"""Configuration, paths, ontology, sensitivity levels, and MCP access profiles."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Sequence

from alfredo.platform_support import default_cloud_backup_dir, restrict_permissions

SENSITIVITY_ORDER: dict[str, int] = {
    "public": 0,
    "private": 1,
    "sensitive": 2,
    "secret": 3,
}

DEFAULT_CIRCLES: tuple[str, ...] = (
    "pro",
    "friends",
    "family",
    "personal",
    "contacts",
    "finance",
    "health",
    "journal",
    "hobbies",
    "identity",
)

ENTITY_TYPES: tuple[str, ...] = (
    "person",
    "project",
    "org",
    "place",
    "activity",
    "skill",
    "life_event",
)

# Older circle names still accepted on input and mapped to their current name.
# `perso` was the default personal circle before it was renamed to `personal`.
CIRCLE_ALIASES: dict[str, str] = {"perso": "personal"}

# Common synonyms mapped to the canonical entity type (applied before validation).
ENTITY_TYPE_ALIASES: dict[str, str] = {
    "organization": "org",
    "organisation": "org",
    "company": "org",
    "business": "org",
    "institution": "org",
    "team": "org",
    "human": "person",
    "people": "person",
    "individual": "person",
    "contact": "person",
    "location": "place",
    "city": "place",
    "country": "place",
    "venue": "place",
    "hobby": "activity",
    "sport": "activity",
    "event": "life_event",
    "milestone": "life_event",
    "lifeevent": "life_event",
}

# Suggested (not enforced) relation types, in lowercase snake_case.
SUGGESTED_RELATION_TYPES: tuple[str, ...] = (
    "knows",
    "friend_of",
    "family_of",
    "partner_of",
    "parent_of",
    "child_of",
    "sibling_of",
    "colleague_of",
    "manager_of",
    "mentor_of",
    "works_at",
    "works_on",
    "member_of",
    "collaborates_with",
    "practices",
    "has_skill",
    "lives_in",
    "located_in",
    "part_of",
    "related_to",
)

# Fallback vector size when the provider does not report one (EmbeddingGemma truncated to
# 512, the historical default). The real dimension of an index comes from the embedding
# settings and is stored in its identity (see embedding_providers.py).
DEFAULT_EMBEDDING_DIM = 512
EMBEDDING_DIM = DEFAULT_EMBEDDING_DIM  # backward-compatible alias

CIRCLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TYPE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def canonical_circle(name: str) -> str:
    """Lowercase a circle name and map legacy aliases (e.g. `perso`) to the current name."""
    clean = (name or "").strip().lower()
    return CIRCLE_ALIASES.get(clean, clean)


def _snake(value: str) -> str:
    out = re.sub(r"[^0-9a-z]+", "_", (value or "").strip().lower())
    return re.sub(r"_+", "_", out).strip("_")


def canonical_entity_type(entity_type: str) -> str:
    """Lowercase snake_case form of an entity type, with aliases applied."""
    clean = _snake(entity_type)
    return ENTITY_TYPE_ALIASES.get(clean, clean)


def validate_entity_type(entity_type: str, allowed: Sequence[str] | None = None) -> str:
    """Normalize an entity type (aliases included) and reject values outside `allowed`."""
    valid = tuple(allowed) if allowed is not None else ENTITY_TYPES
    clean = canonical_entity_type(entity_type)
    if clean not in valid:
        raise ValueError(
            f"Unknown entity type {entity_type!r}. Allowed types: {', '.join(valid)} "
            "(add custom types to the `entity_types` list in config.toml)."
        )
    return clean


def normalize_relation_type(relation_type: str) -> str:
    """Relation types are free-form but stored in lowercase snake_case (`Works At` -> `works_at`)."""
    clean = _snake(relation_type)
    if not clean:
        raise ValueError(
            "Relation type must contain at least one letter or digit. Suggested: "
            + ", ".join(SUGGESTED_RELATION_TYPES)
        )
    return clean


def valid_circles(base: Sequence[str] | None = None) -> tuple[str, ...]:
    """Circles accepted on writes.

    `base` is the user's list from `config.toml` (see `user_settings.load_user_settings`, which
    MemoryService passes in); DEFAULT_CIRCLES is only used when no list is given. Circles named
    in ALFREDO_EXTRA_CIRCLES (comma-separated) are added on top, as a temporary override.
    Malformed names are dropped.
    """
    extra = [
        c.strip().lower()
        for c in os.environ.get("ALFREDO_EXTRA_CIRCLES", "").split(",")
        if c.strip()
    ]
    out: list[str] = []
    for c in [*(c.strip().lower() for c in (DEFAULT_CIRCLES if base is None else base)), *extra]:
        if CIRCLE_NAME_RE.match(c) and c not in out:
            out.append(c)
    return tuple(out)


def validate_circle(circle: str, allowed: Sequence[str] | None = None) -> str:
    """Normalize a circle name and reject unknown or malformed values."""
    valid = valid_circles(allowed)
    clean = (circle or "").strip().lower()
    if clean not in valid and CIRCLE_ALIASES.get(clean) in valid:
        # Legacy name (e.g. `perso` from an older agent or config): map it to the current one.
        clean = CIRCLE_ALIASES[clean]
    if not CIRCLE_NAME_RE.match(clean) or clean not in valid:
        raise ValueError(
            f"Unknown circle {circle!r}. Valid circles: {', '.join(valid)} "
            "(add custom circles to the `circles` list in config.toml)."
        )
    return clean


def validate_sensitivity(sensitivity: str) -> str:
    if sensitivity not in SENSITIVITY_ORDER:
        raise ValueError(
            f"Unknown sensitivity {sensitivity!r}. Valid: {', '.join(SENSITIVITY_ORDER)}."
        )
    return sensitivity


@dataclass(frozen=True)
class AccessProfile:
    name: str
    max_sensitivity: str
    allowed_circles: tuple[str, ...] | None  # None means all circles allowed
    allow_write: bool = True
    require_hitl_for: tuple[str, ...] = ("sensitive", "secret")
    # True only for the local Studio UI, operated directly by the human owner.
    trusted_human: bool = False
    # False when nobody sits at the machine (remote transport): anything that would need a
    # human approval dialog is denied immediately instead of blocking on a dialog.
    interactive_hitl: bool = True
    # Write actions this profile may perform (service action names). None means all writes.
    write_actions: tuple[str, ...] | None = None

    @property
    def max_sensitivity_rank(self) -> int:
        return SENSITIVITY_ORDER[self.max_sensitivity]

    def can_access(self, circle: str, sensitivity: str) -> bool:
        rank = SENSITIVITY_ORDER.get(sensitivity, 3)
        if rank > self.max_sensitivity_rank:
            return False
        if self.allowed_circles is not None and circle not in self.allowed_circles:
            return False
        return True

    def can_access_all(self, circles: list[str] | tuple[str, ...], sensitivity: str) -> bool:
        """Every circle must be in scope (used for writes)."""
        return bool(circles) and all(self.can_access(c, sensitivity) for c in circles)

    def can_access_any(self, circles: list[str] | tuple[str, ...], sensitivity: str) -> bool:
        """At least one circle must be in scope (used for reads of multi-circle items)."""
        return any(self.can_access(c, sensitivity) for c in circles)

    def visible_circles(self, circles: list[str] | tuple[str, ...]) -> list[str]:
        if self.allowed_circles is None:
            return list(circles)
        return [c for c in circles if c in self.allowed_circles]

    def needs_hitl(self, sensitivity: str) -> bool:
        return sensitivity in self.require_hitl_for

    def sensitivities_without_hitl(self) -> list[str]:
        return [
            s
            for s, rank in SENSITIVITY_ORDER.items()
            if rank <= self.max_sensitivity_rank and not self.needs_hitl(s)
        ]

    def can_write(self, action: str) -> bool:
        if not self.allow_write:
            return False
        return self.write_actions is None or action in self.write_actions


# Service actions that create or modify memories (used to enforce `write_actions`).
WRITE_ACTIONS: tuple[str, ...] = (
    "upsert_entity",
    "link_entities",
    "log_episode",
    "add_fact",
    "supersede_fact",
    # Studio-only edits: listed so that a restricted `write_actions` profile never gets them.
    "update_entity",
    "merge_entities",
    "edit_fact",
    "delete_entity",
    "delete_relation",
    "delete_fact",
)


# Circles the built-in `work` profile may see (intersected with the configured circles).
WORK_CIRCLES: tuple[str, ...] = ("pro", "identity", "contacts")
# Writes a remote (HTTP, web chat) profile may ever perform.
REMOTE_WRITE_ACTIONS: tuple[str, ...] = ("log_episode", "add_fact")
CONFIGURABLE_PROFILE_KEYS: tuple[str, ...] = ("circles", "max_sensitivity", "hitl_from", "write_actions")


def _hitl_levels(hitl_from: str) -> tuple[str, ...]:
    """Every sensitivity at or above `hitl_from` needs a human approval."""
    rank = SENSITIVITY_ORDER[hitl_from]
    return tuple(s for s, r in SENSITIVITY_ORDER.items() if r >= rank)


def _builtin_profiles(
    circles: Sequence[str], remote_circles: Sequence[str]
) -> dict[str, AccessProfile]:
    configured = [canonical_circle(c) for c in circles]
    return {
        "work": AccessProfile(
            name="work",
            max_sensitivity="private",
            # Empty when none of pro/identity/contacts is configured: MCP startup refuses it.
            allowed_circles=tuple(c for c in WORK_CIRCLES if c in configured),
            allow_write=True,
            require_hitl_for=("sensitive", "secret"),
        ),
        "personal": AccessProfile(
            name="personal",
            max_sensitivity="sensitive",
            allowed_circles=None,
            allow_write=True,
            require_hitl_for=("sensitive", "secret"),
        ),
        "full": AccessProfile(
            name="full",
            max_sensitivity="secret",
            allowed_circles=None,
            allow_write=True,
            require_hitl_for=("sensitive", "secret"),
        ),
        # Opt-in remote access (HTTP transport behind a tunnel, used by web chat apps such as
        # Claude.ai or Le Chat). The chat provider sees every retrieved memory, so the scope
        # stays at 'private' or below, limited to the circles listed in `remote_circles`
        # (none by default), no approval dialog is ever shown (nobody is at the machine),
        # and writes are limited to journal episodes and facts.
        "remote": AccessProfile(
            name="remote",
            max_sensitivity="private",
            allowed_circles=tuple(dict.fromkeys(canonical_circle(c) for c in remote_circles)),
            allow_write=True,
            require_hitl_for=("sensitive", "secret"),
            interactive_hitl=False,
            write_actions=REMOTE_WRITE_ACTIONS,
        ),
        "ui": AccessProfile(
            name="ui",
            max_sensitivity="secret",
            allowed_circles=None,
            allow_write=True,
            require_hitl_for=(),
            trusted_human=True,
        ),
    }


def build_profiles(
    circles: Sequence[str] | None = None,
    overrides: dict | None = None,
    remote_circles: Sequence[str] | None = None,
) -> dict[str, AccessProfile]:
    """Built-in profiles adjusted to the configured circles, plus `[profiles.<name>]` tables.

    A table named like a built-in (work, personal, full, remote) overrides only the keys it
    sets; any other name defines a new profile (defaults: all circles, max 'private', approval
    from 'sensitive', all writes). `ui` is reserved for Alfredo Studio and is not configurable.
    Raises ValueError with a clear message on unknown circles, sensitivities, or write actions.
    """
    configured = list(valid_circles(None if circles is None else [canonical_circle(c) for c in circles]))
    for c in remote_circles or ():
        if canonical_circle(c) not in configured:
            raise ValueError(
                f"remote_circles: unknown circle {c!r}. Valid circles: {', '.join(configured)}."
            )
    profiles = _builtin_profiles(configured, remote_circles or ())
    for name, raw in (overrides or {}).items():
        where = f"[profiles.{name}]"
        if name == "ui":
            raise ValueError(f"{where}: the 'ui' profile is reserved for Alfredo Studio and cannot be configured.")
        if not PROFILE_NAME_RE.match(name):
            raise ValueError(f"{where}: invalid profile name (lowercase letters, digits, '-' or '_').")
        if not isinstance(raw, dict):
            raise ValueError(f"{where}: must be a table.")
        unknown = sorted(set(raw) - set(CONFIGURABLE_PROFILE_KEYS))
        if unknown:
            raise ValueError(
                f"{where}: unknown key(s) {', '.join(unknown)}. Allowed: {', '.join(CONFIGURABLE_PROFILE_KEYS)}."
            )
        base = profiles.get(name)
        if base is None:
            base = AccessProfile(
                name=name,
                max_sensitivity="private",
                allowed_circles=None,
                require_hitl_for=("sensitive", "secret"),
            )

        allowed_circles = base.allowed_circles
        if "circles" in raw:
            if name == "remote":
                raise ValueError(f"{where}: set the remote circles with the top-level `remote_circles` list.")
            value = raw["circles"]
            if value == "all":
                allowed_circles = None
            elif isinstance(value, list) and value and all(isinstance(c, str) for c in value):
                out: list[str] = []
                for c in value:
                    clean = canonical_circle(c)
                    if clean not in configured:
                        raise ValueError(
                            f"{where}: unknown circle {c!r}. Valid circles: {', '.join(configured)}."
                        )
                    if clean not in out:
                        out.append(clean)
                allowed_circles = tuple(out)
            else:
                raise ValueError(f'{where}: circles must be "all" or a non-empty list of circle names.')

        max_sensitivity = base.max_sensitivity
        if "max_sensitivity" in raw:
            max_sensitivity = str(raw["max_sensitivity"])
            if max_sensitivity not in SENSITIVITY_ORDER:
                raise ValueError(
                    f"{where}: unknown max_sensitivity {max_sensitivity!r}. Valid: {', '.join(SENSITIVITY_ORDER)}."
                )
            if name == "remote" and SENSITIVITY_ORDER[max_sensitivity] > SENSITIVITY_ORDER["private"]:
                raise ValueError(f"{where}: max_sensitivity cannot exceed 'private' for remote access.")

        require_hitl_for = base.require_hitl_for
        if "hitl_from" in raw:
            hitl_from = str(raw["hitl_from"])
            if hitl_from not in SENSITIVITY_ORDER:
                raise ValueError(
                    f"{where}: unknown hitl_from {hitl_from!r}. Valid: {', '.join(SENSITIVITY_ORDER)}."
                )
            require_hitl_for = _hitl_levels(hitl_from)

        write_actions = base.write_actions
        if "write_actions" in raw:
            value = raw["write_actions"]
            if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
                raise ValueError(f"{where}: write_actions must be a list of action names.")
            for a in value:
                if a not in WRITE_ACTIONS:
                    raise ValueError(
                        f"{where}: unknown write action {a!r}. Valid: {', '.join(WRITE_ACTIONS)}."
                    )
                if name == "remote" and a not in REMOTE_WRITE_ACTIONS:
                    raise ValueError(
                        f"{where}: remote access may only use {', '.join(REMOTE_WRITE_ACTIONS)}."
                    )
            write_actions = tuple(dict.fromkeys(value))

        profiles[name] = replace(
            base,
            allowed_circles=allowed_circles,
            max_sensitivity=max_sensitivity,
            require_hitl_for=require_hitl_for,
            write_actions=write_actions,
        )
    return profiles


# Built-in profiles for the default circles (no config.toml). MemoryService builds its own
# set from the user's settings; use `MemoryService.get_profile` in application code.
PROFILES: dict[str, AccessProfile] = build_profiles()


@dataclass
class AlfredoConfig:
    home_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("ALFREDO_HOME", Path.home() / ".alfredo"))
    )
    embedding_backend: str = field(
        default_factory=lambda: os.environ.get("ALFREDO_EMBEDDING_BACKEND", "lmstudio")
    )
    lmstudio_url: str = field(
        default_factory=lambda: os.environ.get("ALFREDO_LMSTUDIO_URL", "http://127.0.0.1:1234/v1")
    )
    lmstudio_model: str = field(
        default_factory=lambda: os.environ.get("ALFREDO_LMSTUDIO_MODEL", "")
    )

    @property
    def db_path(self) -> Path:
        return self.home_dir / "alfredo.db"

    @property
    def media_dir(self) -> Path:
        return self.home_dir / "media"

    @property
    def backup_dir(self) -> Path:
        return self.home_dir / "backups"

    @property
    def cloud_backup_dir(self) -> Path | None:
        """Synced folder for off-device encrypted snapshots.

        ALFREDO_BACKUP_DIR overrides the OS default (iCloud Drive on macOS, OneDrive on
        Windows, none on Linux).
        """
        override = os.environ.get("ALFREDO_BACKUP_DIR")
        if override:
            return Path(override).expanduser()
        return default_cloud_backup_dir()

    @property
    def icloud_backup_dir(self) -> Path | None:
        """Backward-compatible alias for cloud_backup_dir."""
        return self.cloud_backup_dir

    def ensure_dirs(self) -> None:
        for directory in (self.home_dir, self.media_dir, self.backup_dir):
            directory.mkdir(parents=True, exist_ok=True)
            restrict_permissions(directory)


def get_profile(name: str, profiles: dict[str, AccessProfile] | None = None) -> AccessProfile:
    table = PROFILES if profiles is None else profiles
    if name not in table:
        valid = ", ".join(table.keys())
        raise ValueError(f"Unknown profile '{name}'. Valid profiles: {valid}")
    return table[name]
