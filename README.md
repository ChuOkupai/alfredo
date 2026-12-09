<p align="center">
  <img src="docs/assets/logo.svg" width="140" alt="Alfredo logo: a bow tie drawn as a small graph of connected nodes">
</p>

# 🧠 Alfredo

Local encrypted AI second brain: give your AI chat apps and agents the right context about your life and work, scoped and compact, instead of flooding them with slop.

Alfredo keeps what you know about your people, projects, health, money and days in one encrypted database on your machine. Each app or agent you connect gets a narrow, compact slice of it: a work agent sees your work, never your health or finances. Sensitive data needs your approval. Old facts are kept as history, not overwritten.

It runs on your machine by default and needs no subscription: use it with LM Studio or Ollama for embeddings and with the chat apps and agents you already have. Remote embedding providers and web chats are strictly opt-in.

## ✨ Features

### 📚 Core

- 🔐 Encrypted at rest: one SQLCipher (AES-256) database, master key in your OS credential store (macOS Keychain, Windows Credential Manager, Linux Secret Service)
- 🔌 MCP server for chat apps (LM Studio, Claude Desktop, AnythingLLM, Jan, Cherry Studio) and coding agents (Claude Code, Codex, Antigravity)
- ⭕ Circles: tag memories `pro`, `family`, `health`, `finance`... An entity can belong to several circles at once (a colleague who is also a friend)
- 🏷️ Sensitivity levels: `public`, `private`, `sensitive`, `secret`
- 🎭 Access profiles: `work` sees only `pro`, `identity` and `contacts` up to `private`; `personal` sees every circle; you can define your own
- ✋ Human in the loop: a native OS dialog asks you before any agent reads or writes `sensitive` or `secret` data
- 🕰️ Bi-temporal facts: a fact that changes is superseded, not overwritten, so your history stays queryable
- 📓 Journal episodes with mood and energy, linked to the facts they produced
- 🔎 Hybrid retrieval: keyword search (FTS5) and vector search (sqlite-vec) fused with RRF, a small 1-hop boost from the entity graph, ACT-R recency/frequency scoring and reranking
- 🧾 Audit log of every agent read and write, hash-chained so tampering is detectable

### 🎁 Nice-to-haves

- 🖥️ Alfredo Studio: a local web UI with an overview, search and editor, a relationship graph, a month-by-month journal timeline and the agent audit log (approved and denied requests at a glance, system events hidden by default)
- 🎬 A fictional demo persona to see the value before adding your own data
- 🧩 Embedding providers of your choice: LM Studio, Ollama, OpenAI, Voyage AI, any OpenAI-compatible API, or `none` (keyword search only)
- 🩺 `alfredo doctor` checks the whole installation and prints a fix for each problem
- 💾 Encrypted backups (local, iCloud Drive, OneDrive or any synced folder), restore, key export and import
- 📥 Import from Claude memory, Perplexity, generic JSON or Markdown
- 🪄 `/alfredo-listen` and `/alfredo-dream` skills to journal and to consolidate memories
- 🌐 Opt-in remote access for web chats (Claude.ai, Le Chat) behind a bearer token and a tunnel

### 📊 Why scoped context matters

Numbers from `alfredo demo tour` on the fictional persona Alex Morgan:

| Context sent to the agent | Items | ~Tokens | Health/finance items |
| --- | ---: | ---: | ---: |
| Dump everything into the prompt | 170 | 5,160 | 26 |
| Work agent core memory | 45 | 1,420 | 0 |
| Personal agent core memory | 45 | 1,335 | 4 |
| "Who is Jonah Reyes?" (work agent search) | 5 | ~200 | 0 |

The work agent sees Jonah the colleague. The personal agent also sees Jonah the climbing friend. Neither receives the old flat or the old job: those facts were superseded and stay as history.

## 📸 Screenshots

Screenshots come from the fictional demo (`alfredo demo ui`). No real data.

![Alfredo Studio overview: memory counts per circle and recent activity](docs/screenshots/overview.png)
![Multi-circle relationship graph of the demo persona](docs/screenshots/graph.png)
![Journal timeline grouped by month, with mood and energy per episode](docs/screenshots/journal.png)
![Hybrid search and fact editor](docs/screenshots/search.png)
![Agent audit log with profiles, circles, and approved or denied human approvals](docs/screenshots/audit.png)

## 📦 Prerequisites

- macOS, Linux, or Windows 10/11 (x64)
- [uv](https://docs.astral.sh/uv/) (it installs a matching Python 3.11 to 3.13 for you)
- An embeddings provider for semantic search, for example [LM Studio](https://lmstudio.ai) or [Ollama](https://ollama.com). Or pick `none`: keyword search still works

No compiler and no system SQLCipher are needed: `sqlcipher3` and `sqlite-vec` ship prebuilt wheels.

## 🛠️ Setup

```sh
git clone https://github.com/ChuOkupai/alfredo.git
cd alfredo
uv sync
```

Per OS:

- **macOS**: the master key goes to the Keychain, approval dialogs use `osascript`. Nothing else to install.
- **Linux**: needs a Secret Service (GNOME Keyring or KWallet) and `zenity` or `kdialog` for approvals. Headless? See [docs/linux.md](docs/linux.md).
- **Windows 10/11**: run commands in PowerShell, use x64 Python. See [docs/windows.md](docs/windows.md).

## 🚀 Quickstart

Guided setup (name, languages, circles, embeddings, key backup, clients):

```sh
uv run alfredo init
```

Check everything:

```sh
uv run alfredo doctor
```

Try the fictional demo first if you prefer. It lives in `~/.alfredo-demo`, uses its own key file and never touches your real memory:

```sh
uv run alfredo demo init --embedding hash   # offline seeding, demo-only vectors
uv run alfredo demo tour                    # work agent vs personal agent, with token counts
uv run alfredo demo ui                      # Studio on the demo data
```

## 🔌 Connect your apps

| App | Command |
| --- | --- |
| LM Studio | `uv run alfredo setup-agent --agent lmstudio` |
| Claude Desktop | `uv run alfredo setup-agent --agent claude-desktop` |
| AnythingLLM, Jan, Cherry Studio | `uv run alfredo setup-agent --agent anythingllm` (or `jan`, `cherry`) |
| Claude Code | `uv run alfredo setup-agent --agent claude` |
| Codex | `uv run alfredo setup-agent --agent codex` |
| Antigravity | `uv run alfredo setup-agent --agent agy` |
| Claude.ai, Le Chat (web, opt-in) | see [docs/remote.md](docs/remote.md) |

Details, config file locations and local model tips: [docs/clients.md](docs/clients.md).

## 🧭 Usage (CLI)

Every command has `--help`. Add `--debug` before the command for full tracebacks.

### 🏁 Init

```sh
uv run alfredo init
uv run alfredo init --no-interactive --name Alice --conversation-lang en --storage-lang en --embeddings lmstudio
```

What it does:

- Writes `~/.alfredo/config.toml` (name, languages, circles, default circle, remote circles)
- Creates the master key in the OS credential store and the encrypted database
- Configures and live-tests the embedding provider (`--embeddings none` for keyword search only)
- Offers a key backup and registers the clients it detects
- Is safe to run again: it keeps your current values as defaults

### 🩺 Doctor

```sh
uv run alfredo doctor
```

What it does:

- Checks Python, uv, SQLCipher, FTS5, sqlite-vec, the master key, the database and its schema version
- Checks `config.toml`, profiles, circles in use, embeddings and the vector index
- Checks approval dialogs, file permissions, client registrations and the audit chain
- Prints `OK`, `WARN` or `FAIL` with a fix command, and exits 1 on any `FAIL`

### 🔍 Search

```sh
uv run alfredo search "Jonah Reyes" --profile work
uv run alfredo search "home commute" --historical --top-k 5
```

What it does:

- Runs the same hybrid search agents use, scoped by the access profile (default `personal`)
- `--historical` includes superseded facts
- Writes an audit entry (the query is stored as a hash, not as text)

`uv run alfredo status` prints counts per circle and the embedding index state.

### 🖥️ UI

```sh
uv run alfredo ui
```

What it does:

- Starts Alfredo Studio on `http://127.0.0.1:8777` and opens the printed URL, which carries a per-launch token
- Studio has full access, `secret` included: it is you at the keyboard
- Listens on loopback only. `--insecure-expose` is required for any other host (avoid it)

### 🎬 Demo

```sh
uv run alfredo demo init --embedding hash
uv run alfredo demo init --force            # wipe and reseed with your configured provider
uv run alfredo demo tour
uv run alfredo demo ui
```

What it does:

- Seeds Alex Morgan, a fictional product designer: 145 facts (10 superseding older ones), 44 entities, 66 relations, 25 journal episodes and simulated agent activity
- `tour` asks the same questions as a `work` agent and a `personal` agent and counts tokens against a "dump everything" baseline
- `ui` opens Studio on the demo home (port 8778)
- Refuses to target your real `~/.alfredo`. `--home` picks another folder

`--embedding hash` vectors are not semantic: ranking then leans on keywords. Use your real provider for semantic results.

### 🧬 Embeddings

```sh
uv run alfredo embeddings list
uv run alfredo embeddings set --provider ollama --model embeddinggemma --dimensions 512
uv run alfredo embeddings test
uv run alfredo reindex
```

What it does:

- `list` shows providers, defaults and where API keys are read from
- `show` prints the resolved settings and the identity stored in the database
- `set` saves `~/.alfredo/embeddings.json` (never the API key). Remote providers need `--allow-remote`
- `test` runs a live round trip with a fixed probe text (no memory is sent)
- `reindex` rebuilds the index after a model change. Vectors from different models are never mixed

Providers, privacy rules and examples: [docs/embeddings.md](docs/embeddings.md).

### 🤖 Setup-agent

```sh
uv run alfredo setup-agent --agent claude
uv run alfredo setup-agent --agent all --profile work --dry-run
```

What it does:

- Registers Alfredo's local MCP server in the app or agent, with an absolute path to `uv`
- Installs the `/alfredo-listen` and `/alfredo-dream` skills for coding agents
- Merges JSON or TOML configs (other servers are kept, a `.alfredo.bak` copy is saved)
- `--profile work|personal|full` or a custom `[profiles.<name>]` (default `personal`), `--dry-run` writes nothing
- `--agent all` means the three coding agents. Chat apps are set up one by one

`uv run alfredo uninstall` lists what setup wrote, `--yes` removes it.

### 💾 Backup and restore

```sh
uv run alfredo backup
uv run alfredo backup --cloud
uv run alfredo restore ~/.alfredo/backups/alfredo-20261201-090000.db
```

What it does:

- `backup` writes an encrypted, consistent snapshot to `~/.alfredo/backups/`
- `--cloud` also copies it to iCloud Drive (macOS), OneDrive (Windows) or `ALFREDO_BACKUP_DIR`. `--cloud-dir` picks any folder
- `restore` checks that the backup opens, keeps the current database as `backups/alfredo-pre-restore-*.db`, then replaces it
- `restore --key-file` opens a backup made with another key

Stop MCP servers and Studio before a restore.

### 📤 Export

```sh
uv run alfredo export --format markdown --out memories.md
uv run alfredo export --format json --profile work
```

What it does:

- Writes your memories as **plaintext** JSON or Markdown, grouped by circle and entity
- Scoped by profile (default `full`). `secret` items only with `--include-secret`
- `--history` includes superseded facts (default: yes for JSON, no for Markdown)
- Records the export in the audit log

### 🔑 Key

```sh
uv run alfredo key export --out ~/alfredo-master-key.txt
uv run alfredo key import < ~/alfredo-master-key.txt
```

What it does:

- `export` writes the master key to a new private file (or prints it), after a typed confirmation
- `import` checks that a key opens the database, then stores it in the OS credential store
- Without the key, the database and every backup are unreadable. Export it once and keep it offline or in a password manager

### 🧾 Audit

```sh
uv run alfredo audit verify
```

What it does:

- Recomputes the hash chain of the audit log and reports the first tampered row
- Prints the head hash. Keep a copy elsewhere: it is the only way to detect removal of the newest rows

Studio shows the log itself (agent, profile, action, circle, sensitivity, approval).

### 🔌 MCP

```sh
uv run alfredo mcp --profile personal --agent-name claude-code
uv run alfredo mcp --profile work --agent-name codex
```

What it does:

- Starts the MCP server over stdio. Apps usually start it for you (see `setup-agent`)
- `--profile` sets what the client can see. `--agent-name` labels its audit entries
- Exposes tools (`memory_get_core`, `memory_search`, `memory_get_entity`, `memory_add_fact`, `memory_supersede_fact`, `memory_log_episode`, ...) and the `alfredo_listen` and `alfredo_dream` prompts
- `--transport http` is the opt-in remote mode for web chats: read [docs/remote.md](docs/remote.md) first

## 💡 Tips

- Start every agent session with `memory_get_core`: it is the compact block the agent should load first.
- Give each client its own `--agent-name`: the audit log then tells you who did what.
- Prefer `work` for coding agents. They rarely need your private life.
- Life changed? Supersede the fact (`memory_supersede_fact` or Studio) instead of editing it, so the history stays.
- Export the master key right after `init`. No key, no data.
- Run `alfredo doctor` after an upgrade, a provider change or a move to another machine.

## 🗂️ Configuration & storage

`~/.alfredo/config.toml` is yours: `alfredo init` writes it and you can edit it by hand. `alfredo config` prints the values in use.

```toml
user_name = "Alice"
conversation_lang = "en"
storage_lang = "en"
circles = ["pro", "friends", "family", "personal", "contacts", "finance", "health", "journal", "hobbies", "identity"]
default_circle = "personal"          # used when a write names no circle
remote_circles = ["pro", "hobbies"]  # what opt-in web chats may see (none if absent)

[profiles.work]                      # narrow a built-in profile
circles = ["pro", "contacts"]

[profiles.coach]                     # or define your own
circles = ["health", "hobbies", "journal"]
max_sensitivity = "private"
hitl_from = "sensitive"
write_actions = ["log_episode", "add_fact"]
```

Every key, the vocabulary (entity types, relation types) and migrations: [docs/configuration.md](docs/configuration.md).

Files under `~/.alfredo` (`%USERPROFILE%\.alfredo` on Windows, or `ALFREDO_HOME`):

```text
~/.alfredo/
├── alfredo.db               # encrypted SQLCipher database
├── config.toml              # your settings
├── embeddings.json          # embedding provider settings (no API key)
├── import_mapping.toml      # optional, private import rules
├── backups/                 # encrypted snapshots, pre-migration and pre-restore copies
└── media/                   # journal attachments
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `ALFREDO_HOME` | `~/.alfredo` | Data folder |
| `ALFREDO_BACKUP_DIR` | iCloud Drive (macOS), OneDrive (Windows), none (Linux) | Target of `backup --cloud` |
| `ALFREDO_KEY_FILE` | unset | Path to a file holding the master key (`0600` on POSIX) |
| `ALFREDO_DB_KEY` | unset | Master key in the environment. Headless hosts and tests only |
| `ALFREDO_EMBEDDING_*` | unset | Override `embeddings.json`, see [docs/embeddings.md](docs/embeddings.md) |
| `ALFREDO_EXTRA_CIRCLES` | unset | Extra circles on top of `config.toml` (temporary) |
| `ALFREDO_DEBUG` | unset | `1` shows full tracebacks |

## 🔒 Security & privacy

- Data at rest is encrypted. The key never leaves the OS credential store unless you export it.
- Agents only reach memories through the MCP server, filtered by profile before retrieval.
- `sensitive` and `secret` access asks you in a native dialog. `secret` approvals are never cached.
- Studio listens on loopback only, behind a per-launch token.
- Remote embeddings and web chats are off unless you turn them on, and never receive `secret` items.

Encryption at rest does not protect a compromised user account. Read the threat model in [SECURITY.md](SECURITY.md) and the design in [docs/architecture.md](docs/architecture.md).

## 🧪 Testing

```sh
uv run --extra dev pytest -q
```

Tests run against temporary homes with the test-only `hash` provider: no embedding server and no real data needed.

## 🤝 Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md). In short:

- Sign off every commit (`git commit -s`, Developer Certificate of Origin)
- Use fictional data only, and run the privacy guard: `uv run scripts/check_pii.py`
- AI coding agents: see [AGENTS.md](AGENTS.md)

## ⚖️ License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
