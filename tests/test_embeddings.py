"""Embedding providers, privacy gate, vector-space guard, and dynamic-dimension reindex."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import numpy as np
import pytest

from alfredo import embedding_providers as ep
from alfredo.config import AlfredoConfig
from alfredo.embedding_providers import (
    EmbeddingConfigError,
    EmbeddingMismatchError,
    EmbeddingSettings,
    EmbeddingUnavailableError,
    HashProvider,
    build_provider,
)
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService

FAKE_KEY = "sk-test-DO-NOT-LEAK-123456"


def _vec(n: int, seed: int = 0) -> list[float]:
    rng = np.random.default_rng(seed)
    return (rng.normal(size=n) * 3.0).tolist()  # deliberately not normalized


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(ep._ENV_FIELDS.values()) + [
        "OPENAI_API_KEY",
        "VOYAGE_API_KEY",
        ep.GENERIC_API_KEY_ENV,
        "ALFREDO_LMSTUDIO_URL",
        "ALFREDO_LMSTUDIO_MODEL",
    ]:
        monkeypatch.delenv(name, raising=False)
    # Never touch the real OS keyring from tests.
    import keyring

    monkeypatch.setattr(keyring, "get_password", lambda *a, **k: None)


# ----------------------------------------------------------------------
# Providers (mocked HTTP)
# ----------------------------------------------------------------------
def test_openai_provider_sends_dimensions_and_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        body = json.loads(req.content)
        seen["body"] = body
        data = [
            {"object": "embedding", "index": i, "embedding": _vec(256, i)}
            for i in reversed(range(len(body["input"])))
        ]
        return httpx.Response(200, json={"object": "list", "data": data})

    s = EmbeddingSettings(provider="openai", dimensions=256, allow_remote=True)
    p = build_provider(s, client=_client(handler))
    vecs = p.embed(["a", "b"], kind="query")
    assert seen["url"] == "https://api.openai.com/v1/embeddings"
    assert seen["auth"] == f"Bearer {FAKE_KEY}"
    assert seen["body"] == {"model": "text-embedding-3-small", "input": ["a", "b"], "dimensions": 256}
    assert len(vecs) == 2 and all(len(v) == 256 for v in vecs)
    assert abs(np.linalg.norm(vecs[0]) - 1.0) < 1e-5
    # results are re-ordered by index
    expected0 = np.asarray(_vec(256, 0)) / np.linalg.norm(_vec(256, 0))
    assert np.allclose(vecs[0], expected0, atol=1e-5)
    assert p.identity().dim == 256


def test_voyage_provider_uses_native_input_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", FAKE_KEY)
    bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://ai.mongodb.com/v1/embeddings"
        body = json.loads(req.content)
        bodies.append(body)
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": _vec(512)}], "model": body["model"]}
        )

    s = EmbeddingSettings(provider="voyage", dimensions=512, allow_remote=True)
    p = build_provider(s, client=_client(handler))
    p.embed(["hello"], kind="query")
    p.embed(["hello"], kind="document")
    assert bodies[0]["input_type"] == "query" and bodies[1]["input_type"] == "document"
    assert bodies[0]["output_dimension"] == 512
    assert bodies[0]["input"] == ["hello"]  # no client-side prefix, Voyage applies its own
    assert p.identity().prompt_preset == "none"


def test_voyage_rejects_unsupported_dimension() -> None:
    with pytest.raises(EmbeddingConfigError):
        EmbeddingSettings(provider="voyage", dimensions=300, allow_remote=True).validate()


def test_ollama_native_embed_endpoint() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "http://127.0.0.1:11434/api/embed"
        body = json.loads(req.content)
        assert body["model"] == "embeddinggemma"
        assert body["dimensions"] == 512
        return httpx.Response(200, json={"embeddings": [_vec(768) for _ in body["input"]]})

    p = build_provider(EmbeddingSettings(provider="ollama"), client=_client(handler))
    vecs = p.embed(["x", "y", "z"])
    assert len(vecs) == 3 and len(vecs[0]) == 512  # server ignored dims: truncated client side
    assert not EmbeddingSettings(provider="ollama").is_remote


def test_lmstudio_autodetects_embeddinggemma_and_truncates() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "qwen3-8b"}, {"id": "text-embedding-embeddinggemma-300m"}]},
            )
        body = json.loads(req.content)
        assert body["model"] == "text-embedding-embeddinggemma-300m"
        assert "dimensions" not in body
        assert body["input"] == ["raw text"]  # historical behavior: no task prompt
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": _vec(768)}]})

    p = build_provider(EmbeddingSettings(provider="lmstudio"), client=_client(handler))
    v = p.embed(["raw text"], kind="query")[0]
    assert len(v) == 512
    ident = p.identity()
    assert ident.model == "text-embedding-embeddinggemma-300m" and ident.dim == 512


def test_lmstudio_unreachable_fails_loudly() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    p = build_provider(EmbeddingSettings(provider="lmstudio"), client=_client(handler))
    with pytest.raises(EmbeddingUnavailableError):
        p.embed(["hello"])


def test_openai_compatible_with_prefix_preset_and_generic_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ep.GENERIC_API_KEY_ENV, FAKE_KEY)

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "http://127.0.0.1:8000/v1/embeddings"
        assert req.headers["authorization"] == f"Bearer {FAKE_KEY}"
        body = json.loads(req.content)
        assert "dimensions" not in body
        assert body["input"] == ["search_query: hi"]
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": _vec(768)}]})

    s = EmbeddingSettings(
        provider="openai-compatible", base_url="http://127.0.0.1:8000/v1", model="nomic-embed-text"
    )
    assert s.effective_dimensions == 768
    p = build_provider(s, client=_client(handler))
    assert len(p.embed(["hi"], kind="query")[0]) == 768
    with pytest.raises(EmbeddingConfigError):
        EmbeddingSettings(provider="openai-compatible", model="m").validate()


def test_remote_requires_opt_in_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    with pytest.raises(EmbeddingConfigError, match="remote"):
        build_provider(EmbeddingSettings(provider="openai"))
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(EmbeddingConfigError, match="OPENAI_API_KEY"):
        build_provider(EmbeddingSettings(provider="openai", allow_remote=True))
    # A non-loopback openai-compatible host also counts as remote.
    s = EmbeddingSettings(provider="openai-compatible", base_url="https://api.mistral.ai/v1", model="mistral-embed")
    assert s.is_remote and s.max_embed_sensitivity == "private"


def test_errors_never_leak_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}})

    p = build_provider(EmbeddingSettings(provider="openai", allow_remote=True), client=_client(handler))
    with pytest.raises(EmbeddingUnavailableError) as exc:
        p.embed(["hello"])
    assert "401" in str(exc.value)
    assert FAKE_KEY not in str(exc.value)


def test_short_vector_is_an_error_not_padded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": _vec(128)}]})

    s = EmbeddingSettings(provider="openai", dimensions=256, allow_remote=True)
    with pytest.raises(EmbeddingUnavailableError, match="128"):
        build_provider(s, client=_client(handler)).embed(["x"])


def test_unknown_model_requires_explicit_dimensions() -> None:
    s = EmbeddingSettings(provider="openai-compatible", base_url="http://localhost:9/v1", model="mystery")
    assert s.effective_dimensions is None
    with pytest.raises(EmbeddingConfigError, match="dimension"):
        build_provider(s)


# ----------------------------------------------------------------------
# Settings resolution
# ----------------------------------------------------------------------
def test_settings_precedence_and_file_has_no_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AlfredoConfig(home_dir=tmp_path, embedding_backend="lmstudio")
    # Defaults: LM Studio 512d, identical to the historical behavior.
    s = ep.resolve_settings(cfg)
    assert (s.provider, s.effective_dimensions, s.is_remote) == ("lmstudio", 512, False)

    ep.save_settings_file(
        cfg, EmbeddingSettings(provider="voyage", model="voyage-4-lite", dimensions=256, allow_remote=True)
    )
    monkeypatch.setenv("VOYAGE_API_KEY", FAKE_KEY)
    s = ep.resolve_settings(cfg)
    assert (s.provider, s.effective_model, s.effective_dimensions) == ("voyage", "voyage-4-lite", 256)
    assert s.sources["provider"] == "file"
    assert FAKE_KEY not in ep.settings_path(cfg).read_text()
    if os.name != "nt":
        assert ep.settings_path(cfg).stat().st_mode & 0o777 == 0o600  # same as config.toml

    monkeypatch.setenv("ALFREDO_EMBEDDING_DIMENSIONS", "1024")
    assert ep.resolve_settings(cfg).effective_dimensions == 1024

    # Test hash mode always wins.
    assert ep.resolve_settings(AlfredoConfig(home_dir=tmp_path, embedding_backend="hash")).provider == "hash"


def test_legacy_lmstudio_env_still_honored(tmp_path: Path) -> None:
    cfg = AlfredoConfig(
        home_dir=tmp_path,
        embedding_backend="lmstudio",
        lmstudio_url="http://127.0.0.1:4321/v1",
        lmstudio_model="my-embed",
    )
    s = ep.resolve_settings(cfg)
    assert s.effective_base_url == "http://127.0.0.1:4321/v1"
    assert s.effective_model == "my-embed"


# ----------------------------------------------------------------------
# Service level: vector-space guard, reindex to a new dimension, privacy gate
# ----------------------------------------------------------------------
def _svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dim: int | None = None) -> MemoryService:
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    if dim is None:
        monkeypatch.delenv("ALFREDO_EMBEDDING_DIMENSIONS", raising=False)
    else:
        monkeypatch.setenv("ALFREDO_EMBEDDING_DIMENSIONS", str(dim))
    clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    return MemoryService(config=cfg, db_key="test-secret-master-key-12345")


def test_dimension_mismatch_blocks_then_reindex_rebuilds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _svc(tmp_path, monkeypatch)
    svc.add_fact(title="Kayak", content="Sea kayaking trip in Brittany.", circle="hobbies", profile_name="ui")
    svc.add_fact(title="Expo", content="Building a mobile app with Expo.", circle="pro", profile_name="ui")
    assert svc.embedding_status()["status"] == "ok"
    with svc.db.session() as conn:
        assert svc.db.get_meta(conn)["embedding.dim"] == "512"

    # Same DB, new configured dimension: vector writes and search must be refused.
    svc2 = _svc(tmp_path, monkeypatch, dim=256)
    st = svc2.embedding_status()
    assert st["status"] == "mismatch"
    with pytest.raises(EmbeddingMismatchError, match="alfredo reindex"):
        svc2.add_fact(title="New", content="Should fail loudly.", profile_name="ui")
    with pytest.raises(EmbeddingMismatchError):
        svc2.search(query="kayak", profile_name="personal")
    # The failed write did not leave a partial row behind.
    with svc2.db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 2

    res = svc2.reindex_all()
    assert res["dim"] == 256 and res["vectors"] == 2
    with svc2.db.session() as conn:
        assert svc2.db.vec_dim(conn) == 256
        assert svc2.db.get_meta(conn)["embedding.dim"] == "256"
    assert svc2.embedding_status()["status"] == "ok"
    hits = svc2.search(query="kayak Brittany", profile_name="personal")
    assert hits and hits[0]["title"] == "Kayak"
    svc2.add_fact(title="Works", content="Writes are accepted again.", profile_name="ui")

    # And the old 512d configuration is now the one refused.
    svc3 = _svc(tmp_path, monkeypatch)
    with pytest.raises(EmbeddingMismatchError):
        svc3.search(query="kayak", profile_name="personal")


def test_different_model_same_dim_is_detected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _svc(tmp_path, monkeypatch)
    svc.add_fact(title="A", content="alpha beta", profile_name="ui")
    other = ep.EmbeddingIdentity("lmstudio", "text-embedding-embeddinggemma-300m", 512, "none")
    with svc.db.session() as conn:
        with pytest.raises(EmbeddingMismatchError, match="embeddinggemma"):
            svc.db.check_embedding_identity(conn, other)
    # Changing only the prompt preset also changes the vector space.
    prompted = ep.EmbeddingIdentity("hash", "blake2b-hash", 512, "embeddinggemma")
    assert prompted.fingerprint != svc.embedder.identity().fingerprint


def test_legacy_database_without_metadata_is_adopted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _svc(tmp_path, monkeypatch)
    svc.add_fact(title="Legacy", content="Built before metadata existed.", profile_name="ui")
    with svc.db.session() as conn:
        conn.execute("DELETE FROM alfredo_meta")
    svc2 = _svc(tmp_path, monkeypatch)
    assert svc2.embedding_status()["status"] == "legacy"
    assert svc2.search(query="legacy metadata", profile_name="personal")
    assert svc2.embedding_status()["status"] == "ok"


def test_remote_provider_keeps_sensitive_fts_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _svc(tmp_path, monkeypatch)
    # Simulate a remote provider: privacy policy from remote settings, vectors from the hash model.
    svc.embedder.settings = EmbeddingSettings(provider="openai", dimensions=512, allow_remote=True)
    svc.embedder._provider = HashProvider(EmbeddingSettings(provider="hash"))
    assert svc.embedder.can_embed("private")
    assert not svc.embedder.can_embed("sensitive")
    assert not svc.embedder.can_embed("secret")

    svc.add_fact(title="Pub", content="Public talk about Expo.", sensitivity="public", profile_name="ui")
    svc.add_fact(title="Health", content="Medical appointment details.", sensitivity="sensitive", profile_name="ui")
    with svc.db.session() as conn:
        assert svc.db.vec_count(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] == 2

    # Opting in to 'sensitive' for remote embeds them on reindex.
    svc.embedder.settings.remote_max_sensitivity = "sensitive"
    assert svc.reindex_all()["vectors"] == 2


def test_raising_sensitivity_to_secret_drops_vector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _svc(tmp_path, monkeypatch)
    fact = svc.add_fact(title="Pin", content="Door code memo.", profile_name="ui")
    with svc.db.session() as conn:
        assert svc.db.vec_count(conn) == 1
    svc.update_fact_direct(fact_id=fact["id"], sensitivity="secret")
    with svc.db.session() as conn:
        assert svc.db.vec_count(conn) == 0


def test_cli_set_writes_settings_without_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from alfredo.cli import app

    monkeypatch.setenv("ALFREDO_HOME", str(tmp_path))
    runner = CliRunner()
    res = runner.invoke(app, ["embeddings", "set", "--provider", "openai", "--dimensions", "512"], input="n\n")
    assert res.exit_code == 0, res.output
    data = json.loads((tmp_path / "embeddings.json").read_text())
    assert data["provider"] == "openai" and data["allow_remote"] is False
    assert "Privacy warning" in " ".join(res.output.split())

    res = runner.invoke(app, ["embeddings", "set", "--provider", "voyage", "--yes"])
    assert res.exit_code == 0, res.output
    data = json.loads((tmp_path / "embeddings.json").read_text())
    assert data["provider"] == "voyage" and data["allow_remote"] is True
    assert not any("key" in k and k != "api_key_env" for k in data)

    res = runner.invoke(app, ["embeddings", "set", "--provider", "voyage", "--dimensions", "300"])
    assert res.exit_code == 2
