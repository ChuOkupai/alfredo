"""Plaintext export (JSON / Markdown) and encrypted backup restore."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from alfredo.config import AccessProfile, AlfredoConfig, SENSITIVITY_ORDER, get_profile
from alfredo.platform_support import restrict_permissions

EXPORT_FORMATS = ("json", "markdown")
EXPORT_WARNING = (
    "WARNING: this export is PLAINTEXT. Anyone who can read the output can read these memories. "
    "Store it on an encrypted disk, never commit or sync it, and delete it when you are done."
)
ALFREDO_TABLES = ("entities", "facts", "episodes", "relations")


class RestoreError(RuntimeError):
    """The backup cannot be restored (unreadable, wrong key, not an Alfredo database)."""


def _circles(row: dict) -> list[str]:
    raw = row.get("circles_json")
    try:
        values = json.loads(raw) if raw else []
    except (TypeError, json.JSONDecodeError):
        values = []
    values = [c for c in values if isinstance(c, str) and c]
    return values or [row.get("circle") or ""]


def _visible(profile: AccessProfile, circles: list[str], sensitivity: str, include_secret: bool) -> bool:
    if sensitivity == "secret" and not include_secret:
        return False
    if SENSITIVITY_ORDER.get(sensitivity, 3) > profile.max_sensitivity_rank:
        return False
    return profile.allowed_circles is None or any(c in profile.allowed_circles for c in circles)


def collect_export(
    db,
    *,
    profile_name: str = "full",
    profile: AccessProfile | None = None,
    include_secret: bool = False,
    include_history: bool = True,
) -> dict:
    """Read every memory the profile may see. Plain SQL: no HITL, no access counters touched.

    Pass `profile` (e.g. `MemoryService.get_profile(name)`) to honor config.toml; `profile_name`
    alone resolves against the built-in profiles of the default circles.
    """
    if profile is None:
        profile = get_profile(profile_name)
    with db.session() as conn:
        rows = {
            table: [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
            for table in ALFREDO_TABLES
        }

    def keep(row: dict) -> bool:
        return _visible(profile, _circles(row), row.get("sensitivity", "secret"), include_secret)

    entities = [r for r in rows["entities"] if keep(r)]
    entity_ids = {r["id"] for r in entities}
    facts = [r for r in rows["facts"] if keep(r)]
    if not include_history:
        facts = [r for r in facts if r.get("superseded_by") is None and r.get("valid_until") is None]
    relations = [
        r for r in rows["relations"]
        if keep(r) and r["from_entity_id"] in entity_ids and r["to_entity_id"] in entity_ids
    ]
    for item in (*entities, *relations):
        item["circles"] = _circles(item)
        item.pop("circles_json", None)
    for item in (*entities,):
        try:
            item["metadata"] = json.loads(item.pop("metadata_json", "{}") or "{}")
        except json.JSONDecodeError:
            item["metadata"] = {}
    episodes = [r for r in rows["episodes"] if keep(r)]
    for ep in episodes:
        for key in ("tags_json", "media_paths_json"):
            try:
                ep[key.removesuffix("_json")] = json.loads(ep.pop(key, "[]") or "[]")
            except json.JSONDecodeError:
                ep[key.removesuffix("_json")] = []
    return {
        "format": "alfredo-export",
        "version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "profile": profile.name,
        "include_secret": include_secret,
        "include_history": include_history,
        "entities": entities,
        "facts": facts,
        "episodes": episodes,
        "relations": relations,
    }


def to_json(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"


def _md_escape(text: str) -> str:
    return (text or "").replace("\r", "").strip()


def _fact_line(f: dict) -> str:
    title = _md_escape(f.get("title") or f.get("category") or "")
    head = f"**{title}**: " if title else ""
    span = f.get("valid_from", "")[:10]
    if f.get("valid_until") or f.get("superseded_by"):
        span += f" to {(f.get('valid_until') or '?')[:10]}, superseded"
    tags = f"{f.get('sensitivity')}, since {span}"
    return f"- {head}{_md_escape(f.get('content', ''))} _({tags})_"


def to_markdown(data: dict) -> str:
    """Grouped by circle, then entity. Superseded facts appear when the export includes history."""
    entities = {e["id"]: e for e in data["entities"]}
    by_circle: dict[str, dict] = {}

    def bucket(circle: str) -> dict:
        return by_circle.setdefault(circle or "(none)", {"entities": {}, "loose": [], "episodes": []})

    for e in data["entities"]:
        for c in e["circles"]:
            bucket(c)["entities"].setdefault(e["id"], [])
    for f in data["facts"]:
        if f.get("entity_id") in entities:
            bucket(f["circle"])["entities"].setdefault(f["entity_id"], []).append(f)
        else:
            bucket(f["circle"])["loose"].append(f)
    for ep in data["episodes"]:
        bucket(ep["circle"])["episodes"].append(ep)
    rel_by_entity: dict[str, list[dict]] = {}
    for r in data["relations"]:
        rel_by_entity.setdefault(r["from_entity_id"], []).append(r)

    lines = [
        "# Alfredo export",
        "",
        f"> {EXPORT_WARNING}",
        "",
        f"Exported {data['exported_at']} with profile `{data['profile']}`"
        f"{', secret memories included' if data['include_secret'] else ''}"
        f"{', including superseded history' if data['include_history'] else ''}.",
        "",
    ]
    for circle in sorted(by_circle):
        group = by_circle[circle]
        lines += [f"## {circle}", ""]
        for eid in sorted(group["entities"], key=lambda i: entities[i]["name"].lower()):
            e = entities[eid]
            lines.append(f"### {_md_escape(e['name'])} ({e['entity_type']})")
            if e.get("summary"):
                lines += ["", _md_escape(e["summary"])]
            lines.append("")
            facts = sorted(group["entities"][eid], key=lambda f: f.get("valid_from", ""))
            lines += [_fact_line(f) for f in facts]
            for r in rel_by_entity.get(eid, []):
                if circle in r["circles"]:
                    target = entities[r["to_entity_id"]]["name"]
                    ctx = f": {_md_escape(r['context'])}" if r.get("context") else ""
                    lines.append(f"- {r['relation_type']} -> {_md_escape(target)}{ctx}")
            lines.append("")
        if group["loose"]:
            lines += ["### Other facts", ""]
            lines += [_fact_line(f) for f in sorted(group["loose"], key=lambda f: f.get("valid_from", ""))]
            lines.append("")
        if group["episodes"]:
            lines += ["### Journal", ""]
            for ep in sorted(group["episodes"], key=lambda x: x.get("occurred_at", "")):
                lines.append(f"#### {ep.get('occurred_at', '')[:10]} {_md_escape(ep.get('title', ''))}")
                lines += ["", _md_escape(ep.get("content", "")), ""]
    return "\n".join(lines).rstrip() + "\n"


def write_private(path: Path, text: str) -> Path:
    """Create `path` with 0600 permissions (refuses to overwrite an existing file)."""
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    restrict_permissions(path)
    return path


# ----------------------------------------------------------------------
# Restore
# ----------------------------------------------------------------------
@dataclass
class RestoreResult:
    restored_from: Path
    db_path: Path
    previous_backup: Path | None
    # PRAGMA user_version of the restored file. Older than db.SCHEMA_VERSION means the pending
    # migrations run on the next open (MemoryService), after a pre-migration backup.
    schema_version: int = 0


def verify_backup(backup: Path, key: str) -> dict:
    """Open `backup` with `key` and check it is an Alfredo database this version can open.

    Returns row counts per table plus `schema_version` (PRAGMA user_version). A backup made
    by a newer Alfredo (schema above db.SCHEMA_VERSION) is refused.
    """
    from alfredo.db import SCHEMA_VERSION, AlfredoDB

    if not backup.is_file():
        raise RestoreError(f"{backup} is not a file.")
    db = AlfredoDB(backup, key)
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        raise RestoreError(
            f"{backup} does not open with this key: wrong key or not an Alfredo database ({exc})."
        ) from exc
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
        missing = [t for t in ALFREDO_TABLES if t not in tables]
        if missing:
            raise RestoreError(f"{backup} is not an Alfredo database (missing: {', '.join(missing)}).")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RestoreError(
                f"{backup} uses schema v{version}, newer than this Alfredo (v{SCHEMA_VERSION}). "
                "Upgrade Alfredo before restoring it."
            )
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ALFREDO_TABLES}
        counts["schema_version"] = version
        return counts
    finally:
        conn.close()


def _snapshot_current(config: AlfredoConfig, current_key: str | None) -> Path | None:
    """Keep the current database before it is replaced (consistent snapshot, else raw copy)."""
    from alfredo.db import AlfredoDB

    db_path = config.db_path
    if not db_path.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = config.backup_dir / f"alfredo-pre-restore-{stamp}.db"
    n = 1
    while dest.exists():
        dest = config.backup_dir / f"alfredo-pre-restore-{stamp}-{n}.db"
        n += 1
    config.backup_dir.mkdir(parents=True, exist_ok=True)
    if current_key:
        try:
            AlfredoDB(db_path, current_key).backup_to(dest)
            restrict_permissions(dest)
            return dest
        except Exception:  # noqa: BLE001 - fall back to a raw copy (e.g. different key)
            dest.unlink(missing_ok=True)
    shutil.copy2(db_path, dest)
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            shutil.copy2(side, dest.with_name(dest.name + suffix))
    restrict_permissions(dest)
    return dest


def restore_backup(
    backup: Path, *, config: AlfredoConfig, key: str, current_key: str | None
) -> RestoreResult:
    """Verify `backup` with `key`, snapshot the current database, then replace it."""
    backup = backup.expanduser().resolve()
    version = verify_backup(backup, key)["schema_version"]
    db_path = config.db_path
    if db_path.exists() and backup == db_path.resolve():
        raise RestoreError("The backup is the live database itself.")
    config.ensure_dirs()
    previous = _snapshot_current(config, current_key)
    tmp = db_path.with_name(db_path.name + ".restore.tmp")
    shutil.copy2(backup, tmp)
    restrict_permissions(tmp)
    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    os.replace(tmp, db_path)
    restrict_permissions(db_path)
    return RestoreResult(
        restored_from=backup, db_path=db_path, previous_backup=previous, schema_version=version
    )
