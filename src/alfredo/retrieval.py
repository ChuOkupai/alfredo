"""4-stage hybrid retrieval: SQL pre-filter -> FTS5 + sqlite-vec RRF -> 1-hop graph + ACT-R -> rerank."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import sqlcipher3

from alfredo.config import AccessProfile, SENSITIVITY_ORDER
from alfredo.db import serialize_f32
from alfredo.embeddings import EmbeddingEngine, activation_from_access, compute_actr_activation

FTS_SAFE_RE = re.compile(r"[^\w\s]", re.UNICODE)

RRF_K = 60.0
# Added to the RRF score of a fact whose entity is one hop away from an entity named in
# the query: about half of a rank-1 hit in one list, so it reorders close calls only.
GRAPH_BOOST = 0.5 / (RRF_K + 1.0)
MAX_GRAPH_SEEDS = 10
MIN_ENTITY_NAME_LEN = 3


def _allowed_sensitivities(profile: AccessProfile, allow_hitl_approved: bool) -> list[str]:
    allowed = []
    for name, rank in SENSITIVITY_ORDER.items():
        if rank > profile.max_sensitivity_rank:
            continue
        if profile.needs_hitl(name) and not allow_hitl_approved:
            continue
        allowed.append(name)
    return allowed


def _fts_query(raw: str) -> str:
    cleaned = FTS_SAFE_RE.sub(" ", raw).strip()
    terms = [t for t in cleaned.split() if len(t) >= 2]
    if not terms:
        return ""
    return " OR ".join(f'"{t}"' for t in terms[:12])


def _row_circles(row) -> list[str]:
    try:
        parsed = json.loads(row["circles_json"] or "[]")
        if isinstance(parsed, list) and parsed:
            return [str(c) for c in parsed]
    except (TypeError, ValueError):
        pass
    return [row["circle"]] if row["circle"] else []


def _visible(row, allowed_sens: set[str], allowed_circles: set[str] | None) -> bool:
    """Same rule as entity reads: allowed sensitivity and at least one circle in scope."""
    if row["sensitivity"] not in allowed_sens:
        return False
    if allowed_circles is None:
        return True
    return any(c in allowed_circles for c in _row_circles(row))


def _match_key(text: str) -> str:
    return " ".join(FTS_SAFE_RE.sub(" ", text.lower()).split())


def graph_neighbors(
    conn: sqlcipher3.Connection,
    query: str,
    *,
    allowed_sens: set[str],
    allowed_circles: set[str] | None,
    include_historical: bool = False,
) -> set[str]:
    """Entity ids one hop away from the entities named in `query`, inside the scope.

    Seeds are entities whose name appears as whole words in the query. Seeds, relations
    and neighbors must all be visible to the profile (allowed sensitivity, a circle in
    scope), so an out-of-scope link can never change a ranking. Expired relations are
    ignored unless history was asked for.
    """
    q_key = f" {_match_key(query)} "
    if not q_key.strip():
        return set()
    sens_ph = ",".join("?" for _ in allowed_sens)
    seeds: list[str] = []
    for row in conn.execute(
        f"SELECT id, name, circle, circles_json, sensitivity FROM entities WHERE sensitivity IN ({sens_ph})",
        list(allowed_sens),
    ):
        key = _match_key(row["name"])
        if len(key) < MIN_ENTITY_NAME_LEN or f" {key} " not in q_key:
            continue
        if _visible(row, allowed_sens, allowed_circles):
            seeds.append(row["id"])
            if len(seeds) >= MAX_GRAPH_SEEDS:
                break
    if not seeds:
        return set()

    seed_ph = ",".join("?" for _ in seeds)
    validity = "" if include_historical else " AND valid_until IS NULL"
    others: set[str] = set()
    for rel in conn.execute(
        f"""
        SELECT from_entity_id, to_entity_id, circle, circles_json, sensitivity FROM relations
        WHERE (from_entity_id IN ({seed_ph}) OR to_entity_id IN ({seed_ph}))
          AND sensitivity IN ({sens_ph}){validity}
        """,
        [*seeds, *seeds, *allowed_sens],
    ):
        if not _visible(rel, allowed_sens, allowed_circles):
            continue
        for end in (rel["from_entity_id"], rel["to_entity_id"]):
            if end not in seeds:
                others.add(end)
    if not others:
        return set()

    other_ids = sorted(others)
    other_ph = ",".join("?" for _ in other_ids)
    return {
        row["id"]
        for row in conn.execute(
            f"SELECT id, circle, circles_json, sensitivity FROM entities WHERE id IN ({other_ph})",
            other_ids,
        )
        if _visible(row, allowed_sens, allowed_circles)
    }


def hybrid_search(
    conn: sqlcipher3.Connection,
    embedder: EmbeddingEngine,
    *,
    query: str,
    profile: AccessProfile,
    hitl_approved: bool = False,
    circles: list[str] | None = None,
    include_historical: bool = False,
    top_k: int = 8,
) -> list[dict]:
    """Execute strict pre-filtered hybrid retrieval across facts and episodes.

    1. Scope: allowed sensitivities and circles from the profile.
    2. Candidates: FTS5 BM25 and sqlite-vec neighbors, fused with RRF (k=60).
    3. Every candidate is checked again against the scope. Facts whose entity is one hop
       away (through a visible relation) from an entity named in the query get a small
       boost (`GRAPH_BOOST`); the graph never adds candidates. Each score is then weighted
       by an ACT-R activation computed now from access_count and last_accessed_at.
    4. Lexical rerank of the top 30 down to `top_k`.
    """
    allowed_sens = _allowed_sensitivities(profile, hitl_approved)
    if not allowed_sens:
        return []

    effective_circles: list[str] | None = None
    if profile.allowed_circles is not None:
        base_set = set(profile.allowed_circles)
        effective_circles = (
            [c for c in circles if c in base_set] if circles else list(profile.allowed_circles)
        )
        if not effective_circles:
            return []
    elif circles:
        effective_circles = list(circles)

    # Stage 1 & 2A: BM25 via FTS5
    fts_ranks: dict[tuple[str, str], int] = {}
    fts_q = _fts_query(query)
    if fts_q:
        sens_ph = ",".join("?" for _ in allowed_sens)
        params: list = [fts_q, *allowed_sens]
        circle_sql = ""
        if effective_circles is not None:
            c_ph = ",".join("?" for _ in effective_circles)
            circle_sql = f" AND circle IN ({c_ph})"
            params.extend(effective_circles)

        rows = conn.execute(
            f"""
            SELECT item_type, item_id, bm25(memory_fts) AS rank_score
            FROM memory_fts
            WHERE memory_fts MATCH ?
              AND sensitivity IN ({sens_ph})
              {circle_sql}
            ORDER BY rank_score
            LIMIT 40
            """,
            params,
        ).fetchall()
        for rank_idx, r in enumerate(rows, start=1):
            fts_ranks[(r["item_type"], r["item_id"])] = rank_idx

    # Stage 2B: Dense vector search via sqlite-vec
    # Skipped entirely with the `none` provider (explicit FTS-only mode).
    vec_ranks: dict[tuple[str, str], int] = {}
    if embedder.semantic_enabled:
        q_vec = embedder.embed(query, kind="query")
        vec_rows = conn.execute(
            """
            SELECT vi.item_type, vi.item_id, mv.distance
            FROM memory_vec mv
            JOIN vec_items vi ON vi.rowid = mv.rowid
            WHERE mv.embedding MATCH ?
              AND k = 40
            ORDER BY mv.distance
            """,
            (serialize_f32(q_vec),),
        ).fetchall()
        for rank_idx, r in enumerate(vec_rows, start=1):
            vec_ranks[(r["item_type"], r["item_id"])] = rank_idx

    # Stage 2C: Reciprocal Rank Fusion (RRF, k=60)
    rrf_k = RRF_K
    candidate_keys = set(fts_ranks.keys()) | set(vec_ranks.keys())
    if not candidate_keys:
        return []

    rrf_scores: dict[tuple[str, str], float] = {}
    for key in candidate_keys:
        score = 0.0
        if key in fts_ranks:
            score += 1.0 / (rrf_k + fts_ranks[key])
        if key in vec_ranks:
            score += 1.0 / (rrf_k + vec_ranks[key])
        rrf_scores[key] = score

    # Stage 3: Strict scope verification + 1-hop graph boost + lazy ACT-R activation
    allowed_sens_set = set(allowed_sens)
    allowed_circle_set = set(effective_circles) if effective_circles is not None else None
    candidates: list[dict] = []
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    # Score with the activation as of now, then store the post-access activation.
    neighbors = graph_neighbors(
        conn,
        query,
        allowed_sens=allowed_sens_set,
        allowed_circles=allowed_circle_set,
        include_historical=include_historical,
    )

    for (item_type, item_id), base_rrf in rrf_scores.items():
        if item_type == "fact":
            row = conn.execute(
                """
                SELECT f.*, e.name AS entity_name, e.entity_type AS entity_type
                FROM facts f
                LEFT JOIN entities e ON e.id = f.entity_id
                WHERE f.id = ?
                """,
                (item_id,),
            ).fetchone()
            if row is None:
                continue
            if row["sensitivity"] not in allowed_sens_set:
                continue
            if allowed_circle_set is not None and row["circle"] not in allowed_circle_set:
                continue
            if not include_historical and (row["valid_until"] is not None or row["superseded_by"] is not None):
                continue

            actr = activation_from_access(row["access_count"], row["last_accessed_at"], now)
            core_boost = 0.008 if row["is_core"] else 0.0
            if row["entity_id"] is not None and row["entity_id"] in neighbors:
                base_rrf += GRAPH_BOOST
            candidates.append(
                {
                    "item_type": "fact",
                    "id": row["id"],
                    "title": row["title"] or row["entity_name"] or row["category"],
                    "content": row["content"],
                    "category": row["category"],
                    "circle": row["circle"],
                    "sensitivity": row["sensitivity"],
                    "lang": row["lang"],
                    "entity_id": row["entity_id"],
                    "entity_name": row["entity_name"],
                    "valid_from": row["valid_from"],
                    "valid_until": row["valid_until"],
                    "recorded_at": row["recorded_at"],
                    "source_episode_id": row["source_episode_id"],
                    "is_core": bool(row["is_core"]),
                    "score": base_rrf * (0.8 + 0.2 * actr) + core_boost,
                }
            )
            conn.execute(
                "UPDATE facts SET access_count = access_count + 1, last_accessed_at = ?, "
                "activation_score = ? WHERE id = ?",
                (now_iso, compute_actr_activation(int(row["access_count"] or 1) + 1, 0.0), item_id),
            )
        elif item_type == "episode":
            row = conn.execute("SELECT * FROM episodes WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                continue
            if row["sensitivity"] not in allowed_sens_set:
                continue
            if allowed_circle_set is not None and row["circle"] not in allowed_circle_set:
                continue

            actr = activation_from_access(row["access_count"], row["last_accessed_at"], now)
            candidates.append(
                {
                    "item_type": "episode",
                    "id": row["id"],
                    "title": row["title"],
                    "content": row["content"],
                    "category": "episode",
                    "circle": row["circle"],
                    "sensitivity": row["sensitivity"],
                    "lang": row["lang"],
                    "occurred_at": row["occurred_at"],
                    "mood": row["mood"],
                    "energy": row["energy"],
                    "recorded_at": row["recorded_at"],
                    "score": base_rrf * (0.8 + 0.2 * actr),
                }
            )
            conn.execute(
                "UPDATE episodes SET access_count = access_count + 1, last_accessed_at = ?, "
                "activation_score = ? WHERE id = ?",
                (now_iso, compute_actr_activation(int(row["access_count"] or 1) + 1, 0.0), item_id),
            )

    # Stage 4: Rerank top 30 -> top_k
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return embedder.rerank(query, candidates[:30], top_k=top_k)
