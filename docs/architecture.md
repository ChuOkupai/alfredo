# Architecture

Alfredo is a single Python package (`src/alfredo/`) around one encrypted SQLite database.
Every entry point (MCP server, CLI, Studio, importer, demo) goes through the same
`MemoryService`, so scope checks, approvals and audit entries are applied the same way
everywhere.

```text
 chat apps / agents ──stdio──▶ mcp_server.py ─┐
 web chats (opt-in) ──https──▶ remote.py ─────┤
 alfredo CLI ────────────────▶ cli.py ────────┼──▶ service.py ──▶ retrieval.py ──▶ db.py (SQLCipher)
 Alfredo Studio ─────────────▶ web/api.py ────┘        │                              ├─ FTS5
                                                       └─▶ embeddings.py              ├─ sqlite-vec
                                                           embedding_providers.py     └─ audit_log
```

## Storage

- **SQLCipher** (AES-256) encrypts the whole database file, WAL included. New databases use a
  raw 256-bit key (`PRAGMA key = "x'...'"`), so no PBKDF2 runs on each connection. Databases
  from older versions used a passphrase key; `alfredo rekey` converts them.
- **Master key**: 64 hex characters from `secrets`, stored with `keyring` in the OS credential
  store (service `alfredo.second-brain`). Read order: `ALFREDO_DB_KEY`, then
  `ALFREDO_KEY_FILE`, then the credential store.
- **Backups** use the SQLite backup API: consistent even while agents write, same key, `0600`.
- On POSIX, folders are `0700` and files `0600`.

## Data model

Three memory horizons:

| Horizon | Table | What it holds |
| --- | --- | --- |
| Short term | core block built from `facts` | compact context an agent loads first (`memory_get_core`) |
| Episodic | `episodes` | journal entries: date, title, content, mood and energy (1 to 5), tags, media |
| Semantic | `entities`, `relations`, `facts` | people, projects, orgs, places, skills, life events, their links, and facts about them |

Every row carries a circle (multi-circle for entities and relations, through `circles_json`),
a sensitivity, a language code and the agent that wrote it.

### Bi-temporal facts

Facts have two time axes:

- **Valid time**: `valid_from` and `valid_until`, when the fact was true in your life.
- **Transaction time**: `recorded_at`, when Alfredo learned it.

`memory_supersede_fact` never overwrites. It closes the old fact (`valid_until`,
`superseded_by`) and inserts the new one. Default reads return current facts only.
`--historical` (CLI) or `include_historical` (MCP) returns the history: "where did I live in
2025?" still has an answer.

Facts can point to the episode they came from (`source_episode_id`), so you can trace a fact
back to the conversation that produced it.

### Entities and relations

Entity types are configurable (see [configuration.md](configuration.md)). Relations are typed
(`works_at`, `climbs_with`...), carry their own circles and sensitivity, and have a validity
period too. `memory_get_entity` returns an entity, its facts and its 1-hop relations, each
filtered by the active profile. The same person can show work links to a work agent and
friendship links to a personal agent.

## Access control

1. **Profiles** (`work`, `personal`, `full`, `remote`, custom) define allowed circles, a
   maximum sensitivity, which levels need approval, and allowed writes.
2. **Pre-retrieval scoping**: filters run in SQL before ranking. An out-of-scope item is never
   a candidate, so it cannot leak through scores or snippets.
3. **Writes are checked twice**: against the requested scope and against the existing row, so
   an agent cannot re-tag (declassify) an item it cannot see.
4. **Uniform answers**: missing and forbidden items both return "not found or denied".
5. **Human in the loop**: `sensitive` and `secret` access triggers a native dialog (osascript on
   macOS, MessageBox on Windows, zenity or kdialog on Linux). No answer within 60 seconds is a
   denial. Approvals are cached for 5 minutes per (profile, agent, action, circle,
   sensitivity) and the button says so ("Approve (5 min)"). `secret` approvals are never
   cached ("Approve once"). Without a dialog backend the request is denied and the log
   explains what to do (install zenity or kdialog, or use a less sensitive profile). The
   `remote` profile never shows a dialog: it denies.

## Retrieval

`memory_search` and `alfredo search` run four stages:

1. **Scope**: allowed sensitivities and circles from the profile (and the approval, if any).
2. **Candidates**: FTS5 BM25 (top 40) and sqlite-vec nearest neighbors (top 40), both inside
   the scope. With the `none` provider the vector side is skipped.
3. **Fusion, graph and activation**: Reciprocal Rank Fusion (k = 60), then each candidate is
   checked again against the scope and superseded facts are dropped unless history was asked
   for. Facts about an entity one hop away from an entity named in the query get a small boost
   (1-hop graph expansion). The score is then weighted by the item's ACT-R activation,
   computed at search time. Core facts get a small boost.
4. **Rerank**: the top 30 are reranked with lexical overlap and an exact-phrase bonus, and the
   top `k` (default 8) are returned.

Every hit increments the item's access count.

### ACT-R activation

Alfredo uses a simplified ACT-R base-level activation: items you use often and recently rank
higher, items left alone fade.

```text
activation = max(0.1, 1 + 0.25 * (ln(access_count) - 0.5 * ln(days_since_last_access)))
```

Search computes the activation of each candidate on the fly from its access count and last
access time, so rankings never depend on a stale stored score. It then writes back the new
access count, time and activation for the items it touched. `alfredo decay` refreshes the
stored score of every fact and episode in bulk, which only matters for what Studio displays
for items nobody searched lately. Run it from time to time if you care about those numbers.

### 1-hop graph boost

The graph never adds results: it only reorders candidates that already passed the scope
check. Seeds are entities whose name appears as whole words in the query. A fact gets the
boost (about half of a rank-1 RRF hit) when its entity is linked to a seed by a current
relation. Seeds, relations and linked entities must all be visible to the profile (allowed
sensitivity without approval, at least one circle in scope), so an out-of-scope link cannot
influence a ranking. Episodes are not linked to entities and are never boosted.

## Embeddings

`embedding_providers.py` defines the providers, the privacy gate (what may be sent to a remote
API) and the index identity. `embeddings.py` wraps them with the reranker and ACT-R helpers.
The identity (provider, model, dimension, prompt preset) is stored in `alfredo_meta`; any
mismatch blocks vector writes and search until `alfredo reindex`. See
[embeddings.md](embeddings.md).

## Audit log

Every read and write by an agent, Studio or the CLI adds a row to `audit_log`: time, agent
name, profile, action, target, circle, sensitivity, approval flag and a summary. Search
queries and entity lookups are stored as a SHA-256 digest, not as text.

Human approval has an explicit outcome in the `hitl` column (schema v6): `approved`, `denied`
or NULL when no approval was involved. A denial is written in its own transaction, so it is
kept even though the denied call rolls back. Rows written before v6 keep `hitl` NULL; Studio
derives their state from `approved_hitl` and the older "HITL DENIED" summaries.

Studio's own page reads (`studio-ui`) and the demo seed (`alfredo-demo-seed`) are audited
like everything else, but Studio counts and lists them as *system events*: they are hidden by
default ("Show system events") and never deleted.

Rows are **hash-chained**: each row stores `prev_hash` and
`hash = sha256(prev_hash + canonical JSON of the row)`, starting from a genesis hash of zeros.
Columns added after the chain existed (`hitl`) join the hashed JSON only when they are not
NULL: older rows keep their original hash, and setting or clearing the value on any row later
breaks the chain.
`alfredo audit verify` recomputes the chain and reports the first edited, inserted or deleted
row.

Limits: removing the newest rows leaves a valid shorter chain, so keep the head hash printed by
`audit verify` somewhere else. Someone holding the master key can rewrite the whole chain.

## Schema migrations

The schema version lives in `PRAGMA user_version`. Numbered steps in `db.py` (`MIGRATIONS`)
are append-only and applied in order at start, after an automatic backup when the database
holds data. A database whose version is above `SCHEMA_VERSION` (written by a newer Alfredo)
is refused before anything is written. See [configuration.md](configuration.md#schema-migrations).

## Modules

| Module | Role |
| --- | --- |
| `cli.py`, `cli_errors.py` | Typer CLI, one-line errors with a fix (`--debug` for tracebacks) |
| `service.py` | `MemoryService`: every read and write, scope checks, HITL, audit |
| `db.py` | SQLCipher connection, schema, migrations, audit chain, embedding identity |
| `retrieval.py` | hybrid search |
| `embeddings.py`, `embedding_providers.py` | providers, privacy gate, reranker, ACT-R |
| `config.py`, `user_settings.py` | paths, circles, sensitivity, profiles, `config.toml` |
| `security.py`, `platform_support.py` | master key, approvals, dialogs, permissions, cloud folders |
| `mcp_server.py` | FastMCP server, tools, prompts, per-profile instructions |
| `remote.py` | opt-in HTTP transport, bearer token, tunnels |
| `web/` | Alfredo Studio (FastAPI and a static UI) |
| `agent_setup.py` | `setup-agent`, `install-skills`, client detection |
| `doctor.py`, `portability.py`, `migrate.py` | health checks, export and restore, import |
| `demo/` | fictional dataset, seeding and tour |
