"""Encrypted SQLCipher database layer with FTS5, sqlite-vec, bi-temporal facts & graph tables."""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

import sqlcipher3
import sqlite_vec

from alfredo.config import CIRCLE_ALIASES, DEFAULT_EMBEDDING_DIM, canonical_entity_type
from alfredo.embedding_providers import EmbeddingIdentity, EmbeddingMismatchError

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    circle TEXT NOT NULL DEFAULT 'personal',
    sensitivity TEXT NOT NULL DEFAULT 'private',
    lang TEXT NOT NULL DEFAULT 'en',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_norm_name ON entities(normalized_name);
CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(entity_type);
CREATE INDEX IF NOT EXISTS idx_entities_scope ON entities(circle, sensitivity);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    mood INTEGER,
    energy INTEGER,
    circle TEXT NOT NULL DEFAULT 'journal',
    sensitivity TEXT NOT NULL DEFAULT 'private',
    lang TEXT NOT NULL DEFAULT 'en',
    media_paths_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    source_agent TEXT NOT NULL DEFAULT 'user',
    access_count INTEGER NOT NULL DEFAULT 1,
    last_accessed_at TEXT NOT NULL,
    activation_score REAL NOT NULL DEFAULT 1.0
);

CREATE INDEX IF NOT EXISTS idx_episodes_occurred ON episodes(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_scope ON episodes(circle, sensitivity);

CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    entity_id TEXT REFERENCES entities(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    circle TEXT NOT NULL DEFAULT 'personal',
    sensitivity TEXT NOT NULL DEFAULT 'private',
    lang TEXT NOT NULL DEFAULT 'en',
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    recorded_at TEXT NOT NULL,
    superseded_by TEXT REFERENCES facts(id) ON DELETE SET NULL,
    source_episode_id TEXT REFERENCES episodes(id) ON DELETE SET NULL,
    source_agent TEXT NOT NULL DEFAULT 'user',
    confidence REAL NOT NULL DEFAULT 0.9,
    is_core INTEGER NOT NULL DEFAULT 0,
    access_count INTEGER NOT NULL DEFAULT 1,
    last_accessed_at TEXT NOT NULL,
    activation_score REAL NOT NULL DEFAULT 1.0
);

CREATE INDEX IF NOT EXISTS idx_facts_entity ON facts(entity_id);
CREATE INDEX IF NOT EXISTS idx_facts_scope ON facts(circle, sensitivity);
CREATE INDEX IF NOT EXISTS idx_facts_valid ON facts(valid_from, valid_until);
CREATE INDEX IF NOT EXISTS idx_facts_core ON facts(is_core);

CREATE TABLE IF NOT EXISTS relations (
    id TEXT PRIMARY KEY,
    from_entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    to_entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    circle TEXT NOT NULL DEFAULT 'personal',
    sensitivity TEXT NOT NULL DEFAULT 'private',
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    recorded_at TEXT NOT NULL,
    source_episode_id TEXT REFERENCES episodes(id) ON DELETE SET NULL,
    source_agent TEXT NOT NULL DEFAULT 'user'
);

CREATE INDEX IF NOT EXISTS idx_relations_from ON relations(from_entity_id);
CREATE INDEX IF NOT EXISTS idx_relations_to ON relations(to_entity_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT,
    circle TEXT,
    sensitivity TEXT,
    summary TEXT NOT NULL,
    approved_hitl INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(timestamp DESC);

CREATE TABLE IF NOT EXISTS vec_items (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    item_type TEXT NOT NULL,
    item_id TEXT NOT NULL UNIQUE
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    item_id UNINDEXED,
    item_type UNINDEXED,
    title,
    content,
    circle UNINDEXED,
    sensitivity UNINDEXED,
    tokenize='unicode61 remove_diacritics 2'
);
"""

VEC_TABLE_SQL = "CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec USING vec0(embedding float[{dim}])"
VEC_DIM_RE = re.compile(r"float\[(\d+)\]", re.IGNORECASE)
LEGACY_PROVIDERS = ("lmstudio", "hash")  # only these could have produced pre-metadata vectors


AUDIT_GENESIS_HASH = "0" * 64
AUDIT_HASHED_COLUMNS: tuple[str, ...] = (
    "id",
    "timestamp",
    "agent_name",
    "profile_name",
    "action",
    "target_type",
    "target_id",
    "circle",
    "sensitivity",
    "summary",
    "approved_hitl",
)
# Columns added after the hash chain existed. They join the hashed payload only when not NULL,
# so rows written before the column existed (NULL) keep their original hash, while setting or
# clearing the value on any row afterwards breaks the chain.
AUDIT_OPTIONAL_HASHED_COLUMNS: tuple[str, ...] = ("hitl",)
AUDIT_HITL_STATES = ("approved", "denied")

_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def serialize_f32(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def audit_row_hash(row, prev_hash: str) -> str:
    """sha256 over the canonical JSON of the audit row, chained to the previous hash."""
    payload = [row[c] for c in AUDIT_HASHED_COLUMNS]
    keys = set(row.keys())
    for c in AUDIT_OPTIONAL_HASHED_COLUMNS:
        if c in keys and row[c] is not None:
            payload.append({c: row[c]})
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"{prev_hash}\n{canonical}".encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# Versioned schema migrations (tracked with PRAGMA user_version)
# ----------------------------------------------------------------------
# SCHEMA_SQL is the version 0 baseline (CREATE ... IF NOT EXISTS only). Every later change is a
# numbered migration below, applied in order and recorded in `PRAGMA user_version`. Each step
# is idempotent: databases created before versioning already have some of these columns.


def _columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _m1_multi_circles(conn) -> None:
    """Multi-circle entities and relations (`circles_json`)."""
    for table in ("entities", "relations"):
        if "circles_json" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN circles_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute(
            f"""
            UPDATE {table}
            SET circles_json = json_array(circle)
            WHERE circles_json = '[]' AND circle IS NOT NULL AND circle != ''
            """
        )


def _m2_audit_hash_chain(conn) -> None:
    """Tamper-evident audit log: `prev_hash` and `hash` columns, legacy rows sealed in id order."""
    cols = _columns(conn, "audit_log")
    if "prev_hash" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
    if "hash" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN hash TEXT")
    unsealed = conn.execute("SELECT * FROM audit_log WHERE hash IS NULL ORDER BY id ASC").fetchall()
    for row in unsealed:
        prev = conn.execute(
            "SELECT hash FROM audit_log WHERE id < ? ORDER BY id DESC LIMIT 1", (row["id"],)
        ).fetchone()
        prev_hash = prev["hash"] if prev and prev["hash"] else AUDIT_GENESIS_HASH
        conn.execute(
            "UPDATE audit_log SET prev_hash = ?, hash = ? WHERE id = ?",
            (prev_hash, audit_row_hash(row, prev_hash), row["id"]),
        )


def _m3_meta_table(conn) -> None:
    """Key/value metadata (embedding identity of the vector index)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS alfredo_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def _rename_circles(circles_json: str | None, aliases: dict[str, str]) -> str | None:
    try:
        parsed = json.loads(circles_json or "[]")
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    out: list[str] = []
    for c in parsed:
        c = aliases.get(str(c), str(c))
        if c not in out:
            out.append(c)
    return json.dumps(out, ensure_ascii=False)


def _m4_rename_legacy_circles(conn) -> None:
    """Rename legacy circles (`perso` -> `personal`) in every circle column and circles_json.

    The audit log is left untouched: rewriting it would break the hash chain, and it records
    what happened at the time.
    """
    for old, new in CIRCLE_ALIASES.items():
        for table in ("facts", "episodes", "entities", "relations"):
            conn.execute(f"UPDATE {table} SET circle = ? WHERE circle = ?", (new, old))
        conn.execute("UPDATE memory_fts SET circle = ? WHERE circle = ?", (new, old))
    for table in ("entities", "relations"):
        rows = conn.execute(f"SELECT id, circles_json FROM {table}").fetchall()
        for r in rows:
            raw = r["circles_json"] or "[]"
            if not any(f'"{old}"' in raw for old in CIRCLE_ALIASES):
                continue
            renamed = _rename_circles(raw, CIRCLE_ALIASES)
            if renamed is not None and renamed != raw:
                conn.execute(f"UPDATE {table} SET circles_json = ? WHERE id = ?", (renamed, r["id"]))


def _m5_normalize_entity_types(conn) -> None:
    """Lowercase snake_case entity types, with aliases (`organization` -> `org`) applied."""
    rows = conn.execute("SELECT DISTINCT entity_type FROM entities").fetchall()
    for r in rows:
        old = r["entity_type"]
        new = canonical_entity_type(old or "")
        if new and new != old:
            conn.execute("UPDATE entities SET entity_type = ? WHERE entity_type = ?", (new, old))


def _m6_audit_hitl_decision(conn) -> None:
    """Structured HITL outcome on audit rows: `hitl` = 'approved' | 'denied' | NULL.

    Existing rows are not backfilled: the column only joins the hash when it is not NULL, so
    every existing hash stays valid. Readers derive the state of older rows from
    `approved_hitl` and the legacy "DENIED" summaries instead.
    """
    if "hitl" not in _columns(conn, "audit_log"):
        conn.execute("ALTER TABLE audit_log ADD COLUMN hitl TEXT")


# (version, description, step). Append only: never renumber or edit a released step.
MIGRATIONS: tuple[tuple[int, str, Callable], ...] = (
    (1, "multi-circle entities and relations (circles_json)", _m1_multi_circles),
    (2, "audit log hash chain (prev_hash, hash)", _m2_audit_hash_chain),
    (3, "alfredo_meta table", _m3_meta_table),
    (4, "rename circle perso to personal", _m4_rename_legacy_circles),
    (5, "normalize entity types (aliases, snake_case)", _m5_normalize_entity_types),
    (6, "audit log hitl decision column (approved, denied)", _m6_audit_hitl_decision),
)
SCHEMA_VERSION = MIGRATIONS[-1][0]


class SchemaTooNewError(RuntimeError):
    """The database was written by a newer Alfredo (PRAGMA user_version > SCHEMA_VERSION)."""

    def __init__(self, found: int, supported: int = SCHEMA_VERSION) -> None:
        self.found = found
        self.supported = supported
        super().__init__(
            f"This database uses schema version {found}, but this Alfredo only knows versions up "
            f"to {supported}. It was written by a newer Alfredo; refusing to open it."
        )
_USER_TABLES = ("entities", "episodes", "facts", "relations", "audit_log")


class AlfredoDB:
    """SQLCipher connection factory.

    Key modes:
    - "raw": the 64-hex master key is used directly as the 256-bit AES key
      (`PRAGMA key = "x'<hex>'"`), skipping PBKDF2. New databases use it when the key is
      a 64-hex string (the format generated in the OS credential store).
    - "passphrase": the key string goes through SQLCipher's PBKDF2. This is the format
      of databases created before raw keys existed, and of any non-hex key.

    Existing passphrase databases keep working: the mode is detected on open, and
    `alfredo rekey` converts them to raw mode explicitly.
    """

    def __init__(self, db_path: Path, db_key: str) -> None:
        self.db_path = db_path
        self.db_key = db_key
        # Identity every vector write must match (set by MemoryService). None disables the guard.
        self.expected_embedding: EmbeddingIdentity | None = None
        self._key_mode: str | None = None

    @property
    def supports_raw_key(self) -> bool:
        return bool(_HEX_KEY_RE.match(self.db_key))

    def _open(self, path: Path, mode: str) -> sqlcipher3.Connection:
        conn = sqlcipher3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlcipher3.Row
        if mode == "raw":
            # Validated as exactly 64 hex chars, so the literal cannot break out.
            conn.execute(f"PRAGMA key = \"x'{self.db_key.lower()}'\"")
        else:
            escaped_key = self.db_key.replace("'", "''")
            conn.execute(f"PRAGMA key = '{escaped_key}'")
        conn.execute("PRAGMA cipher_compatibility = 4")
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return conn

    def _candidate_modes(self) -> list[str]:
        if not self.supports_raw_key:
            return ["passphrase"]
        if self._key_mode == "passphrase":
            return ["passphrase", "raw"]
        return ["raw", "passphrase"]

    def detect_key_mode(self) -> str:
        """Return the key mode of the database file (opening it once if needed)."""
        if self._key_mode is None:
            self.connect().close()
        if self._key_mode is None:  # pragma: no cover - connect() always sets it
            raise RuntimeError("Could not determine the SQLCipher key mode.")
        return self._key_mode

    def connect(self) -> sqlcipher3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.db_path.exists() or self.db_path.stat().st_size == 0
        if is_new:
            mode = "raw" if self.supports_raw_key else "passphrase"
            conn = self._open(self.db_path, mode)
            self._key_mode = mode
            return conn

        last_error: Exception | None = None
        for mode in self._candidate_modes():
            conn = self._open(self.db_path, mode)
            try:
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            except sqlcipher3.DatabaseError as exc:
                conn.close()
                last_error = exc
                continue
            self._key_mode = mode
            return conn
        raise last_error or sqlcipher3.DatabaseError("file is not a database")

    def open_with_same_key(self, path: Path) -> sqlcipher3.Connection:
        """Open another database file (e.g. a backup target) keyed exactly like this one."""
        return self._open(path, self.detect_key_mode())

    def backup_to(self, dest: Path) -> None:
        """Consistent online snapshot via the SQLite backup API, encrypted with the same key.

        Unlike a file copy of a live WAL database, the backup API copies a transactionally
        consistent image. The destination is created with 0600 permissions before
        SQLCipher writes to it, and must not already exist.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        src = self.connect()
        try:
            target = self.open_with_same_key(dest)
            try:
                src.backup(target)
                target.commit()
                target.execute("SELECT count(*) FROM sqlite_master").fetchone()
            finally:
                target.close()
        finally:
            src.close()

    def rekey_to_raw(self) -> bool:
        """Convert a passphrase-keyed database to raw-key mode. Returns True if converted."""
        if not self.supports_raw_key:
            raise ValueError("Raw key mode needs a 64-hex master key (the keyring default).")
        if self.detect_key_mode() == "raw":
            return False
        conn = self._open(self.db_path, "passphrase")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            conn.execute("PRAGMA journal_mode = DELETE").fetchone()
            conn.execute(f"PRAGMA rekey = \"x'{self.db_key.lower()}'\"")
        finally:
            conn.close()
        check = self._open(self.db_path, "raw")
        try:
            check.execute("SELECT count(*) FROM sqlite_master").fetchone()
            check.execute("PRAGMA journal_mode = WAL").fetchone()
        finally:
            check.close()
        self._key_mode = "raw"
        return True

    @contextmanager
    def session(self) -> Iterator[sqlcipher3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def schema_version(conn: sqlcipher3.Connection) -> int:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])

    @staticmethod
    def _has_user_data(conn: sqlcipher3.Connection) -> bool:
        existing = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        for table in _USER_TABLES:
            if table in existing and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return True
        return False

    def _pre_migration_backup(self, backup_dir: Path, current: int) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        base = f"alfredo-pre-migration-v{current}-to-v{SCHEMA_VERSION}-{stamp}"
        dest = backup_dir / f"{base}.db"
        suffix = 1
        while dest.exists():
            dest = backup_dir / f"{base}-{suffix}.db"
            suffix += 1
        self.backup_to(dest)
        return dest

    def init_schema(
        self, embedding_dim: int | None = None, *, backup_dir: Path | None = None
    ) -> dict:
        """Create the baseline schema, then apply pending numbered migrations in order.

        A database written by a newer Alfredo (user_version > SCHEMA_VERSION) is refused with
        SchemaTooNewError before anything is written.
        A database that already holds data is snapshotted (`backup_to`, same key, 0600) into
        `backup_dir` (default: `backups/` next to the database) before any migration runs.
        Returns {"from_version", "to_version", "applied", "backup"}.
        """
        with self.session() as conn:
            current = self.schema_version(conn)
            if current > SCHEMA_VERSION:
                raise SchemaTooNewError(current)
            has_data = current < SCHEMA_VERSION and self._has_user_data(conn)
        backup: Path | None = None
        if has_data:
            backup = self._pre_migration_backup(backup_dir or self.db_path.parent / "backups", current)

        applied: list[int] = []
        with self.session() as conn:
            # Re-checked under this session: a newer Alfredo may have upgraded it meanwhile.
            if self.schema_version(conn) > SCHEMA_VERSION:
                raise SchemaTooNewError(self.schema_version(conn))
            conn.executescript(SCHEMA_SQL)
            # A brand-new database gets its vector table at the configured dimension; an existing
            # one keeps its table untouched (dimension changes only happen through reindex).
            conn.execute(VEC_TABLE_SQL.format(dim=int(embedding_dim or DEFAULT_EMBEDDING_DIM)))
            # Re-read under this session: another process may have migrated meanwhile.
            current = self.schema_version(conn)
            for version, _description, step in MIGRATIONS:
                if version <= current:
                    continue
                step(conn)
                conn.execute(f"PRAGMA user_version = {int(version)}")
                applied.append(version)
        return {
            "from_version": current,
            "to_version": SCHEMA_VERSION,
            "applied": applied,
            "backup": str(backup) if backup else None,
        }

    # ------------------------------------------------------------------
    # Tamper-evident audit log (hash chain)
    # ------------------------------------------------------------------

    def append_audit(self, conn: sqlcipher3.Connection, values: dict) -> int:
        """Insert an audit row and chain it to the previous row.

        The INSERT runs first so this transaction holds the write lock before the previous
        hash is read: concurrent writers (MCP servers, Studio) cannot fork the chain.
        """
        cur = conn.execute(
            """
            INSERT INTO audit_log
            (timestamp, agent_name, profile_name, action, target_type, target_id, circle,
             sensitivity, summary, approved_hitl, hitl)
            VALUES (:timestamp, :agent_name, :profile_name, :action, :target_type, :target_id,
                    :circle, :sensitivity, :summary, :approved_hitl, :hitl)
            """,
            {"hitl": None, **values},
        )
        row_id = int(cur.lastrowid)
        prev = conn.execute(
            "SELECT hash FROM audit_log WHERE id < ? ORDER BY id DESC LIMIT 1", (row_id,)
        ).fetchone()
        prev_hash = prev["hash"] if prev and prev["hash"] else AUDIT_GENESIS_HASH
        row = conn.execute("SELECT * FROM audit_log WHERE id = ?", (row_id,)).fetchone()
        conn.execute(
            "UPDATE audit_log SET prev_hash = ?, hash = ? WHERE id = ?",
            (prev_hash, audit_row_hash(row, prev_hash), row_id),
        )
        return row_id

    def verify_audit_chain(self) -> dict:
        """Recompute the whole chain. Detects edited rows, and deleted or inserted rows
        anywhere but at the tail (compare `head` with a previously recorded value for that)."""
        checked = 0
        prev_hash = AUDIT_GENESIS_HASH
        with self.session() as conn:
            for row in conn.execute("SELECT * FROM audit_log ORDER BY id ASC").fetchall():
                if row["prev_hash"] != prev_hash:
                    return {
                        "ok": False,
                        "checked": checked,
                        "bad_id": row["id"],
                        "head": None,
                        "reason": "prev_hash does not match the previous row (row deleted or inserted)",
                    }
                expected = audit_row_hash(row, prev_hash)
                if row["hash"] != expected:
                    return {
                        "ok": False,
                        "checked": checked,
                        "bad_id": row["id"],
                        "head": None,
                        "reason": "row content does not match its hash (row edited)",
                    }
                prev_hash = expected
                checked += 1
        return {"ok": True, "checked": checked, "bad_id": None, "head": prev_hash, "reason": ""}

    def upsert_search_index(
        self,
        conn: sqlcipher3.Connection,
        *,
        item_type: str,
        item_id: str,
        title: str,
        content: str,
        circle: str,
        sensitivity: str,
        embedding: list[float] | None,
    ) -> None:
        # Update FTS5
        conn.execute(
            "DELETE FROM memory_fts WHERE item_id = ? AND item_type = ?",
            (item_id, item_type),
        )
        conn.execute(
            "INSERT INTO memory_fts (item_id, item_type, title, content, circle, sensitivity) VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, item_type, title, content, circle, sensitivity),
        )

        # Update sqlite-vec (never index 'secret' items into shared vector table if embedding is None)
        if embedding is None:
            # Drop any stale vector (e.g. sensitivity raised, or privacy policy now excludes it).
            self._delete_vector(conn, item_id)
            return
        if self.expected_embedding is not None:
            self.check_embedding_identity(conn, self.expected_embedding)
        if len(embedding) != self.vec_dim(conn):
            raise EmbeddingMismatchError(
                f"Vector has {len(embedding)} dims but memory_vec stores {self.vec_dim(conn)}. "
                "Run `alfredo reindex`."
            )

        row = conn.execute(
            "SELECT rowid FROM vec_items WHERE item_id = ?", (item_id,)
        ).fetchone()
        if row is not None:
            rowid = int(row["rowid"])
            conn.execute("DELETE FROM memory_vec WHERE rowid = ?", (rowid,))
        else:
            cur = conn.execute(
                "INSERT INTO vec_items (item_type, item_id) VALUES (?, ?)",
                (item_type, item_id),
            )
            rowid = int(cur.lastrowid)

        conn.execute(
            "INSERT INTO memory_vec (rowid, embedding) VALUES (?, ?)",
            (rowid, serialize_f32(embedding)),
        )

    def _delete_vector(self, conn: sqlcipher3.Connection, item_id: str) -> None:
        row = conn.execute("SELECT rowid FROM vec_items WHERE item_id = ?", (item_id,)).fetchone()
        if row is not None:
            rowid = int(row["rowid"])
            conn.execute("DELETE FROM memory_vec WHERE rowid = ?", (rowid,))
            conn.execute("DELETE FROM vec_items WHERE rowid = ?", (rowid,))

    def delete_search_index(
        self, conn: sqlcipher3.Connection, *, item_type: str, item_id: str
    ) -> None:
        conn.execute(
            "DELETE FROM memory_fts WHERE item_id = ? AND item_type = ?",
            (item_id, item_type),
        )
        row = conn.execute(
            "SELECT rowid FROM vec_items WHERE item_id = ?", (item_id,)
        ).fetchone()
        if row is not None:
            rowid = int(row["rowid"])
            conn.execute("DELETE FROM memory_vec WHERE rowid = ?", (rowid,))
            conn.execute("DELETE FROM vec_items WHERE rowid = ?", (rowid,))

    # ------------------------------------------------------------------
    # Embedding metadata & vector-space guard
    # ------------------------------------------------------------------
    @staticmethod
    def get_meta(conn: sqlcipher3.Connection, prefix: str = "") -> dict[str, str]:
        rows = conn.execute(
            "SELECT key, value FROM alfredo_meta WHERE key LIKE ?", (f"{prefix}%",)
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}

    @staticmethod
    def set_meta(conn: sqlcipher3.Connection, values: dict[str, str]) -> None:
        conn.executemany(
            "INSERT INTO alfredo_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()),
        )

    @staticmethod
    def vec_dim(conn: sqlcipher3.Connection) -> int:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'memory_vec'"
        ).fetchone()
        if row is None:
            return 0
        m = VEC_DIM_RE.search(row["sql"] or "")
        return int(m.group(1)) if m else 0

    @staticmethod
    def vec_count(conn: sqlcipher3.Connection) -> int:
        return int(conn.execute("SELECT COUNT(*) FROM vec_items").fetchone()[0])

    def stored_embedding_meta(self, conn: sqlcipher3.Connection) -> dict[str, str]:
        meta = self.get_meta(conn, "embedding.")
        meta.setdefault("embedding.table_dim", str(self.vec_dim(conn)))
        meta.setdefault("embedding.vectors", str(self.vec_count(conn)))
        return meta

    def recreate_vec_table(self, conn: sqlcipher3.Connection, dim: int) -> None:
        """Drop all vectors and recreate memory_vec at `dim` (used by reindex only)."""
        conn.execute("DROP TABLE IF EXISTS memory_vec")
        conn.execute("DELETE FROM vec_items")
        conn.execute(VEC_TABLE_SQL.format(dim=int(dim)))

    def record_embedding_identity(
        self, conn: sqlcipher3.Connection, identity: EmbeddingIdentity
    ) -> None:
        meta = identity.as_meta()
        meta["embedding.updated_at"] = datetime.now(timezone.utc).isoformat()
        self.set_meta(conn, meta)

    def check_embedding_identity(
        self, conn: sqlcipher3.Connection, identity: EmbeddingIdentity
    ) -> None:
        """Refuse to mix vector spaces. Adopts the identity on first use of an empty/legacy index."""
        stored = self.get_meta(conn, "embedding.")
        table_dim = self.vec_dim(conn)
        stored_fp = stored.get("embedding.fingerprint")

        if stored_fp == identity.fingerprint and table_dim == identity.dim:
            return

        count = self.vec_count(conn)
        if count == 0:
            # Empty index: nothing can be mixed, adopt the configured identity.
            if table_dim != identity.dim:
                self.recreate_vec_table(conn, identity.dim)
            self.record_embedding_identity(conn, identity)
            return
        if (
            stored_fp is None
            and identity.provider in LEGACY_PROVIDERS
            and identity.prompt_preset == "none"
            and table_dim == identity.dim
        ):
            # Pre-metadata database built by the historical LM Studio 512d pipeline.
            self.record_embedding_identity(conn, identity)
            return

        stored_label = (
            f"{stored.get('embedding.provider', '?')}:{stored.get('embedding.model', '?')} "
            f"({stored.get('embedding.dim', table_dim)}d, prompts={stored.get('embedding.prompt_preset', '?')})"
            if stored_fp
            else f"unknown legacy model ({table_dim}d)"
        )
        raise EmbeddingMismatchError(
            f"Embedding model changed: the database index was built with {stored_label} "
            f"but the configuration now uses {identity.label()}. Vectors from different models "
            "cannot be mixed, so vector writes and semantic search are disabled. "
            "Run `alfredo reindex` to rebuild the index with the new model, or revert with "
            "`alfredo embeddings set` / ALFREDO_EMBEDDING_* variables."
        )
