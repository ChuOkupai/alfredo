# Importing memories

`alfredo import` loads an existing memory export into the encrypted database:

```bash
uv run alfredo import --format claude-memory ~/exports/claude_memories.json
uv run alfredo import --format perplexity ~/exports/perplexity_memories.json --lang fr
uv run alfredo import --format json ~/exports/alfredo.json
uv run alfredo import --format markdown ~/notes/about-me.md --mapping ~/private/mapping.toml
```

Nothing personal is hardcoded in Alfredo. Routing rules (entity names, circles, sensitivity,
noise filters) come from an optional mapping file that you keep **outside the repository**.
By default Alfredo reads `~/.alfredo/import_mapping.toml` (or `$ALFREDO_HOME/import_mapping.toml`)
when it exists; `--mapping` points to another file.

## Language

Imported facts and entities are tagged with a language code chosen in this order:

1. `lang` on an individual fact (generic JSON format only);
2. `--lang` on the command line (the language the export is written in);
3. `[defaults] lang` in the mapping file;
4. `storage_lang` from `~/.alfredo/config.toml` (default `en`).

Alfredo does not translate. If an export is written in another language than your storage
language, pass `--lang` so the tag is honest, then run `/alfredo-dream` to normalize the facts.

## Formats

### `claude-memory`

```json
{
  "exported_at": "2026-01-15T10:00:00+00:00",
  "memories": [
    {
      "name": "acme-launch",
      "description": "Customer portal for Acme Corp",
      "category": "work",
      "items": ["Acme Launch ships in Q3.", "Bob owns the billing module."]
    }
  ]
}
```

Each memory becomes an entity (named after the `[dossiers.<name>]` rule, else the title-cased
`name`) and each item becomes a fact linked to it. When a user entity is known (see `[user]`
below, or `user_name` in `config.toml`), each entity is linked to it.

### `perplexity`

```json
{
  "memories": [
    {
      "memory_key": "bio.home_city",
      "display_key": "bio.home_city",
      "display_key_pretty": "Bio",
      "display_value": "Lives in Springfield",
      "updated_at": "2026-02-01T00:00:00+00:00"
    }
  ]
}
```

Each memory becomes a fact. `display_key_pretty` is the category used for routing: built-in
defaults map common categories (`Bio`, `Work`, `Finance`, `Health`, `Hobbies`, ...) to circles
and sensitivity levels, and `[categories.<Name>]` overrides them.

### `json` (generic Alfredo schema)

```json
{
  "entities": [
    {"name": "Bob", "entity_type": "person", "summary": "Fictional colleague",
     "circles": ["pro", "friends"], "sensitivity": "private", "link_to_user": true}
  ],
  "facts": [
    {"title": "Bob", "content": "Bob works at ExampleCo.", "entity": "Bob",
     "category": "work", "circle": "pro", "sensitivity": "private",
     "valid_from": "2026-01-01T00:00:00+00:00", "is_core": false, "lang": "en"},
    {"title": "Home", "content": "Alice lives in Springfield.", "entity": "@user", "category": "Bio"}
  ]
}
```

Every field except `content` (facts) and `name` (entities) is optional. `"entity": "@user"`
links the fact to the user entity.

### `markdown`

```markdown
# Work
- Leads the Rocket project at Acme Corp

## Health
1. Runs twice a week
```

Headings set the current section (used as title and category for routing); bullet and
numbered items become facts.

## Mapping file (fictitious example)

```toml
# ~/.alfredo/import_mapping.toml  (never commit this file)

[defaults]
circle = "personal"       # used when nothing else matches
sensitivity = "private"
entity_type = "activity"
# lang = "fr"             # language of your exports, if not the storage language

[user]
entity = "Alice"          # root person entity; defaults to user_name from config.toml
summary = "Primary user of this Alfredo instance."

# claude-memory dossiers, keyed by the memory `name`
[dossiers.profile]
entity = "@user"          # attach these facts to the user entity
circle = "identity"
core = true

[dossiers.acme-launch]
entity = "Acme Launch"
entity_type = "project"   # person, project, org, place, activity, skill, life_event
circle = "pro"
sensitivity = "private"
core = true

[dossiers.exampleco]
entity = "ExampleCo"
entity_type = "org"
circle = "pro"

# Category routing (Perplexity category, Markdown heading, JSON fact category)
[categories.Finance]
circle = "finance"
sensitivity = "secret"

[categories."Side Projects"]
circle = "hobbies"
sensitivity = "public"

# Entries to skip (exact memory keys and case-insensitive regular expressions)
[noise]
keys = ["misc.shopping_list"]
patterns = ["grocery list", "parking spot"]
```
