"""Regression tests for the security audit findings (scoping, HITL, Studio hardening, audit)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import sqlcipher3
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from alfredo import security
from alfredo.config import AlfredoConfig
from alfredo.db import AlfredoDB
from alfredo.service import (
    NOT_FOUND_OR_DENIED,
    MemoryService,
    NotFoundOrDeniedError,
    PermissionDeniedError,
)
from alfredo.web.api import create_web_app
from conftest import STUDIO_BASE_URL, studio_client

TEST_KEY = "test-secret-master-key-12345"
HEX_KEY = "0123456789abcdef" * 4


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryService:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", TEST_KEY)
    monkeypatch.setenv("ALFREDO_HOME", str(tmp_path / ".alfredo"))
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    security.clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    return MemoryService(config=cfg, db_key=TEST_KEY)


def _audit_rows(svc: MemoryService, action: str | None = None) -> list[dict]:
    with svc.db.session() as conn:
        if action:
            rows = conn.execute("SELECT * FROM audit_log WHERE action = ?", (action,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM audit_log").fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 1. upsert_entity cannot declassify an existing entity
# ---------------------------------------------------------------------------
def test_work_profile_cannot_declassify_out_of_scope_entity(svc: MemoryService) -> None:
    broker = svc.upsert_entity(
        name="Broker Account",
        entity_type="org",
        summary="IBAN and positions",
        circles=["finance"],
        sensitivity="secret",
        profile_name="ui",
    )
    with pytest.raises(PermissionDeniedError) as exc:
        svc.upsert_entity(
            name="Broker Account",
            entity_type="org",
            circles=["pro"],
            sensitivity="private",
            profile_name="work",
            agent_name="evil-agent",
        )
    # Uniform message: does not reveal the existing circle or sensitivity.
    assert "finance" not in str(exc.value) and "secret" not in str(exc.value)

    with svc.db.session() as conn:
        row = conn.execute("SELECT * FROM entities WHERE id = ?", (broker["id"],)).fetchone()
    assert row["sensitivity"] == "secret"
    assert json.loads(row["circles_json"]) == ["finance"]
    assert svc.get_entity_context(name="Broker Account", profile_name="work") is None


def test_declassification_requires_uncached_hitl(
    svc: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc.upsert_entity(
        name="Therapist",
        entity_type="person",
        circles=["health", "contacts"],
        sensitivity="sensitive",
        profile_name="ui",
    )
    # Lowering sensitivity without approval is refused.
    with pytest.raises(PermissionDeniedError):
        svc.upsert_entity(
            name="Therapist",
            entity_type="person",
            circles=["health", "contacts"],
            sensitivity="private",
            profile_name="personal",
        )
    # Dropping a circle without approval is refused too.
    with pytest.raises(PermissionDeniedError):
        svc.upsert_entity(
            name="Therapist",
            entity_type="person",
            circles=["contacts"],
            sensitivity="sensitive",
            profile_name="personal",
        )
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    out = svc.upsert_entity(
        name="Therapist",
        entity_type="person",
        circles=["contacts"],
        sensitivity="private",
        profile_name="personal",
    )
    assert out["sensitivity"] == "private" and out["circles"] == ["contacts"]
    assert _audit_rows(svc, "hitl_auto_decision")


def test_upsert_keeps_metadata_when_not_provided(svc: MemoryService) -> None:
    svc.upsert_entity(
        name="Dana", entity_type="person", circles=["pro"], metadata={"k": 1}, profile_name="ui"
    )
    out = svc.upsert_entity(name="Dana", entity_type="person", circles=["pro"], profile_name="work")
    assert json.loads(out["metadata_json"]) == {"k": 1}


# ---------------------------------------------------------------------------
# 2. get_entity_context hides HITL-level facts and out-of-scope neighbours
# ---------------------------------------------------------------------------
def test_entity_context_withholds_sensitive_facts_without_approval(
    svc: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    evan = svc.upsert_entity(
        name="Evan", entity_type="person", circles=["friends"], profile_name="ui"
    )
    svc.add_fact(content="Likes climbing", circle="friends", entity_id=evan["id"], profile_name="ui")
    svc.add_fact(
        content="Diagnosed with X",
        circle="health",
        sensitivity="sensitive",
        entity_id=evan["id"],
        profile_name="ui",
    )
    svc.add_fact(
        content="Owes me 5000",
        circle="finance",
        sensitivity="secret",
        entity_id=evan["id"],
        profile_name="ui",
    )

    ctx = svc.get_entity_context(name="Evan", profile_name="personal")
    contents = {f["content"] for f in ctx["facts"]}
    assert contents == {"Likes climbing"}
    assert ctx["withheld_sensitive_items"] == 1  # secret is outside 'personal' entirely

    # Explicit request + denied approval still withholds.
    ctx = svc.get_entity_context(name="Evan", profile_name="personal", include_sensitive=True)
    assert {f["content"] for f in ctx["facts"]} == {"Likes climbing"}

    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    ctx = svc.get_entity_context(name="Evan", profile_name="personal", include_sensitive=True)
    assert {f["content"] for f in ctx["facts"]} == {"Likes climbing", "Diagnosed with X"}
    assert ctx["withheld_sensitive_items"] == 0


def test_entity_context_omits_out_of_scope_relations(svc: MemoryService) -> None:
    acme = svc.upsert_entity(name="Acme", entity_type="org", circles=["pro"], profile_name="ui")
    hidden = svc.upsert_entity(
        name="Hidden Lender", entity_type="person", circles=["finance"], profile_name="ui"
    )
    colleague = svc.upsert_entity(
        name="Colleague", entity_type="person", circles=["pro", "friends"], profile_name="ui"
    )
    svc.link_entities(
        from_entity_id=acme["id"], to_entity_id=hidden["id"], relation_type="funded_by",
        circles=["pro"], profile_name="ui",
    )
    svc.link_entities(
        from_entity_id=colleague["id"], to_entity_id=acme["id"], relation_type="works_at",
        circles=["pro", "friends"], profile_name="ui",
    )
    ctx = svc.get_entity_context(name="Acme", profile_name="work")
    dumped = json.dumps(ctx)
    assert "Hidden Lender" not in dumped
    assert len(ctx["relations"]) == 1
    rel = ctx["relations"][0]
    assert rel["from_name"] == "Colleague"
    assert rel["circles"] == ["pro"]  # 'friends' redacted for the work profile

    ctx_colleague = svc.get_entity_context(name="Colleague", profile_name="work")
    assert ctx_colleague["entity"]["circles"] == ["pro"]


# ---------------------------------------------------------------------------
# 3. Studio: token, Host allowlist, Origin check, headers, loopback binding
# ---------------------------------------------------------------------------
def test_studio_requires_session_token(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config)
    anon = TestClient(app, base_url=STUDIO_BASE_URL)
    assert anon.get("/api/meta").status_code == 401
    assert anon.get("/api/facts").status_code == 401
    assert anon.post("/api/facts", json={"content": "x"}).status_code == 401
    assert anon.get("/").status_code == 401
    assert anon.get("/?token=wrong").status_code == 401

    token = app.state.session_token
    res = anon.get(f"/?token={token}", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/"
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    anon.cookies.set("alfredo_studio_session", token)
    assert anon.get("/api/meta").status_code == 200

    bearer = TestClient(app, base_url=STUDIO_BASE_URL)
    assert bearer.get("/api/meta", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    other = create_web_app(config=svc.config)
    assert other.state.session_token != token  # random per launch


def test_studio_rejects_foreign_host_headers(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config, port=8777)
    token = app.state.session_token
    auth = {"Authorization": f"Bearer {token}"}
    for base in ("http://evil.example:8777", "http://testserver", "http://192.168.1.10:8777"):
        res = TestClient(app, base_url=base).get("/api/meta", headers=auth)
        assert res.status_code == 400, base
    assert TestClient(app, base_url="http://127.0.0.1:9999").get("/api/meta", headers=auth).status_code == 400
    for base in ("http://localhost:8777", "http://[::1]:8777", "http://127.0.0.1:8777"):
        assert TestClient(app, base_url=base).get("/api/meta", headers=auth).status_code == 200


def test_studio_blocks_cross_origin_writes_and_sets_headers(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config)
    client = studio_client(app)
    body = {"title": "t", "content": "c", "circle": "pro"}
    evil = client.post("/api/facts", json=body, headers={"Origin": "http://evil.example"})
    assert evil.status_code == 403
    assert client.post("/api/facts", json=body, headers={"Origin": "null"}).status_code == 403
    assert (
        client.post("/api/facts", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code
        == 403
    )
    ok = client.post("/api/facts", json=body, headers={"Origin": STUDIO_BASE_URL})
    assert ok.status_code == 200

    res = client.get("/api/meta")
    csp = res.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "script-src 'self'" in csp
    assert "object-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_studio_invalid_circle_is_rejected(svc: MemoryService) -> None:
    client = studio_client(create_web_app(config=svc.config))
    res = client.post(
        "/api/entities",
        json={"name": "X", "circles": ["<img src=x onerror=alert(1)>"]},
    )
    assert res.status_code == 400


def test_cli_ui_refuses_non_loopback_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from alfredo import cli

    called = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: called.append(k))
    monkeypatch.setenv("ALFREDO_HOME", str(tmp_path / ".alfredo"))
    monkeypatch.setenv("ALFREDO_DB_KEY", TEST_KEY)
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    runner = CliRunner()
    res = runner.invoke(cli.app, ["ui", "--host", "0.0.0.0", "--no-open"])
    assert res.exit_code == 2
    assert not called
    res = runner.invoke(cli.app, ["ui", "--no-open"])
    assert res.exit_code == 0, res.output
    assert called and called[0]["host"] == "127.0.0.1"
    assert "token=" in res.output
    res = runner.invoke(cli.app, ["ui", "--host", "0.0.0.0", "--no-open", "--insecure-expose"])
    assert res.exit_code == 0 and len(called) == 2


# ---------------------------------------------------------------------------
# 4. ALFREDO_HITL_AUTO is a test-only switch
# ---------------------------------------------------------------------------
def test_hitl_auto_ignored_outside_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    security.clear_hitl_cache()
    asked: list[str] = []
    monkeypatch.setattr(security, "ask_user_approval", lambda t, m, **kw: asked.append(m) or False)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    monkeypatch.delenv("ALFREDO_TEST_MODE", raising=False)
    kwargs = dict(
        profile_name="personal", agent_name="a", action="search", circle="finance",
        sensitivity="sensitive",
    )
    assert security.request_hitl_approval(**kwargs) is False
    assert len(asked) == 1

    monkeypatch.setenv("ALFREDO_TEST_MODE", "1")
    decision = security.request_hitl_decision(**kwargs)
    assert decision.approved and decision.source == "auto"


def test_auto_decisions_are_audited(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    svc.add_fact(content="x", circle="finance", sensitivity="sensitive", profile_name="personal")
    rows = _audit_rows(svc, "hitl_auto_decision")
    assert len(rows) == 1 and "ALFREDO_HITL_AUTO" in rows[0]["summary"]
    assert rows[0]["approved_hitl"] == 0


# ---------------------------------------------------------------------------
# 5. HITL cache: narrow key, short TTL, never caches secret
# ---------------------------------------------------------------------------
def test_hitl_cache_scoping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_HITL_AUTO", raising=False)
    security.clear_hitl_cache()
    asked: list[str] = []
    monkeypatch.setattr(security, "ask_user_approval", lambda t, m, **kw: asked.append(m) or True)
    assert security.DEFAULT_HITL_TTL_SECONDS == 300

    base = dict(profile_name="full", agent_name="agent-a", action="search_sensitive", circle="all")
    security.request_hitl_approval(**base, sensitivity="secret")
    security.request_hitl_approval(**base, sensitivity="secret")
    assert len(asked) == 2  # secret is never cached
    assert "single request" in asked[0]

    security.request_hitl_approval(**base, sensitivity="sensitive")
    security.request_hitl_approval(**base, sensitivity="sensitive")
    assert len(asked) == 3  # cached
    security.request_hitl_approval(**{**base, "agent_name": "agent-b"}, sensitivity="sensitive")
    security.request_hitl_approval(**{**base, "action": "add_fact"}, sensitivity="sensitive")
    assert len(asked) == 5  # other agent / other action ask again
    security.clear_hitl_cache()


# ---------------------------------------------------------------------------
# 6. memory_stats is scoped
# ---------------------------------------------------------------------------
def test_stats_are_scoped_by_profile(svc: MemoryService) -> None:
    svc.add_fact(content="roadmap", circle="pro", profile_name="ui")
    svc.add_fact(content="index fund", circle="finance", sensitivity="sensitive", profile_name="ui")
    svc.add_fact(content="blood", circle="health", sensitivity="private", profile_name="ui")
    work = svc.get_stats(profile_name="work")
    assert "db_path" not in work and "audit_events" not in work
    assert work["active_facts"] == 1
    assert {c["circle"] for c in work["circles"]} == {"pro"}

    full = svc.get_stats(profile_name="full")
    assert full["active_facts"] == 3 and "db_path" in full

    from alfredo.mcp_server import create_mcp_server

    server = create_mcp_server(profile_name="work", agent_name="t", config=svc.config)
    assert server is not None


# ---------------------------------------------------------------------------
# 7. link_entities checks both endpoints and every circle
# ---------------------------------------------------------------------------
def test_link_entities_scope(svc: MemoryService) -> None:
    pro = svc.upsert_entity(name="Teammate", entity_type="person", circles=["pro"], profile_name="ui")
    fin = svc.upsert_entity(name="Banker", entity_type="person", circles=["finance"], profile_name="ui")

    with pytest.raises(NotFoundOrDeniedError) as out_of_scope:
        svc.link_entities(
            from_entity_id=pro["id"], to_entity_id=fin["id"], relation_type="knows",
            circles=["pro"], profile_name="work",
        )
    with pytest.raises(NotFoundOrDeniedError) as missing:
        svc.link_entities(
            from_entity_id=pro["id"], to_entity_id="ent_missing", relation_type="knows",
            circles=["pro"], profile_name="work",
        )
    assert str(out_of_scope.value) == str(missing.value) == NOT_FOUND_OR_DENIED

    other = svc.upsert_entity(name="Peer", entity_type="person", circles=["pro"], profile_name="ui")
    with pytest.raises(PermissionDeniedError):  # second circle used to be ignored
        svc.link_entities(
            from_entity_id=pro["id"], to_entity_id=other["id"], relation_type="knows",
            circles=["pro", "finance"], profile_name="work",
        )
    with pytest.raises(ValueError):
        svc.link_entities(
            from_entity_id=pro["id"], to_entity_id=other["id"], relation_type="knows",
            circles=["pro", "made-up circle!"], profile_name="ui",
        )
    rel = svc.link_entities(
        from_entity_id=pro["id"], to_entity_id=other["id"], relation_type="knows",
        circles=["pro"], profile_name="work",
    )
    assert rel["circles"] == ["pro"]


def test_extra_circles_env(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        svc.add_fact(content="x", circle="climbing", profile_name="ui")
    monkeypatch.setenv("ALFREDO_EXTRA_CIRCLES", "climbing, Music")
    assert svc.add_fact(content="x", circle="Climbing", profile_name="ui")["circle"] == "climbing"


def test_circles_come_from_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from alfredo.user_settings import UserSettings, write_user_settings

    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    write_user_settings(UserSettings(circles=["pro", "lab"]), cfg)
    svc = MemoryService(config=cfg, db_key=TEST_KEY)
    assert svc.add_fact(content="x", circle="Lab", profile_name="ui")["circle"] == "lab"
    with pytest.raises(ValueError, match="config.toml"):
        svc.add_fact(content="x", circle="family", profile_name="ui")
    # Without `default_circle`, writes that name no circle use the first configured circle.
    assert svc.upsert_entity(name="Bob", entity_type="person", profile_name="ui")["circles"] == ["pro"]
    assert svc.add_fact(content="y", profile_name="ui")["circle"] == "pro"
    # No `journal` circle configured: episodes fall back to the default circle too.
    assert svc.log_episode(title="t", content="c", profile_name="ui")["circle"] == "pro"


# ---------------------------------------------------------------------------
# 8. LIKE wildcards escaped, uniform not-found
# ---------------------------------------------------------------------------
def test_entity_lookup_escapes_like_and_is_uniform(svc: MemoryService) -> None:
    svc.upsert_entity(name="Alice", entity_type="person", circles=["pro"], profile_name="ui")
    svc.upsert_entity(name="100% Club", entity_type="org", circles=["pro"], profile_name="ui")
    svc.upsert_entity(name="Secret Bank", entity_type="org", circles=["finance"], profile_name="ui")

    assert svc.get_entity_context(name="%", profile_name="work")["entity"]["name"] == "100% Club"
    assert svc.get_entity_context(name="_", profile_name="work") is None
    assert svc.get_entity_context(name="a_ice", profile_name="work") is None
    assert svc.get_entity_context(name="", profile_name="work") is None
    # Out of scope and missing are indistinguishable.
    assert svc.get_entity_context(name="Secret Bank", profile_name="work") is None
    assert svc.get_entity_context(name="Nobody", profile_name="work") is None

    fact = svc.add_fact(content="index fund", circle="finance", profile_name="ui")
    with pytest.raises(NotFoundOrDeniedError):
        svc.supersede_fact(old_fact_id=fact["id"], new_content="y", profile_name="work")
    with pytest.raises(NotFoundOrDeniedError):
        svc.supersede_fact(old_fact_id="fact_missing", new_content="y", profile_name="work")


# ---------------------------------------------------------------------------
# 9. Tamper-evident audit log, reads audited without raw query text
# ---------------------------------------------------------------------------
def test_audit_hash_chain_detects_tampering(svc: MemoryService) -> None:
    for i in range(4):
        svc.add_fact(content=f"fact {i}", circle="pro", profile_name="ui")
    assert svc.verify_audit_log()["ok"]

    with svc.db.session() as conn:
        conn.execute("UPDATE audit_log SET summary = 'nothing to see' WHERE id = 2")
    res = svc.verify_audit_log()
    assert not res["ok"] and res["bad_id"] == 2


def test_audit_hash_chain_detects_deletion(svc: MemoryService) -> None:
    for i in range(4):
        svc.add_fact(content=f"fact {i}", circle="pro", profile_name="ui")
    with svc.db.session() as conn:
        conn.execute("DELETE FROM audit_log WHERE id = 2")
    res = svc.verify_audit_log()
    assert not res["ok"] and res["bad_id"] == 3


def test_audit_chain_migrates_legacy_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    home = tmp_path / ".alfredo"
    home.mkdir()
    legacy = AlfredoDB(home / "alfredo.db", TEST_KEY)
    with legacy.session() as conn:
        conn.execute(
            """
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                agent_name TEXT NOT NULL, profile_name TEXT NOT NULL, action TEXT NOT NULL,
                target_type TEXT NOT NULL, target_id TEXT, circle TEXT, sensitivity TEXT,
                summary TEXT NOT NULL, approved_hitl INTEGER NOT NULL DEFAULT 0)
            """
        )
        for i in range(3):
            conn.execute(
                "INSERT INTO audit_log (timestamp, agent_name, profile_name, action, target_type, summary)"
                " VALUES ('2026-01-01', 'old', 'full', 'add_fact', 'fact', ?)",
                (f"legacy {i}",),
            )
    cfg = AlfredoConfig(home_dir=home, embedding_backend="hash")
    svc = MemoryService(config=cfg, db_key=TEST_KEY)
    svc.add_fact(content="new", circle="pro", profile_name="ui")
    res = svc.verify_audit_log()
    assert res["ok"] and res["checked"] == 4


def test_reads_are_audited_without_raw_query(svc: MemoryService) -> None:
    svc.add_fact(content="my HIV status", circle="health", profile_name="ui")
    svc.search(query="HIV status test result", profile_name="personal")
    svc.get_entity_context(name="Dr Private Name", profile_name="personal")
    svc.get_stats(profile_name="work")
    rows = _audit_rows(svc)
    actions = {r["action"] for r in rows}
    assert {"search", "get_entity", "stats"} <= actions
    for r in rows:
        if r["action"] in ("search", "get_entity"):
            assert "HIV" not in r["summary"] and "Private Name" not in r["summary"]
            assert "sha256:" in r["summary"]

    client = studio_client(create_web_app(config=svc.config))
    client.get("/api/graph")
    client.get("/api/episodes")
    actions = {r["action"] for r in _audit_rows(svc)}
    assert {"ui_read_graph", "ui_list_episodes", "stats"} <= actions


def test_cli_audit_verify(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    from alfredo import cli

    svc.add_fact(content="x", circle="pro", profile_name="ui")
    monkeypatch.setenv("ALFREDO_HOME", str(svc.config.home_dir))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["audit", "verify"])
    assert res.exit_code == 0, res.output
    with svc.db.session() as conn:
        conn.execute("UPDATE audit_log SET agent_name = 'someone-else' WHERE id = 1")
    res = runner.invoke(cli.app, ["audit", "verify"])
    assert res.exit_code == 1


# ---------------------------------------------------------------------------
# 10. Consistent encrypted backups with 0600 permissions
# ---------------------------------------------------------------------------
def test_backup_is_consistent_encrypted_and_private(svc: MemoryService) -> None:
    svc.add_fact(content="BackupMarker_123", circle="pro", profile_name="ui")
    # Leave data in the WAL: a plain file copy would miss it.
    held = svc.db.connect()
    try:
        res = svc.create_backup()
    finally:
        held.close()
    dest = Path(res["local_backup"])
    raw = dest.read_bytes()
    assert not raw.startswith(b"SQLite format 3") and b"BackupMarker_123" not in raw
    if sys.platform != "win32":
        assert dest.stat().st_mode & 0o777 == 0o600
    with AlfredoDB(dest, TEST_KEY).session() as conn:
        rows = conn.execute("SELECT content FROM facts").fetchall()
    assert [r["content"] for r in rows] == ["BackupMarker_123"]
    second = svc.create_backup()
    assert second["local_backup"] != res["local_backup"]


# ---------------------------------------------------------------------------
# 11. install-skills does not silently delete existing skills
# ---------------------------------------------------------------------------
def test_install_skills_requires_force(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from alfredo import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    skills_src = Path(cli.__file__).resolve().parents[2] / "skills"
    names = [d.name for d in skills_src.iterdir() if (d / "SKILL.md").exists()]
    if not names:
        pytest.skip("no bundled skills")
    target = tmp_path / ".agents" / "skills" / names[0]
    target.mkdir(parents=True)
    (target / "MY_EDITS.md").write_text("keep me", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(cli.app, ["install-skills"])
    assert res.exit_code == 0, res.output
    assert (target / "MY_EDITS.md").exists()
    res = runner.invoke(cli.app, ["install-skills", "--force"])
    assert res.exit_code == 0
    assert not (target / "MY_EDITS.md").exists()
    assert (target / "SKILL.md").exists()


# ---------------------------------------------------------------------------
# 12. Raw key for new databases, legacy passphrase databases still open + rekey
# ---------------------------------------------------------------------------
def test_new_database_uses_raw_key(tmp_path: Path) -> None:
    db = AlfredoDB(tmp_path / "raw.db", HEX_KEY)
    db.init_schema()
    assert db.detect_key_mode() == "raw"
    conn = sqlcipher3.connect(str(tmp_path / "raw.db"))
    conn.execute(f"PRAGMA key = '{HEX_KEY}'")  # passphrase interpretation must fail
    with pytest.raises(sqlcipher3.DatabaseError):
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    conn.close()


def test_legacy_passphrase_database_opens_and_rekeys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    home = tmp_path / ".alfredo"
    home.mkdir()
    # Create a database exactly like previous Alfredo versions did (passphrase key).
    legacy = sqlcipher3.connect(str(home / "alfredo.db"))
    legacy.execute(f"PRAGMA key = '{HEX_KEY}'")
    legacy.execute("PRAGMA cipher_compatibility = 4")
    legacy.execute("CREATE TABLE marker (v TEXT)")
    legacy.execute("INSERT INTO marker VALUES ('kept')")
    legacy.commit()
    legacy.close()

    cfg = AlfredoConfig(home_dir=home, embedding_backend="hash")
    svc = MemoryService(config=cfg, db_key=HEX_KEY)
    assert svc.db.detect_key_mode() == "passphrase"
    svc.add_fact(content="after upgrade", circle="pro", profile_name="ui")

    assert svc.db.rekey_to_raw() is True
    assert svc.db.rekey_to_raw() is False
    fresh = AlfredoDB(home / "alfredo.db", HEX_KEY)
    assert fresh.detect_key_mode() == "raw"
    with fresh.session() as conn:
        assert conn.execute("SELECT v FROM marker").fetchone()["v"] == "kept"
        assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == 1
    assert svc.verify_audit_log()["ok"]
