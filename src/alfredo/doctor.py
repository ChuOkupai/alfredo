"""`alfredo doctor`: read-only health checks with a fix command for each problem.

The checks never create a database, a key or a config file: a missing piece is reported
with the command that creates it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tomllib
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from alfredo.config import AlfredoConfig

OK, WARN, FAIL = "OK", "WARN", "FAIL"
LANG_RE = re.compile(r"^[a-z]{2}$")
REQUIRED_TABLES = ("entities", "episodes", "facts", "relations", "audit_log", "alfredo_meta", "memory_fts")


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class DoctorContext:
    config: AlfredoConfig
    home: Path
    which: Callable[[str], str | None]
    environ: Mapping[str, str]
    key: str | None = None
    key_error: str | None = None
    db_ok: bool = False


def _python_check(ctx: DoctorContext) -> list[Check]:
    v = sys.version_info
    out = []
    if (3, 11) <= (v.major, v.minor) <= (3, 13):
        out.append(Check("python", OK, f"Python {v.major}.{v.minor}.{v.micro}"))
    else:
        out.append(
            Check("python", FAIL, f"Python {v.major}.{v.minor} is not supported (3.11 to 3.13)",
                  "uv python install 3.12 && uv sync")
        )
    uv = ctx.which("uv")
    if uv:
        out.append(Check("uv", OK, uv))
    else:
        out.append(Check("uv", WARN, "uv not found on PATH (agents start Alfredo with uv)",
                         "Install uv: https://docs.astral.sh/uv/"))
    return out


def _sqlite_check(ctx: DoctorContext) -> list[Check]:
    try:
        import sqlcipher3
        import sqlite_vec
    except ImportError as exc:
        return [Check("sqlcipher", FAIL, f"import failed: {exc}", "uv sync")]
    try:
        conn = sqlcipher3.connect(":memory:")
        try:
            conn.execute("PRAGMA key = 'doctor-probe'")
            row = conn.execute("PRAGMA cipher_version").fetchone()
            cipher = row[0] if row else None
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            vec = conn.execute("SELECT vec_version()").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - any failure here is a broken install
        return [Check("sqlcipher", FAIL, f"SQLCipher/FTS5/sqlite-vec unusable: {exc}",
                      "uv sync --reinstall-package sqlcipher3 --reinstall-package sqlite-vec")]
    if not cipher:
        return [Check("sqlcipher", FAIL, "SQLite build without SQLCipher encryption", "uv sync")]
    return [Check("sqlcipher", OK, f"SQLCipher {cipher}, FTS5, sqlite-vec {vec}")]


def _key_check(ctx: DoctorContext) -> list[Check]:
    from alfredo import security

    source = security.get_db_key_source()
    try:
        ctx.key = security.read_db_key()
    except security.KeyStoreUnavailableError as exc:
        ctx.key_error = str(exc)
        fix = (
            f"chmod 600 {ctx.environ.get(security.KEY_FILE_ENV)}"
            if source == "file" and "chmod" in str(exc)
            else "alfredo key import, or set ALFREDO_KEY_FILE to a 0600 key file"
        )
        return [Check("master key", FAIL, str(exc), fix)]
    if ctx.key is None:
        if ctx.config.db_path.exists():
            return [Check("master key", FAIL, "the keyring has no Alfredo master key but a database exists",
                          "alfredo key import (from your key backup)")]
        return [Check("master key", WARN, "no key yet (created on first start)", "alfredo init")]
    if source == "env":
        return [Check("master key", WARN, "read from ALFREDO_DB_KEY (anyone reading this environment holds it)",
                      "store it in the keyring: alfredo key import, then unset ALFREDO_DB_KEY")]
    if source == "file":
        return [Check("master key", OK, f"key file {ctx.environ.get(security.KEY_FILE_ENV)}")]
    try:
        import keyring

        backend = type(keyring.get_keyring()).__name__
    except Exception:  # noqa: BLE001 - only used for display
        backend = "keyring"
    return [Check("master key", OK, f"OS credential store ({backend})")]


def _db_checks(ctx: DoctorContext) -> list[Check]:
    from alfredo.db import AlfredoDB

    path = ctx.config.db_path
    if not path.exists():
        return [Check("database", WARN, f"{path} does not exist yet", "alfredo init")]
    if not ctx.key:
        return [Check("database", FAIL, "cannot open: no master key", "alfredo key import")]
    db = AlfredoDB(path, ctx.key)
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        return [Check("database", FAIL, f"cannot open {path}: wrong key or not an Alfredo database ({exc})",
                      "alfredo key import (the key matching this database)")]
    out: list[Check] = []
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
        missing = [t for t in REQUIRED_TABLES if t not in tables]
        ctx.db_ok = True
        out.append(Check("database", OK, f"{path} opens ({db.detect_key_mode()} key)"))
        if missing:
            out.append(Check("schema", FAIL, f"missing tables: {', '.join(missing)}",
                             "alfredo status (re-runs the schema migrations)"))
        else:
            out.append(_schema_version_check(ctx, conn))
        out.extend(_embedding_checks(ctx, db, conn))
        out.extend(_circle_usage_check(ctx, conn))
    finally:
        conn.close()
    res = db.verify_audit_chain()
    if res["ok"]:
        out.append(Check("audit chain", OK, f"{res['checked']} rows, head {str(res['head'])[:16]}..."))
    else:
        out.append(Check("audit chain", FAIL, f"broken at row {res['bad_id']}: {res['reason']}",
                         "alfredo audit verify (investigate; restore a backup if tampered)"))
    return out


def _schema_version_check(ctx: DoctorContext, conn) -> Check:
    """Compare PRAGMA user_version with the migrations this code knows (db.SCHEMA_VERSION)."""
    from alfredo.db import MIGRATIONS, SCHEMA_VERSION

    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        return Check("schema", FAIL,
                     f"database schema v{version} is newer than this Alfredo (v{SCHEMA_VERSION})",
                     "upgrade Alfredo (git pull && uv sync), or restore a backup made by this version")
    if version < SCHEMA_VERSION:
        pending = [f"v{v} {desc}" for v, desc, _ in MIGRATIONS if v > version]
        return Check("schema", WARN,
                     f"schema v{version}, {len(pending)} pending migration(s): {'; '.join(pending)}",
                     "alfredo status (applies them; a pre-migration backup is made automatically "
                     f"in {ctx.config.backup_dir})")
    return Check("schema", OK, f"v{version} (up to date)")


def _embedding_checks(ctx: DoctorContext, db, conn) -> list[Check]:
    from alfredo import embedding_providers as ep
    from alfredo.embeddings import EmbeddingEngine

    try:
        settings = ep.resolve_settings(ctx.config)
    except ep.EmbeddingUnavailableError as exc:
        return [Check("embeddings", FAIL, str(exc), "alfredo embeddings set --provider lmstudio")]
    if settings.provider == "none":
        return [Check("embeddings", OK, "disabled (FTS-only search)")]
    try:
        ident = EmbeddingEngine(ctx.config, settings).identity()
    except ep.EmbeddingUnavailableError as exc:
        fix = "lms server start && lms load <model>" if settings.provider == "lmstudio" else "alfredo embeddings test"
        return [Check("embeddings", FAIL, f"{settings.provider}: {exc}", fix)]
    out = [Check("embeddings", OK, ident.label())]
    stored = db.stored_embedding_meta(conn)
    vectors = int(stored.get("embedding.vectors", "0") or 0)
    table_dim = int(stored.get("embedding.table_dim", "0") or 0)
    fp = stored.get("embedding.fingerprint")
    if fp == ident.fingerprint and table_dim == ident.dim:
        out.append(Check("embedding index", OK, f"{vectors} vectors match {ident.label()}"))
    elif vectors == 0:
        out.append(Check("embedding index", OK, "empty (adopts the configured model on first write)"))
    elif fp is None and table_dim == ident.dim:
        out.append(Check("embedding index", WARN, "legacy index without identity metadata", "alfredo reindex"))
    else:
        out.append(Check("embedding index", FAIL, "indexed with a different model or dimension", "alfredo reindex"))
    return out


def _legacy_circle_names(data: dict) -> list[str]:
    """Where a raw config.toml still uses an old circle name (e.g. `perso`)."""
    from alfredo.config import CIRCLE_ALIASES

    def legacy(values) -> bool:
        items = values if isinstance(values, list) else [values]
        return any(isinstance(v, str) and v.strip().lower() in CIRCLE_ALIASES for v in items)

    where = [key for key in ("circles", "default_circle", "remote_circles") if legacy(data.get(key, []))]
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        where += [
            f"profiles.{name}.circles" for name, table in profiles.items()
            if isinstance(table, dict) and legacy(table.get("circles", []))
        ]
    return where


def _settings_check(ctx: DoctorContext) -> list[Check]:
    from alfredo.config import CIRCLE_ALIASES, CIRCLE_NAME_RE
    from alfredo.user_settings import load_user_settings, settings_path

    path = settings_path(ctx.config)
    if not path.is_file():
        return [Check("config.toml", WARN, f"{path} not found (neutral defaults are used)", "alfredo init")]
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        with warnings.catch_warnings():
            # Legacy circle names are reported below as a WARN with a fix.
            warnings.simplefilter("ignore")
            settings = load_user_settings(ctx.config)
        profiles = settings.access_profiles()
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        return [Check("config.toml", FAIL, f"invalid: {exc}", f"fix or delete {path}, then alfredo init")]
    out: list[Check] = []
    problems = [
        f"{k}={v!r}" for k, v in (("conversation_lang", settings.conversation_lang), ("storage_lang", settings.storage_lang))
        if not LANG_RE.match(v)
    ]
    bad_circles = [c for c in settings.circles if not CIRCLE_NAME_RE.match(c)]
    if problems or bad_circles:
        detail = "; ".join(
            ([f"not ISO 639-1: {', '.join(problems)}"] if problems else [])
            + ([f"invalid circle names: {', '.join(bad_circles)}"] if bad_circles else [])
        )
        out.append(Check("config.toml", FAIL, detail, "alfredo init"))
    else:
        out.append(Check("config.toml", OK, f"{len(settings.circles)} circles (default "
                                             f"{settings.effective_default_circle}), languages "
                                             f"{settings.conversation_lang}/{settings.storage_lang}"))
    legacy = _legacy_circle_names(raw)
    if legacy:
        renames = ", ".join(f"'{old}' with '{new}'" for old, new in CIRCLE_ALIASES.items())
        out.append(Check("legacy circle names", WARN,
                         f"old circle names in {', '.join(legacy)} (read as the new names for now)",
                         f"in {path}, replace {renames}"))
    empty = sorted(name for name, p in profiles.items() if p.allowed_circles == () and name != "remote")
    if empty:
        out.append(Check("profiles", WARN, f"profiles that see no circle: {', '.join(empty)}",
                         f"list circles for them in [profiles.<name>] in {path}"))
    else:
        out.append(Check("profiles", OK, ", ".join(profiles)))
    if not settings.remote_circles and _remote_token_exists():
        out.append(Check("remote circles", WARN,
                         "a remote (web chat) token exists but remote_circles is empty: web chats see nothing",
                         f'list the circles web chats may see in {path} (e.g. remote_circles = ["pro"])'))
    return out


def _remote_token_exists() -> bool:
    from alfredo import remote

    try:
        return bool(remote.load_token())
    except Exception:  # noqa: BLE001 - an unreadable keyring is reported by the key check
        return False


def _circle_usage_check(ctx: DoctorContext, conn) -> list[Check]:
    from alfredo.user_settings import load_user_settings

    try:
        known = set(load_user_settings(ctx.config).circles)
    except (ValueError, tomllib.TOMLDecodeError):
        return []
    used: set[str] = set()
    for table in ("facts", "episodes", "entities", "relations"):
        used.update(r[0] for r in conn.execute(f"SELECT DISTINCT circle FROM {table}").fetchall())
    orphans = sorted(c for c in used if c and c not in known)
    if orphans:
        return [Check("circles in use", WARN, f"memories use circles missing from config.toml: {', '.join(orphans)}",
                      "add them to `circles` in config.toml")]
    return [Check("circles in use", OK, f"{len(used)} circles used, all declared")]


def _dialog_check(ctx: DoctorContext) -> list[Check]:
    from alfredo.platform_support import current_os

    os_name = current_os()
    if os_name == "macos":
        ok = bool(ctx.which("osascript")) or Path("/usr/bin/osascript").exists()
        return [Check("approval dialogs", OK if ok else FAIL, "osascript" if ok else "osascript not found",
                      "" if ok else "macOS ships osascript; check PATH")]
    if os_name == "windows":
        return [Check("approval dialogs", OK, "Windows MessageBox")]
    tool = ctx.which("zenity") or ctx.which("kdialog")
    display = ctx.environ.get("DISPLAY") or ctx.environ.get("WAYLAND_DISPLAY")
    if tool and display:
        return [Check("approval dialogs", OK, Path(tool).name)]
    reason = "no zenity or kdialog" if not tool else "no graphical session (DISPLAY/WAYLAND_DISPLAY)"
    return [Check("approval dialogs", WARN, f"{reason}: sensitive access will be denied",
                  "install zenity (sudo apt install zenity) or kdialog")]


def _permission_checks(ctx: DoctorContext) -> list[Check]:
    from alfredo.platform_support import current_os

    if current_os() == "windows":
        return [Check("permissions", OK, "inherited user-profile ACLs (Windows)")]
    home = ctx.config.home_dir
    loose: list[str] = []
    for path, wanted in ((home, 0o700), (ctx.config.db_path, 0o600), (home / "config.toml", 0o600),
                         (ctx.config.backup_dir, 0o700)):
        if path.exists() and path.stat().st_mode & 0o077:
            loose.append(f"{path} ({path.stat().st_mode & 0o777:03o}, want {wanted:03o})")
    if loose:
        return [Check("permissions", FAIL, "readable by others: " + "; ".join(loose),
                      f"chmod -R go-rwx {home}")]
    return [Check("permissions", OK, f"{home} private")]


def _client_checks(ctx: DoctorContext) -> list[Check]:
    from alfredo import agent_setup as ag

    found: dict[str, dict] = {}
    codex = ag.codex_config_path(ctx.home)
    if codex.is_file():
        try:
            entry = tomllib.loads(codex.read_text(encoding="utf-8")).get("mcp_servers", {}).get(ag.DEFAULT_SERVER_NAME)
        except tomllib.TOMLDecodeError:
            entry = None
        if entry:
            found["codex"] = entry
    json_files = {
        "claude": ctx.home / ".claude.json",
        "claude-desktop": ag.claude_desktop_config_path(ctx.home, environ=ctx.environ),
        "lmstudio": ag.lmstudio_mcp_path(ctx.home),
    }
    for name, path in json_files.items():
        if path is None or not path.is_file():
            continue
        try:
            entry = (json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}).get(ag.DEFAULT_SERVER_NAME)
        except (json.JSONDecodeError, OSError, AttributeError):
            entry = None
        if isinstance(entry, dict):
            found[name] = entry
    if not found:
        return [Check("clients", WARN, "Alfredo is not registered in any client (codex, claude, claude-desktop, lmstudio)",
                      "alfredo setup-agent --agent <client>")]
    out: list[Check] = []
    for name, entry in found.items():
        command = str(entry.get("command", ""))
        args = [str(a) for a in entry.get("args", [])]
        problems = []
        cmd_path = Path(command)
        if not command or (cmd_path.is_absolute() and not cmd_path.exists()) or (
            not cmd_path.is_absolute() and not ctx.which(command)
        ):
            problems.append(f"command not found: {command or '(empty)'}")
        if "--directory" in args:
            idx = args.index("--directory")
            if idx + 1 < len(args) and not Path(args[idx + 1]).is_dir():
                problems.append(f"checkout missing: {args[idx + 1]}")
        if problems:
            out.append(Check(f"client {name}", FAIL, "; ".join(problems), f"alfredo setup-agent --agent {name}"))
        else:
            out.append(Check(f"client {name}", OK, f"{command} {' '.join(args[-4:])}"))
    return out


def run_checks(
    config: AlfredoConfig | None = None,
    *,
    home: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Check]:
    ctx = DoctorContext(
        config=config or AlfredoConfig(),
        home=home or Path.home(),
        which=which or shutil.which,
        environ=os.environ if environ is None else environ,
    )
    checks: list[Check] = []
    for step in (_python_check, _sqlite_check, _key_check, _settings_check, _db_checks,
                 _dialog_check, _permission_checks, _client_checks):
        try:
            checks.extend(step(ctx))
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
            checks.append(Check(step.__name__.strip("_").replace("_check", ""), FAIL, f"check crashed: {exc}",
                                "alfredo --debug doctor"))
    return checks
