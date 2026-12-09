"""High-level Alfredo MemoryService: CRUD, bi-temporal supersede, graph, core memory, audit & backups."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from alfredo.config import (
    SENSITIVITY_ORDER,
    WRITE_ACTIONS,
    AccessProfile,
    AlfredoConfig,
    get_profile,
    normalize_relation_type,
    valid_circles,
    validate_circle,
    validate_entity_type,
    validate_sensitivity,
)
from alfredo.db import AUDIT_HITL_STATES, AlfredoDB
from alfredo.embedding_providers import (
    SEMANTIC_DISABLED_MESSAGE,
    EmbeddingIdentity,
    EmbeddingUnavailableError,
)
from alfredo.embeddings import EmbeddingEngine, activation_from_access
from alfredo.retrieval import hybrid_search
from alfredo.platform_support import restrict_permissions
from alfredo.security import get_or_create_db_key, request_hitl_decision
from alfredo.user_settings import UserSettings, load_user_settings

# Uniform messages: never reveal whether an out-of-scope item exists.
NOT_FOUND_OR_DENIED = "Not found or outside the active profile scope."
SCOPE_DENIED = "Access denied: outside the active profile scope."
# Audit rows written by Alfredo itself rather than by an agent: Studio page reads and edits,
# and the demo seed/tour. Studio hides them by default; they are never deleted.
SYSTEM_AUDIT_AGENTS: tuple[str, ...] = ("studio-ui", "alfredo-demo-seed", "demo-tour-reference")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# Facts in the core memory block: one default for the service and the MCP tool.
DEFAULT_CORE_MEMORY_ITEMS = 40


def _norm_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally (used with ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _digest(text: str) -> str:
    """Non-reversible descriptor for audit summaries (no raw query text at rest)."""
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{h} len={len(text)}"


def _rank(sensitivity: str) -> int:
    return SENSITIVITY_ORDER.get(sensitivity, SENSITIVITY_ORDER["secret"])


def _normalize_circles(
    circle: str,
    circles: list[str] | None,
    allowed: tuple[str, ...] | None = None,
    default: str = "",
) -> tuple[str, list[str]]:
    """Normalize and validate every circle (not just the primary one) against `allowed`.

    With no circle at all, `default` (the configured default circle) is used.
    """
    seen: list[str] = []
    for c in (circles or []):
        if not (c or "").strip():
            continue
        clean = validate_circle(c, allowed)
        if clean not in seen:
            seen.append(clean)
    if seen:
        return seen[0], seen
    if circle:
        primary = validate_circle(circle, allowed)
    elif default:
        primary = validate_circle(default, allowed)
    else:
        valid = valid_circles(allowed)
        primary = "personal" if "personal" in valid or not valid else valid[0]
    return primary, [primary]


def _merge_existing_circles(circle: str, circles: list[str]) -> tuple[str, list[str]]:
    """Dedupe circles already stored in the database (no validation of legacy values)."""
    seen: list[str] = []
    for c in circles:
        clean = (c or "").strip().lower()
        if clean and clean not in seen:
            seen.append(clean)
    if seen:
        return seen[0], seen
    primary = (circle or "personal").strip().lower()
    return primary, [primary]


def _parse_circles_row(row) -> list[str]:
    raw = row["circles_json"] if "circles_json" in row.keys() else "[]"
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list) and parsed:
            return [str(c) for c in parsed]
    except Exception:
        pass
    return [row["circle"]] if row["circle"] else []


class PermissionDeniedError(PermissionError):
    """Raised when an MCP profile or HITL check rejects access."""


class NotFoundOrDeniedError(ValueError):
    """Raised identically for missing and out-of-scope items (no enumeration oracle)."""

    def __init__(self, message: str = NOT_FOUND_OR_DENIED) -> None:
        super().__init__(message)


class MemoryService:
    def __init__(
        self,
        config: AlfredoConfig | None = None,
        db_key: str | None = None,
        settings: UserSettings | None = None,
    ) -> None:
        self.config = config or AlfredoConfig()
        self.config.ensure_dirs()
        # config.toml is read (and validated: circles, profiles, entity types) before the
        # database is touched, so a bad file fails fast with a clear message.
        self.settings: UserSettings = settings or load_user_settings(self.config)
        self.profiles: dict[str, AccessProfile] = self.settings.access_profiles()
        key = db_key or get_or_create_db_key()
        self.embedder = EmbeddingEngine(self.config)
        self.db = AlfredoDB(self.config.db_path, key)
        self.schema_migration = self.db.init_schema(
            embedding_dim=self.embedder.settings.effective_dimensions,
            backup_dir=self.config.backup_dir,
        )
        if self.schema_migration.get("backup"):
            restrict_permissions(Path(self.schema_migration["backup"]))
        restrict_permissions(self.config.db_path)
        # Circles accepted on writes come from the user's config.toml (read once at start).
        self.allowed_circles: tuple[str, ...] = tuple(self.settings.circles)
        self.entity_types: tuple[str, ...] = tuple(self.settings.entity_types)
        self.default_circle: str = self.settings.effective_default_circle
        self.journal_circle: str = self.settings.journal_circle

    def get_profile(self, name: str) -> AccessProfile:
        """Access profile by name: built-ins adjusted to config.toml, plus `[profiles.*]`."""
        return get_profile(name, self.profiles)

    # ------------------------------------------------------------------
    # Embedding helpers (privacy gate + vector-space guard)
    # ------------------------------------------------------------------
    def _vector_identity(self) -> EmbeddingIdentity:
        ident = self.embedder.identity()
        self.db.expected_embedding = ident
        return ident

    def _embed_for_index(
        self, title: str, content: str, sensitivity: str, conn=None
    ) -> list[float] | None:
        """Return a document vector, or None when the item must stay FTS-only.

        'secret' items are never embedded. With a remote provider, items above
        `remote_max_sensitivity` (default: private) are never sent off-machine.
        The DB identity check runs BEFORE any text is sent to the provider.
        """
        if not self.embedder.can_embed(sensitivity):
            return None
        ident = self._vector_identity()
        if conn is not None:
            self.db.check_embedding_identity(conn, ident)
        else:
            with self.db.session() as c:
                self.db.check_embedding_identity(c, ident)
        return self.embedder.embed(f"{title}\n{content}", kind="document")

    # ------------------------------------------------------------------
    # Security & Audit helpers
    # ------------------------------------------------------------------
    def _hitl(
        self,
        *,
        profile: AccessProfile,
        agent_name: str,
        action: str,
        circle: str,
        sensitivity: str,
        reason: str = "",
        ttl_seconds: int | None = None,
        conn=None,
    ) -> bool:
        """Request human approval; auto-decisions (test mode only) are always audited.

        Profiles without a human at the machine (`interactive_hitl=False`, remote transport)
        are denied at once: no dialog, no cached approval, no ALFREDO_HITL_AUTO decision.
        """
        if not profile.interactive_hitl:
            raise PermissionDeniedError(
                f"Profile '{profile.name}' cannot ask for human approval (remote access, nobody at "
                f"the machine): {action} on sensitivity='{sensitivity}' is denied. "
                "Use a local agent instead."
            )
        kwargs = {}
        if ttl_seconds is not None:
            kwargs["ttl_seconds"] = ttl_seconds
        decision = request_hitl_decision(
            profile_name=profile.name,
            agent_name=agent_name,
            action=action,
            circle=circle,
            sensitivity=sensitivity,
            reason=reason,
            **kwargs,
        )
        if decision.source == "auto" and decision.approved:
            audit = dict(
                agent_name=agent_name,
                profile_name=profile.name,
                action="hitl_auto_decision",
                target_type="hitl",
                target_id=None,
                circle=circle,
                sensitivity=sensitivity,
                summary=f"approved {action} via ALFREDO_HITL_AUTO",
            )
            if conn is not None:
                self._log_audit(conn, **audit)
            else:
                with self.db.session() as own:
                    self._log_audit(own, **audit)
        elif not decision.approved:
            # The caller raises right after a denial, which rolls back its own transaction:
            # record the denial in a separate session so it survives. `conn` (if any) has only
            # read at this point, so this write does not wait on it.
            via = " via ALFREDO_HITL_AUTO" if decision.source == "auto" else ""
            with self.db.session() as own:
                self._log_audit(
                    own,
                    agent_name=agent_name,
                    profile_name=profile.name,
                    action="hitl_auto_decision" if decision.source == "auto" else "hitl_denied",
                    target_type="hitl",
                    target_id=None,
                    circle=circle,
                    sensitivity=sensitivity,
                    summary=f"denied {action}{via}",
                    hitl="denied",
                )
        return decision.approved

    def _enforce_scope(
        self,
        *,
        profile: AccessProfile,
        agent_name: str,
        action: str,
        circle: str,
        sensitivity: str,
        reason: str = "",
    ) -> bool:
        return self._enforce_scope_multi(
            profile=profile,
            agent_name=agent_name,
            action=action,
            # Existing rows may carry a circle later removed from config.toml: normalize only.
            circles=[(circle or "").strip().lower()],
            sensitivity=sensitivity,
            reason=reason,
        )

    def _enforce_scope_multi(
        self,
        *,
        profile: AccessProfile,
        agent_name: str,
        action: str,
        circles: list[str],
        sensitivity: str,
        reason: str = "",
    ) -> bool:
        """Every circle must be in scope; one HITL prompt covers the whole request."""
        self._check_write_allowed(profile, action)
        validate_sensitivity(sensitivity)
        for c in circles:
            if not profile.can_access(c, sensitivity):
                raise PermissionDeniedError(
                    f"Profile '{profile.name}' cannot access circle='{c}' sensitivity='{sensitivity}'."
                )
        approved_hitl = False
        if profile.needs_hitl(sensitivity):
            scope = ",".join(circles)
            approved_hitl = self._hitl(
                profile=profile,
                agent_name=agent_name,
                action=action,
                circle=scope,
                sensitivity=sensitivity,
                reason=reason,
            )
            if not approved_hitl:
                raise PermissionDeniedError(
                    f"Human approval denied for {action} on circle='{scope}', sensitivity='{sensitivity}'."
                )
        return approved_hitl

    @staticmethod
    def _check_write_allowed(profile: AccessProfile, action: str) -> None:
        """Refuse write actions outside the profile's `write_actions` (e.g. remote profile)."""
        if action in WRITE_ACTIONS and not profile.can_write(action):
            raise PermissionDeniedError(f"Profile '{profile.name}' is not allowed to {action}.")

    def _check_entity_write(
        self,
        *,
        profile: AccessProfile,
        agent_name: str,
        action: str,
        existing,
        new_circles: list[str],
        new_sensitivity: str,
    ) -> bool:
        """Authorize a modification of an existing entity.

        The profile must be allowed to see every circle of the existing entity at its
        existing sensitivity, and every requested circle at the requested sensitivity.
        Lowering the sensitivity or dropping circles (declassification) always needs a
        fresh, uncached human approval, except from the trusted Studio UI.
        """
        self._check_write_allowed(profile, action)
        validate_sensitivity(new_sensitivity)
        old_circles = _parse_circles_row(existing)
        old_sens = existing["sensitivity"]
        if not profile.trusted_human and not profile.can_access_all(old_circles, old_sens):
            raise PermissionDeniedError(SCOPE_DENIED)
        for c in new_circles:
            if not profile.can_access(c, new_sensitivity):
                raise PermissionDeniedError(
                    f"Profile '{profile.name}' cannot access circle='{c}' sensitivity='{new_sensitivity}'."
                )
        if profile.trusted_human:
            return False

        lowered = _rank(new_sensitivity) < _rank(old_sens)
        removed = [c for c in old_circles if c not in new_circles]
        highest = new_sensitivity if _rank(new_sensitivity) >= _rank(old_sens) else old_sens
        scope = ",".join(dict.fromkeys(old_circles + new_circles))
        if lowered or removed:
            details = []
            if lowered:
                details.append(f"sensitivity {old_sens} -> {new_sensitivity}")
            if removed:
                details.append(f"remove circles {', '.join(removed)}")
            approved = self._hitl(
                profile=profile,
                agent_name=agent_name,
                action=f"declassify_{action}",
                circle=scope,
                sensitivity=highest,
                reason=f"Declassify entity '{existing['name']}': {'; '.join(details)}",
                ttl_seconds=0,
            )
            if not approved:
                raise PermissionDeniedError(
                    "Human approval denied: lowering sensitivity or removing circles of an "
                    "existing entity requires explicit approval."
                )
            return True
        if profile.needs_hitl(highest):
            approved = self._hitl(
                profile=profile,
                agent_name=agent_name,
                action=action,
                circle=scope,
                sensitivity=highest,
                reason=f"Update entity '{existing['name']}'",
            )
            if not approved:
                raise PermissionDeniedError(
                    f"Human approval denied for {action} on sensitivity='{highest}'."
                )
            return True
        return False

    def _entity_readable(self, profile: AccessProfile, row) -> bool:
        return profile.can_access_any(_parse_circles_row(row), row["sensitivity"])

    def audit_read(
        self,
        *,
        action: str,
        summary: str,
        profile_name: str = "ui",
        agent_name: str = "studio-ui",
        target_type: str = "read",
        circle: str | None = None,
        sensitivity: str | None = None,
    ) -> None:
        """Record a read operation (e.g. Studio UI listing) in the audit log."""
        with self.db.session() as conn:
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action=action,
                target_type=target_type,
                target_id=None,
                circle=circle,
                sensitivity=sensitivity,
                summary=summary,
            )

    def verify_audit_log(self) -> dict:
        return self.db.verify_audit_chain()

    def _log_audit(
        self,
        conn,
        *,
        agent_name: str,
        profile_name: str,
        action: str,
        target_type: str,
        target_id: str | None,
        circle: str | None,
        sensitivity: str | None,
        summary: str,
        approved_hitl: bool = False,
        hitl: str | None = None,
        timestamp: str | None = None,
    ) -> None:
        if hitl is None and approved_hitl:
            hitl = "approved"
        if hitl is not None and hitl not in AUDIT_HITL_STATES:
            raise ValueError(f"Invalid hitl state '{hitl}' (expected one of {AUDIT_HITL_STATES}).")
        self.db.append_audit(
            conn,
            {
                "timestamp": timestamp or _now_iso(),
                "agent_name": agent_name,
                "profile_name": profile_name,
                "action": action,
                "target_type": target_type,
                "target_id": target_id,
                "circle": circle,
                "sensitivity": sensitivity,
                "summary": summary[:300],
                "approved_hitl": 1 if approved_hitl else 0,
                "hitl": hitl,
            },
        )

    def record_audit_event(
        self,
        *,
        agent_name: str,
        profile_name: str,
        action: str,
        summary: str,
        target_type: str = "query",
        target_id: str | None = None,
        circle: str | None = None,
        sensitivity: str | None = None,
        approved_hitl: bool = False,
        hitl: str | None = None,
        timestamp: str | None = None,
    ) -> None:
        """Append an audit event recorded outside the regular service calls.

        Used by integrations that enforce access themselves (and by the demo seed to replay
        agent activity with historical timestamps).
        """
        with self.db.session() as conn:
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action=action,
                target_type=target_type,
                target_id=target_id,
                circle=circle,
                sensitivity=sensitivity,
                summary=summary,
                approved_hitl=approved_hitl,
                hitl=hitl,
                timestamp=timestamp,
            )

    # ------------------------------------------------------------------
    # Entities & Relations (Graph)
    # ------------------------------------------------------------------
    def upsert_entity(
        self,
        *,
        name: str,
        entity_type: str,
        summary: str = "",
        circle: str = "",
        circles: list[str] | None = None,
        sensitivity: str = "private",
        lang: str = "en",
        metadata: dict | None = None,
        profile_name: str = "full",
        agent_name: str = "user",
    ) -> dict:
        profile = self.get_profile(profile_name)
        validate_sensitivity(sensitivity)
        entity_type = validate_entity_type(entity_type, self.entity_types)
        primary_circle, circle_list = _normalize_circles(circle, circles, self.allowed_circles, self.default_circle)
        norm = _norm_name(name)
        if not norm:
            raise ValueError("Entity name must not be empty.")
        lookup_sql = "SELECT * FROM entities WHERE normalized_name = ? AND entity_type = ?"

        # Authorize against the EXISTING entity too: otherwise a narrow profile could
        # re-tag an out-of-scope entity into its own scope (declassification) and read it.
        with self.db.session() as conn:
            existing = conn.execute(lookup_sql, (norm, entity_type)).fetchone()
        if existing is not None:
            hitl = self._check_entity_write(
                profile=profile,
                agent_name=agent_name,
                action="upsert_entity",
                existing=existing,
                new_circles=circle_list,
                new_sensitivity=sensitivity,
            )
        else:
            hitl = self._enforce_scope_multi(
                profile=profile,
                agent_name=agent_name,
                action="upsert_entity",
                circles=circle_list,
                sensitivity=sensitivity,
                reason=f"Upsert entity '{name}'",
            )
        now = _now_iso()
        circles_json = json.dumps(circle_list, ensure_ascii=False)

        with self.db.session() as conn:
            current = conn.execute(lookup_sql, (norm, entity_type)).fetchone()
            if (existing is None) != (current is None) or (
                existing is not None
                and (
                    current["id"] != existing["id"]
                    or current["sensitivity"] != existing["sensitivity"]
                    or _parse_circles_row(current) != _parse_circles_row(existing)
                )
            ):
                raise PermissionDeniedError("Entity changed concurrently; retry the request.")
            if existing:
                eid = existing["id"]
                merged_summary = summary or existing["summary"]
                meta_json = (
                    json.dumps(metadata, ensure_ascii=False)
                    if metadata is not None
                    else existing["metadata_json"]
                )
                conn.execute(
                    """
                    UPDATE entities
                    SET name = ?, summary = ?, circle = ?, circles_json = ?, sensitivity = ?, lang = ?, metadata_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, merged_summary, primary_circle, circles_json, sensitivity, lang, meta_json, now, eid),
                )
                action = "update_entity"
            else:
                eid = _new_id("ent")
                meta_json = json.dumps(metadata or {}, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO entities
                    (id, name, normalized_name, entity_type, summary, circle, circles_json, sensitivity, lang, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (eid, name, norm, entity_type, summary, primary_circle, circles_json, sensitivity, lang, meta_json, now, now),
                )
                action = "create_entity"

            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action=action,
                target_type="entity",
                target_id=eid,
                circle=",".join(circle_list),
                sensitivity=sensitivity,
                summary=f"{entity_type}: {name} ({', '.join(circle_list)})",
                approved_hitl=hitl,
            )
            row = conn.execute("SELECT * FROM entities WHERE id = ?", (eid,)).fetchone()
            out = dict(row)
            out["circles"] = _parse_circles_row(row)
            return out

    def update_entity(
        self,
        *,
        entity_id: str,
        name: str | None = None,
        entity_type: str | None = None,
        summary: str | None = None,
        circles: list[str] | None = None,
        sensitivity: str | None = None,
        profile_name: str = "ui",
        agent_name: str = "studio-ui",
    ) -> dict:
        profile = self.get_profile(profile_name)
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
            if row is None or not (profile.trusted_human or self._entity_readable(profile, row)):
                raise NotFoundOrDeniedError()
            requested_circles = (
                _normalize_circles(row["circle"], circles, self.allowed_circles)[1]
                if circles is not None
                else _parse_circles_row(row)
            )
            hitl = self._check_entity_write(
                profile=profile,
                agent_name=agent_name,
                action="update_entity",
                existing=row,
                new_circles=requested_circles,
                new_sensitivity=sensitivity if sensitivity is not None else row["sensitivity"],
            )

            new_name = name if name is not None else row["name"]
            new_norm = _norm_name(new_name)
            new_type = (
                validate_entity_type(entity_type, self.entity_types)
                if entity_type is not None
                else row["entity_type"]
            )
            new_summary = summary if summary is not None else row["summary"]
            new_sens = sensitivity if sensitivity is not None else row["sensitivity"]
            if circles is not None:
                primary_circle, circle_list = _normalize_circles(
                    row["circle"], circles, self.allowed_circles
                )
            else:
                circle_list = _parse_circles_row(row)
                primary_circle = circle_list[0] if circle_list else row["circle"]
            circles_json = json.dumps(circle_list, ensure_ascii=False)
            now = _now_iso()

            conn.execute(
                """
                UPDATE entities
                SET name = ?, normalized_name = ?, entity_type = ?, summary = ?, circle = ?, circles_json = ?, sensitivity = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_name,
                    new_norm,
                    new_type,
                    new_summary,
                    primary_circle,
                    circles_json,
                    new_sens,
                    now,
                    entity_id,
                ),
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="update_entity",
                target_type="entity",
                target_id=entity_id,
                circle=",".join(circle_list),
                sensitivity=new_sens,
                summary=f"{new_type}: {new_name} ({', '.join(circle_list)})",
                approved_hitl=hitl,
            )
            updated = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
            out = dict(updated)
            out["circles"] = _parse_circles_row(updated)
            return out

    def delete_entity(self, entity_id: str, agent_name: str = "studio-ui") -> None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
            if row is None:
                return
            conn.execute("UPDATE facts SET entity_id = NULL WHERE entity_id = ?", (entity_id,))
            conn.execute(
                "DELETE FROM relations WHERE from_entity_id = ? OR to_entity_id = ?",
                (entity_id, entity_id),
            )
            conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name="ui",
                action="delete_entity",
                target_type="entity",
                target_id=entity_id,
                circle=row["circle"],
                sensitivity=row["sensitivity"],
                summary=f"Deleted entity {entity_id} ({row['name']})",
            )

    def merge_entities(
        self,
        *,
        source_entity_id: str,
        target_entity_id: str,
        profile_name: str = "ui",
        agent_name: str = "studio-ui",
    ) -> dict:
        if source_entity_id == target_entity_id:
            raise ValueError("Cannot merge an entity into itself.")

        with self.db.session() as conn:
            source = conn.execute(
                "SELECT * FROM entities WHERE id = ?", (source_entity_id,)
            ).fetchone()
            if source is None:
                raise ValueError(f"Source entity '{source_entity_id}' not found.")
            target = conn.execute(
                "SELECT * FROM entities WHERE id = ?", (target_entity_id,)
            ).fetchone()
            if target is None:
                raise ValueError(f"Target entity '{target_entity_id}' not found.")

            target_circles = _parse_circles_row(target)
            source_circles = _parse_circles_row(source)
            primary_circle, merged_circles = _merge_existing_circles(
                target["circle"], target_circles + source_circles
            )
            circles_json = json.dumps(merged_circles, ensure_ascii=False)

            target_summary = (target["summary"] or "").strip()
            source_summary = (source["summary"] or "").strip()
            if source_summary and source_summary != target_summary:
                merged_summary = (
                    f"{target_summary} | {source_summary}" if target_summary else source_summary
                )
            else:
                merged_summary = target_summary

            now = _now_iso()
            conn.execute(
                """
                UPDATE entities
                SET summary = ?, circle = ?, circles_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (merged_summary, primary_circle, circles_json, now, target_entity_id),
            )

            conn.execute(
                "UPDATE facts SET entity_id = ? WHERE entity_id = ?",
                (target_entity_id, source_entity_id),
            )
            conn.execute(
                "UPDATE relations SET from_entity_id = ? WHERE from_entity_id = ?",
                (target_entity_id, source_entity_id),
            )
            conn.execute(
                "UPDATE relations SET to_entity_id = ? WHERE to_entity_id = ?",
                (target_entity_id, source_entity_id),
            )
            conn.execute(
                "DELETE FROM relations WHERE from_entity_id = ? AND to_entity_id = ?",
                (target_entity_id, target_entity_id),
            )

            # Deduplicate relations sharing (from_entity_id, to_entity_id, relation_type)
            rel_rows = conn.execute(
                """
                SELECT * FROM relations
                WHERE from_entity_id = ? OR to_entity_id = ?
                ORDER BY recorded_at ASC, id ASC
                """,
                (target_entity_id, target_entity_id),
            ).fetchall()
            grouped: dict[tuple[str, str, str], list] = {}
            for r in rel_rows:
                key = (r["from_entity_id"], r["to_entity_id"], r["relation_type"])
                grouped.setdefault(key, []).append(r)

            for rows in grouped.values():
                if len(rows) <= 1:
                    continue
                keeper = rows[0]
                all_rel_circles: list[str] = []
                contexts: list[str] = []
                for r in rows:
                    all_rel_circles.extend(_parse_circles_row(r))
                    ctx = (r["context"] or "").strip()
                    if ctx and ctx not in contexts:
                        contexts.append(ctx)
                rel_primary, rel_circles = _merge_existing_circles(keeper["circle"], all_rel_circles)
                merged_ctx = " | ".join(contexts)
                conn.execute(
                    """
                    UPDATE relations
                    SET circle = ?, circles_json = ?, context = ?
                    WHERE id = ?
                    """,
                    (
                        rel_primary,
                        json.dumps(rel_circles, ensure_ascii=False),
                        merged_ctx,
                        keeper["id"],
                    ),
                )
                for extra in rows[1:]:
                    conn.execute("DELETE FROM relations WHERE id = ?", (extra["id"],))

            conn.execute("DELETE FROM entities WHERE id = ?", (source_entity_id,))
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="merge_entities",
                target_type="entity",
                target_id=target_entity_id,
                circle=",".join(merged_circles),
                sensitivity=target["sensitivity"],
                summary=f"Merged {source['name']} ({source_entity_id}) -> {target['name']} ({target_entity_id})",
            )
            updated = conn.execute(
                "SELECT * FROM entities WHERE id = ?", (target_entity_id,)
            ).fetchone()
            out = dict(updated)
            out["circles"] = _parse_circles_row(updated)
            return out

    def link_entities(
        self,
        *,
        from_entity_id: str,
        to_entity_id: str,
        relation_type: str,
        context: str = "",
        circle: str = "",
        circles: list[str] | None = None,
        sensitivity: str = "private",
        valid_from: str | None = None,
        source_episode_id: str | None = None,
        profile_name: str = "full",
        agent_name: str = "user",
    ) -> dict:
        profile = self.get_profile(profile_name)
        self._check_write_allowed(profile, "link_entities")
        validate_sensitivity(sensitivity)
        relation_type = normalize_relation_type(relation_type)
        primary_circle, circle_list = _normalize_circles(circle, circles, self.allowed_circles, self.default_circle)

        # Both endpoints must exist AND be visible to the profile; missing and
        # out-of-scope endpoints produce the same error.
        with self.db.session() as conn:
            endpoints = []
            for ent_id in (from_entity_id, to_entity_id):
                ent = conn.execute("SELECT * FROM entities WHERE id = ?", (ent_id,)).fetchone()
                if ent is None or not self._entity_readable(profile, ent):
                    raise NotFoundOrDeniedError()
                endpoints.append(ent)

        for c in circle_list:
            if not profile.can_access(c, sensitivity):
                raise PermissionDeniedError(
                    f"Profile '{profile.name}' cannot access circle='{c}' sensitivity='{sensitivity}'."
                )
        highest = max(
            [sensitivity, endpoints[0]["sensitivity"], endpoints[1]["sensitivity"]], key=_rank
        )
        hitl = False
        if profile.needs_hitl(highest):
            hitl = self._hitl(
                profile=profile,
                agent_name=agent_name,
                action="link_entities",
                circle=",".join(circle_list),
                sensitivity=highest,
                reason=f"Link {from_entity_id} -[{relation_type}]-> {to_entity_id}",
            )
            if not hitl:
                raise PermissionDeniedError(
                    f"Human approval denied for link_entities on sensitivity='{highest}'."
                )
        now = _now_iso()
        rid = _new_id("rel")
        circles_json = json.dumps(circle_list, ensure_ascii=False)
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO relations
                (id, from_entity_id, to_entity_id, relation_type, context, circle, circles_json, sensitivity, valid_from, recorded_at, source_episode_id, source_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    from_entity_id,
                    to_entity_id,
                    relation_type,
                    context,
                    primary_circle,
                    circles_json,
                    sensitivity,
                    valid_from or now,
                    now,
                    source_episode_id,
                    agent_name,
                ),
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="link_entities",
                target_type="relation",
                target_id=rid,
                circle=",".join(circle_list),
                sensitivity=sensitivity,
                summary=f"{from_entity_id} -[{relation_type}]-> {to_entity_id} ({', '.join(circle_list)})",
                approved_hitl=hitl,
            )
            row = conn.execute("SELECT * FROM relations WHERE id = ?", (rid,)).fetchone()
            out = dict(row)
            out["circles"] = _parse_circles_row(row)
            return out

    def delete_relation(self, relation_id: str, agent_name: str = "studio-ui") -> None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM relations WHERE id = ?", (relation_id,)).fetchone()
            if row is None:
                return
            conn.execute("DELETE FROM relations WHERE id = ?", (relation_id,))
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name="ui",
                action="delete_relation",
                target_type="relation",
                target_id=relation_id,
                circle=row["circle"],
                sensitivity=row["sensitivity"],
                summary=f"Deleted relation {relation_id}",
            )

    # ------------------------------------------------------------------
    # Episodes (Medium-Term / Daily Journal 2.0)
    # ------------------------------------------------------------------
    def log_episode(
        self,
        *,
        title: str,
        content: str,
        occurred_at: str | None = None,
        mood: int | None = None,
        energy: int | None = None,
        circle: str = "",
        sensitivity: str = "private",
        lang: str = "en",
        media_paths: list[str] | None = None,
        tags: list[str] | None = None,
        profile_name: str = "full",
        agent_name: str = "user",
        source_agent: str | None = None,
    ) -> dict:
        profile = self.get_profile(profile_name)
        circle = validate_circle(circle or self.journal_circle, self.allowed_circles)
        hitl = self._enforce_scope(
            profile=profile,
            agent_name=agent_name,
            action="log_episode",
            circle=circle,
            sensitivity=sensitivity,
            reason=f"Log episode '{title}'",
        )
        now = _now_iso()
        ep_id = _new_id("ep")
        occ = occurred_at or now
        emb = self._embed_for_index(title, content, sensitivity)

        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO episodes
                (id, occurred_at, recorded_at, title, content, mood, energy, circle, sensitivity, lang, media_paths_json, tags_json, source_agent, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep_id,
                    occ,
                    now,
                    title,
                    content,
                    mood,
                    energy,
                    circle,
                    sensitivity,
                    lang,
                    json.dumps(media_paths or [], ensure_ascii=False),
                    json.dumps(tags or [], ensure_ascii=False),
                    source_agent or agent_name,
                    now,
                ),
            )
            self.db.upsert_search_index(
                conn,
                item_type="episode",
                item_id=ep_id,
                title=title,
                content=content,
                circle=circle,
                sensitivity=sensitivity,
                embedding=emb,
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="log_episode",
                target_type="episode",
                target_id=ep_id,
                circle=circle,
                sensitivity=sensitivity,
                summary=title,
                approved_hitl=hitl,
            )
            row = conn.execute("SELECT * FROM episodes WHERE id = ?", (ep_id,)).fetchone()
            return dict(row)

    # ------------------------------------------------------------------
    # Bi-Temporal Facts (Long-Term Semantic & Autobiographical)
    # ------------------------------------------------------------------
    def add_fact(
        self,
        *,
        content: str,
        title: str = "",
        category: str = "general",
        circle: str = "",
        sensitivity: str = "private",
        lang: str = "en",
        entity_id: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        source_episode_id: str | None = None,
        confidence: float = 0.9,
        is_core: bool = False,
        profile_name: str = "full",
        agent_name: str = "user",
        source_agent: str | None = None,
    ) -> dict:
        """`source_agent` (default: `agent_name`) names who the fact came from; the audit row
        always records the caller (`agent_name`)."""
        profile = self.get_profile(profile_name)
        circle = validate_circle(circle or self.default_circle, self.allowed_circles)
        hitl = self._enforce_scope(
            profile=profile,
            agent_name=agent_name,
            action="add_fact",
            circle=circle,
            sensitivity=sensitivity,
            reason=f"Add fact in {circle}",
        )
        now = _now_iso()
        fid = _new_id("fact")
        emb = self._embed_for_index(title, content, sensitivity)

        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO facts
                (id, entity_id, title, content, category, circle, sensitivity, lang, valid_from, valid_until, recorded_at, source_episode_id, source_agent, confidence, is_core, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    entity_id,
                    title,
                    content,
                    category,
                    circle,
                    sensitivity,
                    lang,
                    valid_from or now,
                    valid_until,
                    now,
                    source_episode_id,
                    source_agent or agent_name,
                    confidence,
                    1 if is_core else 0,
                    now,
                ),
            )
            self.db.upsert_search_index(
                conn,
                item_type="fact",
                item_id=fid,
                title=title or category,
                content=content,
                circle=circle,
                sensitivity=sensitivity,
                embedding=emb,
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="add_fact",
                target_type="fact",
                target_id=fid,
                circle=circle,
                sensitivity=sensitivity,
                summary=(title or content)[:120],
                approved_hitl=hitl,
            )
            row = conn.execute("SELECT * FROM facts WHERE id = ?", (fid,)).fetchone()
            return dict(row)

    def supersede_fact(
        self,
        *,
        old_fact_id: str,
        new_content: str,
        new_title: str | None = None,
        valid_from: str | None = None,
        source_episode_id: str | None = None,
        profile_name: str = "full",
        agent_name: str = "user",
        source_agent: str | None = None,
    ) -> dict:
        """Bi-temporal non-destructive update: closes old fact's valid_until and links new fact."""
        profile = self.get_profile(profile_name)
        now = _now_iso()
        effective_from = valid_from or now

        with self.db.session() as conn:
            old = conn.execute("SELECT * FROM facts WHERE id = ?", (old_fact_id,)).fetchone()
            if old is None or not profile.can_access(old["circle"], old["sensitivity"]):
                raise NotFoundOrDeniedError()

            hitl = self._enforce_scope(
                profile=profile,
                agent_name=agent_name,
                action="supersede_fact",
                circle=old["circle"],
                sensitivity=old["sensitivity"],
                reason=f"Supersede fact '{old_fact_id}'",
            )

            new_id = _new_id("fact")
            title = new_title if new_title is not None else old["title"]
            emb = self._embed_for_index(title, new_content, old["sensitivity"], conn=conn)

            conn.execute(
                """
                INSERT INTO facts
                (id, entity_id, title, content, category, circle, sensitivity, lang, valid_from, valid_until, recorded_at, source_episode_id, source_agent, confidence, is_core, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    old["entity_id"],
                    title,
                    new_content,
                    old["category"],
                    old["circle"],
                    old["sensitivity"],
                    old["lang"],
                    effective_from,
                    now,
                    source_episode_id or old["source_episode_id"],
                    source_agent or agent_name,
                    old["confidence"],
                    old["is_core"],
                    now,
                ),
            )
            conn.execute(
                "UPDATE facts SET valid_until = ?, superseded_by = ? WHERE id = ?",
                (effective_from, new_id, old_fact_id),
            )
            self.db.upsert_search_index(
                conn,
                item_type="fact",
                item_id=new_id,
                title=title or old["category"],
                content=new_content,
                circle=old["circle"],
                sensitivity=old["sensitivity"],
                embedding=emb,
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="supersede_fact",
                target_type="fact",
                target_id=new_id,
                circle=old["circle"],
                sensitivity=old["sensitivity"],
                summary=f"Superseded {old_fact_id} -> {new_id}",
                approved_hitl=hitl,
            )
            row = conn.execute("SELECT * FROM facts WHERE id = ?", (new_id,)).fetchone()
            return dict(row)

    def update_fact_direct(
        self,
        *,
        fact_id: str,
        title: str | None = None,
        content: str | None = None,
        circle: str | None = None,
        sensitivity: str | None = None,
        category: str | None = None,
        is_core: bool | None = None,
        profile_name: str = "ui",
        agent_name: str = "studio-ui",
    ) -> dict:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()
            if row is None:
                raise ValueError(f"Fact '{fact_id}' not found.")

            new_title = title if title is not None else row["title"]
            new_content = content if content is not None else row["content"]
            new_circle = validate_circle(circle, self.allowed_circles) if circle is not None else row["circle"]
            new_sens = (
                validate_sensitivity(sensitivity) if sensitivity is not None else row["sensitivity"]
            )
            new_cat = category if category is not None else row["category"]
            new_core = (1 if is_core else 0) if is_core is not None else row["is_core"]

            conn.execute(
                """
                UPDATE facts
                SET title = ?, content = ?, circle = ?, sensitivity = ?, category = ?, is_core = ?
                WHERE id = ?
                """,
                (new_title, new_content, new_circle, new_sens, new_cat, new_core, fact_id),
            )
            emb = self._embed_for_index(new_title, new_content, new_sens, conn=conn)
            self.db.upsert_search_index(
                conn,
                item_type="fact",
                item_id=fact_id,
                title=new_title or new_cat,
                content=new_content,
                circle=new_circle,
                sensitivity=new_sens,
                embedding=emb,
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="edit_fact",
                target_type="fact",
                target_id=fact_id,
                circle=new_circle,
                sensitivity=new_sens,
                summary=f"Edited fact {fact_id}",
            )
            return dict(conn.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone())

    def delete_fact(self, fact_id: str, agent_name: str = "studio-ui") -> None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()
            if row is None:
                return
            conn.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
            self.db.delete_search_index(conn, item_type="fact", item_id=fact_id)
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name="ui",
                action="delete_fact",
                target_type="fact",
                target_id=fact_id,
                circle=row["circle"],
                sensitivity=row["sensitivity"],
                summary=f"Deleted fact {fact_id}",
            )

    # ------------------------------------------------------------------
    # Search, Core Memory & Entity Context
    # ------------------------------------------------------------------
    def search(
        self,
        *,
        query: str,
        profile_name: str = "personal",
        agent_name: str = "user",
        circles: list[str] | None = None,
        include_sensitive: bool = False,
        include_historical: bool = False,
        top_k: int = 8,
    ) -> list[dict]:
        profile = self.get_profile(profile_name)
        hitl_approved = False
        if include_sensitive and not profile.interactive_hitl:
            raise PermissionDeniedError(
                f"Profile '{profile.name}' cannot search sensitive memories (remote access, no human "
                "approval possible). Retry with include_sensitive=False."
            )
        if include_sensitive and profile.max_sensitivity_rank >= SENSITIVITY_ORDER["sensitive"]:
            # A `secret`-level approval is never cached, so a broad "all circles" approval
            # can never silently unlock secret data on later searches.
            hitl_approved = self._hitl(
                profile=profile,
                agent_name=agent_name,
                action="search_sensitive",
                circle=",".join(circles) if circles else "all",
                sensitivity=profile.max_sensitivity,
                reason=f"Search query: {query[:80]}",
            )

        with self.db.session() as conn:
            if self.embedder.semantic_enabled:
                self.db.check_embedding_identity(conn, self._vector_identity())
            results = hybrid_search(
                conn,
                self.embedder,
                query=query,
                profile=profile,
                hitl_approved=hitl_approved,
                circles=circles,
                include_historical=include_historical,
                top_k=top_k,
            )
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="search",
                target_type="query",
                target_id=None,
                circle=",".join(circles) if circles else "scoped",
                sensitivity=profile.max_sensitivity if hitl_approved else "private",
                # Raw query text can itself be sensitive: store only a digest.
                summary=f"q={_digest(query)} -> {len(results)} hits",
                approved_hitl=hitl_approved,
            )
            if not self.embedder.semantic_enabled:
                # Say it on every hit: callers (agents, CLI) must not mistake keyword-only
                # results for a semantic search.
                for hit in results:
                    hit["search_mode"] = f"keyword only: {SEMANTIC_DISABLED_MESSAGE}"
            return results

    def get_core_memory(
        self, *, profile_name: str = "personal", agent_name: str = "user", max_items: int = DEFAULT_CORE_MEMORY_ITEMS
    ) -> dict:
        """Short-term Core Memory block (<200 lines) scoped to the active MCP profile."""
        profile = self.get_profile(profile_name)
        allowed_sens = [
            s
            for s, rank in SENSITIVITY_ORDER.items()
            if rank <= profile.max_sensitivity_rank and not profile.needs_hitl(s)
        ]
        if not allowed_sens:
            return {"profile": profile_name, "facts": [], "recent_episodes": []}

        sens_ph = ",".join("?" for _ in allowed_sens)
        params: list = [*allowed_sens]
        circle_sql = ""
        if profile.allowed_circles is not None:
            c_ph = ",".join("?" for _ in profile.allowed_circles)
            circle_sql = f" AND circle IN ({c_ph})"
            params.extend(profile.allowed_circles)

        with self.db.session() as conn:
            facts = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT id, title, content, category, circle, sensitivity, valid_from, is_core
                    FROM facts
                    WHERE valid_until IS NULL AND superseded_by IS NULL
                      AND sensitivity IN ({sens_ph})
                      {circle_sql}
                    ORDER BY is_core DESC, activation_score DESC, recorded_at DESC
                    LIMIT ?
                    """,
                    [*params, max_items],
                ).fetchall()
            ]
            episodes = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT id, occurred_at, title, content, mood, energy, circle
                    FROM episodes
                    WHERE sensitivity IN ({sens_ph})
                      {circle_sql}
                    ORDER BY occurred_at DESC
                    LIMIT 5
                    """,
                    params,
                ).fetchall()
            ]
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="get_core_memory",
                target_type="core",
                target_id=None,
                circle="scoped",
                sensitivity="private",
                summary=f"Loaded {len(facts)} core facts, {len(episodes)} recent episodes",
            )
            return {"profile": profile_name, "facts": facts, "recent_episodes": episodes}

    def get_entity_context(
        self,
        *,
        name: str,
        profile_name: str = "personal",
        agent_name: str = "user",
        include_sensitive: bool = False,
    ) -> dict | None:
        """Entity + bi-temporal facts + 1-hop relations, filtered by the active profile.

        - Missing and out-of-scope entities both return None (no enumeration oracle).
        - Facts/relations whose sensitivity needs HITL are withheld unless the human
          approved that level (the entity's own level, or an extra prompt when
          `include_sensitive=True`). Only a count of withheld items is returned.
        - Relations to entities the profile cannot see are omitted entirely, and
          out-of-scope circles are redacted from returned circle lists.
        """
        profile = self.get_profile(profile_name)
        norm = _norm_name(name)
        approved_rank = -1
        any_hitl = False

        def allowed(sensitivity: str) -> bool:
            return not profile.needs_hitl(sensitivity) or _rank(sensitivity) <= approved_rank

        def redact(d: dict, row) -> dict:
            visible = profile.visible_circles(_parse_circles_row(row))
            d["circles"] = visible
            if d.get("circle") not in visible:
                d["circle"] = visible[0] if visible else None
            d.pop("circles_json", None)
            return d

        with self.db.session() as conn:
            ent = None
            if norm:
                candidates = conn.execute(
                    r"""
                    SELECT * FROM entities
                    WHERE normalized_name = ? OR normalized_name LIKE ? ESCAPE '\'
                    ORDER BY (normalized_name = ?) DESC, length(normalized_name) ASC, id ASC
                    LIMIT 50
                    """,
                    (norm, f"%{_escape_like(norm)}%", norm),
                ).fetchall()
                ent = next((c for c in candidates if self._entity_readable(profile, c)), None)
            if ent is None:
                self._log_audit(
                    conn,
                    agent_name=agent_name,
                    profile_name=profile_name,
                    action="get_entity",
                    target_type="entity",
                    target_id=None,
                    circle="scoped",
                    sensitivity=None,
                    summary=f"lookup {_digest(name)} -> not found",
                )
                return None

            if profile.needs_hitl(ent["sensitivity"]):
                if not self._hitl(
                    profile=profile,
                    agent_name=agent_name,
                    action="get_entity_context",
                    circle=",".join(profile.visible_circles(_parse_circles_row(ent))),
                    sensitivity=ent["sensitivity"],
                    reason=f"Inspect entity '{ent['name']}'",
                    conn=conn,
                ):
                    raise PermissionDeniedError("Human approval denied.")
                approved_rank = _rank(ent["sensitivity"])
                any_hitl = True

            fact_rows = [
                r
                for r in conn.execute(
                    "SELECT * FROM facts WHERE entity_id = ? ORDER BY valid_from DESC",
                    (ent["id"],),
                ).fetchall()
                if profile.can_access(r["circle"], r["sensitivity"])
            ]

            rel_rows = []
            for r in conn.execute(
                "SELECT * FROM relations WHERE from_entity_id = ? OR to_entity_id = ?",
                (ent["id"], ent["id"]),
            ).fetchall():
                if not profile.can_access_any(_parse_circles_row(r), r["sensitivity"]):
                    continue
                other_id = r["to_entity_id"] if r["from_entity_id"] == ent["id"] else r["from_entity_id"]
                other = conn.execute("SELECT * FROM entities WHERE id = ?", (other_id,)).fetchone()
                if other is None or not self._entity_readable(profile, other):
                    continue  # never leak names of out-of-scope entities
                rel_rows.append((r, other))

            def pending() -> list[str]:
                sens = [r["sensitivity"] for r in fact_rows if not allowed(r["sensitivity"])]
                for r, other in rel_rows:
                    for s in (r["sensitivity"], other["sensitivity"]):
                        if not allowed(s):
                            sens.append(s)
                return sens

            withheld = pending()
            if include_sensitive and withheld:
                level = max(withheld, key=_rank)
                if self._hitl(
                    profile=profile,
                    agent_name=agent_name,
                    action="get_entity_context_sensitive",
                    circle=",".join(profile.visible_circles(_parse_circles_row(ent))),
                    sensitivity=level,
                    reason=f"Reveal {len(withheld)} sensitive item(s) of entity '{ent['name']}'",
                    conn=conn,
                ):
                    approved_rank = max(approved_rank, _rank(level))
                    any_hitl = True

            facts = [dict(r) for r in fact_rows if allowed(r["sensitivity"])]
            rels = []
            for r, other in rel_rows:
                if not (allowed(r["sensitivity"]) and allowed(other["sensitivity"])):
                    continue
                d = redact(dict(r), r)
                d["from_name"] = ent["name"] if r["from_entity_id"] == ent["id"] else other["name"]
                d["to_name"] = ent["name"] if r["to_entity_id"] == ent["id"] else other["name"]
                rels.append(d)
            withheld_count = (len(fact_rows) - len(facts)) + (len(rel_rows) - len(rels))

            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile_name,
                action="get_entity",
                target_type="entity",
                target_id=ent["id"],
                circle=",".join(profile.visible_circles(_parse_circles_row(ent))),
                sensitivity=ent["sensitivity"],
                summary=(
                    f"lookup {_digest(name)} -> {len(facts)} facts, {len(rels)} relations, "
                    f"{withheld_count} withheld"
                ),
                approved_hitl=any_hitl,
            )
            return {
                "entity": redact(dict(ent), ent),
                "facts": facts,
                "relations": rels,
                "withheld_sensitive_items": withheld_count,
            }

    # ------------------------------------------------------------------
    # Maintenance: ACT-R Decay Recalculation & Encrypted Snapshots
    # ------------------------------------------------------------------
    def recalculate_decay(self) -> dict:
        """Bulk-refresh the stored ACT-R activation of every fact and episode.

        Search already recomputes activation lazily for its candidates; this keeps the
        stored scores (shown in Studio) fresh for items that are never searched.
        """
        now = datetime.now(timezone.utc)
        updated_facts = 0
        updated_episodes = 0
        with self.db.session() as conn:
            for table in ("facts", "episodes"):
                rows = conn.execute(
                    f"SELECT id, access_count, last_accessed_at FROM {table}"
                ).fetchall()
                for r in rows:
                    score = activation_from_access(r["access_count"], r["last_accessed_at"], now)
                    conn.execute(
                        f"UPDATE {table} SET activation_score = ? WHERE id = ?",
                        (score, r["id"]),
                    )
                    if table == "facts":
                        updated_facts += 1
                    else:
                        updated_episodes += 1
        return {"updated_facts": updated_facts, "updated_episodes": updated_episodes}

    def reindex_all(self) -> dict:
        """Rebuild FTS and the vector index with the configured embedding model.

        All vectors are computed BEFORE the index is touched, so a provider failure leaves the
        existing index intact. Then, in one transaction, memory_vec is recreated at the configured
        dimension, every item is re-indexed, and the new embedding identity is recorded.

        With the `none` provider, FTS is rebuilt and every stored vector is cleared.
        """
        if not self.embedder.semantic_enabled:
            return self._reindex_fts_only()
        ident = self.embedder.identity()
        with self.db.session() as conn:
            facts = [dict(r) for r in conn.execute("SELECT * FROM facts").fetchall()]
            episodes = [dict(r) for r in conn.execute("SELECT * FROM episodes").fetchall()]

        items: list[tuple[str, dict, str]] = [
            ("fact", r, r["title"] or r["category"]) for r in facts
        ] + [("episode", r, r["title"]) for r in episodes]
        to_embed = [
            (i, f"{r['title']}\n{r['content']}")
            for i, (_, r, _) in enumerate(items)
            if self.embedder.can_embed(r["sensitivity"])
        ]
        vectors = self.embedder.embed_many([t for _, t in to_embed], kind="document")
        by_index = {i: v for (i, _), v in zip(to_embed, vectors)}

        with self.db.session() as conn:
            self.db.recreate_vec_table(conn, ident.dim)
            self.db.record_embedding_identity(conn, ident)
            self.db.expected_embedding = ident
            for i, (item_type, r, title) in enumerate(items):
                self.db.upsert_search_index(
                    conn,
                    item_type=item_type,
                    item_id=r["id"],
                    title=title,
                    content=r["content"],
                    circle=r["circle"],
                    sensitivity=r["sensitivity"],
                    embedding=by_index.get(i),
                )
        return {
            "backend": ident.label(),
            "facts_reindexed": len(facts),
            "episodes_reindexed": len(episodes),
            "vectors": len(by_index),
            "fts_only": len(items) - len(by_index),
            "dim": ident.dim,
        }

    def _reindex_fts_only(self) -> dict:
        with self.db.session() as conn:
            facts = [dict(r) for r in conn.execute("SELECT * FROM facts").fetchall()]
            episodes = [dict(r) for r in conn.execute("SELECT * FROM episodes").fetchall()]
            self.db.recreate_vec_table(conn, self.db.vec_dim(conn) or (self.embedder.settings.effective_dimensions or 512))
            conn.execute("DELETE FROM alfredo_meta WHERE key LIKE 'embedding.%'")
            self.db.expected_embedding = None
            for item_type, rows in (("fact", facts), ("episode", episodes)):
                for r in rows:
                    title = r["title"] or r.get("category", "") if item_type == "fact" else r["title"]
                    self.db.upsert_search_index(
                        conn,
                        item_type=item_type,
                        item_id=r["id"],
                        title=title,
                        content=r["content"],
                        circle=r["circle"],
                        sensitivity=r["sensitivity"],
                        embedding=None,
                    )
        return {
            "backend": self.embedder.backend,
            "facts_reindexed": len(facts),
            "episodes_reindexed": len(episodes),
            "vectors": 0,
            "fts_only": len(facts) + len(episodes),
            "dim": 0,
            "semantic_search": False,
            "message": f"{SEMANTIC_DISABLED_MESSAGE}: all stored vectors were cleared.",
        }

    def embedding_status(self) -> dict:
        """Configured vs stored embedding identity, without raising."""
        s = self.embedder.settings
        info: dict = {
            "provider": s.provider,
            "model": s.effective_model or "(auto-detect)",
            "base_url": s.effective_base_url,
            "dimensions": s.effective_dimensions,
            "remote": s.is_remote,
            "allow_remote": s.allow_remote,
            "max_embedded_sensitivity": s.max_embed_sensitivity,
            "status": "unknown",
            "error": None,
        }
        with self.db.session() as conn:
            stored = self.db.stored_embedding_meta(conn)
        info["stored"] = stored
        info["semantic_search"] = self.embedder.semantic_enabled
        if not self.embedder.semantic_enabled:
            info["status"] = "disabled"
            info["model"] = "-"
            info["message"] = SEMANTIC_DISABLED_MESSAGE
            vectors = int(stored.get("embedding.vectors", "0"))
            if vectors:
                info["message"] += (
                    f"; {vectors} stored vectors are ignored (run `alfredo reindex` to clear them)"
                )
            return info
        try:
            ident = self.embedder.identity()
        except EmbeddingUnavailableError as exc:
            info["status"] = "unavailable"
            info["error"] = str(exc)
            return info
        info["model"] = ident.model
        info["prompt_preset"] = ident.prompt_preset
        info["fingerprint"] = ident.fingerprint
        fp = stored.get("embedding.fingerprint")
        vectors = int(stored.get("embedding.vectors", "0"))
        table_dim = int(stored.get("embedding.table_dim", "0"))
        if fp == ident.fingerprint and table_dim == ident.dim:
            info["status"] = "ok"
        elif vectors == 0:
            info["status"] = "empty"
        elif fp is None and table_dim == ident.dim and s.provider in ("lmstudio", "hash"):
            info["status"] = "legacy"
        else:
            info["status"] = "mismatch"
            info["error"] = "Configured model differs from the indexed one. Run `alfredo reindex`."
        return info

    def create_backup(
        self,
        copy_to_cloud: bool = False,
        *,
        cloud_dir: Path | None = None,
        copy_to_icloud: bool | None = None,
    ) -> dict:
        """Snapshot the encrypted database, optionally copying it to a synced cloud folder.

        The cloud folder defaults to config.cloud_backup_dir (iCloud Drive on macOS,
        OneDrive on Windows, ALFREDO_BACKUP_DIR anywhere). `copy_to_icloud` is a
        backward-compatible alias of `copy_to_cloud`.
        """
        if copy_to_icloud is not None:
            copy_to_cloud = copy_to_cloud or copy_to_icloud
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest = self.config.backup_dir / f"alfredo-{stamp}.db"
        suffix = 1
        while dest.exists():
            dest = self.config.backup_dir / f"alfredo-{stamp}-{suffix}.db"
            suffix += 1
        # Consistent snapshot through the SQLite backup API (never a raw copy of a live
        # WAL database), encrypted with the same key, created with 0600 permissions.
        self.db.backup_to(dest)
        restrict_permissions(dest)

        cloud_dest: Path | None = None
        cloud_error: str | None = None
        if copy_to_cloud:
            explicit = cloud_dir is not None or bool(os.environ.get("ALFREDO_BACKUP_DIR"))
            target_dir = cloud_dir or self.config.cloud_backup_dir
            if target_dir is None:
                cloud_error = "No default cloud folder on this OS; set ALFREDO_BACKUP_DIR."
            elif not explicit and not target_dir.parent.exists():
                cloud_error = f"Cloud folder not found: {target_dir.parent}"
            else:
                target_dir.mkdir(parents=True, exist_ok=True)
                cloud_dest = target_dir / dest.name
                shutil.copy2(dest, cloud_dest)
                restrict_permissions(cloud_dest)

        return {
            "local_backup": str(dest),
            "cloud_backup": str(cloud_dest) if cloud_dest else None,
            "cloud_error": cloud_error,
            # Backward-compatible key
            "icloud_backup": str(cloud_dest) if cloud_dest else None,
        }

    def get_stats(self, *, profile_name: str = "full", agent_name: str = "user") -> dict:
        """Database statistics scoped to the profile.

        `full` and the Studio UI see everything (including db_path and audit counts).
        Narrower profiles only see counts for circles/sensitivities they can access, and
        never the absolute database path.
        """
        profile = self.get_profile(profile_name)
        unrestricted = profile.trusted_human or (
            profile.allowed_circles is None
            and profile.max_sensitivity_rank == SENSITIVITY_ORDER["secret"]
        )
        with self.db.session() as conn:
            fact_rows = conn.execute(
                """
                SELECT circle, sensitivity,
                       (valid_until IS NULL AND superseded_by IS NULL) AS active,
                       (valid_until IS NULL) AS open_ended,
                       COUNT(*) AS n
                FROM facts GROUP BY circle, sensitivity, active, open_ended
                """
            ).fetchall()
            ep_rows = conn.execute(
                "SELECT circle, sensitivity, COUNT(*) AS n FROM episodes GROUP BY circle, sensitivity"
            ).fetchall()
            ent_rows = conn.execute("SELECT circle, circles_json, sensitivity FROM entities").fetchall()
            rel_rows = conn.execute("SELECT circle, circles_json, sensitivity FROM relations").fetchall()

            def ok(circle: str, sens: str) -> bool:
                return unrestricted or profile.can_access(circle, sens)

            facts_active = sum(r["n"] for r in fact_rows if r["active"] and ok(r["circle"], r["sensitivity"]))
            facts_hist = sum(r["n"] for r in fact_rows if not r["active"] and ok(r["circle"], r["sensitivity"]))
            episodes = sum(r["n"] for r in ep_rows if ok(r["circle"], r["sensitivity"]))
            entities = sum(
                1
                for r in ent_rows
                if unrestricted or profile.can_access_any(_parse_circles_row(r), r["sensitivity"])
            )
            relations = sum(
                1
                for r in rel_rows
                if unrestricted or profile.can_access_any(_parse_circles_row(r), r["sensitivity"])
            )
            per_circle: dict[str, int] = {}
            for r in fact_rows:
                if r["open_ended"] and ok(r["circle"], r["sensitivity"]):
                    per_circle[r["circle"]] = per_circle.get(r["circle"], 0) + r["n"]
            circles = [
                {"circle": c, "count": n}
                for c, n in sorted(per_circle.items(), key=lambda kv: (-kv[1], kv[0]))
            ]
            out = {
                "profile": profile.name,
                "embedding_backend": self.embedder.backend,
                "embedding_remote": self.embedder.is_remote,
                "semantic_search": self.embedder.semantic_enabled,
                "active_facts": facts_active,
                "historical_facts": facts_hist,
                "episodes": episodes,
                "entities": entities,
                "relations": relations,
                "circles": circles,
            }
            if unrestricted:
                out["db_path"] = str(self.config.db_path)
                out["audit_events"] = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
                marks = ",".join("?" for _ in SYSTEM_AUDIT_AGENTS)
                system = conn.execute(
                    f"SELECT COUNT(*) FROM audit_log WHERE agent_name IN ({marks})",
                    SYSTEM_AUDIT_AGENTS,
                ).fetchone()[0]
                out["agent_audit_events"] = out["audit_events"] - system
                out["system_audit_events"] = system
            self._log_audit(
                conn,
                agent_name=agent_name,
                profile_name=profile.name,
                action="stats",
                target_type="stats",
                target_id=None,
                circle="all" if unrestricted else "scoped",
                sensitivity=None,
                summary=f"stats: {facts_active} active facts visible",
            )
            return out
