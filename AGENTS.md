# AGENTS.md: Alfredo

Guide for AI coding agents working on this repository. User docs: [README.md](README.md) and
[docs/](docs/). Design: [docs/architecture.md](docs/architecture.md).

## Rules

- **Source code only.** Never commit `.db` files, exports, key files, mapping files or any
  personal data. Run `uv run scripts/check_pii.py` before committing.
- **Fictitious data only** in code, tests, prompts, skills and docs: Alice, Bob, Acme Corp,
  ExampleCo, Springfield, or the demo persona (Alex Morgan, Port Velmar). Never hardcode a user
  name, language or circle choice: read them from `config.toml`.
- **Never touch the real home.** Tests and experiments use a temporary `ALFREDO_HOME`, the
  `hash` provider and `ALFREDO_DB_KEY` or `ALFREDO_KEY_FILE`. Do not read or write
  `~/.alfredo`, the OS keyring or real client configs.
- **English** for code, comments, CLI output, docs and commit messages.
- **Writing style**: short sentences, no em dashes (use a comma, colon or parentheses).
  Describe the product as "local by default".
- **Sign off commits** (`git commit -s`, DCO). See [CONTRIBUTING.md](CONTRIBUTING.md).

## Product invariants

- Local by default: stdio MCP, loopback Studio. Remote embeddings and the HTTP transport are
  strictly opt-in.
- No silent fallback: an unreachable embedding provider is an error. `none` is an explicit
  choice, never a fallback.
- One vector space per database: the identity lives in `alfredo_meta`, a mismatch requires
  `alfredo reindex`.
- Scope before retrieval: every read is filtered in SQL by profile; writes are checked against
  the requested scope and the existing row; denied and missing items look the same.
- `secret` is never embedded and its approvals are never cached. `ALFREDO_HITL_AUTO` only works
  with `ALFREDO_TEST_MODE=1`.
- Facts are superseded, not overwritten (`memory_supersede_fact`).
- Every agent action goes through `MemoryService` and lands in the hash-chained audit log.
- Schema changes are new numbered steps appended to `MIGRATIONS` in `db.py`. Never edit a
  released step.

## Layout

| Path | Role |
| --- | --- |
| `src/alfredo/cli.py` | Typer CLI (every command), `cli_errors.py` for friendly errors |
| `src/alfredo/service.py` | `MemoryService`: reads, writes, scope, HITL, audit |
| `src/alfredo/db.py` | SQLCipher, FTS5, sqlite-vec, schema, migrations, audit chain |
| `src/alfredo/retrieval.py` | hybrid search: SQL scope, FTS5 + vectors with RRF, ACT-R, rerank |
| `src/alfredo/embedding_providers.py`, `embeddings.py` | providers, privacy gate, identity, reranker, ACT-R |
| `src/alfredo/config.py`, `user_settings.py` | circles, sensitivity, profiles, `config.toml` |
| `src/alfredo/security.py`, `platform_support.py` | master key, HITL, native dialogs, permissions |
| `src/alfredo/mcp_server.py` | FastMCP tools, prompts `alfredo_listen` and `alfredo_dream` |
| `src/alfredo/remote.py` | opt-in HTTP transport, bearer token, tunnels |
| `src/alfredo/web/` | Alfredo Studio (FastAPI + static UI) |
| `src/alfredo/agent_setup.py` | `setup-agent`, `install-skills`, client detection |
| `src/alfredo/doctor.py`, `portability.py`, `migrate.py` | doctor, export and restore, import |
| `src/alfredo/demo/` | fictional dataset (`data.toml`), seeding, tour |
| `skills/` | `alfredo-listen` and `alfredo-dream` skills (agent-neutral `SKILL.md`) |
| `scripts/check_pii.py` | privacy guard over tracked files |
| `docs/` | user guides |

## Commands

```sh
uv sync --extra dev
uv run --extra dev pytest -q
uv run scripts/check_pii.py
uv run alfredo --help                      # every command has --help
uv run alfredo demo init --embedding hash --home /tmp/alfredo-demo
uv run alfredo demo tour --home /tmp/alfredo-demo
uv run alfredo doctor
```

Keep the docs in sync with the code: when a command or option changes, update `README.md`,
the matching `docs/*.md` file and `CHANGELOG.md`.
