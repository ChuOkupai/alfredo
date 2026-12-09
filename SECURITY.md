# Security Policy

## Reporting a vulnerability

Please report vulnerabilities privately through **GitHub Security Advisories**:
open the repository on GitHub, go to **Security > Advisories > Report a vulnerability**.
Do not open a public issue, and do not include real personal memories in a report:
reproduce with a throwaway database (`ALFREDO_HOME=$(mktemp -d)`).

You should get an acknowledgement within a few days. Fixes are released as regular
commits, with a note in the advisory once users can upgrade.

## Threat model (summary)

Alfredo is a **local, single-user** application. One person owns the machine, the OS
account, the database, and the master key.

### What is protected

| Asset | Protection |
| --- | --- |
| Memories at rest (`~/.alfredo/alfredo.db`, backups, cloud copies) | SQLCipher AES-256. The 256-bit master key lives in the OS credential store (macOS Keychain, Windows Credential Manager, Linux Secret Service). Files are `0600`, folders `0700` on POSIX. |
| Memories against over-curious AI agents | MCP access profiles (`work`, `personal`, `full`, `remote`) filter by circle and sensitivity before retrieval. Writes are checked against the existing item as well as the requested scope, so an agent cannot re-tag (declassify) an entity it cannot see. Out-of-scope and missing items return the same "not found" answer. |
| Sensitive and secret memories | Human-in-the-loop (HITL) approval through a native OS dialog. Approvals are cached for 5 minutes per (profile, agent, action, circle, sensitivity). `secret` approvals are never cached. Lowering a sensitivity or removing circles always asks again. |
| Alfredo Studio (`alfredo ui`) | Loopback only by default, Host header allowlist (DNS rebinding), random per-launch session token exchanged for an `HttpOnly` + `SameSite=Strict` cookie, Origin check on writes, strict CSP and anti-framing headers. |
| Opt-in remote MCP (`alfredo mcp --transport http`) | Off unless started explicitly. Always runs with the `remote` profile: only the circles listed in `remote_circles` (none by default), `public` and `private` memories only, writes limited to `log_episode` and `add_fact` (still checked against circles from `config.toml`). Anything that would need HITL is denied at once: no dialog, no cached approval, no `ALFREDO_HITL_AUTO`. Non-loopback binds require a bearer token (stored in the OS credential store, compared in constant time). Audit rows carry `[transport=http token=<id>]`. The chat provider sees every memory it retrieves. |
| Accountability | Every agent read and write is recorded in a hash-chained audit log (`alfredo audit verify`). Search queries and entity lookups are stored as a SHA-256 digest, not as raw text. |

### Out of scope / known limits

- **A compromised OS account is game over.** Malware running as you can read the
  keyring entry, attach to the process, or read the decrypted data while Alfredo runs.
  Encryption at rest protects lost or stolen disks and backups, not a live session.
- **HITL is a speed bump, not a sandbox.** An agent with shell access as your user can
  bypass the MCP server entirely (read the key from the keyring, open the database).
  Profiles and HITL only constrain agents that reach your data through the MCP tools.
  Read each approval dialog: it names the agent, action, circle and sensitivity.
- **`ALFREDO_HITL_AUTO`** is honored only when `ALFREDO_TEST_MODE=1` (the test suite).
  Production ignores it and prints a warning, so an agent that can edit its own MCP
  environment cannot silently switch approvals off. The `remote` profile ignores it
  even in test mode. The `ui` profile is reserved for Studio and refused by the MCP server.
- **`ALFREDO_DB_KEY`** bypasses the credential store (headless Linux, tests). Anything
  that can read that environment, such as an MCP client config file, holds the master key.
  Alfredo warns once per process when it is used.
- **Key sources and recovery.** The master key is read from `ALFREDO_DB_KEY`, then
  `ALFREDO_KEY_FILE` (path to a file holding the key, refused on POSIX unless it is `0600`),
  then the OS credential store. Only the credential store ever gets a newly created key.
  `setup-agent` may forward the `ALFREDO_KEY_FILE` path to clients, never a key value.
  Without the key, the database and every backup are unreadable: save it once with
  `alfredo key export --out <file>` (typed confirmation, `0600` file) and keep it offline or
  in a password manager. `alfredo key import` checks that a key opens the database before
  storing it in the credential store. `alfredo export` writes **plaintext** (JSON or
  Markdown, `secret` memories only with `--include-secret`) and is recorded in the audit log.
- **Studio** has full access, including secret data, because it is operated by the
  owner. Anyone holding the session token (printed in your terminal and briefly in the
  browser history) has the same access until `alfredo ui` stops. Cookies are not isolated
  by port, so other servers on `localhost` receive the cookie: do not run untrusted local
  web servers next to it. `--insecure-expose` serves plain HTTP to the network: avoid it.
- **Audit log integrity**: the hash chain detects edited, inserted or deleted rows,
  except the newest rows being truncated. Record the head hash printed by
  `alfredo audit verify` outside the database to detect that. Someone holding the master
  key can rewrite the whole chain consistently.
- **Existence oracle on upsert**: refusing to update an out-of-scope entity with the same
  name and type reveals that such an entity exists (not its content or scope).
- **Embeddings** are computed by the provider you configure. With a local one (LM Studio,
  Ollama on loopback), any process that can talk to it sees the text being embedded. A remote
  provider needs an explicit opt-in and receives memory text up to `private` by default
  (`remote_max_sensitivity`), plus search queries. `secret` items are never embedded. See
  [docs/embeddings.md](docs/embeddings.md).

## Supported versions

Only the latest commit on `main` receives security fixes.
