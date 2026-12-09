"""Studio audit, overview and fact views: audit filters, explicit HITL states, schema v6
(`audit_log.hitl`), agent vs system audit counts and the fact source agent."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from alfredo.config import AlfredoConfig
from alfredo.db import AUDIT_HASHED_COLUMNS, SCHEMA_VERSION
from alfredo.security import clear_hitl_cache
from alfredo.service import SYSTEM_AUDIT_AGENTS, MemoryService, PermissionDeniedError
from alfredo.web.api import audit_hitl_state, create_web_app
from conftest import studio_client

DB_KEY = "test-secret-master-key-12345"


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryService:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", DB_KEY)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    return MemoryService(config=cfg, db_key=DB_KEY)


def _event(svc: MemoryService, agent: str, ts: str, **kw) -> None:
    svc.record_audit_event(
        agent_name=agent,
        profile_name=kw.pop("profile", "personal"),
        action=kw.pop("action", "search"),
        summary=kw.pop("summary", f"{agent} at {ts}"),
        timestamp=ts,
        **kw,
    )


def _seed_audit(svc: MemoryService) -> None:
    # Inserted out of chronological order on purpose: the API sorts by timestamp.
    _event(svc, "codex", "2026-11-25T10:00:00+00:00", target_type="fact", action="add_fact")
    _event(svc, "claude-code", "2026-11-27T10:00:00+00:00", approved_hitl=True,
           action="search_sensitive", sensitivity="sensitive")
    _event(svc, "agy", "2026-11-26T10:00:00+00:00", hitl="denied", action="search_sensitive",
           summary="HITL DENIED by user: q='x'")
    # Legacy denial: no structured column, recognized from the summary.
    _event(svc, "lmstudio", "2026-11-24T10:00:00+00:00", summary="HITL DENIED by user: inspect 'y'")
    _event(svc, "alfredo-demo-seed", "2026-11-28T10:00:00+00:00", target_type="entity")
    svc.audit_read(action="ui_list_facts", summary="browse")  # studio-ui, timestamp = now


def test_audit_api_filters_sort_and_hitl_states(svc: MemoryService) -> None:
    _seed_audit(svc)
    client = studio_client(create_web_app(config=svc.config))

    def get(**params) -> list[dict]:
        res = client.get("/api/audit", params=params)
        assert res.status_code == 200, res.text
        return res.json()["items"]

    everything = get()
    stamps = [r["timestamp"] for r in everything]
    assert stamps == sorted(stamps, reverse=True)

    agents_only = get(exclude_agents=",".join(SYSTEM_AUDIT_AGENTS))
    assert [r["agent_name"] for r in agents_only] == ["claude-code", "agy", "codex", "lmstudio"]

    states = {r["agent_name"]: r["hitl_state"] for r in agents_only}
    assert states == {"claude-code": "approved", "agy": "denied", "codex": "none", "lmstudio": "denied"}

    assert [r["agent_name"] for r in get(hitl="approved")] == ["claude-code"]
    assert {r["agent_name"] for r in get(hitl="denied")} == {"agy", "lmstudio"}
    assert {r["agent_name"] for r in get(hitl="any")} == {"claude-code", "agy", "lmstudio"}
    assert [r["agent_name"] for r in get(hitl_only=True)] == ["claude-code"]  # older spelling

    assert [r["agent_name"] for r in get(agent="codex")] == ["codex"]
    assert {r["agent_name"] for r in get(kinds="fact,entity")} == {"codex", "alfredo-demo-seed"}
    assert client.get("/api/audit", params={"hitl": "maybe"}).status_code == 400

    body = client.get("/api/audit").json()
    assert set(body["system_agents"]) == set(SYSTEM_AUDIT_AGENTS)
    assert {"codex", "studio-ui"} <= set(body["facets"]["agents"])
    assert svc.verify_audit_log()["ok"]


def test_hitl_denial_is_recorded_explicitly(svc: MemoryService) -> None:
    # ALFREDO_HITL_AUTO=deny: the caller's transaction rolls back, the denial row must survive.
    with pytest.raises(PermissionDeniedError):
        svc.add_fact(content="x", circle="finance", sensitivity="sensitive",
                     profile_name="personal", agent_name="cursor-agent")
    with svc.db.session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM audit_log WHERE hitl = 'denied'")]
    assert len(rows) == 1
    assert rows[0]["agent_name"] == "cursor-agent" and rows[0]["approved_hitl"] == 0
    assert audit_hitl_state(rows[0]) == "denied"
    assert svc.verify_audit_log()["ok"]


def test_hitl_approval_sets_structured_state(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    svc.add_fact(content="x", circle="finance", sensitivity="sensitive", profile_name="personal")
    with svc.db.session() as conn:
        row = conn.execute("SELECT * FROM audit_log WHERE action = 'add_fact'").fetchone()
    assert row["approved_hitl"] == 1 and row["hitl"] == "approved"
    with pytest.raises(ValueError):
        svc.record_audit_event(agent_name="a", profile_name="ui", action="x", summary="s", hitl="maybe")


def _legacy_hash(row: dict, prev_hash: str) -> str:
    """Hash formula of schema v5 and earlier (no `hitl` column)."""
    canonical = json.dumps([row[c] for c in AUDIT_HASHED_COLUMNS], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{prev_hash}\n{canonical}".encode("utf-8")).hexdigest()


def test_migration_6_adds_hitl_without_changing_hashes(svc: MemoryService) -> None:
    for i in range(3):
        _event(svc, "codex", f"2026-11-2{i}T10:00:00+00:00")
    # Emulate a v5 database: no `hitl` column yet.
    with svc.db.session() as conn:
        conn.execute("ALTER TABLE audit_log DROP COLUMN hitl")
        conn.execute("PRAGMA user_version = 5")
        before = {r["id"]: r["hash"] for r in conn.execute("SELECT id, hash FROM audit_log")}
        for r in conn.execute("SELECT * FROM audit_log ORDER BY id"):
            assert r["hash"] == _legacy_hash(dict(r), r["prev_hash"])

    reopened = MemoryService(config=svc.config, db_key=DB_KEY)
    assert reopened.schema_migration["applied"] == [6] == [SCHEMA_VERSION]
    with reopened.db.session() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_log)")}
        assert "hitl" in cols
        after = {r["id"]: r["hash"] for r in conn.execute("SELECT id, hash FROM audit_log")}
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE hitl IS NOT NULL").fetchone()[0] == 0
    assert after == before
    assert reopened.verify_audit_log()["ok"]

    # Idempotent: running the step again changes nothing.
    again = MemoryService(config=svc.config, db_key=DB_KEY)
    assert again.schema_migration["applied"] == []

    # New rows chain onto the old ones; tampering with the new column is detected.
    _event(again, "agy", "2026-11-29T10:00:00+00:00", hitl="denied")
    assert again.verify_audit_log()["ok"]
    with again.db.session() as conn:
        first = conn.execute("SELECT MIN(id) FROM audit_log").fetchone()[0]
        conn.execute("UPDATE audit_log SET hitl = 'approved' WHERE id = ?", (first,))
    report = again.verify_audit_log()
    assert not report["ok"] and report["bad_id"] == first


def test_overview_counts_agent_events_apart_from_system(svc: MemoryService) -> None:
    _seed_audit(svc)
    stats = svc.get_stats(profile_name="ui", agent_name="studio-ui")
    # get_stats audits itself (as studio-ui) after counting.
    assert stats["agent_audit_events"] == 4
    assert stats["system_audit_events"] == 2
    assert stats["audit_events"] == 6

    client = studio_client(create_web_app(config=svc.config))
    meta = client.get("/api/meta").json()["stats"]
    assert meta["agent_audit_events"] == 4
    assert meta["system_audit_events"] >= 3


def test_fact_source_agent_and_audit_fallback(svc: MemoryService) -> None:
    seeded = svc.add_fact(content="Seeded fact", profile_name="ui", agent_name="alfredo-demo-seed",
                          source_agent="claude-code")
    assert seeded["source_agent"] == "claude-code"
    with svc.db.session() as conn:
        row = conn.execute("SELECT agent_name FROM audit_log WHERE target_id = ?", (seeded["id"],)).fetchone()
    assert row["agent_name"] == "alfredo-demo-seed"  # the audit row keeps the real caller

    legacy = svc.add_fact(content="Legacy fact", profile_name="ui", agent_name="codex")
    with svc.db.session() as conn:
        conn.execute("UPDATE facts SET source_agent = '' WHERE id = ?", (legacy["id"],))

    client = studio_client(create_web_app(config=svc.config))
    items = {f["id"]: f for f in client.get("/api/facts").json()["items"]}
    assert items[seeded["id"]]["source_agent"] == "claude-code"
    assert items[legacy["id"]]["source_agent"] == "codex"
    assert items[legacy["id"]]["source_agent_inferred"] is True

    hits = client.get("/api/facts", params={"q": "Seeded fact"}).json()["items"]
    assert any(h["id"] == seeded["id"] and h["source_agent"] == "claude-code" for h in hits)
