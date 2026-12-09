"""Tests for `alfredo demo`: isolated demo home, seeding, idempotency, safety, and the tour."""

from __future__ import annotations

import json
import os
from pathlib import Path

import keyring
import pytest
from typer.testing import CliRunner

from alfredo import service as service_module
from alfredo.cli import app
from alfredo.demo import DemoError, init_demo, load_dataset, open_demo_service, run_tour
from alfredo.demo.seed import dataset_circles
from alfredo.security import clear_hitl_cache
from alfredo.user_settings import load_user_settings

runner = CliRunner()


def _flat(text: str) -> str:
    """Collapse whitespace: rich wraps long lines at the test terminal width."""
    return " ".join(text.split())


def _forbid_keyring(*_args, **_kwargs):
    raise AssertionError("The demo must never touch the OS keyring.")


def _forbid_hitl(*_args, **_kwargs):
    raise AssertionError("Seeding the demo must never ask for a HITL decision.")


def _isolate(mp: pytest.MonkeyPatch, root: Path) -> None:
    """Fake HOME so the real ~/.alfredo and ~/.alfredo-demo can never be reached."""
    mp.setenv("HOME", str(root))
    mp.setenv("USERPROFILE", str(root))
    mp.setenv("ALFREDO_HOME", str(root / ".alfredo"))
    mp.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    mp.setenv("ALFREDO_HITL_AUTO", "deny")
    mp.delenv("ALFREDO_DB_KEY", raising=False)
    mp.setattr(keyring, "get_password", _forbid_keyring)
    mp.setattr(keyring, "set_password", _forbid_keyring)
    mp.setattr(service_module, "request_hitl_decision", _forbid_hitl)
    clear_hitl_cache()


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _isolate(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory):
    """One full seed of the real dataset, shared by the module (seeding takes a few seconds)."""
    root = tmp_path_factory.mktemp("demo-root")
    with pytest.MonkeyPatch.context() as mp:
        _isolate(mp, root)
        home = root / "demo-home"
        result = runner.invoke(app, ["demo", "init", "--home", str(home), "--embedding", "hash"])
        yield root, home, result, mp


def test_dataset_is_coherent() -> None:
    data = load_dataset()
    keys = {e["key"] for e in data["entities"]}
    assert 35 <= len(keys) <= 50
    assert len(data["relations"]) >= 60
    assert 120 <= len(data["facts"]) <= 200
    assert len(data["episodes"]) >= 25
    for r in data["relations"]:
        assert r["from"] in keys and r["to"] in keys
    seen: set[str] = set()
    for f in data["facts"]:
        if f.get("entity"):
            assert f["entity"] in keys
        if f.get("supersedes"):
            assert f["supersedes"] in seen
        if f.get("key"):
            seen.add(f["key"])
    multi = [e for e in data["entities"] if len(e["circles"]) >= 3]
    assert multi, "at least one entity must span several circles"
    sens = {f.get("sensitivity", "private") for f in data["facts"]}
    assert {"public", "private", "sensitive", "secret"} - {"public"} <= sens
    raw = (Path(__file__).resolve().parents[1] / "src/alfredo/demo/data.toml").read_text("utf-8")
    assert "\u2014" not in raw  # no em dashes in shipped text
    assert "local" + "-first" not in raw.lower()  # retired tagline, split to keep it out of grep


def test_demo_init_seeds_isolated_home(seeded) -> None:
    root, home, result, _mp = seeded
    assert result.exit_code == 0, result.output
    assert "not semantic" in _flat(result.output).lower()
    assert (home / "demo.json").is_file()
    assert (home / "demo.key").is_file()
    if os.name != "nt":
        for name in ("demo.json", "embeddings.json", "config.toml", "demo.key"):
            assert (home / name).stat().st_mode & 0o777 == 0o600, name
    assert not (root / ".alfredo").exists(), "the real home must stay untouched"
    config = (home / "config.toml").read_text(encoding="utf-8")
    assert 'user_name = "Alex Morgan"' in config

    svc = open_demo_service(home)
    stats = svc.get_stats()
    data = load_dataset()
    assert stats["entities"] == len(data["entities"])
    assert stats["relations"] == len(data["relations"])
    assert stats["episodes"] == len(data["episodes"])
    superseded = sum(1 for f in data["facts"] if f.get("supersedes"))
    assert stats["historical_facts"] == superseded >= 5
    assert stats["active_facts"] == len(data["facts"]) - superseded
    with svc.db.session() as conn:
        agents = {r[0] for r in conn.execute("SELECT DISTINCT agent_name FROM audit_log")}
        denied = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE summary LIKE '%DENIED%' AND approved_hitl = 0"
        ).fetchone()[0]
        vectors = conn.execute("SELECT COUNT(*) FROM memory_vec").fetchone()[0]
        structured_denied = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE hitl = 'denied'"
        ).fetchone()[0]
        sources = {r[0] for r in conn.execute("SELECT DISTINCT source_agent FROM facts")}
        sources |= {r[0] for r in conn.execute("SELECT DISTINCT source_agent FROM episodes")}
    assert {"claude-code", "codex", "lmstudio"} <= agents
    assert denied >= 1
    assert structured_denied == denied
    # Facts and episodes name a simulated source agent, never the seed itself.
    assert "alfredo-demo-seed" not in sources and {"claude-code", "lmstudio"} <= sources
    assert vectors > 0


def test_demo_init_is_idempotent(seeded) -> None:
    _root, home, _result, _mp = seeded
    before = open_demo_service(home).get_stats()
    again = runner.invoke(app, ["demo", "init", "--home", str(home), "--embedding", "hash"])
    assert again.exit_code == 0, again.output
    assert "already initialized" in _flat(again.output)
    after = open_demo_service(home).get_stats()
    for key in ("active_facts", "historical_facts", "entities", "relations", "episodes"):
        assert before[key] == after[key]


def test_tour_work_profile_excludes_health_and_finance(seeded) -> None:
    _root, home, _result, _mp = seeded
    result = runner.invoke(app, ["demo", "tour", "--home", str(home)])
    assert result.exit_code == 0, result.output
    out = result.output
    assert 'Baseline "dump everything"' in out
    assert "health/finance" in out

    work_blocks: list[list[str]] = []
    personal_blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("work agent (work)"):
            current = []
            work_blocks.append(current)
        elif stripped.startswith("personal agent (personal)"):
            current = []
            personal_blocks.append(current)
        elif stripped.startswith("---") or stripped.startswith("Core memory"):
            current = None
        elif current is not None:
            current.append(stripped)
    assert len(work_blocks) == 4 and len(personal_blocks) == 4
    for block in work_blocks:
        text = "\n".join(block)
        assert "[health/" not in text and "[finance/" not in text
        assert "health/finance items: 0" in text
    # The same person is seen through more circles by the personal agent.
    assert "climbs_with" in "\n".join(personal_blocks[1])
    assert "climbs_with" not in "\n".join(work_blocks[1])
    # Sensitive health items stay locked without human approval.
    for block in personal_blocks:
        assert "/sensitive]" not in "\n".join(block) and "/secret]" not in "\n".join(block)
    # Compact: every scoped answer is a small fraction of the naive dump.
    assert "% of the dump" in out


def test_run_tour_mentions_outdated_history(seeded) -> None:
    _root, home, _result, _mp = seeded
    text = run_tour(open_demo_service(home))
    assert "outdated versions" in text
    assert "work core memory" in text


def test_refuses_real_home(isolated: Path) -> None:
    for target in (isolated / ".alfredo", Path("~/.alfredo")):
        result = runner.invoke(
            app, ["demo", "init", "--home", str(target), "--embedding", "hash"]
        )
        assert result.exit_code == 1
        assert "real Alfredo home" in _flat(result.output)
    assert not (isolated / ".alfredo").exists()
    with pytest.raises(DemoError):
        init_demo(isolated, embedding="hash")  # the home directory itself


def test_refuses_foreign_database(isolated: Path) -> None:
    other = isolated / "other"
    other.mkdir()
    (other / "alfredo.db").write_bytes(b"not a demo")
    result = runner.invoke(
        app, ["demo", "init", "--home", str(other), "--embedding", "hash", "--force"]
    )
    assert result.exit_code == 1
    assert "not created by the demo" in _flat(result.output)
    assert (other / "alfredo.db").read_bytes() == b"not a demo"


def _tiny_dataset() -> dict:
    full = load_dataset()
    entities = [e for e in full["entities"] if e["key"] in ("alex", "jonah", "granite")]
    return {
        "persona": full["persona"],
        "entities": entities,
        "relations": [
            {"from": "jonah", "to": "alex", "type": "climbs_with", "circles": ["hobbies", "friends"]},
        ],
        "episodes": [full["episodes"][0]],
        "facts": [
            {"key": "goal", "title": "Goal", "content": "Run 10 km.", "circle": "hobbies"},
            {"supersedes": "goal", "content": "Run a half marathon.", "valid_from": "2026-09-20"},
            {"title": "Bank", "content": "Banks at Coastline.", "circle": "finance", "sensitivity": "sensitive"},
        ],
        "audit": full["audit"][:2],
    }


def test_force_reseeds_without_duplicates(isolated: Path) -> None:
    home = isolated / "tiny-demo"
    first = init_demo(home, embedding="hash", data=_tiny_dataset())
    assert first.status == "created"
    second = init_demo(home, embedding="hash", data=_tiny_dataset())
    assert second.status == "exists"
    third = init_demo(home, embedding="hash", force=True, data=_tiny_dataset())
    assert third.status == "created"
    stats = open_demo_service(home).get_stats()
    assert stats["entities"] == 3
    assert stats["relations"] == 1
    assert stats["active_facts"] == 2
    assert stats["historical_facts"] == 1
    marker = json.loads((home / "demo.json").read_text(encoding="utf-8"))
    assert marker["persona"] == "Alex Morgan"


def test_unreachable_provider_requires_explicit_hash(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALFREDO_EMBEDDING_BACKEND", raising=False)
    monkeypatch.setenv("ALFREDO_EMBEDDING_PROVIDER", "lmstudio")
    monkeypatch.setenv("ALFREDO_EMBEDDING_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("ALFREDO_EMBEDDING_MODEL", "demo-test-model")
    monkeypatch.setenv("ALFREDO_EMBEDDING_DIMENSIONS", "512")
    home = isolated / "offline-demo"
    result = runner.invoke(app, ["demo", "init", "--home", str(home)])
    assert result.exit_code == 1
    assert "--embedding hash" in _flat(result.output)
    assert "not reachable" in _flat(result.output)
    assert not (home / "alfredo.db").exists()


def test_demo_commands_require_init(isolated: Path) -> None:
    result = runner.invoke(app, ["demo", "tour", "--home", str(isolated / "missing")])
    assert result.exit_code == 1
    assert "alfredo demo init" in _flat(result.output)


def test_demo_audit_chain_verifies(seeded) -> None:
    """Replayed audit events with historical timestamps still go through the hash chain."""
    _root, home, result, _mp = seeded
    assert result.exit_code == 0, result.output
    svc = open_demo_service(home)
    report = svc.verify_audit_log()
    assert report["ok"] is True, report
    assert report["checked"] >= len(load_dataset().get("audit", []))


def test_demo_config_declares_dataset_circles(seeded) -> None:
    _root, home, result, _mp = seeded
    assert result.exit_code == 0, result.output
    svc = open_demo_service(home)
    declared = set(load_user_settings(svc.config).circles)
    used = set(dataset_circles(load_dataset()))
    assert used <= declared
    assert {"contacts", "identity"} <= declared


def test_demo_key_is_raw_hex(seeded) -> None:
    _root, home, _result, _mp = seeded
    key = (home / "demo.key").read_text(encoding="utf-8").strip()
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
