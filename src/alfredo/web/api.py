"""FastAPI backend for Alfredo Studio (local encrypted read/write web interface)."""

from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from alfredo.config import (
    SENSITIVITY_ORDER,
    SUGGESTED_RELATION_TYPES,
    AlfredoConfig,
    valid_circles,
)
from alfredo.service import (
    SYSTEM_AUDIT_AGENTS,
    MemoryService,
    NotFoundOrDeniedError,
    PermissionDeniedError,
)
from alfredo.web.guard import StudioGuard, generate_session_token

STATIC_DIR = Path(__file__).resolve().parent / "static"

# On Windows, mimetypes reads the registry, where ".js" is often mapped to "text/plain".
# Browsers then refuse to run the ES module bundle, so pin the correct types explicitly.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")


# Rows written before the structured `hitl` column (schema v6) keep it NULL so their hash
# stays valid: their state is derived from `approved_hitl` and the denial summaries.
_LEGACY_DENIED_SQL = (
    "(summary LIKE 'HITL DENIED%' OR summary LIKE 'denied % via ALFREDO_HITL_AUTO')"
)
_HITL_APPROVED_SQL = "(hitl = 'approved' OR (hitl IS NULL AND approved_hitl = 1))"
_HITL_DENIED_SQL = f"(hitl = 'denied' OR (hitl IS NULL AND approved_hitl = 0 AND {_LEGACY_DENIED_SQL}))"


def audit_hitl_state(row: dict) -> str:
    """'approved', 'denied' or 'none' for one audit row (structured column first)."""
    if row.get("hitl") in ("approved", "denied"):
        return row["hitl"]
    if row.get("approved_hitl"):
        return "approved"
    summary = row.get("summary") or ""
    if summary.startswith("HITL DENIED") or (
        summary.startswith("denied ") and summary.endswith("via ALFREDO_HITL_AUTO")
    ):
        return "denied"
    return "none"


def _csv(value: str) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()][:50]


class FactCreateIn(BaseModel):
    title: str = ""
    content: str
    category: str = "general"
    circle: str = ""  # empty: the configured default circle
    sensitivity: str = "private"
    lang: str = "en"
    entity_id: str | None = None
    is_core: bool = False


class FactUpdateIn(BaseModel):
    title: str | None = None
    content: str | None = None
    category: str | None = None
    circle: str | None = None
    sensitivity: str | None = None
    is_core: bool | None = None


class FactSupersedeIn(BaseModel):
    new_content: str
    new_title: str | None = None
    valid_from: str | None = None


class EpisodeCreateIn(BaseModel):
    title: str
    content: str
    mood: int | None = None
    energy: int | None = None
    circle: str = ""  # empty: `journal` if configured, else the default circle
    sensitivity: str = "private"
    lang: str = "en"


class EntityUpsertIn(BaseModel):
    name: str
    entity_type: str = "person"
    summary: str = ""
    circles: list[str] = []  # empty: the configured default circle
    sensitivity: str = "private"
    lang: str = "en"


class EntityUpdateIn(BaseModel):
    name: str | None = None
    entity_type: str | None = None
    summary: str | None = None
    circles: list[str] | None = None
    sensitivity: str | None = None


class EntityMergeIn(BaseModel):
    source_entity_id: str
    target_entity_id: str


class RelationCreateIn(BaseModel):
    from_entity_id: str
    to_entity_id: str
    relation_type: str
    context: str = ""
    circles: list[str] = []  # empty: the configured default circle
    sensitivity: str = "private"


def create_web_app(
    config: AlfredoConfig | None = None,
    *,
    session_token: str | None = None,
    allowed_hosts: set[str] | None = None,
    port: int | None = None,
    db_key: str | None = None,
) -> FastAPI:
    """Build the Studio app.

    Every /api route requires the per-launch session token (cookie or Bearer header);
    see alfredo.web.guard for the Host allowlist, Origin check and security headers.
    The token is exposed as `app.state.session_token` for the launcher and tests.
    `db_key` bypasses the OS credential store (used by the demo with its own key file).
    """
    service = MemoryService(config=config, db_key=db_key)
    app = FastAPI(
        title="Alfredo Studio",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    token = session_token or generate_session_token()
    app.state.session_token = token
    app.middleware("http")(StudioGuard(session_token=token, allowed_hosts=allowed_hosts, port=port))

    @app.exception_handler(NotFoundOrDeniedError)
    async def _not_found(_request: Request, exc: NotFoundOrDeniedError):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(PermissionDeniedError)
    async def _denied(_request: Request, exc: PermissionDeniedError):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(ValueError)
    async def _invalid(_request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def _with_source_agents(items: list[dict]) -> list[dict]:
        """Ensure every fact/episode carries `source_agent`.

        Search hits do not include the column: read it from the row. When the stored value
        is empty, fall back to the agent of the creating audit event (`source_agent_inferred`).
        """
        missing = [d["id"] for d in items if d.get("id") and not (d.get("source_agent") or "").strip()]
        if not missing:
            return items
        marks = ",".join("?" for _ in missing)
        found: dict[str, str] = {}
        inferred: dict[str, str] = {}
        with service.db.session() as conn:
            for table in ("facts", "episodes"):
                for r in conn.execute(
                    f"SELECT id, source_agent FROM {table} WHERE id IN ({marks})", missing
                ).fetchall():
                    if (r["source_agent"] or "").strip():
                        found[r["id"]] = r["source_agent"]
            rest = [i for i in missing if i not in found]
            if rest:
                rest_marks = ",".join("?" for _ in rest)
                for r in conn.execute(
                    f"""
                    SELECT target_id, agent_name FROM audit_log
                    WHERE target_id IN ({rest_marks})
                      AND action IN ('add_fact', 'supersede_fact', 'log_episode')
                    ORDER BY id ASC
                    """,
                    rest,
                ).fetchall():
                    inferred.setdefault(r["target_id"], r["agent_name"])
        for d in items:
            if (d.get("source_agent") or "").strip():
                continue
            if d.get("id") in found:
                d["source_agent"] = found[d["id"]]
            elif d.get("id") in inferred:
                d["source_agent"] = inferred[d["id"]]
                d["source_agent_inferred"] = True
        return items

    @app.get("/api/meta")
    def get_meta():
        return {
            "stats": service.get_stats(profile_name="ui", agent_name="studio-ui"),
            "circles": list(valid_circles(service.allowed_circles)),
            "entity_types": list(service.entity_types),
            "default_circle": service.default_circle,
            "journal_circle": service.journal_circle,
            "suggested_relation_types": list(SUGGESTED_RELATION_TYPES),
            "semantic_search": service.embedder.semantic_enabled,
            "sensitivities": list(SENSITIVITY_ORDER.keys()),
        }

    @app.get("/api/facts")
    def list_facts(
        q: str = "",
        circle: str = "all",
        sensitivity: str = "all",
        include_historical: bool = False,
    ):
        if q.strip():
            hits = service.search(
                query=q.strip(),
                profile_name="ui",
                agent_name="studio-ui",
                circles=None if circle == "all" else [circle],
                include_sensitive=True,
                include_historical=include_historical,
                top_k=50,
            )
            if sensitivity != "all":
                hits = [h for h in hits if h.get("sensitivity") == sensitivity]
            return {"items": _with_source_agents(hits), "mode": "hybrid_search"}

        with service.db.session() as conn:
            clauses = []
            params: list = []
            if not include_historical:
                clauses.append("f.valid_until IS NULL AND f.superseded_by IS NULL")
            if circle != "all":
                clauses.append("f.circle = ?")
                params.append(circle)
            if sensitivity != "all":
                clauses.append("f.sensitivity = ?")
                params.append(sensitivity)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"""
                SELECT f.*, e.name AS entity_name, e.entity_type AS entity_type
                FROM facts f
                LEFT JOIN entities e ON e.id = f.entity_id
                {where}
                ORDER BY f.is_core DESC, f.valid_from DESC, f.recorded_at DESC
                LIMIT 300
                """,
                params,
            ).fetchall()
        service.audit_read(
            action="ui_list_facts",
            summary=f"browse circle={circle[:32]} sensitivity={sensitivity[:16]} -> {len(rows)} rows",
        )
        return {"items": _with_source_agents([dict(r) for r in rows]), "mode": "browse"}

    @app.post("/api/facts")
    def create_fact(payload: FactCreateIn):
        return service.add_fact(
            title=payload.title,
            content=payload.content,
            category=payload.category,
            circle=payload.circle,
            sensitivity=payload.sensitivity,
            lang=payload.lang,
            entity_id=payload.entity_id,
            is_core=payload.is_core,
            profile_name="ui",
            agent_name="studio-ui",
        )

    @app.patch("/api/facts/{fact_id}")
    def update_fact(fact_id: str, payload: FactUpdateIn):
        try:
            return service.update_fact_direct(
                fact_id=fact_id,
                title=payload.title,
                content=payload.content,
                category=payload.category,
                circle=payload.circle,
                sensitivity=payload.sensitivity,
                is_core=payload.is_core,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/facts/{fact_id}/supersede")
    def supersede_fact(fact_id: str, payload: FactSupersedeIn):
        try:
            return service.supersede_fact(
                old_fact_id=fact_id,
                new_content=payload.new_content,
                new_title=payload.new_title,
                valid_from=payload.valid_from,
                profile_name="ui",
                agent_name="studio-ui",
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/facts/{fact_id}")
    def delete_fact(fact_id: str):
        service.delete_fact(fact_id)
        return {"deleted": fact_id}

    @app.get("/api/episodes")
    def list_episodes(limit: int = 100):
        with service.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM episodes ORDER BY occurred_at DESC LIMIT ?", (limit,)
            ).fetchall()
        service.audit_read(action="ui_list_episodes", summary=f"{len(rows)} episodes")
        return {"items": _with_source_agents([dict(r) for r in rows])}

    @app.post("/api/episodes")
    def create_episode(payload: EpisodeCreateIn):
        return service.log_episode(
            title=payload.title,
            content=payload.content,
            mood=payload.mood,
            energy=payload.energy,
            circle=payload.circle,
            sensitivity=payload.sensitivity,
            lang=payload.lang,
            profile_name="ui",
            agent_name="studio-ui",
        )

    @app.get("/api/graph")
    def get_graph():
        import json as _json

        with service.db.session() as conn:
            raw_entities = conn.execute(
                """
                SELECT e.*, COUNT(f.id) AS fact_count
                FROM entities e
                LEFT JOIN facts f ON f.entity_id = e.id AND f.valid_until IS NULL
                GROUP BY e.id
                """
            ).fetchall()
            entities = []
            for r in raw_entities:
                d = dict(r)
                try:
                    c_list = _json.loads(d.get("circles_json") or "[]")
                except Exception:
                    c_list = []
                d["circles"] = c_list or ([d["circle"]] if d.get("circle") else [service.default_circle])
                entities.append(d)

            raw_rels = conn.execute("SELECT * FROM relations").fetchall()
            relations = []
            for r in raw_rels:
                d = dict(r)
                try:
                    c_list = _json.loads(d.get("circles_json") or "[]")
                except Exception:
                    c_list = []
                d["circles"] = c_list or ([d["circle"]] if d.get("circle") else [service.default_circle])
                relations.append(d)

        service.audit_read(
            action="ui_read_graph", summary=f"{len(entities)} nodes, {len(relations)} edges"
        )
        return {"nodes": entities, "edges": relations}

    @app.post("/api/entities")
    def create_entity(payload: EntityUpsertIn):
        primary = payload.circles[0] if payload.circles else ""
        return service.upsert_entity(
            name=payload.name,
            entity_type=payload.entity_type,
            summary=payload.summary,
            circle=primary,
            circles=payload.circles,
            sensitivity=payload.sensitivity,
            lang=payload.lang,
            profile_name="ui",
            agent_name="studio-ui",
        )

    @app.post("/api/entities/merge")
    def merge_entities(payload: EntityMergeIn):
        try:
            return service.merge_entities(
                source_entity_id=payload.source_entity_id,
                target_entity_id=payload.target_entity_id,
                profile_name="ui",
                agent_name="studio-ui",
            )
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.patch("/api/entities/{entity_id}")
    def update_entity(entity_id: str, payload: EntityUpdateIn):
        try:
            return service.update_entity(
                entity_id=entity_id,
                name=payload.name,
                entity_type=payload.entity_type,
                summary=payload.summary,
                circles=payload.circles,
                sensitivity=payload.sensitivity,
                profile_name="ui",
                agent_name="studio-ui",
            )
        except NotFoundOrDeniedError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/entities/{entity_id}")
    def delete_entity(entity_id: str):
        service.delete_entity(entity_id)
        return {"deleted": entity_id}

    @app.post("/api/relations")
    def create_relation(payload: RelationCreateIn):
        primary = payload.circles[0] if payload.circles else ""
        return service.link_entities(
            from_entity_id=payload.from_entity_id,
            to_entity_id=payload.to_entity_id,
            relation_type=payload.relation_type,
            context=payload.context,
            circle=primary,
            circles=payload.circles,
            sensitivity=payload.sensitivity,
            profile_name="ui",
            agent_name="studio-ui",
        )

    @app.delete("/api/relations/{relation_id}")
    def delete_relation(relation_id: str):
        service.delete_relation(relation_id)
        return {"deleted": relation_id}

    @app.get("/api/audit")
    def list_audit(
        limit: int = 150,
        agent: str = "",
        exclude_agents: str = "",
        profile: str = "",
        action: str = "",
        kinds: str = "",
        hitl: str = "",
        hitl_only: bool = False,
    ):
        """Audit rows, newest first (by timestamp).

        `exclude_agents` and `kinds` (target types) take comma-separated lists. `hitl` is
        `approved`, `denied` or `any` (either); `hitl_only` is the older spelling of
        `approved`. `system_agents` in the response lists the agents Studio hides by default.
        """
        limit = max(1, min(int(limit), 1000))
        hitl = (hitl or "").strip().lower()
        if hitl_only and not hitl:
            hitl = "approved"
        if hitl and hitl not in ("approved", "denied", "any"):
            raise ValueError("hitl must be one of: approved, denied, any.")
        clauses: list[str] = []
        params: list = []
        if agent.strip():
            clauses.append("agent_name = ?")
            params.append(agent.strip())
        excluded = _csv(exclude_agents)
        if excluded:
            clauses.append(f"agent_name NOT IN ({','.join('?' for _ in excluded)})")
            params.extend(excluded)
        if profile.strip():
            clauses.append("profile_name = ?")
            params.append(profile.strip())
        if action.strip():
            clauses.append("action = ?")
            params.append(action.strip())
        kind_list = _csv(kinds)
        if kind_list:
            clauses.append(f"target_type IN ({','.join('?' for _ in kind_list)})")
            params.extend(kind_list)
        if hitl == "approved":
            clauses.append(_HITL_APPROVED_SQL)
        elif hitl == "denied":
            clauses.append(_HITL_DENIED_SQL)
        elif hitl == "any":
            clauses.append(f"({_HITL_APPROVED_SQL} OR {_HITL_DENIED_SQL})")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with service.db.session() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_log {where} ORDER BY timestamp DESC, id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
            facets = {
                key: [r[0] for r in conn.execute(
                    f"SELECT DISTINCT {col} FROM audit_log ORDER BY {col}"
                ).fetchall()]
                for key, col in (
                    ("agents", "agent_name"),
                    ("profiles", "profile_name"),
                    ("actions", "action"),
                    ("kinds", "target_type"),
                )
            }
        items = []
        for r in rows:
            d = dict(r)
            d["hitl_state"] = audit_hitl_state(d)
            items.append(d)
        service.audit_read(action="ui_read_audit", summary=f"{len(items)} audit rows")
        return {"items": items, "facets": facets, "system_agents": list(SYSTEM_AUDIT_AGENTS)}

    @app.post("/api/backup")
    def trigger_backup(cloud: bool = False, icloud: bool = False):
        return service.create_backup(copy_to_cloud=cloud or icloud)

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
