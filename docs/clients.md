# Connecting chat apps and agents

Alfredo speaks the Model Context Protocol (MCP), so any MCP client can read and write your
memories. The default path stays on your machine: the client starts `alfredo mcp` as a child
process over stdio, and nothing leaves your computer except what the chat model itself
receives. If that model is local too (LM Studio), nothing leaves at all.

Web chats (Claude.ai, Le Chat) need the opt-in remote mode: see [remote.md](remote.md).

## Client table

| Client | Setup | Status |
| --- | --- | --- |
| LM Studio (>= 0.3.17) | `alfredo setup-agent --agent lmstudio` (merges `~/.lmstudio/mcp.json`) | Supported |
| Claude Desktop | `alfredo setup-agent --agent claude-desktop` (merges `claude_desktop_config.json`) | macOS and Windows. Snippet printed on Linux |
| AnythingLLM Desktop (>= 1.8.0) | `alfredo setup-agent --agent anythingllm` (merges `<storage>/plugins/anythingllm_mcp_servers.json`) | Supported |
| Jan | `alfredo setup-agent --agent jan` prints the values for Settings > MCP Servers | Manual paste |
| Cherry Studio | `alfredo setup-agent --agent cherry` prints JSON for Settings > MCP > Add > Import from JSON | Manual paste |
| Claude Code | `alfredo setup-agent --agent claude` (runs `claude mcp add --scope user`) | Supported, skills installed |
| Codex (CLI and IDE) | `alfredo setup-agent --agent codex` (merges `~/.codex/config.toml`) | Supported, skills installed |
| Antigravity (`agy`) | `alfredo setup-agent --agent agy` (prints the command to paste) | Supported, skills installed |
| Claude.ai, Le Chat (web) | `alfredo mcp --transport http --auth token` + `alfredo tunnel`, see [remote.md](remote.md) | Opt-in, bearer token |
| ChatGPT (web) | needs OAuth for custom connectors | Not supported yet |

## How `setup-agent` works

```sh
uv run alfredo setup-agent --agent lmstudio --dry-run   # show the change, write nothing
uv run alfredo setup-agent --agent lmstudio
uv run alfredo setup-agent --agent all --profile work   # the three coding agents
```

- The profile is `personal` by default. `--profile work` narrows it, `--profile full` widens it.
  A custom `[profiles.<name>]` from `config.toml` works too (see
  [configuration.md](configuration.md)).
- The command uses an absolute path to `uv` and to this checkout, so the server starts from any
  working directory, even from a GUI app with a minimal `PATH`. Run it again after moving the
  checkout.
- Each client gets its own agent name (`lmstudio`, `claude-desktop`, `anythingllm`, `jan`,
  `cherry-studio`, `claude-code`, `codex`, `agy`), so the audit log shows who did what.
  Override it with `--agent-name`.
- Configs are merged, never overwritten: other servers and settings are kept, the previous file
  is saved as `<file>.alfredo.bak`, and the new file is written atomically.
- If the app folder does not exist yet (app not installed or never started), the snippet is
  printed instead of creating it.
- `--agent all` means the three coding agents only. Chat apps are chosen one by one.
- Non-secret settings set at setup time (`ALFREDO_HOME`, `ALFREDO_KEY_FILE`, embedding
  settings...) are pinned in the client config, because desktop apps start with a minimal
  environment. `ALFREDO_DB_KEY`, API keys and test switches are never written.
- Existing skill folders are kept (they may hold your edits). `--force` replaces them.

`alfredo uninstall` lists what setup wrote. `alfredo uninstall --yes` removes it.

## Chat apps

Chat apps get no skill files. The `alfredo_listen` and `alfredo_dream` flows are exposed as MCP
prompts, which most clients list in their prompt or slash menu.

### Free local stack with LM Studio

You can run everything on your machine, with no subscription and no cloud call:

1. Install [LM Studio](https://lmstudio.ai) 0.3.17 or later. It can also serve Alfredo's
   embeddings (EmbeddingGemma).
2. Download a chat model with tool calling support, for example a Qwen3 instruct model (8B,
   14B, or 30B-A3B if you have the memory) or Gemma 3 12B / 27B.
3. Run `uv run alfredo setup-agent --agent lmstudio`, reload tools in LM Studio (Program tab)
   and enable the `alfredo` server.
4. Ask the model to call `memory_get_core` first, or use the `alfredo_listen` prompt to
   journal.

Tool calling tips with local models:

- Small models (under about 7B) often skip tools, send wrong argument types, or loop. Prefer
  8B and above, and models whose card mentions native tool use.
- Keep the context window at 16k tokens or more: tool schemas, Alfredo's instructions and
  retrieved memories all take room.
- Lower the temperature (around 0.2 to 0.5) for more reliable JSON arguments.
- LM Studio asks before each tool call by default. Keep it on for write tools.
- If the model writes memories in the wrong language, remind it of the storage language from
  `memory_get_profile`.

### Claude Desktop

`setup-agent --agent claude-desktop` merges the server into
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows). Restart Claude Desktop afterwards.

## Coding agents

### Claude Code

`setup-agent --agent claude` links the skills into `~/.claude/skills/` and runs:

```sh
claude mcp add --scope user --transport stdio alfredo -- "$(which uv)" --directory "$PWD" run alfredo mcp --profile personal --agent-name claude-code
```

If `claude` is not on your `PATH`, the command is printed so you can run it yourself. In Claude
Code, check the server with `/mcp`, then use `/alfredo-listen` or `/alfredo-dream`. The MCP
prompts are also available as `/alfredo:alfredo_listen` and `/alfredo:alfredo_dream`.

### Codex

`setup-agent --agent codex` links the skills into `~/.agents/skills/` and merges this block into
`~/.codex/config.toml` (or `$CODEX_HOME/config.toml`). Re-running replaces only this block.

```toml
[mcp_servers.alfredo]
command = "/opt/homebrew/bin/uv"
args = ["--directory", "/path/to/alfredo", "run", "alfredo", "mcp", "--profile", "personal", "--agent-name", "codex"]
startup_timeout_sec = 30
tool_timeout_sec = 600        # leaves time to answer the approval dialog
env_vars = ["ALFREDO_HOME"]   # only the ALFREDO_* variables set when you ran setup-agent
```

Codex forwards only a small whitelist of environment variables to stdio MCP servers, so
`setup-agent` lists the Alfredo variables present at setup time in `env_vars`: `ALFREDO_HOME`,
`ALFREDO_KEY_FILE`, `ALFREDO_BACKUP_DIR`, `ALFREDO_LMSTUDIO_URL`, `ALFREDO_LMSTUDIO_MODEL` and
the embedding settings (`ALFREDO_EMBEDDING_PROVIDER`, `_MODEL`, `_BASE_URL`, `_DIMENSIONS`,
`_PROMPT_PRESET`, `_ALLOW_REMOTE`, `_REMOTE_MAX_SENSITIVITY`). Desktop chat apps get the same
values pinned in their `env` block. Keys (`ALFREDO_DB_KEY`, `ALFREDO_EMBEDDING_API_KEY`) and
test switches are never written.

Manual equivalent (`codex mcp add` has no timeout flags, edit `config.toml` afterwards):

```sh
codex mcp add alfredo -- "$(which uv)" --directory "$PWD" run alfredo mcp --profile personal --agent-name codex
```

In Codex, run `/mcp` to check the server, then invoke `$alfredo-listen` or `$alfredo-dream`
(or pick them from `/skills`). Codex does not surface MCP prompts as slash commands.

### Antigravity

`setup-agent --agent agy` links the skills into `~/.agents/skills/` and prints the MCP command
to add in Antigravity's MCP settings.

## Tool annotations

Every tool carries MCP annotations, so clients can auto-approve reads and confirm writes:

- Read only: `memory_get_profile`, `memory_get_core`, `memory_search`, `memory_get_entity`,
  `memory_stats`
- Destructive: `memory_supersede_fact`
- Idempotent: `memory_upsert_entity`
- Others: `memory_add_fact`, `memory_log_episode`, `memory_link_entities`
- None is open-world.

Sensitive and secret memories still need your approval in a native OS dialog, whatever the
client.
