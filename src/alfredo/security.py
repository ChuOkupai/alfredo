"""Security primitives: OS keyring encryption key management and HITL approvals.

The SQLCipher master key is stored with `keyring`, which maps to the macOS Keychain,
the Windows Credential Manager, or the Secret Service (GNOME Keyring / KWallet) on Linux.
"""

from __future__ import annotations

import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass

import keyring
from keyring.errors import KeyringError

from alfredo.platform_support import ask_user_approval

KEYCHAIN_SERVICE = "alfredo.second-brain"
KEYCHAIN_ACCOUNT = "sqlcipher-master-key"

# In-memory HITL approval cache:
# {(profile_name, agent_name, action, circle, sensitivity): expires_at_monotonic}
# `secret` approvals are never cached: the human is asked every single time.
_HITL_CACHE: dict[tuple[str, str, str, str, str], float] = {}
_HITL_LOCK = threading.Lock()
DEFAULT_HITL_TTL_SECONDS = 300  # 5 minutes
NEVER_CACHED_SENSITIVITIES: frozenset[str] = frozenset({"secret"})

_WARNED: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(f"[alfredo] WARNING: {message}", file=sys.stderr, flush=True)


def is_test_mode() -> bool:
    """True only when the test suite explicitly opted in (see tests/conftest.py)."""
    return os.environ.get("ALFREDO_TEST_MODE") == "1"


class KeyStoreUnavailableError(RuntimeError):
    """Raised when no usable OS credential store is available for the master key."""


KEY_FILE_ENV = "ALFREDO_KEY_FILE"
DB_KEY_ENV = "ALFREDO_DB_KEY"


class KeyFileError(KeyStoreUnavailableError):
    """ALFREDO_KEY_FILE is set but the file is missing, empty or readable by others."""


def read_key_file(path: str | os.PathLike[str]) -> str:
    """Read a master key file. On POSIX the file must not be readable by group or others."""
    from pathlib import Path

    key_path = Path(path).expanduser()
    if not key_path.is_file():
        raise KeyFileError(f"{KEY_FILE_ENV} points to {key_path}, which is not a file.")
    if os.name != "nt":
        mode = key_path.stat().st_mode & 0o777
        if mode & 0o077:
            raise KeyFileError(
                f"{key_path} is readable by other users (mode {mode:03o}). "
                f"Run `chmod 600 {key_path}`."
            )
    key = key_path.read_text(encoding="utf-8").strip()
    if not key:
        raise KeyFileError(f"{key_path} is empty.")
    return key


def get_db_key_source() -> str:
    """Where the master key is read from: env, file or keyring (no key is read or created)."""
    if os.environ.get(DB_KEY_ENV):
        return "env"
    if os.environ.get(KEY_FILE_ENV):
        return "file"
    return "keyring"


def read_db_key() -> str | None:
    """Return the master key without ever creating one (None when the keyring has no entry).

    Precedence: ALFREDO_DB_KEY > ALFREDO_KEY_FILE > OS credential store.
    """
    env_key = os.environ.get(DB_KEY_ENV)
    if env_key:
        if not is_test_mode():
            _warn_once(
                "db_key_env",
                "ALFREDO_DB_KEY is set: the master key is read from the environment instead "
                "of the OS credential store. Anyone able to read this environment can "
                "decrypt the database.",
            )
        return env_key
    key_file = os.environ.get(KEY_FILE_ENV)
    if key_file:
        return read_key_file(key_file)
    try:
        return keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT) or None
    except KeyringError as exc:
        raise _keystore_error(exc) from exc


def store_db_key(key: str) -> None:
    """Save the master key in the OS credential store (used by `alfredo key import`)."""
    try:
        keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, key)
    except KeyringError as exc:
        raise _keystore_error(exc) from exc


def delete_db_key() -> bool:
    """Remove the master key from the OS credential store. Returns False if it was absent."""
    try:
        if keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT) is None:
            return False
        keyring.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
    except KeyringError as exc:
        raise _keystore_error(exc) from exc
    return True


def _keystore_error(exc: Exception) -> KeyStoreUnavailableError:
    return KeyStoreUnavailableError(
        f"No usable OS credential store ({type(exc).__name__}: {exc}). "
        "Alfredo stores its SQLCipher master key in the macOS Keychain, the Windows "
        "Credential Manager, or the Linux Secret Service (gnome-keyring / KWallet). "
        "Start one of these, point ALFREDO_KEY_FILE at a 0600 file holding the key, "
        "or (headless hosts and tests only) set ALFREDO_DB_KEY."
    )


def get_or_create_db_key() -> str:
    """Retrieve the SQLCipher master key, creating it in the OS credential store if needed.

    The key is 64 hex chars, far below the Windows Credential Manager blob limit
    (2560 bytes), and the service name is a plain ASCII string valid on every backend.

    Precedence: `ALFREDO_DB_KEY` > `ALFREDO_KEY_FILE` > OS credential store.

    `ALFREDO_DB_KEY` exists for tests and for headless hosts without a Secret Service.
    Anything that can read this process environment (for example an MCP client config file)
    then holds the master key, so a warning is printed once per process.
    `ALFREDO_KEY_FILE` names a file holding the key (0600 required on POSIX); only the path
    travels through the environment. Neither variable ever creates a key.
    """
    existing = read_db_key()
    if existing:
        return existing
    new_key = secrets.token_hex(32)
    try:
        keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, new_key)
    except KeyringError as exc:
        raise _keystore_error(exc) from exc
    return new_key


@dataclass(frozen=True)
class HitlDecision:
    """Outcome of a HITL request. `source` is one of: auto, cache, dialog."""

    approved: bool
    source: str

    def __bool__(self) -> bool:  # pragma: no cover - convenience only
        return self.approved


def _auto_decision() -> bool | None:
    """Return the forced decision from ALFREDO_HITL_AUTO, honored only in test mode.

    In production an agent able to edit its own MCP server environment could otherwise
    silently disable the human approval dialog.
    """
    mode = os.environ.get("ALFREDO_HITL_AUTO")
    if not mode:
        return None
    if not is_test_mode():
        _warn_once(
            "hitl_auto_ignored",
            f"ALFREDO_HITL_AUTO={mode!r} is ignored outside the test suite "
            "(ALFREDO_TEST_MODE=1). Human approval dialogs stay active.",
        )
        return None
    if mode == "approve":
        return True
    if mode == "deny":
        return False
    return None


def approval_label(ttl_seconds: int, *, cacheable: bool = True) -> str:
    """Approve button text derived from the real cache TTL.

    Cached approvals read "Approve (5 min)" for a 300 s TTL; approvals that are never
    cached (secret data, ttl <= 0) read "Approve once".
    """
    if not cacheable or ttl_seconds <= 0:
        return "Approve once"
    if ttl_seconds % 60 == 0:
        return f"Approve ({ttl_seconds // 60} min)"
    if ttl_seconds < 60:
        return f"Approve ({ttl_seconds} s)"
    return f"Approve ({ttl_seconds // 60} min {ttl_seconds % 60} s)"


def _cache_key(
    profile_name: str, agent_name: str, action: str, circle: str, sensitivity: str
) -> tuple[str, str, str, str, str]:
    return (profile_name, agent_name, action, circle, sensitivity)


def request_hitl_decision(
    *,
    profile_name: str,
    agent_name: str,
    action: str,
    circle: str,
    sensitivity: str,
    reason: str = "",
    ttl_seconds: int = DEFAULT_HITL_TTL_SECONDS,
) -> HitlDecision:
    """Ask the human for explicit approval and report where the decision came from.

    Uses a native OS dialog (osascript on macOS, MessageBox on Windows, zenity/kdialog
    on Linux) so it works cleanly even when the MCP server is attached over stdio
    (where stdin/stdout belong to JSON-RPC). Without a dialog backend, access is denied.

    Approvals are cached per (profile, agent, action, circle, sensitivity) for
    `ttl_seconds`. Approvals for `secret` data are never cached, so a broad approval
    (for example circle "all") can never silently cover secret data later on.
    """
    auto = _auto_decision()
    if auto is not None:
        print(
            f"[alfredo] WARNING: HITL auto-{'approved' if auto else 'denied'} "
            f"(test mode) {action} circle={circle} sensitivity={sensitivity} agent={agent_name}",
            file=sys.stderr,
            flush=True,
        )
        return HitlDecision(approved=auto, source="auto")

    cacheable = sensitivity not in NEVER_CACHED_SENSITIVITIES and ttl_seconds > 0
    key = _cache_key(profile_name, agent_name, action, circle, sensitivity)
    now = time.monotonic()
    if cacheable:
        with _HITL_LOCK:
            if _HITL_CACHE.get(key, 0.0) > now:
                return HitlDecision(approved=True, source="cache")

    prompt_msg = (
        f"Agent: {agent_name} (profile: {profile_name})\n"
        f"Action: {action}\n"
        f"Scope: circle={circle}, sensitivity={sensitivity}"
    )
    if sensitivity in NEVER_CACHED_SENSITIVITIES:
        prompt_msg += "\nThis approval covers this single request only."
    if reason:
        prompt_msg += f"\nReason: {reason}"

    approved = bool(
        ask_user_approval(
            "Alfredo: Sensitive Memory Access",
            prompt_msg,
            approve_label=approval_label(ttl_seconds, cacheable=cacheable),
        )
    )

    if approved and cacheable:
        with _HITL_LOCK:
            _HITL_CACHE[key] = now + ttl_seconds
    return HitlDecision(approved=approved, source="dialog")


def request_hitl_approval(
    *,
    profile_name: str,
    agent_name: str,
    action: str,
    circle: str,
    sensitivity: str,
    reason: str = "",
    ttl_seconds: int = DEFAULT_HITL_TTL_SECONDS,
) -> bool:
    """Boolean wrapper around request_hitl_decision (kept for backward compatibility)."""
    return request_hitl_decision(
        profile_name=profile_name,
        agent_name=agent_name,
        action=action,
        circle=circle,
        sensitivity=sensitivity,
        reason=reason,
        ttl_seconds=ttl_seconds,
    ).approved


def clear_hitl_cache() -> None:
    with _HITL_LOCK:
        _HITL_CACHE.clear()
