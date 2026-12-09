"""Friendly CLI error reporting: one-line messages with a fix, no traceback.

Tracebacks are shown only with `alfredo --debug ...` or ALFREDO_DEBUG=1.
"""

from __future__ import annotations

import os
import sys
import traceback
from dataclasses import dataclass, field

import typer
import typer.core

from alfredo.embedding_providers import (
    EmbeddingConfigError,
    EmbeddingMismatchError,
    EmbeddingUnavailableError,
)
from alfredo.security import KeyStoreUnavailableError

DEBUG_ENV = "ALFREDO_DEBUG"


@dataclass
class FriendlyError:
    message: str
    hints: list[str] = field(default_factory=list)


def debug_enabled(flag: bool = False) -> bool:
    return flag or os.environ.get(DEBUG_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _is_not_a_database(exc: BaseException) -> bool:
    try:
        import sqlcipher3
    except ImportError:  # pragma: no cover - sqlcipher3 is a hard dependency
        return False
    return isinstance(exc, sqlcipher3.DatabaseError) and "not a database" in str(exc).lower()


def describe(exc: BaseException) -> FriendlyError | None:
    """Map a known exception to a friendly message. None means: not a known user error."""
    from alfredo.db import SchemaTooNewError
    from alfredo.service import NotFoundOrDeniedError, PermissionDeniedError

    if isinstance(exc, SchemaTooNewError):
        return FriendlyError(
            str(exc),
            [
                "Upgrade Alfredo (git pull, then uv sync) and run the command again",
                "Or restore a backup made by this version: alfredo restore <backup>",
            ],
        )

    if isinstance(exc, EmbeddingMismatchError):
        return FriendlyError(
            f"Embedding index mismatch: {exc}",
            ["Rebuild the index with the configured model: alfredo reindex"],
        )
    if isinstance(exc, EmbeddingConfigError):
        return FriendlyError(
            f"Embedding configuration error: {exc}",
            [
                "Show the resolved settings: alfredo embeddings show",
                "Pick a provider and model: alfredo embeddings set --provider lmstudio",
            ],
        )
    if isinstance(exc, EmbeddingUnavailableError):
        return FriendlyError(
            f"Embedding provider unavailable: {exc}",
            [
                "Start LM Studio's server: lms server start",
                "Load an embedding model: lms load <model> (EmbeddingGemma recommended, see `lms ls`)",
                "Or choose another provider: alfredo embeddings set --provider <name>",
                "Then check it: alfredo embeddings test",
            ],
        )
    if isinstance(exc, KeyStoreUnavailableError):
        return FriendlyError(
            str(exc),
            [
                "Restore a saved key into the credential store: alfredo key import",
                "Or point ALFREDO_KEY_FILE at a 0600 file holding the key",
                "Diagnose: alfredo doctor",
            ],
        )
    if _is_not_a_database(exc):
        return FriendlyError(
            "Cannot open the database: wrong key or not an Alfredo database.",
            [
                "Check which key is used (ALFREDO_DB_KEY > ALFREDO_KEY_FILE > keyring): alfredo doctor",
                "Restore the matching key: alfredo key import",
            ],
        )
    if isinstance(exc, PermissionDeniedError):
        return FriendlyError(f"Permission denied: {exc}")
    if isinstance(exc, NotFoundOrDeniedError):
        return FriendlyError(str(exc))
    if isinstance(exc, OSError):
        where = f" ({exc.filename})" if getattr(exc, "filename", None) else ""
        reason = exc.strerror or str(exc)
        return FriendlyError(
            f"File system error{where}: {reason}",
            ["Check that the folder exists and is writable (ALFREDO_HOME, ALFREDO_BACKUP_DIR)"],
        )
    return None


def report(exc: BaseException, *, debug: bool = False) -> int:
    """Print a friendly message (or the traceback in debug mode) and return the exit code."""
    if debug_enabled(debug):
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
        return 1
    info = describe(exc)
    if info is None:
        info = FriendlyError(
            f"Unexpected error: {type(exc).__name__}: {exc}",
            ["Re-run with --debug (or ALFREDO_DEBUG=1) for the full traceback"],
        )
    typer.secho(f"Error: {info.message}", fg="red", err=True)
    for hint in info.hints:
        typer.echo(f"  -> {hint}", err=True)
    return 1


class FriendlyGroup(typer.core.TyperGroup):
    """Typer group that turns known exceptions into one-line messages and exit code 1."""

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (typer.Exit, typer.Abort, typer.TyperException):
            raise
        except KeyboardInterrupt:
            raise typer.Abort() from None
        except Exception as exc:  # noqa: BLE001 - this is the top-level error boundary
            root = ctx.find_root()
            code = report(exc, debug=bool(root.params.get("debug")))
            raise typer.Exit(code) from None
