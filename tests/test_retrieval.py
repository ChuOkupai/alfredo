"""Retrieval stage 3: scope-safe 1-hop graph boost and lazy ACT-R activation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alfredo.config import AlfredoConfig
from alfredo.retrieval import graph_neighbors
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService

KEY = "test-secret-master-key-12345"


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryService:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", KEY)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    return MemoryService(config=cfg, db_key=KEY)


def _person(svc: MemoryService, name: str, circles: list[str], sensitivity: str = "private") -> str:
    return svc.upsert_entity(
        name=name, entity_type="person", circles=circles, sensitivity=sensitivity, profile_name="ui"
    )["id"]


def _neighbors(svc: MemoryService, query: str, profile_name: str) -> set[str]:
    profile = svc.get_profile(profile_name)
    sens = set(profile.sensitivities_without_hitl())
    circles = set(profile.allowed_circles) if profile.allowed_circles is not None else None
    with svc.db.session() as conn:
        return graph_neighbors(conn, query, allowed_sens=sens, allowed_circles=circles)


def test_graph_boost_ranks_linked_fact_first(svc: MemoryService) -> None:
    lysa = _person(svc, "Lysa Thorne", ["pro"])
    corwin = _person(svc, "Corwin Vale", ["pro"])
    dax = _person(svc, "Dax Merrow", ["pro"])
    # Same text for both facts: only the graph can tell them apart.
    # The unlinked one is written first so insertion order cannot explain the result.
    for entity_id in (dax, corwin):
        svc.add_fact(
            title="Standups",
            content="Prefers async standups on Mondays.",
            circle="pro",
            entity_id=entity_id,
            profile_name="ui",
        )
    svc.link_entities(
        from_entity_id=lysa, to_entity_id=corwin, relation_type="works_with", circle="pro", profile_name="ui"
    )

    assert _neighbors(svc, "Lysa Thorne standups", "work") == {corwin}
    hits = svc.search(query="Lysa Thorne async standups", profile_name="work", agent_name="t")
    facts = [h for h in hits if h["title"] == "Standups"]
    assert [h["entity_id"] for h in facts] == [corwin, dax]
    assert facts[0]["score"] > facts[1]["score"]


def test_graph_boost_respects_profile_scope(svc: MemoryService) -> None:
    lysa = _person(svc, "Lysa Thorne", ["pro"])
    kin = _person(svc, "Mira Thorne", ["pro"])
    hidden = _person(svc, "Orrin Thorne", ["family"])
    quiet = _person(svc, "Pell Asher", ["pro"])
    # Relation outside the work circles: invisible to `work`.
    svc.link_entities(
        from_entity_id=lysa, to_entity_id=kin, relation_type="sibling_of", circle="family", profile_name="ui"
    )
    # Neighbor entity outside the work circles.
    svc.link_entities(
        from_entity_id=lysa, to_entity_id=hidden, relation_type="works_with", circle="pro", profile_name="ui"
    )
    # Relation that needs approval: never used without it.
    svc.link_entities(
        from_entity_id=lysa,
        to_entity_id=quiet,
        relation_type="works_with",
        circle="pro",
        sensitivity="sensitive",
        profile_name="ui",
    )
    svc.add_fact(content="Orrin Thorne keeps the family recipes.", circle="family", entity_id=hidden, profile_name="ui")

    assert _neighbors(svc, "Lysa Thorne", "work") == set()
    assert _neighbors(svc, "Lysa Thorne", "personal") == {kin, hidden}
    # A seed must itself be in scope: the family-only entity cannot start an expansion for work.
    assert _neighbors(svc, "Orrin Thorne", "work") == set()

    hits = svc.search(query="Lysa Thorne family recipes", profile_name="work", agent_name="t")
    assert all(h["circle"] in {"pro", "identity", "contacts"} for h in hits)


def test_search_uses_fresh_activation_without_decay(svc: MemoryService) -> None:
    old = svc.add_fact(title="Tea", content="Drinks smoked oolong tea.", circle="friends", profile_name="ui")
    fresh = svc.add_fact(title="Tea", content="Drinks smoked oolong tea.", circle="friends", profile_name="ui")
    long_ago = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    with svc.db.session() as conn:
        # Stale stored scores claim the old fact is the most active one.
        conn.execute(
            "UPDATE facts SET access_count = 1, last_accessed_at = ?, activation_score = 5.0 WHERE id = ?",
            (long_ago, old["id"]),
        )
        conn.execute(
            "UPDATE facts SET access_count = 30, last_accessed_at = ?, activation_score = 0.1 WHERE id = ?",
            (now, fresh["id"]),
        )

    hits = svc.search(query="smoked oolong tea", profile_name="personal", agent_name="t")
    assert [h["id"] for h in hits[:2]] == [fresh["id"], old["id"]]

    with svc.db.session() as conn:
        stored = {
            r["id"]: r["activation_score"]
            for r in conn.execute("SELECT id, activation_score FROM facts").fetchall()
        }
    # Search wrote back the post-access activation: the stale 5.0 and 0.1 are gone.
    assert stored[old["id"]] != 5.0 and stored[fresh["id"]] > 1.0
