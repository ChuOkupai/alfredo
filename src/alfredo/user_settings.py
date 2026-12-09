"""Per-user settings stored in `<ALFREDO_HOME>/config.toml` (name, languages, circles, profiles).

Alfredo ships with no assumption about who its user is. Everything personal lives in this
file, outside the repository. Example:

    user_name = "Alice"
    conversation_lang = "en"
    storage_lang = "en"
    circles = ["pro", "friends", "family", "personal", "contacts", "finance", "health", "journal", "hobbies", "identity"]
    default_circle = "personal"         # optional, defaults to "personal" if listed, else the first circle
    remote_circles = ["pro", "hobbies"] # circles the remote (web chat) profile may see; none if absent
    entity_types = ["person", "project", "org", "place", "activity", "skill", "life_event"]

    [profiles.work]                     # override a built-in profile (work, personal, full, remote)
    circles = ["pro", "contacts"]

    [profiles.coach]                    # or define a new one
    circles = ["health", "hobbies", "journal"]
    max_sensitivity = "private"
    hitl_from = "sensitive"
    write_actions = ["log_episode", "add_fact"]

A circle named `perso` (the old name of `personal`) is read as `personal`, with a warning.
"""

from __future__ import annotations

import json
import tomllib
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from alfredo.config import (
    CIRCLE_ALIASES,
    DEFAULT_CIRCLES,
    ENTITY_TYPES,
    SUGGESTED_RELATION_TYPES,
    TYPE_NAME_RE,
    AccessProfile,
    AlfredoConfig,
    build_profiles,
    canonical_circle,
    canonical_entity_type,
)

CONFIG_FILENAME = "config.toml"
DEFAULT_USER_NAME = "the user"

LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "fr": "French",
    "es": "Spanish",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "nl": "Dutch",
    "ja": "Japanese",
    "zh": "Chinese",
}


def language_name(code: str) -> str:
    """Human-readable language name for an ISO 639-1 code (falls back to the code itself)."""
    return LANGUAGE_NAMES.get(code.lower(), code)


@dataclass
class UserSettings:
    user_name: str = DEFAULT_USER_NAME
    conversation_lang: str = "en"
    storage_lang: str = "en"
    circles: list[str] = field(default_factory=lambda: list(DEFAULT_CIRCLES))
    # Circle used by writes that name none. Empty means the first configured circle.
    default_circle: str = ""
    # Circles visible to the `remote` profile (HTTP transport). Empty means none.
    remote_circles: list[str] = field(default_factory=list)
    entity_types: list[str] = field(default_factory=lambda: list(ENTITY_TYPES))
    # Raw `[profiles.<name>]` tables (validated by `access_profiles`).
    profiles: dict[str, dict] = field(default_factory=dict)

    @property
    def effective_default_circle(self) -> str:
        if self.default_circle:
            return canonical_circle(self.default_circle)
        canon = [canonical_circle(c) for c in self.circles]
        if "personal" in canon or not canon:
            return "personal"
        return canon[0]

    @property
    def journal_circle(self) -> str:
        """Default circle of journal episodes: `journal` if configured, else the default circle."""
        if "journal" in (canonical_circle(c) for c in self.circles):
            return "journal"
        return self.effective_default_circle

    def access_profiles(self) -> dict[str, AccessProfile]:
        """Built-in and configured access profiles (raises ValueError on invalid tables)."""
        return build_profiles(self.circles, self.profiles, self.remote_circles)

    @property
    def is_named(self) -> bool:
        return bool(self.user_name.strip()) and self.user_name != DEFAULT_USER_NAME

    @property
    def possessive(self) -> str:
        """`Alice's` or `the user's`."""
        return f"{self.user_name}'s"

    def as_dict(self) -> dict:
        return {
            "user_name": self.user_name,
            "conversation_lang": self.conversation_lang,
            "conversation_language": language_name(self.conversation_lang),
            "storage_lang": self.storage_lang,
            "storage_language": language_name(self.storage_lang),
            "circles": list(self.circles),
            "default_circle": self.effective_default_circle,
            "journal_circle": self.journal_circle,
            "entity_types": list(self.entity_types),
            "suggested_relation_types": list(SUGGESTED_RELATION_TYPES),
        }

    def to_toml(self) -> str:
        def q(value: str) -> str:
            # JSON string escaping is valid TOML basic-string escaping.
            return json.dumps(value, ensure_ascii=False)

        def qlist(values) -> str:
            return "[" + ", ".join(q(v) for v in values) + "]"

        out = (
            "# Alfredo user settings. Edit freely; read at every start.\n"
            f"user_name = {q(self.user_name)}\n"
            f"conversation_lang = {q(self.conversation_lang)}\n"
            f"storage_lang = {q(self.storage_lang)}\n"
            f"circles = {qlist(self.circles)}\n"
        )
        if self.default_circle:
            out += f"default_circle = {q(self.default_circle)}\n"
        if self.remote_circles:
            out += f"remote_circles = {qlist(self.remote_circles)}\n"
        if list(self.entity_types) != list(ENTITY_TYPES):
            out += f"entity_types = {qlist(self.entity_types)}\n"
        for name, table in self.profiles.items():
            out += f"\n[profiles.{name}]\n"
            for key, value in table.items():
                rendered = qlist(value) if isinstance(value, list) else q(str(value))
                out += f"{key} = {rendered}\n"
        return out


def settings_path(config: AlfredoConfig | None = None) -> Path:
    return (config or AlfredoConfig()).home_dir / CONFIG_FILENAME


_ALIAS_WARNED: set[str] = set()


class LegacyCircleWarning(UserWarning):
    """A config.toml still uses an old circle name (e.g. `perso`)."""


def _warn_alias_once(path: Path, old: str) -> None:
    key = f"{path}:{old}"
    if key in _ALIAS_WARNED:
        return
    _ALIAS_WARNED.add(key)
    warnings.warn(
        f"{path}: circle '{old}' was renamed to '{CIRCLE_ALIASES[old]}'. It is read as "
        f"'{CIRCLE_ALIASES[old]}' for now; update config.toml to silence this warning.",
        LegacyCircleWarning,
        stacklevel=3,
    )


def _string_list(path: Path, data: dict, key: str, default: list[str]) -> list[str]:
    value = data.get(key, default)
    if not isinstance(value, list) or not all(isinstance(c, str) and c for c in value):
        raise ValueError(f"{path}: '{key}' must be a list of non-empty strings")
    return list(value)


def _circle_list(path: Path, values: list[str]) -> list[str]:
    """Map legacy circle names (warning once per file) and drop duplicates."""
    out: list[str] = []
    for c in values:
        low = c.strip().lower()
        if low in CIRCLE_ALIASES:
            _warn_alias_once(path, low)
            c = CIRCLE_ALIASES[low]
        if c not in out:
            out.append(c)
    return out


def load_user_settings(config: AlfredoConfig | None = None) -> UserSettings:
    """Read `config.toml`; missing file or keys fall back to neutral defaults.

    Raises ValueError (naming the file) on malformed values, unknown circles in
    `default_circle`, `remote_circles` or a profile, and unknown sensitivities.
    """
    path = settings_path(config)
    if not path.is_file():
        return UserSettings()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    defaults = UserSettings()
    circles = _circle_list(path, _string_list(path, data, "circles", defaults.circles))
    remote_circles = _circle_list(path, _string_list(path, data, "remote_circles", []))

    default_circle = str(data.get("default_circle") or "").strip().lower()
    if default_circle in CIRCLE_ALIASES:
        _warn_alias_once(path, default_circle)
        default_circle = CIRCLE_ALIASES[default_circle]
    if default_circle and default_circle not in [c.strip().lower() for c in circles]:
        raise ValueError(
            f"{path}: default_circle {default_circle!r} is not in circles ({', '.join(circles)})."
        )

    entity_types: list[str] = []
    for t in _string_list(path, data, "entity_types", defaults.entity_types):
        clean = canonical_entity_type(t)
        if not TYPE_NAME_RE.match(clean):
            raise ValueError(f"{path}: invalid entity type {t!r} in entity_types.")
        if clean not in entity_types:
            entity_types.append(clean)

    raw_profiles = data.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ValueError(f"{path}: 'profiles' must be a set of [profiles.<name>] tables")
    profiles: dict[str, dict] = {}
    for name, table in raw_profiles.items():
        table = dict(table) if isinstance(table, dict) else table
        if isinstance(table, dict) and isinstance(table.get("circles"), list):
            table["circles"] = _circle_list(path, table["circles"])
        profiles[name] = table

    settings = UserSettings(
        user_name=str(data.get("user_name") or defaults.user_name).strip(),
        conversation_lang=str(data.get("conversation_lang") or defaults.conversation_lang).strip(),
        storage_lang=str(data.get("storage_lang") or defaults.storage_lang).strip(),
        circles=circles,
        default_circle=default_circle,
        remote_circles=remote_circles,
        entity_types=entity_types,
        profiles=profiles,
    )
    try:
        settings.access_profiles()
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return settings


def write_user_settings(settings: UserSettings, config: AlfredoConfig | None = None) -> Path:
    path = settings_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings.to_toml(), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path
