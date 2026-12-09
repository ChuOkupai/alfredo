"""End-to-end tests for Alfredo: SQLCipher encryption, scoping, HITL, bi-temporal facts, search & API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alfredo.config import AlfredoConfig
from alfredo.migrate import ImportMapping, import_file, load_mapping
from alfredo.user_settings import UserSettings
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService, PermissionDeniedError
from alfredo.web.api import create_web_app
from conftest import studio_client


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryService:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", "test-secret-master-key-12345")
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    return MemoryService(config=cfg, db_key="test-secret-master-key-12345")


def test_sqlcipher_encrypts_database_at_rest(svc: MemoryService) -> None:
    svc.add_fact(
        title="Secret Project",
        content="UniquePlaintextMarker_99887766",
        circle="pro",
        sensitivity="private",
        profile_name="ui",
    )
    raw_bytes = svc.config.db_path.read_bytes()
    assert b"UniquePlaintextMarker_99887766" not in raw_bytes
    assert not raw_bytes.startswith(b"SQLite format 3")


def test_profile_scoping_and_hitl(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    svc.add_fact(
        title="Acme Launch SaaS",
        content="Customer portal SaaS built for Acme Corp.",
        circle="pro",
        sensitivity="private",
        profile_name="ui",
    )
    svc.add_fact(
        title="Personal Finance",
        content="ExampleCo index fund position in a brokerage account.",
        circle="finance",
        sensitivity="sensitive",
        profile_name="ui",
    )

    # Work profile sees pro/private, NEVER finance/sensitive
    work_hits = svc.search(query="ExampleCo Acme", profile_name="work", agent_name="claude-code")
    assert len(work_hits) == 1
    assert work_hits[0]["circle"] == "pro"

    # Personal profile without HITL approval cannot see sensitive finance
    denied_hits = svc.search(
        query="ExampleCo",
        profile_name="personal",
        agent_name="claude-code",
        include_sensitive=True,
    )
    assert all(h["sensitivity"] != "sensitive" for h in denied_hits)

    # With HITL approval, personal profile unlocks sensitive finance
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    approved_hits = svc.search(
        query="ExampleCo",
        profile_name="personal",
        agent_name="claude-code",
        include_sensitive=True,
    )
    assert any("ExampleCo" in h["content"] for h in approved_hits)

    # Work profile cannot write into finance
    with pytest.raises(PermissionDeniedError):
        svc.add_fact(
            title="Blocked",
            content="Should fail",
            circle="finance",
            sensitivity="sensitive",
            profile_name="work",
        )


def test_bitemporal_supersede_preserves_history(svc: MemoryService) -> None:
    f1 = svc.add_fact(
        title="Current Role",
        content="Consultant working on the Rocket project for Acme Corp.",
        circle="pro",
        sensitivity="private",
        valid_from="2026-01-01T00:00:00+00:00",
        profile_name="ui",
    )
    f2 = svc.supersede_fact(
        old_fact_id=f1["id"],
        new_content="Head of Engineering at ExampleCo in Springfield.",
        valid_from="2026-12-01T00:00:00+00:00",
        profile_name="ui",
    )
    assert f2["id"] != f1["id"]

    active_hits = svc.search(query="Rocket ExampleCo", profile_name="personal")
    ids = {h["id"] for h in active_hits}
    assert f2["id"] in ids
    assert f1["id"] not in ids

    hist_hits = svc.search(
        query="Rocket ExampleCo", profile_name="personal", include_historical=True
    )
    hist_ids = {h["id"] for h in hist_hits}
    assert f1["id"] in hist_ids
    assert f2["id"] in hist_ids


def test_web_studio_api_crud_and_audit(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config)
    client = studio_client(app)

    res = client.post(
        "/api/facts",
        json={
            "title": "Springfield Base",
            "content": "Alice lives in Springfield.",
            "circle": "identity",
            "sensitivity": "private",
            "is_core": True,
        },
    )
    assert res.status_code == 200
    fid = res.json()["id"]

    meta = client.get("/api/meta").json()
    assert meta["stats"]["active_facts"] == 1

    upd = client.patch(f"/api/facts/{fid}", json={"sensitivity": "public"})
    assert upd.status_code == 200
    assert upd.json()["sensitivity"] == "public"

    audit = client.get("/api/audit").json()
    assert len(audit["items"]) >= 2


CLAUDE_DUMP = {
    "exported_at": "2026-01-15T10:00:00+00:00",
    "memories": [
        {
            "name": "profile",
            "description": "Who the user is",
            "category": "identity",
            "items": ["Alice lives in Springfield.", "Alice prefers short answers."],
        },
        {
            "name": "acme-launch",
            "description": "Customer portal for Acme Corp",
            "category": "work",
            "items": ["Acme Launch ships in Q3.", "  ", "Grocery list: milk and eggs."],
        },
        {
            "name": "side-quest",
            "description": "Unmapped dossier",
            "items": ["Learning the cello."],
        },
    ],
}

PERPLEXITY_DUMP = {
    "memories": [
        {
            "memory_key": "bio.home_city",
            "display_key": "bio.home_city",
            "display_key_pretty": "Bio",
            "display_value": "Lives in Springfield",
            "updated_at": "2026-02-01T00:00:00+00:00",
        },
        {
            "memory_key": "finance.broker",
            "display_key": "finance.broker",
            "display_key_pretty": "Finance",
            "display_value": "Uses ExampleCo as a broker",
            "updated_at": "2026-02-01T00:00:00+00:00",
        },
        {
            "memory_key": "misc.groceries",
            "display_key": "misc.groceries",
            "display_key_pretty": "Tools",
            "display_value": "Grocery list: bread",
        },
        {"memory_key": "empty", "display_value": "  "},
    ]
}

MAPPING_TOML = """
[user]
entity = "Alice"
summary = "Fictional test user"

[dossiers.profile]
entity = "@user"
circle = "identity"
core = true

[dossiers.acme-launch]
entity = "Acme Launch"
entity_type = "project"
circle = "pro"
core = true

[categories.Finance]
circle = "finance"
sensitivity = "secret"

[noise]
keys = ["misc.groceries"]
patterns = ["grocery list"]
"""


@pytest.fixture()
def dumps(tmp_path: Path) -> dict[str, Path]:
    import json

    claude = tmp_path / "claude_memories.json"
    claude.write_text(json.dumps(CLAUDE_DUMP), encoding="utf-8")
    px = tmp_path / "perplexity_memories.json"
    px.write_text(json.dumps(PERPLEXITY_DUMP), encoding="utf-8")
    mapping = tmp_path / "import_mapping.toml"
    mapping.write_text(MAPPING_TOML, encoding="utf-8")
    return {"claude": claude, "perplexity": px, "mapping": mapping}


def test_import_claude_memory_with_mapping(svc: MemoryService, dumps: dict[str, Path]) -> None:
    rules = load_mapping(dumps["mapping"], svc.config)
    res = import_file(svc, dumps["claude"], fmt="claude-memory", mapping=rules)
    assert res["imported_facts"] == 4
    assert res["skipped_noise"] == 1
    assert res["lang"] == "en"

    graph = svc.get_entity_context(name="Alice", profile_name="ui")
    assert graph is not None
    assert len(graph["facts"]) == 2
    project = svc.get_entity_context(name="Acme Launch", profile_name="ui")
    assert project is not None and project["entity"]["entity_type"] == "project"
    assert svc.get_entity_context(name="Side Quest", profile_name="ui") is not None
    assert svc.get_entity_context(name="@user", profile_name="ui") is None


def test_import_perplexity_routes_and_filters(svc: MemoryService, dumps: dict[str, Path]) -> None:
    rules = load_mapping(dumps["mapping"], svc.config)
    res = import_file(
        svc, dumps["perplexity"], fmt="perplexity", mapping=rules, lang="fr"
    )
    assert res["imported_facts"] == 2
    assert res["skipped_noise"] == 1
    assert res["lang"] == "fr"
    hits = svc.search(query="ExampleCo broker", profile_name="ui")
    assert any(h["circle"] == "finance" and h["sensitivity"] == "secret" for h in hits)


def test_import_without_mapping_is_neutral(svc: MemoryService, dumps: dict[str, Path]) -> None:
    # No mapping and an anonymous user: no root person entity, nothing filtered.
    res = import_file(
        svc, dumps["claude"], fmt="claude-memory", mapping=ImportMapping(), settings=UserSettings()
    )
    assert res["imported_facts"] == 5
    assert res["skipped_noise"] == 0
    assert svc.get_stats()["relations"] == 0


def test_import_uses_configured_storage_lang(svc: MemoryService, tmp_path: Path) -> None:
    md = tmp_path / "notes.md"
    md.write_text("# Work\n- Leads the Rocket project\n\n## Health\n1. Runs twice a week\n", encoding="utf-8")
    res = import_file(svc, md, fmt="markdown", settings=UserSettings(storage_lang="de"))
    assert res["imported_facts"] == 2
    assert res["lang"] == "de"
    hits = svc.search(query="Rocket", profile_name="ui")
    assert hits and hits[0]["circle"] == "pro"


def test_import_generic_json(svc: MemoryService, tmp_path: Path) -> None:
    import json

    path = tmp_path / "export.json"
    path.write_text(
        json.dumps(
            {
                "entities": [
                    {"name": "Bob", "entity_type": "person", "circles": ["pro", "friends"], "link_to_user": True}
                ],
                "facts": [
                    {"title": "Bob", "content": "Bob works at ExampleCo.", "entity": "Bob", "circle": "pro"},
                    {"title": "Home", "content": "Alice lives in Springfield.", "entity": "@user", "category": "Bio"},
                ],
            }
        ),
        encoding="utf-8",
    )
    res = import_file(svc, path, fmt="json", settings=UserSettings(user_name="Alice"))
    assert res["imported_facts"] == 2
    alice = svc.get_entity_context(name="Alice", profile_name="ui")
    assert alice is not None and len(alice["facts"]) == 1
    assert svc.get_stats()["relations"] == 1


def test_strict_lmstudio_fails_fast_without_fallback(tmp_path: Path) -> None:
    from alfredo.embeddings import EmbeddingEngine, EmbeddingUnavailableError

    cfg = AlfredoConfig(
        home_dir=tmp_path / ".alfredo",
        embedding_backend="lmstudio",
        lmstudio_url="http://127.0.0.1:19999/v1",
    )
    engine = EmbeddingEngine(cfg)
    with pytest.raises(EmbeddingUnavailableError):
        engine.embed("hello world")


def test_multicircle_entities_and_relations(svc: MemoryService) -> None:
    alice = svc.upsert_entity(
        name="Alice", entity_type="person", circles=["identity", "pro"], profile_name="ui"
    )
    friend = svc.upsert_entity(
        name="Bob",
        entity_type="person",
        summary="Fictional co-founder and friend",
        circles=["pro", "friends"],
        profile_name="ui",
    )
    rel = svc.link_entities(
        from_entity_id=alice["id"],
        to_entity_id=friend["id"],
        relation_type="co_founder",
        circles=["pro", "friends"],
        profile_name="ui",
    )
    assert set(rel["circles"]) == {"pro", "friends"}

    app = create_web_app(config=svc.config)
    client = studio_client(app)
    graph = client.get("/api/graph").json()
    assert any(set(e["circles"]) == {"pro", "friends"} for e in graph["edges"])


def test_entity_update_and_delete_api(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config)
    client = studio_client(app)

    alice = client.post(
        "/api/entities",
        json={
            "name": "Alice",
            "entity_type": "person",
            "summary": "Engineer",
            "circles": ["pro"],
            "sensitivity": "private",
        },
    ).json()
    bob = client.post(
        "/api/entities",
        json={
            "name": "Bob",
            "entity_type": "person",
            "summary": "Designer",
            "circles": ["pro"],
            "sensitivity": "private",
        },
    ).json()

    # Link a fact and a relation to Alice
    fact = client.post(
        "/api/facts",
        json={
            "title": "Alice Role",
            "content": "Alice leads backend systems.",
            "circle": "pro",
            "entity_id": alice["id"],
        },
    ).json()
    client.post(
        "/api/relations",
        json={
            "from_entity_id": alice["id"],
            "to_entity_id": bob["id"],
            "relation_type": "works_with",
            "circles": ["pro"],
        },
    )

    # PATCH updates fields, normalized_name, circles
    upd = client.patch(
        f"/api/entities/{alice['id']}",
        json={
            "name": "  Alice   Dupont ",
            "entity_type": "person",
            "summary": "Staff Engineer",
            "circles": ["pro", "friends"],
            "sensitivity": "public",
        },
    )
    assert upd.status_code == 200
    body = upd.json()
    assert body["name"] == "  Alice   Dupont "
    assert body["normalized_name"] == "alice dupont"
    assert body["summary"] == "Staff Engineer"
    assert body["circle"] == "pro"
    assert body["circles"] == ["pro", "friends"]
    assert body["sensitivity"] == "public"

    # PATCH on unknown entity -> 404
    missing = client.patch("/api/entities/ent_doesnotexist", json={"summary": "nope"})
    assert missing.status_code == 404

    # DELETE unlinks facts, deletes relations, deletes entity
    del_res = client.delete(f"/api/entities/{alice['id']}")
    assert del_res.status_code == 200
    assert del_res.json() == {"deleted": alice["id"]}

    graph = client.get("/api/graph").json()
    assert all(n["id"] != alice["id"] for n in graph["nodes"])
    assert len(graph["edges"]) == 0

    facts = client.get("/api/facts").json()["items"]
    linked = [f for f in facts if f["id"] == fact["id"]]
    assert len(linked) == 1
    assert linked[0]["entity_id"] is None


def test_entity_merge_api(svc: MemoryService) -> None:
    app = create_web_app(config=svc.config)
    client = studio_client(app)

    target = client.post(
        "/api/entities",
        json={
            "name": "Acme Corp",
            "entity_type": "company",
            "summary": "Primary client",
            "circles": ["pro", "finance"],
        },
    ).json()
    source = client.post(
        "/api/entities",
        json={
            "name": "ACME",
            "entity_type": "company",
            "summary": "Duplicate alias",
            "circles": ["finance", "personal"],
        },
    ).json()
    partner = client.post(
        "/api/entities",
        json={
            "name": "Sam",
            "entity_type": "person",
            "summary": "Advisor",
            "circles": ["pro"],
        },
    ).json()

    # Fact linked to source
    src_fact = client.post(
        "/api/facts",
        json={
            "title": "ACME Contract",
            "content": "Signed Q3 advisory contract.",
            "circle": "pro",
            "entity_id": source["id"],
        },
    ).json()

    # Self-loop candidate: source -> target
    client.post(
        "/api/relations",
        json={
            "from_entity_id": source["id"],
            "to_entity_id": target["id"],
            "relation_type": "alias_of",
            "circles": ["pro"],
        },
    )
    # Duplicate relation candidates: both target and source have works_with -> partner
    client.post(
        "/api/relations",
        json={
            "from_entity_id": target["id"],
            "to_entity_id": partner["id"],
            "relation_type": "works_with",
            "context": "Board advisory",
            "circles": ["pro"],
        },
    )
    client.post(
        "/api/relations",
        json={
            "from_entity_id": source["id"],
            "to_entity_id": partner["id"],
            "relation_type": "works_with",
            "context": "Product sprint",
            "circles": ["friends"],
        },
    )

    # Error cases: self-merge (400) and missing entity (404)
    self_err = client.post(
        "/api/entities/merge",
        json={"source_entity_id": target["id"], "target_entity_id": target["id"]},
    )
    assert self_err.status_code == 400
    not_found_err = client.post(
        "/api/entities/merge",
        json={"source_entity_id": "ent_missing", "target_entity_id": target["id"]},
    )
    assert not_found_err.status_code == 404

    # Perform merge
    merged = client.post(
        "/api/entities/merge",
        json={"source_entity_id": source["id"], "target_entity_id": target["id"]},
    )
    assert merged.status_code == 200
    m = merged.json()
    assert m["id"] == target["id"]
    assert m["circles"] == ["pro", "finance", "personal"]
    assert m["summary"] == "Primary client | Duplicate alias"

    # Source entity removed, self-loop removed, duplicate relation merged into 1
    graph = client.get("/api/graph").json()
    node_ids = {n["id"] for n in graph["nodes"]}
    assert target["id"] in node_ids
    assert source["id"] not in node_ids

    assert len(graph["edges"]) == 1
    edge = graph["edges"][0]
    assert edge["from_entity_id"] == target["id"]
    assert edge["to_entity_id"] == partner["id"]
    assert edge["relation_type"] == "works_with"
    assert edge["circles"] == ["pro", "friends"]
    assert edge["context"] == "Board advisory | Product sprint"

    # Fact relinked to target
    facts = client.get("/api/facts").json()["items"]
    relinked = [f for f in facts if f["id"] == src_fact["id"]]
    assert len(relinked) == 1
    assert relinked[0]["entity_id"] == target["id"]


def test_audit_filtering_api(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> None:
    # Create audit events across different agents, profiles, actions, and HITL flags
    svc.add_fact(
        title="Work Note",
        content="Roadmap item",
        circle="pro",
        sensitivity="private",
        profile_name="work",
        agent_name="claude-code",
    )
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")
    svc.add_fact(
        title="Sensitive Note",
        content="Portfolio allocation",
        circle="finance",
        sensitivity="sensitive",
        profile_name="personal",
        agent_name="cursor-agent",
    )
    svc.upsert_entity(
        name="Carol",
        entity_type="person",
        circles=["personal"],
        profile_name="ui",
        agent_name="studio-ui",
    )

    app = create_web_app(config=svc.config)
    client = studio_client(app)

    all_audit = client.get("/api/audit").json()["items"]
    assert len(all_audit) >= 3

    by_agent = client.get("/api/audit", params={"agent": "claude-code"}).json()["items"]
    assert len(by_agent) == 1
    assert by_agent[0]["agent_name"] == "claude-code"

    by_action = client.get("/api/audit", params={"action": "create_entity"}).json()["items"]
    assert len(by_action) == 1
    assert by_action[0]["action"] == "create_entity"

    by_hitl = client.get("/api/audit", params={"hitl_only": True}).json()["items"]
    assert len(by_hitl) == 1
    assert by_hitl[0]["approved_hitl"] == 1
    assert by_hitl[0]["agent_name"] == "cursor-agent"

    by_profile = client.get("/api/audit", params={"profile": "work"}).json()["items"]
    assert len(by_profile) == 1
    assert by_profile[0]["profile_name"] == "work"
