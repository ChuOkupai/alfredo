"""FastMCP server exposing Alfredo's encrypted, profile-scoped memory to CLI agents."""

from __future__ import annotations

from typing import Any, Callable

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider

from alfredo.config import (
    SENSITIVITY_ORDER,
    SUGGESTED_RELATION_TYPES,
    WORK_CIRCLES,
    AccessProfile,
    AlfredoConfig,
)
from alfredo.embedding_providers import SEMANTIC_DISABLED_MESSAGE
from alfredo.service import DEFAULT_CORE_MEMORY_ITEMS, MemoryService
from alfredo.user_settings import UserSettings, language_name, load_user_settings

STRUCTURED_QUESTION_TOOLS = (
    "`AskUserQuestion` in Claude Code, `ask_question` in agy, "
    "`request_user_input` in Codex (experimental, availability depends on the mode)"
)

# MCP tool annotations (hints for clients such as Claude Desktop or LM Studio, which use them
# to auto-approve read-only calls and to warn before destructive ones). Every tool works on
# the local encrypted database only, so none of them is open-world.
_READ: dict[str, Any] = {"readOnlyHint": True, "openWorldHint": False}
TOOL_ANNOTATIONS: dict[str, dict[str, Any]] = {
    "memory_get_profile": {"title": "Get user profile", **_READ},
    "memory_get_core": {"title": "Load core memory", **_READ},
    "memory_search": {"title": "Search memories", **_READ},
    "memory_get_entity": {"title": "Get entity context", **_READ},
    "memory_stats": {"title": "Memory statistics", **_READ},
    "memory_log_episode": {
        "title": "Log journal episode",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "memory_add_fact": {
        "title": "Add long-term fact",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "memory_supersede_fact": {
        "title": "Supersede outdated fact",
        "readOnlyHint": False,
        # The old fact is kept as history, but it stops being the current truth.
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "memory_upsert_entity": {
        "title": "Create or update entity",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "memory_link_entities": {
        "title": "Link two entities",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
}


def language_rule(settings: UserSettings) -> str:
    storage = language_name(settings.storage_lang)
    return (
        f"Store facts, episodes, and entities in {storage} by default (lang='{settings.storage_lang}'), "
        "unless a quote, proper noun, idiom, or explicit user instruction requires another language "
        "(then set lang to that ISO 639-1 code)."
    )


def _circles_label(profile: AccessProfile) -> str:
    if profile.allowed_circles is None:
        return "ALL"
    if not profile.allowed_circles:
        return "NONE"
    return ", ".join(profile.allowed_circles)


def build_instructions(profile: AccessProfile, settings: UserSettings) -> str:
    conversation = language_name(settings.conversation_lang)
    return (
        f"Alfredo is {settings.possessive} encrypted local personal second brain. "
        f"User profile: name='{settings.user_name}', conversation language={conversation} "
        f"('{settings.conversation_lang}'), storage language={language_name(settings.storage_lang)} "
        f"('{settings.storage_lang}'). Speak to the user in {conversation}. "
        f"Active access profile: '{profile.name}' (max_sensitivity='{profile.max_sensitivity}', "
        f"allowed_circles={_circles_label(profile)}). "
        f"Memory language rule: {language_rule(settings)} "
        "Never destructively overwrite evolving facts: use memory_supersede_fact to preserve life history."
    )


def listen_prompt(settings: UserSettings, opening_topic: str = "") -> str:
    user = settings.user_name
    conversation = language_name(settings.conversation_lang)
    storage = language_name(settings.storage_lang)
    opening = (
        f"Start with \"{opening_topic}\" (phrased in {conversation})"
        if opening_topic
        else f"Start with a short open question about {settings.possessive} day"
    )
    return (
        "You are Alfredo in **Listening Mode (Journal 2.0)**.\n"
        "1. First call `memory_get_core` and `memory_stats` silently to load recent context and spot under-explored circles.\n"
        f"2. Speak warmly and concisely in {conversation}. {opening}, or a multiple-choice theme picker tailored to {settings.possessive} recent context.\n"
        "3. Vary your follow-ups dynamically (one at a time): alternate open conversational follow-ups with interactive **multiple-choice questionnaires** "
        f"(your agent's structured question tool if available, such as {STRUCTURED_QUESTION_TOOLS}; otherwise clean numbered options) "
        "for mood/energy (1-5), multi-circle tagging (e.g. `pro + friends`), quick preference/value calibrations, and choosing the next thread to explore.\n"
        f"4. When {user} signals they are done (or says 'save'), present a **clean structured summary in {storage}** showing:\n"
        "   - Episode (title, mood, energy, circle, sensitivity)\n"
        "   - Multi-circle Entities & Relations (`circles=['pro', 'friends']`, etc.)\n"
        "   - New long-term facts OR existing facts to supersede (`memory_supersede_fact`)\n"
        f"5. After {settings.possessive} quick OK, persist everything via Alfredo's MCP tools (`memory_log_episode`, `memory_upsert_entity`, `memory_link_entities`, `memory_add_fact`, `memory_supersede_fact`) linking `source_episode_id`.\n"
        f"Memory language rule: {language_rule(settings)}\n"
        f"Valid circles: {', '.join(settings.circles)} (default: {settings.effective_default_circle}). "
        f"Valid entity types: {', '.join(settings.entity_types)}. "
        f"Suggested relation types: {', '.join(SUGGESTED_RELATION_TYPES)}."
    )


def dream_prompt(settings: UserSettings) -> str:
    storage = language_name(settings.storage_lang)
    return (
        "You are running **Alfredo Dream (Memory Consolidation)**.\n"
        "Execute these 4 phases strictly:\n"
        "1. **Orientation**: Call `memory_get_core` and `memory_stats` to inspect current active facts and recent episodes.\n"
        "2. **Signal Gathering**: Search recent episodes and overlapping topics with `memory_search`.\n"
        "3. **Bi-Temporal Consolidation**:\n"
        "   - Distill durable facts from recent episodes (`memory_add_fact` with `source_episode_id`).\n"
        "   - Resolve contradictions non-destructively using `memory_supersede_fact` (set exact `valid_from`).\n"
        "   - Normalize entities and relationships (`memory_upsert_entity`, `memory_link_entities`).\n"
        f"   - Enforce the storage language: {storage} by default (`lang='{settings.storage_lang}'`), keeping only explicit exceptions in another language.\n"
        f"4. **Report**: Present a concise changelog of new facts, superseded facts, and updated entities, in {language_name(settings.conversation_lang)}."
    )


def audit_agent_name(agent_name: str, transport: str, token_id: str | None) -> str:
    """Agent label written to audit_log; remote calls carry the transport and token id."""
    if transport == "stdio":
        return agent_name
    return f"{agent_name} [transport={transport} token={token_id or 'none'}]"


def tool_docs(settings: UserSettings) -> dict[str, str]:
    """Docstrings of the write tools, generated from the user's settings (never hardcoded)."""
    circles = ", ".join(settings.circles)
    default = settings.effective_default_circle
    sensitivities = ", ".join(SENSITIVITY_ORDER)
    types = ", ".join(settings.entity_types)
    relations = ", ".join(SUGGESTED_RELATION_TYPES)
    return {
        "memory_log_episode": (
            "Log a medium-term episodic entry (daily journal, event, reflection, mood 1-5, energy 1-5).\n\n"
            f"circle: one of {circles} (default when empty: {settings.journal_circle}).\n"
            f"Sensitivity: {sensitivities}.\n"
            "Write in the configured storage language (see memory_get_profile) and set lang to its code."
        ),
        "memory_add_fact": (
            "Store a long-term bi-temporal fact. Always link source_episode_id when distilled from an episode.\n\n"
            f"circle: one of {circles} (default when empty: {default}).\n"
            "lang defaults to the configured storage language.\n"
            f"Sensitivity: {sensitivities}."
        ),
        "memory_upsert_entity": (
            "Create or update a graph entity (supports multiple circles, e.g. circles=['pro', 'friends']).\n\n"
            f"entity_type: {types} (common synonyms such as organization or company are mapped).\n"
            f"circle/circles: among {circles} (default when empty: {default})."
        ),
        "memory_link_entities": (
            "Create a typed bi-temporal relation between two entities. Supports multiple circles "
            "(e.g. circles=['pro', 'friends']).\n\n"
            f"relation_type: free text stored in lowercase snake_case; prefer one of {relations}.\n"
            f"circle/circles: among {circles} (default when empty: {default})."
        ),
    }


def create_mcp_server(
    *,
    profile_name: str = "personal",
    agent_name: str = "mcp-agent",
    config: AlfredoConfig | None = None,
    settings: UserSettings | None = None,
    transport: str = "stdio",
    auth: AuthProvider | None = None,
    token_id: str | None = None,
) -> FastMCP:
    config = config or AlfredoConfig()
    settings = settings or load_user_settings(config)
    profiles = settings.access_profiles()
    if profile_name not in profiles:
        raise ValueError(
            f"Unknown profile '{profile_name}'. Valid profiles: "
            f"{', '.join(n for n, p in profiles.items() if not p.trusted_human)}"
        )
    profile = profiles[profile_name]
    if profile.trusted_human:
        raise ValueError(
            f"Profile '{profile.name}' is reserved for Alfredo Studio and cannot be used by MCP agents."
        )
    if profile.name == "work" and profile.allowed_circles == ():
        raise ValueError(
            "Profile 'work' has no circle to show: none of its default circles "
            f"({', '.join(WORK_CIRCLES)}) is in config.toml `circles`. Add a [profiles.work] table "
            'with your work circles, e.g. `circles = ["job"]`, or add one of the default circles.'
        )
    service = MemoryService(config=config, settings=settings)
    audit_agent = audit_agent_name(agent_name, transport, token_id)

    instructions = build_instructions(profile, settings)
    if not profile.interactive_hitl:
        instructions += (
            " Remote access: only 'public' and 'private' memories are reachable, no human approval "
            "can be requested (never set include_sensitive=True), and writes are limited to "
            "memory_log_episode and memory_add_fact."
        )
    if profile.allowed_circles == ():
        instructions += (
            f" No circle is visible to profile '{profile.name}'"
            + (
                ": list the circles web chats may see in `remote_circles` in config.toml."
                if profile.name == "remote"
                else "."
            )
        )
    if not service.embedder.semantic_enabled:
        instructions += (
            f" Note: {SEMANTIC_DISABLED_MESSAGE}; memory_search matches keywords only, so search "
            "with the exact words likely stored."
        )
    mcp = FastMCP(name=f"alfredo-{profile.name}", instructions=instructions, auth=auth)
    docs = tool_docs(settings)

    def tool(name: str, write_action: str | None = None) -> Callable[[Callable], Callable]:
        """Register a tool with its MCP annotations, skipping writes the profile forbids.

        Tools listed in `tool_docs` get their description generated from the settings.
        """
        if write_action is not None and not profile.can_write(write_action):
            return lambda fn: fn
        decorator = mcp.tool(annotations=TOOL_ANNOTATIONS[name])

        def register(fn: Callable) -> Callable:
            if name in docs:
                fn.__doc__ = docs[name]
            return decorator(fn)

        return register

    @tool("memory_get_profile")
    def memory_get_profile() -> dict:
        """Return the user's Alfredo settings: name, languages, circles (and the default one), entity types, suggested relation types, and the active access profile."""
        out = settings.as_dict()
        out["access_profile"] = {
            "name": profile.name,
            "max_sensitivity": profile.max_sensitivity,
            "circles": "all" if profile.allowed_circles is None else list(profile.allowed_circles),
        }
        out["semantic_search"] = service.embedder.semantic_enabled
        return out

    @tool("memory_get_core")
    def memory_get_core(max_items: int = DEFAULT_CORE_MEMORY_ITEMS) -> dict:
        """Load compact short-term Core Memory (<200 lines) and recent journal episodes for the active profile."""
        return service.get_core_memory(
            profile_name=profile.name, agent_name=audit_agent, max_items=max_items
        )

    @tool("memory_search")
    def memory_search(
        query: str,
        circles: list[str] | None = None,
        include_sensitive: bool = False,
        include_historical: bool = False,
        top_k: int = 8,
    ) -> list[dict]:
        """Hybrid search (FTS5 BM25 + sqlite-vec + ACT-R + rerank) across facts and episodes.

        With the `none` embedding provider, semantic search is disabled and each hit carries
        `search_mode` (keyword matching only).
        Set include_sensitive=True only when explicitly needed (triggers a native human approval dialog).
        Set include_historical=True to inspect superseded/past life facts.
        """
        return service.search(
            query=query,
            profile_name=profile.name,
            agent_name=audit_agent,
            circles=circles,
            include_sensitive=include_sensitive,
            include_historical=include_historical,
            top_k=top_k,
        )

    @tool("memory_log_episode", "log_episode")
    def memory_log_episode(
        title: str,
        content: str,
        occurred_at: str | None = None,
        mood: int | None = None,
        energy: int | None = None,
        circle: str = "",
        sensitivity: str = "private",
        lang: str | None = None,
        media_paths: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        return service.log_episode(
            title=title,
            content=content,
            occurred_at=occurred_at,
            mood=mood,
            energy=energy,
            circle=circle,
            sensitivity=sensitivity,
            lang=lang or settings.storage_lang,
            media_paths=media_paths,
            tags=tags,
            profile_name=profile.name,
            agent_name=audit_agent,
        )

    @tool("memory_add_fact", "add_fact")
    def memory_add_fact(
        content: str,
        title: str = "",
        category: str = "general",
        circle: str = "",
        sensitivity: str = "private",
        lang: str | None = None,
        entity_id: str | None = None,
        valid_from: str | None = None,
        source_episode_id: str | None = None,
        is_core: bool = False,
    ) -> dict:
        return service.add_fact(
            content=content,
            title=title,
            category=category,
            circle=circle,
            sensitivity=sensitivity,
            lang=lang or settings.storage_lang,
            entity_id=entity_id,
            valid_from=valid_from,
            source_episode_id=source_episode_id,
            is_core=is_core,
            profile_name=profile.name,
            agent_name=audit_agent,
        )

    @tool("memory_supersede_fact", "supersede_fact")
    def memory_supersede_fact(
        old_fact_id: str,
        new_content: str,
        new_title: str | None = None,
        valid_from: str | None = None,
        source_episode_id: str | None = None,
    ) -> dict:
        """Non-destructively update an outdated/contradicted fact by closing its valid_until and linking the new fact."""
        return service.supersede_fact(
            old_fact_id=old_fact_id,
            new_content=new_content,
            new_title=new_title,
            valid_from=valid_from,
            source_episode_id=source_episode_id,
            profile_name=profile.name,
            agent_name=audit_agent,
        )

    @tool("memory_upsert_entity", "upsert_entity")
    def memory_upsert_entity(
        name: str,
        entity_type: str,
        summary: str = "",
        circle: str = "",
        circles: list[str] | None = None,
        sensitivity: str = "private",
        lang: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        return service.upsert_entity(
            name=name,
            entity_type=entity_type,
            summary=summary,
            circle=circle,
            circles=circles,
            sensitivity=sensitivity,
            lang=lang or settings.storage_lang,
            metadata=metadata,
            profile_name=profile.name,
            agent_name=audit_agent,
        )

    @tool("memory_link_entities", "link_entities")
    def memory_link_entities(
        from_entity_id: str,
        to_entity_id: str,
        relation_type: str,
        context: str = "",
        circle: str = "",
        circles: list[str] | None = None,
        sensitivity: str = "private",
        valid_from: str | None = None,
        source_episode_id: str | None = None,
    ) -> dict:
        return service.link_entities(
            from_entity_id=from_entity_id,
            to_entity_id=to_entity_id,
            relation_type=relation_type,
            context=context,
            circle=circle,
            circles=circles,
            sensitivity=sensitivity,
            valid_from=valid_from,
            source_episode_id=source_episode_id,
            profile_name=profile.name,
            agent_name=audit_agent,
        )

    @tool("memory_get_entity")
    def memory_get_entity(name: str, include_sensitive: bool = False) -> dict | None:
        """Retrieve an entity, its bi-temporal facts, and 1-hop graph relations.

        Sensitive/secret items are withheld (see `withheld_sensitive_items`) unless
        include_sensitive=True, which triggers a native human approval dialog.
        """
        return service.get_entity_context(
            name=name,
            profile_name=profile.name,
            agent_name=audit_agent,
            include_sensitive=include_sensitive,
        )

    @tool("memory_stats")
    def memory_stats() -> dict:
        """Return database statistics and active circles visible to the active profile."""
        return service.get_stats(profile_name=profile.name, agent_name=audit_agent)

    @mcp.prompt()
    def alfredo_listen(opening_topic: str = "") -> str:
        """Enter Alfredo Listening Mode (Journal 2.0) to interview the user and persist structured memories."""
        return listen_prompt(settings, opening_topic)

    @mcp.prompt()
    def alfredo_dream() -> str:
        """Run Alfredo Consolidation ('Dream') to distill recent episodes into bi-temporal long-term facts and prune redundancy."""
        return dream_prompt(settings)

    return mcp
