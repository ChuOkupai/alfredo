"""Circles rename, default circle, versioned migrations, configurable profiles, remote circles,
entity/relation vocabulary, the `none` embedding provider and generated MCP tool docs."""

from __future__ import annotations

import asyncio
import json
import warnings
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alfredo import cli
from alfredo.config import DEFAULT_CIRCLES, AlfredoConfig, validate_circle, validate_entity_type
from alfredo.db import SCHEMA_VERSION, AlfredoDB, audit_row_hash
from alfredo.embedding_providers import EmbeddingUnavailableError
from alfredo.mcp_server import create_mcp_server
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService, PermissionDeniedError
from alfredo.user_settings import (
    LegacyCircleWarning,
    UserSettings,
    load_user_settings,
    settings_path,
    write_user_settings,
)

DB_KEY = "test-secret-master-key-12345"
STATIC = Path(__file__).resolve().parents[1] / "src" / "alfredo" / "web" / "static"


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlfredoConfig:
    home = tmp_path / ".alfredo"
    monkeypatch.setenv("ALFREDO_HOME", str(home))
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.delenv("ALFREDO_EMBEDDING_PROVIDER", raising=False)
    monkeypatch.setenv("ALFREDO_DB_KEY", DB_KEY)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    return AlfredoConfig(home_dir=home, embedding_backend="hash")


def write_toml(cfg: AlfredoConfig, text: str) -> Path:
    path = settings_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ----------------------------------------------------------------------
# 1. Circles: perso -> personal, default_circle
# ----------------------------------------------------------------------
def test_default_circles_use_personal() -> None:
    assert "personal" in DEFAULT_CIRCLES and "perso" not in DEFAULT_CIRCLES
    assert validate_circle("perso") == "personal"
    assert validate_circle("Perso", ["pro", "personal"]) == "personal"


def test_legacy_perso_in_config_is_mapped_and_warned_once(cfg: AlfredoConfig) -> None:
    write_toml(
        cfg,
        'circles = ["pro", "perso", "journal"]\ndefault_circle = "perso"\n'
        'remote_circles = ["perso"]\n[profiles.home]\ncircles = ["perso"]\n',
    )
    with pytest.warns(LegacyCircleWarning, match="renamed to 'personal'"):
        settings = load_user_settings(cfg)
    assert settings.circles == ["pro", "personal", "journal"]
    assert settings.effective_default_circle == "personal"
    assert settings.remote_circles == ["personal"]
    assert settings.access_profiles()["home"].allowed_circles == ("personal",)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        load_user_settings(cfg)  # warned once per file only


def test_default_circle_key_and_journal_default(cfg: AlfredoConfig) -> None:
    write_toml(cfg, 'circles = ["pro", "hobbies", "journal"]\ndefault_circle = "hobbies"\n')
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    assert svc.add_fact(content="Plays chess", profile_name="ui")["circle"] == "hobbies"
    assert svc.upsert_entity(name="Chess", entity_type="activity", profile_name="ui")["circles"] == ["hobbies"]
    assert svc.log_episode(title="Day", content="Good day", profile_name="ui")["circle"] == "journal"


def test_default_circle_must_be_configured(cfg: AlfredoConfig) -> None:
    write_toml(cfg, 'circles = ["pro"]\ndefault_circle = "family"\n')
    with pytest.raises(ValueError, match="default_circle"):
        load_user_settings(cfg)


def test_roundtrip_new_keys(cfg: AlfredoConfig) -> None:
    original = UserSettings(
        circles=["pro", "lab"],
        default_circle="lab",
        remote_circles=["pro"],
        entity_types=["person", "org", "pet"],
        profiles={"lab": {"circles": ["lab"], "max_sensitivity": "private", "write_actions": ["add_fact"]}},
    )
    write_user_settings(original, cfg)
    assert load_user_settings(cfg) == original


# ----------------------------------------------------------------------
# 2. Versioned schema migrations
# ----------------------------------------------------------------------
V0_SCHEMA = """
CREATE TABLE entities (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, normalized_name TEXT NOT NULL,
    entity_type TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
    circle TEXT NOT NULL DEFAULT 'perso', sensitivity TEXT NOT NULL DEFAULT 'private',
    lang TEXT NOT NULL DEFAULT 'en', metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE episodes (
    id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL, mood INTEGER, energy INTEGER,
    circle TEXT NOT NULL DEFAULT 'journal', sensitivity TEXT NOT NULL DEFAULT 'private',
    lang TEXT NOT NULL DEFAULT 'en', media_paths_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]', source_agent TEXT NOT NULL DEFAULT 'user',
    access_count INTEGER NOT NULL DEFAULT 1, last_accessed_at TEXT NOT NULL,
    activation_score REAL NOT NULL DEFAULT 1.0
);
CREATE TABLE facts (
    id TEXT PRIMARY KEY, entity_id TEXT, title TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general', circle TEXT NOT NULL DEFAULT 'perso',
    sensitivity TEXT NOT NULL DEFAULT 'private', lang TEXT NOT NULL DEFAULT 'en',
    valid_from TEXT NOT NULL, valid_until TEXT, recorded_at TEXT NOT NULL, superseded_by TEXT,
    source_episode_id TEXT, source_agent TEXT NOT NULL DEFAULT 'user',
    confidence REAL NOT NULL DEFAULT 0.9, is_core INTEGER NOT NULL DEFAULT 0,
    access_count INTEGER NOT NULL DEFAULT 1, last_accessed_at TEXT NOT NULL,
    activation_score REAL NOT NULL DEFAULT 1.0
);
CREATE TABLE relations (
    id TEXT PRIMARY KEY, from_entity_id TEXT NOT NULL, to_entity_id TEXT NOT NULL,
    relation_type TEXT NOT NULL, context TEXT NOT NULL DEFAULT '',
    circle TEXT NOT NULL DEFAULT 'perso', sensitivity TEXT NOT NULL DEFAULT 'private',
    valid_from TEXT NOT NULL, valid_until TEXT, recorded_at TEXT NOT NULL,
    source_episode_id TEXT, source_agent TEXT NOT NULL DEFAULT 'user'
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, agent_name TEXT NOT NULL,
    profile_name TEXT NOT NULL, action TEXT NOT NULL, target_type TEXT NOT NULL,
    target_id TEXT, circle TEXT, sensitivity TEXT, summary TEXT NOT NULL,
    approved_hitl INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE vec_items (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT, item_type TEXT NOT NULL, item_id TEXT NOT NULL UNIQUE
);
CREATE VIRTUAL TABLE memory_fts USING fts5(
    item_id UNINDEXED, item_type UNINDEXED, title, content, circle UNINDEXED,
    sensitivity UNINDEXED, tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE memory_vec USING vec0(embedding float[512]);
"""

NOW = "2026-01-01T00:00:00+00:00"


def _create_v0_db(cfg: AlfredoConfig, *, with_later_columns: bool = False) -> None:
    """Database as written by Alfredo before versioned migrations (user_version 0)."""
    cfg.home_dir.mkdir(parents=True, exist_ok=True)
    db = AlfredoDB(cfg.db_path, DB_KEY)
    conn = db.connect()
    conn.executescript(V0_SCHEMA)
    if with_later_columns:
        # The owner's real database: ad hoc ALTERs already applied, still at user_version 0.
        for table in ("entities", "relations"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN circles_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute("ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
        conn.execute("ALTER TABLE audit_log ADD COLUMN hash TEXT")
        conn.execute("CREATE TABLE alfredo_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO entities (id, name, normalized_name, entity_type, circle, created_at, updated_at) "
        "VALUES ('ent_a', 'Acme', 'acme', 'Organization', 'perso', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO entities (id, name, normalized_name, entity_type, circle, created_at, updated_at) "
        "VALUES ('ent_b', 'Bob', 'bob', 'human', 'friends', ?, ?)",
        (NOW, NOW),
    )
    if with_later_columns:
        conn.execute("UPDATE entities SET circles_json = '[\"perso\", \"pro\"]' WHERE id = 'ent_a'")
        conn.execute("UPDATE entities SET circles_json = '[\"friends\"]' WHERE id = 'ent_b'")
    conn.execute(
        "INSERT INTO relations (id, from_entity_id, to_entity_id, relation_type, circle, valid_from, recorded_at) "
        "VALUES ('rel_1', 'ent_b', 'ent_a', 'works_at', 'perso', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO facts (id, content, title, circle, valid_from, recorded_at, last_accessed_at) "
        "VALUES ('fact_1', 'Loves sourdough baking', 'Bread', 'perso', ?, ?, ?)",
        (NOW, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO memory_fts (item_id, item_type, title, content, circle, sensitivity) "
        "VALUES ('fact_1', 'fact', 'Bread', 'Loves sourdough baking', 'perso', 'private')"
    )
    conn.execute(
        "INSERT INTO episodes (id, occurred_at, recorded_at, title, content, circle, last_accessed_at) "
        "VALUES ('ep_1', ?, ?, 'Walk', 'Long walk', 'perso', ?)",
        (NOW, NOW, NOW),
    )
    for i in range(2):
        conn.execute(
            "INSERT INTO audit_log (timestamp, agent_name, profile_name, action, target_type, circle, summary) "
            "VALUES (?, 'old-agent', 'full', 'add_fact', 'fact', 'perso', ?)",
            (NOW, f"legacy {i}"),
        )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("with_later_columns", [False, True])
def test_upgrade_v0_database(cfg: AlfredoConfig, with_later_columns: bool) -> None:
    _create_v0_db(cfg, with_later_columns=with_later_columns)
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    mig = svc.schema_migration
    assert mig["from_version"] == 0 and mig["applied"] == list(range(1, SCHEMA_VERSION + 1))
    backup = Path(mig["backup"])
    assert backup.parent == cfg.backup_dir and backup.name.startswith("alfredo-pre-migration-v0-")

    with svc.db.session() as conn:
        assert svc.db.schema_version(conn) == SCHEMA_VERSION
        assert {r["circle"] for r in conn.execute("SELECT circle FROM facts")} == {"personal"}
        assert {r["circle"] for r in conn.execute("SELECT circle FROM episodes")} == {"personal"}
        assert conn.execute("SELECT circle FROM relations").fetchone()[0] == "personal"
        ents = {r["id"]: r for r in conn.execute("SELECT * FROM entities")}
        assert ents["ent_a"]["entity_type"] == "org" and ents["ent_b"]["entity_type"] == "person"
        expected_a = ["personal", "pro"] if with_later_columns else ["personal"]
        assert json.loads(ents["ent_a"]["circles_json"]) == expected_a
        assert conn.execute("SELECT circle FROM memory_fts").fetchone()[0] == "personal"
        # The audit log keeps its history (and its hash chain) untouched.
        assert {r["circle"] for r in conn.execute("SELECT circle FROM audit_log")} == {"perso"}
    assert svc.verify_audit_log()["ok"]

    # Search scoped to the renamed circle finds the migrated fact through FTS.
    hits = svc.search(query="sourdough", profile_name="ui", circles=["personal"])
    assert [h["id"] for h in hits] == ["fact_1"]

    # The backup is the untouched v0 database, encrypted with the same key.
    snap = AlfredoDB(backup, DB_KEY).connect()
    try:
        assert snap.execute("PRAGMA user_version").fetchone()[0] == 0
        assert snap.execute("SELECT circle FROM facts").fetchone()[0] == "perso"
    finally:
        snap.close()

    # A second start finds nothing to migrate and makes no new backup.
    again = MemoryService(config=cfg, db_key=DB_KEY)
    assert again.schema_migration["applied"] == [] and again.schema_migration["backup"] is None
    assert len(list(cfg.backup_dir.glob("alfredo-pre-migration-*.db"))) == 1


def test_new_database_is_at_latest_version_without_backup(cfg: AlfredoConfig) -> None:
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    assert svc.schema_migration["backup"] is None
    with svc.db.session() as conn:
        assert svc.db.schema_version(conn) == SCHEMA_VERSION
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_log)")}
        assert {"prev_hash", "hash"} <= cols
    svc.add_fact(content="x", profile_name="ui")
    assert svc.verify_audit_log()["ok"]


def test_legacy_audit_rows_are_sealed_in_order(cfg: AlfredoConfig) -> None:
    _create_v0_db(cfg)
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    with svc.db.session() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    assert rows[0]["hash"] == audit_row_hash(rows[0], "0" * 64)
    assert rows[1]["prev_hash"] == rows[0]["hash"]


# ----------------------------------------------------------------------
# 3. Configurable access profiles
# ----------------------------------------------------------------------
def test_custom_and_overridden_profiles(cfg: AlfredoConfig) -> None:
    write_toml(
        cfg,
        'circles = ["pro", "health", "hobbies", "journal"]\n'
        '[profiles.coach]\ncircles = ["health", "hobbies"]\nmax_sensitivity = "sensitive"\n'
        'hitl_from = "secret"\nwrite_actions = ["log_episode"]\n'
        '[profiles.work]\ncircles = ["pro", "journal"]\n',
    )
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    coach = svc.get_profile("coach")
    assert coach.allowed_circles == ("health", "hobbies")
    assert coach.max_sensitivity == "sensitive" and coach.require_hitl_for == ("secret",)
    assert coach.can_write("log_episode") and not coach.can_write("add_fact")
    # Sensitive health facts are readable without approval for this profile.
    svc.add_fact(content="Knee rehab exercises", circle="health", sensitivity="sensitive", profile_name="ui")
    hits = svc.search(query="knee rehab", profile_name="coach")
    assert [h["sensitivity"] for h in hits] == ["sensitive"]
    assert svc.search(query="knee rehab", profile_name="work") == []
    with pytest.raises(PermissionDeniedError):
        svc.add_fact(content="x", circle="health", profile_name="coach")

    work = svc.get_profile("work")
    assert work.allowed_circles == ("pro", "journal") and work.max_sensitivity == "private"
    assert svc.get_profile("full").allowed_circles is None


@pytest.mark.parametrize(
    "table, message",
    [
        ('[profiles.x]\ncircles = ["nope"]\n', "unknown circle 'nope'"),
        ('[profiles.x]\nmax_sensitivity = "top"\n', "unknown max_sensitivity"),
        ('[profiles.x]\nhitl_from = "top"\n', "unknown hitl_from"),
        ('[profiles.x]\nwrite_actions = ["drop_db"]\n', "unknown write action"),
        ('[profiles.x]\ncolor = "red"\n', "unknown key"),
        ('[profiles.ui]\ncircles = "all"\n', "reserved for Alfredo Studio"),
        ('[profiles.remote]\nmax_sensitivity = "sensitive"\n', "cannot exceed 'private'"),
        ('[profiles.remote]\ncircles = ["pro"]\n', "remote_circles"),
        ('[profiles.remote]\nwrite_actions = ["upsert_entity"]\n', "remote access may only"),
        ('remote_circles = ["nope"]\n', "remote_circles: unknown circle"),
    ],
)
def test_invalid_profile_tables_fail_at_startup(cfg: AlfredoConfig, table: str, message: str) -> None:
    # Top-level keys must precede the tables in TOML.
    text = table if table.startswith("remote_circles") else 'circles = ["pro", "journal"]\n' + table
    write_toml(cfg, text)
    with pytest.raises(ValueError, match=message):
        MemoryService(config=cfg, db_key=DB_KEY)


def test_work_profile_intersects_circles_and_refuses_empty(cfg: AlfredoConfig) -> None:
    write_toml(cfg, 'circles = ["pro", "lab"]\n')
    assert load_user_settings(cfg).access_profiles()["work"].allowed_circles == ("pro",)

    write_toml(cfg, 'circles = ["job", "home"]\n')
    assert load_user_settings(cfg).access_profiles()["work"].allowed_circles == ()
    with pytest.raises(ValueError, match=r"\[profiles.work\]"):
        create_mcp_server(profile_name="work", config=cfg)
    write_toml(cfg, 'circles = ["job", "home"]\n[profiles.work]\ncircles = ["job"]\n')
    create_mcp_server(profile_name="work", config=cfg)


# ----------------------------------------------------------------------
# 4. Remote profile circles
# ----------------------------------------------------------------------
def test_remote_sees_nothing_without_remote_circles(cfg: AlfredoConfig) -> None:
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    assert svc.get_profile("remote").allowed_circles == ()
    svc.add_fact(content="Sourdough baking", circle="personal", profile_name="ui")
    assert svc.search(query="sourdough", profile_name="remote") == []
    assert svc.get_core_memory(profile_name="remote")["facts"] == []
    with pytest.raises(PermissionDeniedError):
        svc.add_fact(content="x", circle="personal", profile_name="remote")
    server = create_mcp_server(profile_name="remote", config=cfg, transport="http")
    assert "remote_circles" in server.instructions and "allowed_circles=NONE" in server.instructions


def test_remote_sees_only_remote_circles(cfg: AlfredoConfig) -> None:
    write_user_settings(UserSettings(remote_circles=["hobbies"]), cfg)
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    remote = svc.get_profile("remote")
    assert remote.allowed_circles == ("hobbies",) and remote.max_sensitivity == "private"
    assert not remote.interactive_hitl and not remote.can_write("upsert_entity")
    svc.add_fact(content="Chess openings", circle="hobbies", profile_name="ui")
    svc.add_fact(content="Chess club fees", circle="finance", profile_name="ui")
    hits = svc.search(query="chess", profile_name="remote")
    assert {h["circle"] for h in hits} == {"hobbies"}


# ----------------------------------------------------------------------
# 5. Vocabulary
# ----------------------------------------------------------------------
def test_entity_type_aliases_and_validation(cfg: AlfredoConfig) -> None:
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    for raw, canonical in [("Organization", "org"), ("company", "org"), ("organisation", "org"), ("human", "person")]:
        assert svc.upsert_entity(name=f"N {raw}", entity_type=raw, profile_name="ui")["entity_type"] == canonical
    with pytest.raises(ValueError, match="Allowed types: person, project, org"):
        svc.upsert_entity(name="Ship", entity_type="spaceship", profile_name="ui")
    ent = svc.upsert_entity(name="Acme", entity_type="org", profile_name="ui")
    with pytest.raises(ValueError, match="Unknown entity type"):
        svc.update_entity(entity_id=ent["id"], entity_type="spaceship")
    assert validate_entity_type("Life Event") == "life_event"


def test_custom_entity_types(cfg: AlfredoConfig) -> None:
    write_toml(cfg, 'entity_types = ["person", "org", "Pet"]\n')
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    assert svc.upsert_entity(name="Rex", entity_type="pet", profile_name="ui")["entity_type"] == "pet"
    with pytest.raises(ValueError, match="person, org, pet"):
        svc.upsert_entity(name="Paris", entity_type="place", profile_name="ui")


def test_relation_types_are_snake_case(cfg: AlfredoConfig) -> None:
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    a = svc.upsert_entity(name="Ann", entity_type="person", profile_name="ui")
    b = svc.upsert_entity(name="Acme", entity_type="org", profile_name="ui")
    rel = svc.link_entities(from_entity_id=a["id"], to_entity_id=b["id"], relation_type="Works At", profile_name="full")
    assert rel["relation_type"] == "works_at"
    with pytest.raises(ValueError, match="Suggested"):
        svc.link_entities(from_entity_id=a["id"], to_entity_id=b["id"], relation_type=" - ", profile_name="full")


# ----------------------------------------------------------------------
# 6. Embedding provider `none`
# ----------------------------------------------------------------------
def test_provider_none_is_fts_only(cfg: AlfredoConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    # Index a few vectors with the test provider first.
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    svc.add_fact(content="Loves sourdough baking", circle="personal", profile_name="ui")
    with svc.db.session() as conn:
        assert svc.db.vec_count(conn) == 1

    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "none")
    none_cfg = AlfredoConfig(home_dir=cfg.home_dir, embedding_backend="none")
    svc = MemoryService(config=none_cfg, db_key=DB_KEY)
    assert not svc.embedder.semantic_enabled
    with pytest.raises(EmbeddingUnavailableError, match="provider none"):
        svc.embedder.embed("x")

    status = svc.embedding_status()
    assert status["status"] == "disabled" and not status["semantic_search"]
    assert "semantic search disabled (provider none)" in status["message"]
    assert "1 stored vectors are ignored" in status["message"]
    assert "semantic search disabled" in svc.get_stats(profile_name="ui")["embedding_backend"]

    svc.add_fact(content="Sourdough starter feeding schedule", circle="personal", profile_name="ui")
    hits = svc.search(query="sourdough", profile_name="ui")
    assert len(hits) == 2
    assert all(h["search_mode"] == "keyword only: semantic search disabled (provider none)" for h in hits)

    res = svc.reindex_all()
    assert res["vectors"] == 0 and res["facts_reindexed"] == 2
    with svc.db.session() as conn:
        assert svc.db.vec_count(conn) == 0
        assert svc.db.get_meta(conn, "embedding.") == {}
    assert len(svc.search(query="sourdough", profile_name="ui")) == 2

    runner = CliRunner()
    out = " ".join(runner.invoke(cli.app, ["status"]).output.split())
    assert "semantic search disabled (provider none)" in out

    # Switching back to a real provider adopts the empty index without a reindex.
    back = MemoryService(config=cfg, db_key=DB_KEY)
    back.add_fact(content="Rye bread", circle="personal", profile_name="ui")
    assert back.embedding_status()["status"] == "ok"


# ----------------------------------------------------------------------
# 7. Generated MCP docstrings, graph palette
# ----------------------------------------------------------------------
def test_mcp_tool_docs_follow_settings(cfg: AlfredoConfig) -> None:
    from fastmcp import Client

    write_toml(cfg, 'circles = ["pro", "lab", "journal"]\ndefault_circle = "lab"\n')
    server = create_mcp_server(profile_name="personal", config=cfg)

    async def run():
        async with Client(server) as client:
            tools = {t.name: t for t in await client.list_tools()}
            profile = await client.call_tool("memory_get_profile", {})
            fact = await client.call_tool("memory_add_fact", {"content": "Pipette calibration"})
            return tools, profile.structured_content, fact.structured_content

    tools, profile, fact = asyncio.run(run())
    doc = tools["memory_add_fact"].description
    assert "pro, lab, journal" in doc and "default when empty: lab" in doc
    assert "perso" not in doc and "friends" not in doc
    assert "journal" in tools["memory_log_episode"].description
    assert "works_at" in tools["memory_link_entities"].description
    assert "person, project, org" in tools["memory_upsert_entity"].description
    assert profile["default_circle"] == "lab" and "works_at" in profile["suggested_relation_types"]
    assert fact["circle"] == "lab"


def test_graph_palette_hashes_unknown_circles() -> None:
    js = (STATIC / "graph.js").read_text(encoding="utf-8")
    assert "export function circleColor" in js and "HASHED_CIRCLE_PALETTE" in js
    assert "personal:" in js
    assert '"perso"' not in js


# ----------------------------------------------------------------------
# 8. CLI search refuses the Studio-only profile
# ----------------------------------------------------------------------
def test_cli_search_rejects_ui_profile(cfg: AlfredoConfig) -> None:
    runner = CliRunner()
    res = runner.invoke(cli.app, ["search", "anything", "--profile", "ui"])
    assert res.exit_code != 0
    assert "ui" not in (cli.search.__doc__ or "")
    ok = runner.invoke(cli.app, ["search", "anything", "--profile", "work"])
    assert ok.exit_code == 0, ok.output
