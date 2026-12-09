---
name: alfredo-dream
description: Run Alfredo Consolidation ("Dream") to distill recent episodic journal entries into clean bi-temporal long-term facts, resolve contradictions without losing history, normalize entities/relations, and enforce the configured storage language.
---

# Alfredo Dream (Memory Consolidation)

Use this skill when the user invokes it (`/alfredo-dream` in Claude Code and other agents with slash commands, `$alfredo-dream` in Codex, the `alfredo_dream` MCP prompt in Claude Desktop or LM Studio) or asks to consolidate, clean, or synthesize their Alfredo memory.

All `memory_*` tools below come from the `alfredo` MCP server; some agents show them with a prefix (for example `mcp__alfredo__memory_stats`). If none is available, ask the user to run `uv run alfredo setup-agent --agent <claude|codex|claude-desktop|lmstudio>` and restart the session.

The user's name, conversation language and storage language come from `~/.alfredo/config.toml`: read them from the server instructions or `memory_get_profile`. Never assume a name or a language. Report to the user in their configured conversation language.

## 4-Phase SOTA Consolidation Protocol

1. **Orientation**:
   - Call `memory_get_profile`, `memory_stats` and `memory_get_core` to inspect current active facts, core items, and recent episodes.
2. **Signal Gathering**:
   - Use `memory_search` across recent topics/projects to spot duplicate facts, unlinked entities, entries not in the configured storage language that should be normalized, or contradictions with older facts.
3. **Bi-Temporal Consolidation**:
   - Distill durable insights from recent episodes into long-term facts via `memory_add_fact` (always pass `source_episode_id`).
   - **Never overwrite history**: when a belief, job, project status, or preference has changed, call `memory_supersede_fact` with the exact `valid_from` date so the old fact's `valid_until` is closed cleanly.
   - Link entities cleanly (`memory_upsert_entity`, `memory_link_entities`).
   - Respect confidentiality circles strictly (`public`, `private`, `sensitive`, `secret`).
   - Keep Core Memory (`is_core=True`) sharp and compact (< 40 core items).
4. **Audit Report**:
   - Present a short summary: new facts distilled, facts superseded, entities linked, and any sensitive items left untouched.
