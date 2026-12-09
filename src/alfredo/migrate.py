"""Data-driven import of external memory exports into Alfredo.

Supported formats (see docs/import.md for the exact schemas):

- ``claude-memory``: ``{"exported_at": ..., "memories": [{"name", "description", "category", "items": [...]}]}``.
  Each memory becomes an entity and each item a fact linked to it.
- ``perplexity``: ``{"memories": [{"memory_key", "display_key", "display_key_pretty", "display_value", "updated_at"}]}``.
  Each memory becomes a fact; the category (``display_key_pretty``) picks circle and sensitivity.
- ``json``: Alfredo's own generic schema ``{"entities": [...], "facts": [...]}``.
- ``markdown``: headings set the current section, bullet items become facts.

Nothing personal is hardcoded here. Optional per-user mappings (entity names for dossiers,
category routing, noise filters) are read from a TOML file kept outside the repository,
by default ``<ALFREDO_HOME>/import_mapping.toml``.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from alfredo.config import AlfredoConfig, canonical_entity_type
from alfredo.service import MemoryService
from alfredo.user_settings import UserSettings, load_user_settings

FORMATS: tuple[str, ...] = ("claude-memory", "perplexity", "json", "markdown")
MAPPING_FILENAME = "import_mapping.toml"
USER_ENTITY_PLACEHOLDER = "@user"
AGENT_NAME = "importer"

# Generic routing of common memory categories to Alfredo circles. Users can override or
# extend it with `[categories.<Name>]` tables in their mapping file.
DEFAULT_CATEGORY_MAP: dict[str, tuple[str, str]] = {
    "bio": ("identity", "private"),
    "location": ("identity", "private"),
    "language": ("identity", "public"),
    "communication": ("identity", "public"),
    "preferences": ("identity", "private"),
    "work": ("pro", "private"),
    "projects": ("pro", "private"),
    "programming": ("pro", "public"),
    "skills": ("pro", "public"),
    "tools": ("pro", "public"),
    "learning": ("pro", "public"),
    "finance": ("finance", "sensitive"),
    "property": ("finance", "sensitive"),
    "health": ("health", "sensitive"),
    "exercise": ("health", "private"),
    "sports": ("hobbies", "public"),
    "hobbies": ("hobbies", "public"),
    "interests": ("hobbies", "public"),
    "entertainment": ("hobbies", "public"),
    "food": ("personal", "public"),
    "travel": ("personal", "private"),
    "events": ("personal", "private"),
    "people": ("contacts", "private"),
    "shopping": ("personal", "private"),
}

RELATION_BY_TYPE = {
    "project": "works_on",
    "org": "collaborates_with",
    "activity": "practices",
    "skill": "has_skill",
    "place": "related_to",
}


@dataclass
class Route:
    circle: str
    sensitivity: str
    is_core: bool = False


@dataclass
class DossierRule:
    entity: str
    entity_type: str = "activity"
    circle: str = ""  # empty: the configured default circle
    sensitivity: str = "private"
    core: bool = False


@dataclass
class ImportMapping:
    """User-provided import rules. Everything is optional."""

    default_circle: str = ""  # empty: the configured default circle (config.toml)
    default_sensitivity: str = "private"
    default_entity_type: str = "activity"
    lang: str | None = None
    user_entity: str | None = None
    user_entity_summary: str = ""
    categories: dict[str, Route] = field(default_factory=dict)
    dossiers: dict[str, DossierRule] = field(default_factory=dict)
    noise_keys: set[str] = field(default_factory=set)
    noise_patterns: list[re.Pattern[str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "ImportMapping":
        defaults = data.get("defaults", {})
        user = data.get("user", {})
        mapping = cls(
            default_circle=defaults.get("circle", ""),
            default_sensitivity=defaults.get("sensitivity", "private"),
            default_entity_type=defaults.get("entity_type", "activity"),
            lang=defaults.get("lang"),
            user_entity=user.get("entity"),
            user_entity_summary=user.get("summary", ""),
        )
        for name, rule in data.get("categories", {}).items():
            mapping.categories[name.lower()] = Route(
                circle=rule.get("circle", mapping.default_circle),
                sensitivity=rule.get("sensitivity", mapping.default_sensitivity),
                is_core=bool(rule.get("core", False)),
            )
        for key, rule in data.get("dossiers", {}).items():
            # Aliases (organization -> org) are applied here; the type is validated against
            # config.toml `entity_types` when the entity is written.
            entity_type = canonical_entity_type(str(rule.get("entity_type", mapping.default_entity_type)))
            if not entity_type:
                raise ValueError(f"dossiers.{key}: empty entity_type")
            mapping.dossiers[key] = DossierRule(
                entity=rule.get("entity", _titleize(key)),
                entity_type=entity_type,
                circle=rule.get("circle", mapping.default_circle),
                sensitivity=rule.get("sensitivity", mapping.default_sensitivity),
                core=bool(rule.get("core", False)),
            )
        noise = data.get("noise", {})
        mapping.noise_keys = set(noise.get("keys", []))
        mapping.noise_patterns = [re.compile(p, re.I) for p in noise.get("patterns", [])]
        return mapping

    def route(self, category: str) -> Route:
        key = (category or "").lower()
        if key in self.categories:
            return self.categories[key]
        if key in DEFAULT_CATEGORY_MAP:
            circle, sens = DEFAULT_CATEGORY_MAP[key]
            return Route(circle, sens, is_core=key in ("bio", "location"))
        return Route(self.default_circle, self.default_sensitivity)

    def is_noise(self, key: str, text: str) -> bool:
        return key in self.noise_keys or any(p.search(text) for p in self.noise_patterns)


def default_mapping_path(config: AlfredoConfig | None = None) -> Path:
    return (config or AlfredoConfig()).home_dir / MAPPING_FILENAME


def load_mapping(path: Path | None, config: AlfredoConfig | None = None) -> ImportMapping:
    """Load an explicit mapping file, else the default one if it exists, else empty rules."""
    if path is None:
        candidate = default_mapping_path(config)
        if not candidate.is_file():
            return ImportMapping()
        path = candidate
    return ImportMapping.from_dict(tomllib.loads(path.read_text(encoding="utf-8")))


def _titleize(key: str) -> str:
    return key.replace("-", " ").replace("_", " ").strip().title()


class _Importer:
    def __init__(
        self,
        service: MemoryService,
        mapping: ImportMapping,
        settings: UserSettings,
        lang: str | None,
    ) -> None:
        self.svc = service
        self.mapping = mapping
        self.settings = settings
        # Storage language rule: explicit --lang, then mapping default, then config.toml.
        self.lang = lang or mapping.lang or settings.storage_lang
        self.facts = 0
        self.skipped = 0
        self.entities: dict[str, str] = {}
        self._user_id: str | None = None

    # -- entities -------------------------------------------------------------

    @property
    def user_entity_name(self) -> str | None:
        if self.mapping.user_entity:
            return self.mapping.user_entity
        return self.settings.user_name if self.settings.is_named else None

    def user_entity_id(self) -> str | None:
        if self._user_id is None and self.user_entity_name:
            ent = self.entity(
                self.user_entity_name,
                "person",
                summary=self.mapping.user_entity_summary,
                circle="identity",
                sensitivity="private",
            )
            self._user_id = ent
        return self._user_id

    def entity(
        self, name: str, entity_type: str, *, summary: str, circle: str, sensitivity: str,
        circles: list[str] | None = None,
    ) -> str:
        if name == USER_ENTITY_PLACEHOLDER:
            name = self.user_entity_name or "User"
        ent = self.svc.upsert_entity(
            name=name,
            entity_type=entity_type,
            summary=summary,
            circle=circle,
            circles=circles,
            sensitivity=sensitivity,
            lang=self.lang,
            profile_name="ui",
            agent_name=AGENT_NAME,
        )
        self.entities[name] = ent["id"]
        return ent["id"]

    def link_to_user(self, entity_id: str, entity_type: str, *, context: str, circle: str,
                     sensitivity: str, valid_from: str | None) -> None:
        user_id = self.user_entity_id()
        if not user_id or user_id == entity_id:
            return
        self.svc.link_entities(
            from_entity_id=user_id,
            to_entity_id=entity_id,
            relation_type=RELATION_BY_TYPE.get(entity_type, "related_to"),
            context=context,
            circle=circle,
            sensitivity=sensitivity,
            valid_from=valid_from,
            profile_name="ui",
            agent_name=AGENT_NAME,
        )

    def fact(self, *, title: str, content: str, category: str, circle: str, sensitivity: str,
             entity_id: str | None, valid_from: str | None, is_core: bool,
             lang: str | None = None) -> None:
        self.svc.add_fact(
            title=title,
            content=content,
            category=category,
            circle=circle,
            sensitivity=sensitivity,
            lang=lang or self.lang,
            entity_id=entity_id,
            valid_from=valid_from,
            is_core=is_core,
            profile_name="ui",
            agent_name=AGENT_NAME,
        )
        self.facts += 1

    # -- formats --------------------------------------------------------------

    def claude_memory(self, data: dict) -> None:
        exported_at = data.get("exported_at")
        for mem in data.get("memories", []):
            key = mem.get("name", "general")
            rule = self.mapping.dossiers.get(key) or DossierRule(
                entity=_titleize(key),
                entity_type=self.mapping.default_entity_type,
                circle=self.mapping.default_circle,
                sensitivity=self.mapping.default_sensitivity,
            )
            description = mem.get("description", "")
            if rule.entity == USER_ENTITY_PLACEHOLDER and self.user_entity_id():
                ent_id = self.user_entity_id()
                ent_name = self.user_entity_name or "User"
            else:
                ent_name = rule.entity
                ent_id = self.entity(ent_name, rule.entity_type, summary=description,
                                     circle=rule.circle, sensitivity=rule.sensitivity)
                self.link_to_user(ent_id, rule.entity_type, context=description,
                                  circle=rule.circle, sensitivity=rule.sensitivity,
                                  valid_from=exported_at)
            for item in mem.get("items", []):
                clean = str(item).strip()
                if not clean:
                    continue
                if self.mapping.is_noise(key, clean):
                    self.skipped += 1
                    continue
                self.fact(title=ent_name, content=clean, category=mem.get("category", "general"),
                          circle=rule.circle, sensitivity=rule.sensitivity, entity_id=ent_id,
                          valid_from=exported_at, is_core=rule.core)

    def perplexity(self, data: dict) -> None:
        for mem in data.get("memories", []):
            key = mem.get("memory_key", "")
            value = (mem.get("display_value") or "").strip()
            if not value:
                continue
            if self.mapping.is_noise(key, value):
                self.skipped += 1
                continue
            category = mem.get("display_key_pretty") or "Interests"
            route = self.mapping.route(category)
            title = _titleize((mem.get("display_key") or key).split(".")[-1])
            self.fact(title=title, content=value, category=category.lower(), circle=route.circle,
                      sensitivity=route.sensitivity,
                      entity_id=self.user_entity_id() if route.circle == "identity" else None,
                      valid_from=mem.get("updated_at"), is_core=route.is_core)

    def generic_json(self, data: dict) -> None:
        for ent in data.get("entities", []):
            circles = ent.get("circles") or [ent.get("circle", self.mapping.default_circle)]
            entity_type = ent.get("entity_type", self.mapping.default_entity_type)
            ent_id = self.entity(ent["name"], entity_type, summary=ent.get("summary", ""),
                                 circle=circles[0], circles=circles,
                                 sensitivity=ent.get("sensitivity", self.mapping.default_sensitivity))
            if ent.get("link_to_user"):
                self.link_to_user(ent_id, entity_type, context=ent.get("summary", ""),
                                  circle=circles[0],
                                  sensitivity=ent.get("sensitivity", self.mapping.default_sensitivity),
                                  valid_from=ent.get("valid_from"))
        for fact in data.get("facts", []):
            content = (fact.get("content") or "").strip()
            if not content:
                continue
            if self.mapping.is_noise(fact.get("key", ""), content):
                self.skipped += 1
                continue
            route = self.mapping.route(fact.get("category", ""))
            entity_name = fact.get("entity")
            entity_id = None
            if entity_name == USER_ENTITY_PLACEHOLDER:
                entity_id = self.user_entity_id()
            elif entity_name:
                entity_id = self.entities.get(entity_name) or self.entity(
                    entity_name, self.mapping.default_entity_type, summary="",
                    circle=fact.get("circle", route.circle),
                    sensitivity=fact.get("sensitivity", route.sensitivity))
            self.fact(title=fact.get("title", ""), content=content,
                      category=fact.get("category", "general"),
                      circle=fact.get("circle", route.circle),
                      sensitivity=fact.get("sensitivity", route.sensitivity),
                      entity_id=entity_id, valid_from=fact.get("valid_from"),
                      is_core=bool(fact.get("is_core", route.is_core)), lang=fact.get("lang"))

    def markdown(self, text: str) -> None:
        section = "General"
        bullet = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
        for line in text.splitlines():
            heading = re.match(r"^\s*#{1,6}\s+(.*\S)\s*$", line)
            if heading:
                section = heading.group(1)
                continue
            item = bullet.match(line)
            if not item:
                continue
            content = item.group(1)
            if self.mapping.is_noise(section, content):
                self.skipped += 1
                continue
            route = self.mapping.route(section)
            self.fact(title=section, content=content, category=section.lower(), circle=route.circle,
                      sensitivity=route.sensitivity, entity_id=None, valid_from=None,
                      is_core=route.is_core)


def import_file(
    service: MemoryService,
    path: Path,
    *,
    fmt: str,
    mapping: ImportMapping | None = None,
    settings: UserSettings | None = None,
    lang: str | None = None,
) -> dict:
    """Import one export file. Facts are tagged with the storage language unless overridden."""
    if fmt not in FORMATS:
        raise ValueError(f"Unknown format '{fmt}'. Choose from: {', '.join(FORMATS)}")
    settings = settings or load_user_settings(service.config)
    mapping = mapping or ImportMapping()
    imp = _Importer(service, mapping, settings, lang)
    text = path.read_text(encoding="utf-8")
    if fmt == "markdown":
        imp.markdown(text)
    else:
        data = json.loads(text)
        {"claude-memory": imp.claude_memory, "perplexity": imp.perplexity,
         "json": imp.generic_json}[fmt](data)
    return {
        "format": fmt,
        "imported_facts": imp.facts,
        "skipped_noise": imp.skipped,
        "entities_touched": len(imp.entities),
        "lang": imp.lang,
    }
