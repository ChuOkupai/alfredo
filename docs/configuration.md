# Configuration

Alfredo makes no assumption about who you are. Everything personal lives in
`~/.alfredo/config.toml` (or `$ALFREDO_HOME/config.toml`), outside the repository.

- `alfredo init` creates or updates it (guided, or with flags).
- You can edit it by hand at any time. It is read at every start: restart MCP servers and
  Studio after a change.
- `alfredo config` prints the values in use. `alfredo doctor` validates the file.

Embedding settings live in a separate file, `embeddings.json`: see [embeddings.md](embeddings.md).

## Full example

```toml
user_name = "Alice"
conversation_lang = "en"
storage_lang = "en"
circles = ["pro", "friends", "family", "personal", "contacts", "finance", "health", "journal", "hobbies", "identity"]
default_circle = "personal"
remote_circles = ["pro", "hobbies"]
entity_types = ["person", "project", "org", "place", "activity", "skill", "life_event", "pet"]

[profiles.work]
circles = ["pro", "contacts"]

[profiles.coach]
circles = ["health", "hobbies", "journal"]
max_sensitivity = "private"
hitl_from = "sensitive"
write_actions = ["log_episode", "add_fact"]
```

## Top-level keys

| Key | Default | Meaning |
| --- | --- | --- |
| `user_name` | `"the user"` | How agents address you. The MCP instructions say "Alice's second brain" |
| `conversation_lang` | `"en"` | Language agents speak with you (ISO 639-1) |
| `storage_lang` | `"en"` | Default language memories are stored in (ISO 639-1) |
| `circles` | the ten circles above | Circles accepted on writes. An unknown circle is rejected |
| `default_circle` | `personal` if listed, else the first circle | Circle used when a write names none |
| `remote_circles` | none | Circles the `remote` profile (opt-in web chats) may see |
| `entity_types` | `person, project, org, place, activity, skill, life_event` | Entity types accepted on writes |
| `[profiles.<name>]` | none | Override a built-in profile or define a new one |

The MCP server instructions, the `alfredo_listen` and `alfredo_dream` prompts and the
`memory_get_profile` tool are generated from this file. Skills never hardcode a name or a
language.

## Circles

A circle is a life area: `pro`, `family`, `health`, `finance`... Every fact, episode, entity and
relation carries circles and a sensitivity.

- Names are lowercase letters, digits, `-` or `_`, up to 32 characters.
- **Entities and relations can be in several circles.** A colleague who is also a climbing
  partner can be in `pro` and `friends`. A work agent then sees the colleague and the work
  links, not the friendship.
- Facts and episodes have one circle each.
- Journal episodes go to `journal` when it exists, else to `default_circle`.
- To add a circle, append it to `circles` and restart. `ALFREDO_EXTRA_CIRCLES=a,b` adds
  circles temporarily without editing the file.
- `doctor` warns when memories use a circle that is missing from `config.toml`.
- `perso`, the old name of `personal`, is still read as `personal` with a warning. Update the
  file to silence it.

## Sensitivity levels

| Level | Typical content | Who sees it |
| --- | --- | --- |
| `public` | things you would put on a profile page | every profile in scope |
| `private` | everyday facts, work notes, friends | every profile in scope |
| `sensitive` | health, money, relationships | profiles allowed up to `sensitive`, after your approval |
| `secret` | identity numbers, anything you would lock in a safe | `full` profile and Studio only, approval every time |

`secret` items are never embedded, by any provider.

## Access profiles

A profile decides what an MCP client can see and write. Filters run in SQL **before**
retrieval: out-of-scope items never reach ranking, and agents get the same "not found" answer
for missing and forbidden items.

| Profile | Circles | Max sensitivity | Approval needed for | Writes |
| --- | --- | --- | --- | --- |
| `work` | `pro`, `identity`, `contacts` | `private` | `sensitive`, `secret` | all agent writes |
| `personal` | all | `sensitive` | `sensitive`, `secret` | all agent writes |
| `full` | all | `secret` | `sensitive`, `secret` | all agent writes |
| `remote` | `remote_circles` (none by default) | `private` | denied, no dialog | `log_episode`, `add_fact` |
| `ui` | all | `secret` | none | all (reserved for Studio) |

- `work` only keeps the circles from its list that you configured. If none exists, the MCP
  server refuses to start with it.
- `remote` is the only profile of the HTTP transport. See [remote.md](remote.md).
- `ui` is reserved for Alfredo Studio and cannot be configured or used by the MCP server.

### `[profiles.<name>]` tables

A table named like a built-in (`work`, `personal`, `full`, `remote`) overrides only the keys it
sets. Any other name defines a new profile. Profile names are lowercase letters, digits, `-`
or `_`.

| Key | Values | Default for a new profile |
| --- | --- | --- |
| `circles` | `"all"` or a non-empty list of configured circles | `"all"` |
| `max_sensitivity` | `public`, `private`, `sensitive`, `secret` | `private` |
| `hitl_from` | the lowest level that needs your approval | `sensitive` |
| `write_actions` | list of allowed writes (below) | all |

Write actions: `upsert_entity`, `link_entities`, `log_episode`, `add_fact`, `supersede_fact`,
plus the Studio-only edits `update_entity`, `merge_entities`, `edit_fact`, `delete_entity`,
`delete_relation`, `delete_fact`.

Rules for `remote`: set its circles with the top-level `remote_circles`, `max_sensitivity` can
not exceed `private`, and `write_actions` can only contain `log_episode` and `add_fact`.

Use a custom profile with `alfredo mcp --profile coach`, `alfredo search --profile coach` or
`alfredo export --profile coach`, or register it in a client with
`alfredo setup-agent --agent claude --profile coach`. `setup-agent` accepts the built-in
profiles and every `[profiles.<name>]` table, never `ui` (Studio only).

## Vocabulary

**Entity types.** Built in: `person`, `project`, `org`, `place`, `activity`, `skill`,
`life_event`. Add your own to `entity_types` (lowercase snake_case). Common synonyms are mapped
on input: `company`, `organization`, `team` become `org`; `city`, `country`, `venue` become
`place`; `hobby`, `sport` become `activity`; `event`, `milestone` become `life_event`; `human`,
`contact` become `person`.

**Relation types** are free-form and stored in lowercase snake_case (`Works At` becomes
`works_at`). Suggested: `knows`, `friend_of`, `family_of`, `partner_of`, `parent_of`,
`child_of`, `sibling_of`, `colleague_of`, `manager_of`, `mentor_of`, `works_at`, `works_on`,
`member_of`, `collaborates_with`, `practices`, `has_skill`, `lives_in`, `located_in`,
`part_of`, `related_to`.

## Languages

Memories are stored in `storage_lang` and tagged with a `lang` code. Agents use another code
only for quotes, proper nouns or when you ask. `alfredo import --lang` tags imported text
honestly; Alfredo does not translate.

## Schema migrations

The database schema is versioned with `PRAGMA user_version`. On start, Alfredo applies missing
steps in order:

| Version | Change |
| --- | --- |
| 1 | multi-circle entities and relations |
| 2 | audit log hash chain |
| 3 | `alfredo_meta` table (embedding identity) |
| 4 | rename circle `perso` to `personal` |
| 5 | normalize entity types (aliases, snake_case) |
| 6 | audit log `hitl` column (`approved`, `denied`), existing hashes unchanged |

- Before migrating a database that holds data, Alfredo writes
  `backups/alfredo-pre-migration-v<from>-to-v<to>-<timestamp>.db`.
- A database written by a newer Alfredo (schema version above the one this release knows) is
  never opened: every command stops with a clear error, `alfredo doctor` fails, and
  `alfredo restore` refuses a backup with a newer schema. Upgrade Alfredo instead.
- `alfredo doctor` shows the schema version and pending migrations.
- `alfredo restore` accepts an older backup: it is migrated on the next start, after the same
  automatic backup.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `ALFREDO_HOME` | `~/.alfredo` | Data folder (database, settings, backups, media) |
| `ALFREDO_BACKUP_DIR` | iCloud Drive (macOS), OneDrive (Windows), none (Linux) | Target of `backup --cloud` |
| `ALFREDO_KEY_FILE` | unset | File holding the master key, `0600` on POSIX. Read when `ALFREDO_DB_KEY` is unset, before the credential store |
| `ALFREDO_DB_KEY` | unset | Master key in the environment. Anything that can read the environment can decrypt the database |
| `ALFREDO_EXTRA_CIRCLES` | unset | Comma-separated circles accepted on top of `circles` |
| `ALFREDO_DEBUG` | unset | `1` shows full tracebacks (same as `alfredo --debug`) |
| `ALFREDO_EMBEDDING_*` | unset | See [embeddings.md](embeddings.md) |
| `CODEX_HOME` | `~/.codex` | Where `setup-agent --agent codex` finds `config.toml` |
| `ALFREDO_TEST_MODE`, `ALFREDO_HITL_AUTO` | unset | Test suite only. `ALFREDO_HITL_AUTO` is ignored unless `ALFREDO_TEST_MODE=1` |
