# Embeddings

Alfredo combines keyword search (SQLite FTS5) with vector search (sqlite-vec). Vectors come
from an embedding model that you choose. Nothing is sent anywhere unless you pick a remote
provider and opt in.

## Providers

| Provider | Runs | Endpoint | Default model | API key |
| --- | --- | --- | --- | --- |
| `lmstudio` (default) | local | `http://127.0.0.1:1234/v1/embeddings` (OpenAI-compatible) | auto-detect, prefers EmbeddingGemma | none |
| `ollama` | local | `http://127.0.0.1:11434/api/embed` | `embeddinggemma` | none |
| `openai` | remote | `https://api.openai.com/v1/embeddings` | `text-embedding-3-small` (1536d) | `OPENAI_API_KEY` |
| `voyage` | remote | `https://ai.mongodb.com/v1/embeddings` | `voyage-4` (1024d) | `VOYAGE_API_KEY` |
| `openai-compatible` | depends on `--base-url` | `{base}/embeddings` | required | `ALFREDO_EMBEDDING_API_KEY` or `--api-key-env` |
| `none` | nothing to run | none | none | none |

- **`lmstudio`** is the default when nothing is configured. It truncates EmbeddingGemma to 512
  dimensions (Matryoshka), which keeps the database small.
- **`ollama`** is the other free local option: `ollama pull embeddinggemma`.
- **`voyage`**: Anthropic has no embedding model of its own and points to Voyage AI. Atlas model
  API keys use `https://ai.mongodb.com/v1` (the default). Legacy Voyage dashboard keys use
  `--base-url https://api.voyageai.com/v1`.
- **`openai-compatible`** covers any server speaking the OpenAI `/embeddings` shape: Mistral
  (`https://api.mistral.ai/v1`, `mistral-embed`), Together, Gemini's OpenAI layer, vLLM,
  llama.cpp server, Ollama's `/v1`. Add `--send-dimensions` only if the server supports the
  `dimensions` field.
- **`none`** turns semantic search off on purpose. Search uses FTS5, ACT-R and reranking only.
  Results say "keyword only" so nobody mistakes them for semantic hits.

`hash` also exists, for the test suite and the offline demo only. Its vectors are not semantic,
and `setup-agent` never forwards it to clients.

## Commands

```sh
uv run alfredo embeddings list     # providers, defaults, key env vars
uv run alfredo embeddings show     # resolved settings (with their source) and the identity stored in the DB
uv run alfredo embeddings set ...  # save ~/.alfredo/embeddings.json
uv run alfredo embeddings test     # live round trip with a fixed probe text: dimension, latency
uv run alfredo reindex             # rebuild FTS5 and every vector with the configured model
uv run alfredo status              # includes the index state (ok, empty, legacy, mismatch, disabled)
```

## Examples

```sh
# Ollama, EmbeddingGemma at 512d
uv run alfredo embeddings set --provider ollama --model embeddinggemma --dimensions 512

# LM Studio with another model and its recommended prompts
uv run alfredo embeddings set --provider lmstudio --model text-embedding-nomic-embed-text-v1.5 \
  --dimensions 768 --prompt-preset nomic

# Keyword search only
uv run alfredo embeddings set --provider none

# OpenAI (remote): key from the environment
export OPENAI_API_KEY=...
uv run alfredo embeddings set --provider openai --model text-embedding-3-large --dimensions 1024 --allow-remote

# Voyage AI (remote): key prompted and saved in the OS keyring
uv run alfredo embeddings set --provider voyage --model voyage-4-lite --dimensions 512 --store-api-key --allow-remote

# Any OpenAI-compatible API
uv run alfredo embeddings set --provider openai-compatible --base-url https://api.mistral.ai/v1 \
  --model mistral-embed --dimensions 1024 --api-key-env MISTRAL_API_KEY --allow-remote

uv run alfredo embeddings test && uv run alfredo reindex
```

`alfredo init --embeddings <provider>` runs the same code path and a live test.

## One vector space per database

Alfredo never mixes vectors from different models, and never falls back silently.

- The index identity (provider, model, dimension, prompt preset) is stored in the encrypted
  database. The vector table is created at the configured dimension.
- If the configured identity differs from the stored one, vector writes and semantic search
  fail with a message telling you to run `alfredo reindex`.
- `alfredo reindex` computes every new vector first. A provider failure leaves the old index
  intact. Then it recreates the table and records the new identity in one transaction.
- An unreachable provider is an error. Alfredo does not switch to another model.
- Vectors are truncated to the configured dimension and L2-normalized. A model that returns
  fewer dimensions than configured is an error, never zero-padded.
- With `none`, `reindex` rebuilds FTS5 and clears stored vectors. Switching from `none` to a
  provider needs a `reindex` to embed existing memories.

### Prompt presets

Some models expect a prefix on queries and documents. `--prompt-preset` accepts `auto`, `none`,
`embeddinggemma`, `nomic`, `e5`, `mxbai` and `qwen3`.

- `auto` picks the preset from the model name. It keeps raw text for EmbeddingGemma, so
  existing indexes stay valid.
- `embeddinggemma` enables Google's task prompts. It changes the vectors: run `reindex`.
- Voyage handles query and document types natively.

## Privacy

A provider is **remote** when its base URL is not a loopback address. That includes an Ollama
or LM Studio server on another machine.

- Remote providers need an explicit opt-in: `--allow-remote`, the confirmation in
  `alfredo embeddings set`, or `ALFREDO_EMBEDDING_ALLOW_REMOTE=1`. Without it, every embedding
  call is refused.
- Memory titles and contents up to `--remote-max-sensitivity` (default `private`) are sent.
  `sensitive` memories stay keyword-only unless you raise it to `sensitive`.
- `secret` memories are never embedded, by any provider, local or remote.
- Search queries are embedded too, so they reach the provider.
- API keys are read only from an environment variable or the OS keyring (service
  `alfredo.embeddings`, account = provider name). They never go to `embeddings.json`, the
  database, logs or error messages.

## Environment overrides

Environment variables override `embeddings.json`:

| Variable | Setting |
| --- | --- |
| `ALFREDO_EMBEDDING_PROVIDER` | provider |
| `ALFREDO_EMBEDDING_MODEL` | model id |
| `ALFREDO_EMBEDDING_BASE_URL` | base URL |
| `ALFREDO_EMBEDDING_DIMENSIONS` | stored dimension |
| `ALFREDO_EMBEDDING_PROMPT_PRESET` | prompt preset |
| `ALFREDO_EMBEDDING_ALLOW_REMOTE` | `1` to opt in to a remote provider |
| `ALFREDO_EMBEDDING_REMOTE_MAX_SENSITIVITY` | `public`, `private` or `sensitive` |
| `ALFREDO_EMBEDDING_API_KEY_ENV` | name of the variable holding the key |
| `ALFREDO_EMBEDDING_SEND_DIMENSIONS` | send `dimensions` to the API |
| `ALFREDO_EMBEDDING_API_KEY` | API key for `openai-compatible` |
| `ALFREDO_LMSTUDIO_URL`, `ALFREDO_LMSTUDIO_MODEL` | legacy, still honored for `lmstudio` |

`ALFREDO_EMBEDDING_BACKEND` is deprecated: use `ALFREDO_EMBEDDING_PROVIDER`.

Desktop apps start Alfredo with a minimal environment. Prefer `embeddings set` (a file) over
environment variables, or re-run `setup-agent` after changing them.
