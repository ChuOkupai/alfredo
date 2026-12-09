# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - Unreleased

First open source release preparation.

### Added

- **Windows 10/11 support** through a cross-platform OS layer: Windows Credential Manager,
  native approval dialogs (MessageBox, zenity/kdialog on Linux), OneDrive backups, UTF-8 console.
- **Clients**: `alfredo setup-agent` for Codex, Claude Code and Antigravity (skills and MCP
  registration), and for chat apps (Claude Desktop, LM Studio, AnythingLLM, Jan, Cherry Studio).
  Opt-in remote MCP over HTTP (`--transport http`, bearer token, `remote` profile) with
  `alfredo tunnel` (Tailscale Funnel, Cloudflare quick tunnel) and `alfredo token`.
- **Embedding providers**: LM Studio (default, EmbeddingGemma), Ollama, OpenAI, Voyage AI and
  any OpenAI-compatible API through `alfredo embeddings list|show|set|test`. Remote providers
  need an explicit opt-in, never receive `secret` memories, and the index identity guard
  refuses to mix vector spaces (`alfredo reindex`).
- **Demo**: `alfredo demo init|tour|ui` seeds a fictitious dataset in a separate home.
- **Guided setup**: `alfredo init` asks for name, languages (ISO 639-1), circles, the default
  circle, the circles opt-in web chats may see (`remote_circles`, empty by default) and the
  embedding provider (or `none` for keyword-only search), runs a live embedding test, offers a
  key backup and registers detected clients. Every answer has a flag for non-interactive use.
- `alfredo doctor`: OK/WARN/FAIL health checks with a fix command for each problem
  (SQLCipher, FTS5, sqlite-vec, key, database, schema version and pending migrations, config,
  legacy circle names, access profiles, embeddings, dialogs, permissions, client configs,
  audit chain).
- Key recovery: `alfredo key export` and `alfredo key import`, and `ALFREDO_KEY_FILE`
  (precedence `ALFREDO_DB_KEY` > `ALFREDO_KEY_FILE` > OS keyring).
- `alfredo export --format json|markdown` (plaintext, profile scoped, audited) and
  `alfredo restore <backup.db>` (verifies the key, keeps the current database first; an older
  backup is migrated on the next start, after an automatic pre-migration backup).
- `alfredo uninstall [--purge]`: removes client entries and skills (dry run by default).
- `alfredo --version`, global `--debug` flag and `ALFREDO_DEBUG=1`.
- Per-user `config.toml` (name, languages, circles, `default_circle`, `remote_circles`,
  `entity_types`, `[profiles.<name>]`), `alfredo config`, data-driven
  `alfredo import` for external memory exports.
- Project files: Apache-2.0 `LICENSE` and `NOTICE`, `CONTRIBUTING.md` with DCO sign-off,
  `SECURITY.md` threat model, issue and pull request templates, CI on macOS, Linux and Windows.

### Changed

- Friendly one-line errors with a suggested fix instead of tracebacks (LM Studio not running,
  wrong key, missing keyring, unwritable backup folder, denied access).
- No false success: `init` says when embeddings are not ready, `reindex` fails when the
  provider is unreachable, `backup --cloud` fails and explains `ALFREDO_BACKUP_DIR` when no
  synced folder is known.
- Versioned schema migrations (`PRAGMA user_version`) with a backup before any migration.
- The `perso` circle is now `personal` (old name still accepted, with a warning).
- Tagline: "Local encrypted AI second brain". Neutral client wording in help and skills.
- Documentation rewritten: shorter README, new guides in `docs/` (Windows, Linux, embeddings,
  configuration, clients, remote access, architecture).
- Search gives a small boost to facts about entities one hop away (through a relation visible
  to the profile) from an entity named in the query, and computes ACT-R activation at search
  time. `alfredo decay` now only refreshes the stored scores in bulk.
- The approval button shows the real cache duration ("Approve (5 min)", "Approve once" for
  `secret`). Without a dialog backend, the denial explains how to fix it.
- `setup-agent --profile` accepts custom `[profiles.<name>]` tables (never `ui`) and forwards
  `ALFREDO_EMBEDDING_PROMPT_PRESET`, `_ALLOW_REMOTE` and `_REMOTE_MAX_SENSITIVITY`.
- Studio audit log: newest first, agent and system events apart (Studio reads and the demo
  seed are hidden behind "Show system events", never deleted), explicit Approved / Denied /
  none HITL badges and an HITL filter (all, any, approved, denied). `/api/audit` takes
  `agent`, `exclude_agents`, `kinds`, `hitl` (`approved|denied|any`) and returns facets.
  The Overview counts agent events only, with a "(+N system)" hint.
- Studio graph: one-line toolbar at 1440 px, labels drawn last at a fixed screen size with
  decluttering, Fit uses both axes with balanced margins, the crossings count is a muted stat
  shown in the planar layout only.
- Studio journal: "Journal Timeline", a vertical timeline grouped by month with date markers.
- Studio fact editor: shows the source agent (from the creating audit event when the column
  is empty) and opens below the top bar, so search and filters stay visible. Monochrome SVG
  navigation icons.
- The demo seed records simulated source agents on facts and episodes, explicit HITL denials
  and more agent activity.
- `ui` and `demo ui` take `--open/--no-open`. A database written by a newer Alfredo is refused
  with a clear error. `embeddings.json` and `demo.json` are created `0600`.

### Deprecated

- `ALFREDO_EMBEDDING_BACKEND`: use `ALFREDO_EMBEDDING_PROVIDER` or `alfredo embeddings set`.
  The old variable still works and prints a warning (except in the test suite).

### Removed

- All personal data and hardcoded user details: everything personal now lives in
  `~/.alfredo/config.toml`, outside the repository.
- The unused `mlx` extra.

### Security

- Scope checks on every write against the existing item, uniform "not found or denied"
  answers, HITL approvals cached per scope and never for `secret` data, `ALFREDO_HITL_AUTO`
  honored only in the test suite.
- Hash-chained audit log (`alfredo audit verify`), hashed search queries.
- Human approval denials are audited explicitly (schema v6 adds `audit_log.hitl`, existing
  hashes unchanged) and survive the rollback of the denied call.
- Studio: loopback only, Host allowlist, per-launch token exchanged for a strict cookie, CSP.
- Raw SQLCipher keys (`alfredo rekey`), consistent `0600` backups through the SQLite backup API.
- `setup-agent` never writes secrets or test switches (`ALFREDO_DB_KEY`, `ALFREDO_HITL_AUTO`,
  `ALFREDO_TEST_MODE`, the `hash` test provider) into client configs.

## [0.1.0]

Initial private version: SQLCipher database with FTS5 and sqlite-vec, bi-temporal facts,
multi-circle entity graph, LM Studio embeddings, FastMCP server with access profiles and
human approval, Alfredo Studio web UI, `/alfredo-listen` and `/alfredo-dream` skills.

[0.2.0]: https://github.com/ChuOkupai/alfredo/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/ChuOkupai/alfredo/releases/tag/v0.1.0
