"""Create and seed an isolated demo home from the fictitious dataset in `data.toml`."""

from __future__ import annotations

import json
import os
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Callable

from alfredo import embedding_providers as ep
from alfredo.config import AlfredoConfig
from alfredo.platform_support import restrict_permissions
from alfredo.service import MemoryService
from alfredo.user_settings import UserSettings, write_user_settings

DEMO_DIRNAME = ".alfredo-demo"
MARKER_FILENAME = "demo.json"
KEY_FILENAME = "demo.key"
DB_FILES = ("alfredo.db", "alfredo.db-wal", "alfredo.db-shm", "alfredo.db-journal")
SEED_AGENT = "alfredo-demo-seed"
# The seed writes through the Studio profile: full scope, no HITL dialog for demo data.
SEED_PROFILE = "ui"

HASH_WARNING = (
    "Embeddings: 'hash' provider. Hash vectors are deterministic token hashes for demos and "
    "tests only: they are NOT semantic, so ranking relies mostly on keywords. Run "
    "`alfredo demo init --force` with a reachable embedding provider for real semantic search."
)


def default_demo_home() -> Path:
    return Path.home() / DEMO_DIRNAME


# Evaluated at import time for display purposes; code paths call default_demo_home().
DEFAULT_DEMO_HOME = default_demo_home()


class DemoError(RuntimeError):
    """Raised when the demo home cannot be created or used safely."""


@dataclass
class DemoInfo:
    home: Path
    status: str  # created | exists
    embedding: str
    counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------
# Paths & safety
# ----------------------------------------------------------------------
def _real_homes() -> list[Path]:
    homes = [Path.home() / ".alfredo"]
    env_home = os.environ.get("ALFREDO_HOME")
    if env_home:
        homes.append(Path(env_home))
    return [h.expanduser().resolve() for h in homes]


def resolve_demo_home(home: Path | str | None = None) -> Path:
    """Resolve the demo home and refuse any path that could be the real Alfredo home."""
    target = Path(home).expanduser().resolve() if home else default_demo_home().resolve()
    for real in _real_homes():
        if target == real:
            raise DemoError(
                f"Refusing to use {target} for the demo: it is the real Alfredo home. "
                "Pick another path with --home (default: ~/.alfredo-demo)."
            )
    if target == Path.home().resolve():
        raise DemoError("Refusing to use your home directory itself as the demo home.")
    return target


def _is_demo_home(home: Path) -> bool:
    return (home / MARKER_FILENAME).is_file()


def _guard_foreign_db(home: Path) -> None:
    """Never adopt (or wipe) a database that was not created by `alfredo demo init`."""
    if (home / "alfredo.db").exists() and not _is_demo_home(home):
        raise DemoError(
            f"{home} already holds an Alfredo database that was not created by the demo. "
            "Refusing to touch it. Choose an empty folder with --home."
        )


def _read_marker(home: Path) -> dict:
    try:
        return json.loads((home / MARKER_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _demo_key(home: Path) -> str:
    """Demo-only SQLCipher key kept in a file inside the demo home (never the OS keyring)."""
    path = home / KEY_FILENAME
    if path.is_file():
        key = path.read_text(encoding="utf-8").strip()
        if key:
            return key
    key = secrets.token_hex(32)
    path.write_text(key + "\n", encoding="utf-8")
    restrict_permissions(path)
    return key


def demo_config(home: Path) -> AlfredoConfig:
    """Config for the demo home. The embedding backend comes from the demo embeddings.json."""
    provider = "lmstudio"
    settings_file = home / ep.SETTINGS_FILENAME
    if settings_file.is_file():
        try:
            provider = json.loads(settings_file.read_text(encoding="utf-8")).get("provider") or provider
        except ValueError:
            pass
    return AlfredoConfig(home_dir=home, embedding_backend=provider)


def open_demo_service(home: Path | str | None = None) -> MemoryService:
    """Open the MemoryService of an initialized demo home with its demo-only key."""
    target = resolve_demo_home(home)
    if not _is_demo_home(target) or not (target / "alfredo.db").exists():
        raise DemoError(f"No demo found in {target}. Run `alfredo demo init` first.")
    return MemoryService(config=demo_config(target), db_key=_demo_key(target))


def activate_demo_env(home: Path) -> None:
    """Point this process at the demo home (used before starting Studio on it).

    Only the current process environment changes. The demo key is passed to Studio directly
    (see `demo_db_key`), so the real keyring entry is never read or written.
    """
    os.environ["ALFREDO_HOME"] = str(home)
    os.environ["ALFREDO_EMBEDDING_BACKEND"] = demo_config(home).embedding_backend


def demo_db_key(home: Path) -> str:
    """Public accessor for the demo-only SQLCipher key of an initialized demo home."""
    return _demo_key(home)


# ----------------------------------------------------------------------
# Dataset
# ----------------------------------------------------------------------
def load_dataset() -> dict:
    raw = resources.files("alfredo.demo").joinpath("data.toml").read_text(encoding="utf-8")
    return tomllib.loads(raw)


def dataset_circles(data: dict) -> list[str]:
    """Every circle the dataset writes to, in first-seen order (audit rows are not validated).

    The demo config.toml declares exactly these, since writes are validated against it.
    """
    out: list[str] = []
    for section in ("entities", "relations"):
        for item in data.get(section, []):
            for c in item.get("circles", []):
                if c not in out:
                    out.append(c)
    for item in data.get("episodes", []):
        c = item.get("circle", "journal")
        if c not in out:
            out.append(c)
    for item in data.get("facts", []):
        if item.get("supersedes"):
            continue
        c = item.get("circle", "personal")
        if c not in out:
            out.append(c)
    return out


def _iso(value: str | None, default_time: str = "09:00:00") -> str | None:
    if not value:
        return None
    text = str(value)
    if "T" not in text:
        text = f"{text}T{default_time}"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _choose_embedding(embedding: str | None) -> tuple[ep.EmbeddingSettings, list[str]]:
    """Pick the demo embedding settings. No silent fallback: an unreachable provider is an error."""
    if embedding == "hash":
        return ep.EmbeddingSettings(provider="hash"), [HASH_WARNING]
    if embedding not in (None, "configured"):
        raise DemoError("--embedding must be 'configured' (default) or 'hash'.")

    settings = ep.resolve_settings(AlfredoConfig())
    if settings.provider == "hash":
        return ep.EmbeddingSettings(provider="hash"), [HASH_WARNING]
    try:
        provider = ep.build_provider(settings)
        ep.probe(provider)
    except ep.EmbeddingUnavailableError as exc:
        raise DemoError(
            f"The configured embedding provider '{settings.provider}' is not reachable: {exc}\n"
            "Start it, or run an offline demo explicitly with `alfredo demo init --embedding hash` "
            "(hash vectors are demo-only and not semantic)."
        ) from exc
    clean = ep.EmbeddingSettings(**settings.to_file_dict())
    notes = []
    if clean.is_remote:
        notes.append(
            f"Embeddings: remote provider {clean.effective_base_url}. Only the fictitious demo "
            "data is sent."
        )
    return clean, notes


def _wipe_demo_db(home: Path) -> None:
    for name in (*DB_FILES, MARKER_FILENAME, ep.SETTINGS_FILENAME):
        path = home / name
        if path.exists():
            path.unlink()


# ----------------------------------------------------------------------
# Seeding (MemoryService API only)
# ----------------------------------------------------------------------
def seed_dataset(
    svc: MemoryService, data: dict, progress: Callable[[str], None] | None = None
) -> dict[str, int]:
    say = progress or (lambda _msg: None)
    common = {"profile_name": SEED_PROFILE, "agent_name": SEED_AGENT}

    def fact_agent(f: dict, index: int) -> str:
        """Simulated agent that wrote a fact (the audit row still names the seed)."""
        if f.get("agent"):
            return f["agent"]
        if f.get("circle") == "journal" or f.get("episode"):
            return "lmstudio"
        if f.get("circle") == "pro":
            return "claude-code" if index % 2 == 0 else "codex"
        return "claude-code"

    say("entities")
    entity_ids: dict[str, str] = {}
    for e in data.get("entities", []):
        circles = list(e["circles"])
        row = svc.upsert_entity(
            name=e["name"],
            entity_type=e["type"],
            summary=e.get("summary", ""),
            circle=circles[0],
            circles=circles,
            sensitivity=e.get("sensitivity", "private"),
            lang="en",
            **common,
        )
        entity_ids[e["key"]] = row["id"]

    say("episodes")
    episode_ids: dict[str, str] = {}
    for ep_data in data.get("episodes", []):
        row = svc.log_episode(
            title=ep_data["title"],
            content=ep_data["content"],
            occurred_at=_iso(ep_data["date"]),
            mood=ep_data.get("mood"),
            energy=ep_data.get("energy"),
            circle=ep_data.get("circle", "journal"),
            sensitivity=ep_data.get("sensitivity", "private"),
            lang="en",
            tags=ep_data.get("tags", []),
            source_agent=ep_data.get("agent", "lmstudio"),
            **common,
        )
        episode_ids[ep_data["key"]] = row["id"]

    say("relations")
    relations = 0
    for r in data.get("relations", []):
        circles = list(r["circles"])
        svc.link_entities(
            from_entity_id=entity_ids[r["from"]],
            to_entity_id=entity_ids[r["to"]],
            relation_type=r["type"],
            context=r.get("context", ""),
            circle=circles[0],
            circles=circles,
            sensitivity=r.get("sensitivity", "private"),
            valid_from=_iso(r.get("valid_from")),
            **common,
        )
        relations += 1

    say("facts")
    current_fact: dict[str, str] = {}  # key -> id of the latest version
    facts = superseded = 0
    for index, f in enumerate(data.get("facts", [])):
        source_episode = episode_ids.get(f["episode"]) if f.get("episode") else None
        if f.get("supersedes"):
            key = f["supersedes"]
            if key not in current_fact:
                raise DemoError(f"data.toml: fact supersedes unknown key '{key}'.")
            row = svc.supersede_fact(
                old_fact_id=current_fact[key],
                new_content=f["content"],
                new_title=f.get("title"),
                valid_from=_iso(f.get("valid_from")),
                source_episode_id=source_episode,
                source_agent=fact_agent(f, index),
                **common,
            )
            current_fact[key] = row["id"]
            superseded += 1
        else:
            row = svc.add_fact(
                title=f.get("title", ""),
                content=f["content"],
                category=f.get("category", "general"),
                circle=f.get("circle", "personal"),
                sensitivity=f.get("sensitivity", "private"),
                lang="en",
                entity_id=entity_ids.get(f["entity"]) if f.get("entity") else None,
                valid_from=_iso(f.get("valid_from") or "2026-08-01"),
                source_episode_id=source_episode,
                is_core=bool(f.get("core", False)),
                source_agent=fact_agent(f, index),
                **common,
            )
            if f.get("key"):
                current_fact[f["key"]] = row["id"]
        facts += 1

    say("audit log")
    audits = 0
    for a in data.get("audit", []):
        svc.record_audit_event(
            agent_name=a["agent"],
            profile_name=a["profile"],
            action=a["action"],
            target_type=a.get("target_type", "query"),
            circle=a.get("circle"),
            sensitivity=a.get("sensitivity"),
            approved_hitl=bool(a.get("approved_hitl", False)),
            hitl=a.get("hitl"),
            summary=a["summary"],
            timestamp=_iso(a["timestamp"]),
        )
        audits += 1

    return {
        "entities": len(entity_ids),
        "relations": relations,
        "episodes": len(episode_ids),
        "facts": facts,
        "superseded": superseded,
        "audit_events": audits,
    }


def init_demo(
    home: Path | str | None = None,
    *,
    embedding: str | None = None,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    data: dict | None = None,
) -> DemoInfo:
    """Create (or recreate with force=True) the demo home and seed it. Idempotent otherwise."""
    target = resolve_demo_home(home)
    _guard_foreign_db(target)

    if _is_demo_home(target) and (target / "alfredo.db").exists() and not force:
        marker = _read_marker(target)
        return DemoInfo(
            home=target,
            status="exists",
            embedding=marker.get("embedding", "unknown"),
            counts=marker.get("counts", {}),
        )

    settings, warnings = _choose_embedding(embedding)
    data = data if data is not None else load_dataset()

    target.mkdir(parents=True, exist_ok=True)
    restrict_permissions(target)
    if force:
        _wipe_demo_db(target)
    key = _demo_key(target)

    persona = data["persona"]
    cfg = AlfredoConfig(home_dir=target, embedding_backend=settings.provider)
    circles = dataset_circles(data)
    write_user_settings(
        UserSettings(
            user_name=persona["user_name"],
            conversation_lang=persona.get("conversation_lang", "en"),
            storage_lang=persona.get("storage_lang", "en"),
            circles=circles,
            default_circle="personal" if "personal" in circles else "",
        ),
        cfg,
    )
    ep.save_settings_file(cfg, settings)

    svc = MemoryService(config=cfg, db_key=key)
    counts = seed_dataset(svc, data, progress=progress)
    embedding_label = svc.embedder.backend

    marker = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "persona": persona["user_name"],
        "embedding": embedding_label,
        "counts": counts,
        "note": "Fictitious demo data created by `alfredo demo init`. Safe to delete.",
    }
    marker_path = target / MARKER_FILENAME
    marker_path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    restrict_permissions(marker_path)
    return DemoInfo(
        home=target, status="created", embedding=embedding_label, counts=counts, warnings=warnings
    )
