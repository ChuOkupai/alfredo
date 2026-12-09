"""Pluggable embedding providers (LM Studio, Ollama, OpenAI, Voyage AI, any OpenAI-compatible API).

Design rules:
- No silent fallback: a provider that fails raises, it never degrades to another model.
- One vector space per database: the identity (provider, model, dim, prompts) is fingerprinted
  and persisted in the DB; any mismatch blocks vector writes and search until `alfredo reindex`.
- API keys are read only from environment variables or the OS keyring. They are never written
  to the settings file, the database, logs, or error messages.
- Remote providers (any non-loopback host) require an explicit opt-in and, by default, never
  receive `sensitive` or `secret` memories (those stay FTS-only).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Protocol, Sequence
from urllib.parse import urlparse

import httpx
import numpy as np

from alfredo.config import DEFAULT_EMBEDDING_DIM, SENSITIVITY_ORDER, AlfredoConfig
from alfredo.platform_support import restrict_permissions

EmbedKind = Literal["query", "document"]

SETTINGS_FILENAME = "embeddings.json"
KEYRING_SERVICE = "alfredo.embeddings"
GENERIC_API_KEY_ENV = "ALFREDO_EMBEDDING_API_KEY"
LOCAL_TIMEOUT_S = 60.0
REMOTE_TIMEOUT_S = 30.0
BATCH_SIZE = 32


# ----------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------
class EmbeddingUnavailableError(RuntimeError):
    """Raised when the configured embedding provider cannot produce vectors."""


class EmbeddingConfigError(EmbeddingUnavailableError):
    """Raised when the embedding configuration is invalid or not allowed (e.g. remote not opted in)."""


class EmbeddingMismatchError(EmbeddingUnavailableError):
    """Raised when the configured embedding identity differs from the one stored in the database."""


# ----------------------------------------------------------------------
# Provider catalog
# ----------------------------------------------------------------------
# Explicit FTS-only mode. Selected only by configuration, never as a fallback.
NO_PROVIDER = "none"
SEMANTIC_DISABLED_MESSAGE = "semantic search disabled (provider none)"

@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    default_base_url: str
    default_model: str
    api_key_env: str | None  # None means no key needed
    key_required: bool
    supports_dimensions_param: bool
    native_input_type: bool  # provider handles query/document itself (Voyage input_type)
    notes: str


PROVIDERS: dict[str, ProviderSpec] = {
    "lmstudio": ProviderSpec(
        name="lmstudio",
        label="LM Studio (local, OpenAI-compatible /v1/embeddings)",
        default_base_url="http://127.0.0.1:1234/v1",
        default_model="",  # auto-detect a loaded embedding model, preferring EmbeddingGemma
        api_key_env=None,
        key_required=False,
        supports_dimensions_param=False,
        native_input_type=False,
        notes="Default. Matryoshka truncation is done client side.",
    ),
    "ollama": ProviderSpec(
        name="ollama",
        label="Ollama (local, native /api/embed)",
        default_base_url="http://127.0.0.1:11434",
        default_model="embeddinggemma",
        api_key_env=None,
        key_required=False,
        supports_dimensions_param=True,
        native_input_type=False,
        notes="Uses /api/embed with the `dimensions` field. Ollama also serves /v1/embeddings (use openai-compatible).",
    ),
    "openai": ProviderSpec(
        name="openai",
        label="OpenAI (remote)",
        default_base_url="https://api.openai.com/v1",
        default_model="text-embedding-3-small",
        api_key_env="OPENAI_API_KEY",
        key_required=True,
        supports_dimensions_param=True,
        native_input_type=False,
        notes="`dimensions` is honored by text-embedding-3-* models only.",
    ),
    "voyage": ProviderSpec(
        name="voyage",
        label="Voyage AI by MongoDB (remote, recommended by Anthropic)",
        default_base_url="https://ai.mongodb.com/v1",
        default_model="voyage-4",
        api_key_env="VOYAGE_API_KEY",
        key_required=True,
        supports_dimensions_param=True,
        native_input_type=True,
        notes="Atlas model API keys use https://ai.mongodb.com/v1; legacy Voyage platform keys use https://api.voyageai.com/v1.",
    ),
    "openai-compatible": ProviderSpec(
        name="openai-compatible",
        label="Any OpenAI-compatible /embeddings API (Mistral, Together, Gemini, vLLM, Ollama /v1...)",
        default_base_url="",
        default_model="",
        api_key_env=GENERIC_API_KEY_ENV,
        key_required=False,
        supports_dimensions_param=False,  # opt in with send_dimensions=true
        native_input_type=False,
        notes="Requires base_url and model. Set send_dimensions=true if the server supports `dimensions`.",
    ),
    "none": ProviderSpec(
        name="none",
        label="None (keyword search only: semantic search disabled)",
        default_base_url="",
        default_model="",
        api_key_env=None,
        key_required=False,
        supports_dimensions_param=False,
        native_input_type=False,
        notes="Explicit FTS-only mode: no vectors are written, search uses FTS5 + ACT-R + rerank.",
    ),
    "hash": ProviderSpec(
        name="hash",
        label="Deterministic hash (TEST ONLY, not semantic)",
        default_base_url="",
        default_model="blake2b-hash",
        api_key_env=None,
        key_required=False,
        supports_dimensions_param=True,
        native_input_type=False,
        notes="For the test suite only (ALFREDO_EMBEDDING_BACKEND=hash).",
    ),
}

# Native output size of well-known models (used to pick a default stored dimension).
KNOWN_MODEL_DIMS: dict[str, int] = {
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    "voyage-4-large": 1024,
    "voyage-4": 1024,
    "voyage-4-lite": 1024,
    "voyage-code-4": 1024,
    "voyage-3-large": 1024,
    "voyage-3.5": 1024,
    "voyage-3.5-lite": 1024,
    "voyage-code-3": 1024,
    "voyage-finance-2": 1024,
    "voyage-law-2": 1024,
    "mistral-embed": 1024,
    "nomic-embed-text": 768,
    "mxbai-embed-large": 1024,
    "bge-m3": 1024,
    "all-minilm": 384,
    "gemini-embedding-001": 3072,
}

# Voyage models that accept output_dimension (256, 512, 1024, 2048).
VOYAGE_FLEXIBLE_DIM_PREFIXES = (
    "voyage-4",
    "voyage-code-4",
    "voyage-3-large",
    "voyage-3.5",
    "voyage-code-3",
)
VOYAGE_ALLOWED_DIMS = (256, 512, 1024, 2048)

# Query/document prompt presets. "none" keeps raw text (historical Alfredo behavior).
PROMPT_PRESETS: dict[str, tuple[str, str]] = {
    "none": ("", ""),
    # Google EmbeddingGemma model card task prompts (opt in, requires reindex).
    "embeddinggemma": ("task: search result | query: ", "title: none | text: "),
    "nomic": ("search_query: ", "search_document: "),
    "e5": ("query: ", "passage: "),
    "mxbai": ("Represent this sentence for searching relevant passages: ", ""),
    "qwen3": (
        "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: ",
        "",
    ),
}


def resolve_prompt_preset(preset: str, model: str, spec: ProviderSpec) -> str:
    """Resolve 'auto' to a concrete preset for the model."""
    if preset != "auto":
        if preset not in PROMPT_PRESETS:
            raise EmbeddingConfigError(
                f"Unknown prompt preset '{preset}'. Valid: auto, {', '.join(PROMPT_PRESETS)}"
            )
        return preset
    if spec.native_input_type:
        return "none"  # provider applies its own query/document prompts
    low = model.lower()
    if "embeddinggemma" in low:
        # Keep historical behavior (raw text) so existing databases stay valid.
        return "none"
    if "nomic-embed" in low:
        return "nomic"
    if re.search(r"(^|[-/_])e5([-_]|$)", low):
        return "e5"
    if "mxbai-embed" in low:
        return "mxbai"
    if "qwen3-embedding" in low:
        return "qwen3"
    return "none"


def default_dimensions(provider: str, model: str) -> int | None:
    if provider == "hash":
        return DEFAULT_EMBEDDING_DIM
    low = model.lower()
    if provider == "lmstudio" and not model:
        return DEFAULT_EMBEDDING_DIM  # auto-detected EmbeddingGemma, historical 512d truncation
    if "embeddinggemma" in low:
        return DEFAULT_EMBEDDING_DIM
    base = low.split("/")[-1].split(":")[0]
    return KNOWN_MODEL_DIMS.get(base)


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
@dataclass
class EmbeddingSettings:
    provider: str = "lmstudio"
    model: str = ""
    base_url: str = ""
    dimensions: int | None = None
    prompt_preset: str = "auto"
    allow_remote: bool = False
    remote_max_sensitivity: str = "private"
    api_key_env: str = ""
    send_dimensions: bool | None = None
    sources: dict[str, str] = field(default_factory=dict, compare=False, repr=False)

    @property
    def spec(self) -> ProviderSpec:
        if self.provider not in PROVIDERS:
            raise EmbeddingConfigError(
                f"Unknown embedding provider '{self.provider}'. Valid: {', '.join(PROVIDERS)}"
            )
        return PROVIDERS[self.provider]

    @property
    def effective_base_url(self) -> str:
        return (self.base_url or self.spec.default_base_url).rstrip("/")

    @property
    def effective_model(self) -> str:
        return self.model or self.spec.default_model

    @property
    def effective_dimensions(self) -> int | None:
        return self.dimensions or default_dimensions(self.provider, self.effective_model)

    @property
    def effective_api_key_env(self) -> str | None:
        return self.api_key_env or self.spec.api_key_env

    @property
    def effective_send_dimensions(self) -> bool:
        if self.send_dimensions is not None:
            return self.send_dimensions
        if not self.spec.supports_dimensions_param:
            return False
        model = self.effective_model.lower()
        if self.provider == "openai":
            return model.startswith("text-embedding-3")
        if self.provider == "voyage":
            return model.startswith(VOYAGE_FLEXIBLE_DIM_PREFIXES)
        return True

    @property
    def semantic_enabled(self) -> bool:
        """False only for the explicit `none` provider (FTS-only mode)."""
        return self.provider != NO_PROVIDER

    @property
    def is_remote(self) -> bool:
        if self.provider in ("hash", NO_PROVIDER):
            return False
        return not is_loopback_url(self.effective_base_url)

    @property
    def max_embed_sensitivity(self) -> str:
        """Highest sensitivity level whose text may be sent to this provider."""
        if self.is_remote:
            return self.remote_max_sensitivity
        return "sensitive"  # 'secret' is never embedded, even locally

    def to_file_dict(self) -> dict:
        data = asdict(self)
        data.pop("sources", None)
        return data

    def validate(self) -> None:
        spec = self.spec
        if self.remote_max_sensitivity not in SENSITIVITY_ORDER:
            raise EmbeddingConfigError(
                f"remote_max_sensitivity must be one of {list(SENSITIVITY_ORDER)}"
            )
        if self.provider == "openai-compatible":
            if not self.base_url:
                raise EmbeddingConfigError("Provider 'openai-compatible' requires base_url.")
            if not self.model:
                raise EmbeddingConfigError("Provider 'openai-compatible' requires model.")
        if self.dimensions is not None and self.dimensions <= 0:
            raise EmbeddingConfigError("dimensions must be a positive integer.")
        if self.provider == "voyage" and self.effective_send_dimensions:
            dim = self.effective_dimensions
            if dim not in VOYAGE_ALLOWED_DIMS:
                raise EmbeddingConfigError(
                    f"Voyage output_dimension must be one of {VOYAGE_ALLOWED_DIMS}, got {dim}."
                )
        resolve_prompt_preset(self.prompt_preset, self.effective_model, spec)


def is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost",) or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def settings_path(config: AlfredoConfig) -> Path:
    return config.home_dir / SETTINGS_FILENAME


def _env_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


_FILE_FIELDS = (
    "provider",
    "model",
    "base_url",
    "dimensions",
    "prompt_preset",
    "allow_remote",
    "remote_max_sensitivity",
    "api_key_env",
    "send_dimensions",
)

_ENV_FIELDS: dict[str, str] = {
    "provider": "ALFREDO_EMBEDDING_PROVIDER",
    "model": "ALFREDO_EMBEDDING_MODEL",
    "base_url": "ALFREDO_EMBEDDING_BASE_URL",
    "dimensions": "ALFREDO_EMBEDDING_DIMENSIONS",
    "prompt_preset": "ALFREDO_EMBEDDING_PROMPT_PRESET",
    "allow_remote": "ALFREDO_EMBEDDING_ALLOW_REMOTE",
    "remote_max_sensitivity": "ALFREDO_EMBEDDING_REMOTE_MAX_SENSITIVITY",
    "api_key_env": "ALFREDO_EMBEDDING_API_KEY_ENV",
    "send_dimensions": "ALFREDO_EMBEDDING_SEND_DIMENSIONS",
}


def _coerce(name: str, value):
    if value is None:
        return None
    if name == "dimensions":
        return int(value) if str(value).strip() else None
    if name in ("allow_remote",):
        return value if isinstance(value, bool) else _env_bool(str(value))
    if name == "send_dimensions":
        if isinstance(value, bool):
            return value
        return None if str(value).strip() == "" else _env_bool(str(value))
    return str(value)


def load_settings_file(config: AlfredoConfig) -> dict:
    path = settings_path(config)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EmbeddingConfigError(f"Invalid embedding settings file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise EmbeddingConfigError(f"Invalid embedding settings file {path}: expected an object.")
    return {k: v for k, v in data.items() if k in _FILE_FIELDS}


def save_settings_file(config: AlfredoConfig, settings: EmbeddingSettings) -> Path:
    settings.validate()
    path = settings_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings.to_file_dict(), indent=2) + "\n", encoding="utf-8")
    restrict_permissions(tmp)  # 0600 like config.toml, before it takes the final name
    tmp.replace(path)
    return path


def resolve_settings(config: AlfredoConfig) -> EmbeddingSettings:
    """Resolve settings. Precedence: test hash mode > ALFREDO_EMBEDDING_* env > settings file > legacy config."""
    if config.embedding_backend == "hash":
        s = EmbeddingSettings(provider="hash")
        s.sources["provider"] = "ALFREDO_EMBEDDING_BACKEND=hash"
        dims = os.environ.get("ALFREDO_EMBEDDING_DIMENSIONS")
        if dims:
            s.dimensions = int(dims)
            s.sources["dimensions"] = "env"
        return s

    values: dict = {}
    sources: dict[str, str] = {}
    file_values = load_settings_file(config)
    for k, v in file_values.items():
        values[k] = _coerce(k, v)
        sources[k] = "file"
    for k, env_name in _ENV_FIELDS.items():
        raw = os.environ.get(env_name)
        if raw is not None and raw != "":
            values[k] = _coerce(k, raw)
            sources[k] = f"env:{env_name}"

    if "provider" not in values:
        values["provider"] = config.embedding_backend or "lmstudio"
        sources["provider"] = "default"

    # Legacy LM Studio settings (ALFREDO_LMSTUDIO_URL / ALFREDO_LMSTUDIO_MODEL) keep working.
    if values["provider"] == "lmstudio":
        if "base_url" not in values and config.lmstudio_url:
            values["base_url"] = config.lmstudio_url
            sources["base_url"] = "legacy:ALFREDO_LMSTUDIO_URL"
        if "model" not in values and config.lmstudio_model:
            values["model"] = config.lmstudio_model
            sources["model"] = "legacy:ALFREDO_LMSTUDIO_MODEL"

    s = EmbeddingSettings(**{k: v for k, v in values.items() if v is not None})
    s.sources = sources
    return s


# ----------------------------------------------------------------------
# Secrets
# ----------------------------------------------------------------------
def get_api_key(settings: EmbeddingSettings) -> tuple[str | None, str]:
    """Return (key, source_description). The key itself must never be printed or logged."""
    env_name = settings.effective_api_key_env
    candidates = [n for n in (env_name, GENERIC_API_KEY_ENV) if n]
    for name in dict.fromkeys(candidates):
        val = os.environ.get(name)
        if val:
            return val, f"env:{name}"
    try:
        import keyring

        val = keyring.get_password(KEYRING_SERVICE, settings.provider)
        if val:
            return val, f"keyring:{KEYRING_SERVICE}/{settings.provider}"
    except Exception:
        pass
    return None, "missing"


def store_api_key(provider: str, key: str) -> str:
    import keyring

    keyring.set_password(KEYRING_SERVICE, provider, key)
    return f"keyring:{KEYRING_SERVICE}/{provider}"


# ----------------------------------------------------------------------
# Identity
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class EmbeddingIdentity:
    provider: str
    model: str
    dim: int
    prompt_preset: str

    @property
    def fingerprint(self) -> str:
        q, d = PROMPT_PRESETS[self.prompt_preset]
        payload = json.dumps(
            {"provider": self.provider, "model": self.model, "dim": self.dim, "q": q, "d": d},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def as_meta(self) -> dict[str, str]:
        return {
            "embedding.provider": self.provider,
            "embedding.model": self.model,
            "embedding.dim": str(self.dim),
            "embedding.prompt_preset": self.prompt_preset,
            "embedding.fingerprint": self.fingerprint,
        }

    def label(self) -> str:
        return f"{self.provider}:{self.model} ({self.dim}d, prompts={self.prompt_preset})"


# ----------------------------------------------------------------------
# Vector helpers
# ----------------------------------------------------------------------
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.-]{1,}")


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def fit_vector(raw: Sequence[float], dim: int, *, source: str) -> list[float]:
    """Matryoshka-truncate to `dim` and L2-normalize. A shorter vector is an error, never padded."""
    arr = np.asarray(raw, dtype=np.float32)
    if arr.ndim != 1 or arr.shape[0] < dim:
        raise EmbeddingUnavailableError(
            f"{source} returned a {arr.shape[0] if arr.ndim == 1 else arr.shape}-dim vector, "
            f"but {dim} dimensions are configured. Lower `dimensions` or pick another model."
        )
    if arr.shape[0] > dim:
        arr = arr[:dim]
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 1e-8:
        raise EmbeddingUnavailableError(f"{source} returned a zero or invalid vector.")
    arr /= norm
    return arr.tolist()


def hash_embedding(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    """Deterministic embedding strictly reserved for explicit test mode."""
    vec = np.zeros(dim, dtype=np.float32)
    for tok in TOKEN_RE.findall(normalize_text(text)):
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "little")
        idx = h % dim
        sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
        vec[idx] += sign * 1.5
    l2 = float(np.linalg.norm(vec))
    if l2 > 1e-8:
        vec /= l2
    return vec.tolist()


# ----------------------------------------------------------------------
# Providers
# ----------------------------------------------------------------------
class EmbeddingProvider(Protocol):
    name: str
    model: str
    dim: int

    def embed(self, texts: Sequence[str], kind: EmbedKind = "document") -> list[list[float]]: ...


def _safe_error_body(resp: httpx.Response) -> str:
    try:
        text = resp.text
    except Exception:
        return ""
    text = " ".join(text.split())
    return text[:200]


class _HTTPProvider:
    """Shared HTTP plumbing for all network providers."""

    def __init__(self, settings: EmbeddingSettings, client: httpx.Client | None = None) -> None:
        settings.validate()
        self.settings = settings
        self.name = settings.provider
        self.base_url = settings.effective_base_url
        dim = settings.effective_dimensions
        if dim is None:
            raise EmbeddingConfigError(
                f"Unknown output dimension for model '{settings.effective_model}'. "
                "Set it explicitly: `alfredo embeddings set --dimensions N` or ALFREDO_EMBEDDING_DIMENSIONS."
            )
        self.dim = dim
        self.model = settings.effective_model
        self.prompt_preset = resolve_prompt_preset(
            settings.prompt_preset, self.model, settings.spec
        )
        self._api_key: str | None = None
        if settings.spec.api_key_env is not None:
            key, _ = get_api_key(settings)
            if key is None and settings.spec.key_required:
                raise EmbeddingConfigError(
                    f"No API key for provider '{settings.provider}'. Export "
                    f"{settings.effective_api_key_env} or run `alfredo embeddings set --provider "
                    f"{settings.provider} --store-api-key` (OS keyring)."
                )
            self._api_key = key
        timeout = REMOTE_TIMEOUT_S if settings.is_remote else LOCAL_TIMEOUT_S
        # Local servers must bypass system proxies: on Windows the "<local>" bypass rule
        # does not cover 127.0.0.1, so a corporate proxy could intercept LM Studio calls.
        self._client = client or httpx.Client(timeout=timeout, trust_env=settings.is_remote)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _apply_prompt(self, texts: Sequence[str], kind: EmbedKind) -> list[str]:
        q, d = PROMPT_PRESETS[self.prompt_preset]
        prefix = q if kind == "query" else d
        return [f"{prefix}{t}" for t in texts]

    def _post(self, url: str, body: dict) -> dict:
        try:
            resp = self._client.post(url, json=body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailableError(
                f"{self.name} embedding request to {url} failed: {type(exc).__name__}: {exc}"
            ) from exc
        if resp.status_code >= 400:
            raise EmbeddingUnavailableError(
                f"{self.name} embedding request to {url} failed with HTTP {resp.status_code}: "
                f"{_safe_error_body(resp)}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EmbeddingUnavailableError(f"{self.name} returned non-JSON from {url}.") from exc

    def _fit_all(self, vectors: list, expected: int) -> list[list[float]]:
        if len(vectors) != expected:
            raise EmbeddingUnavailableError(
                f"{self.name} returned {len(vectors)} vectors for {expected} inputs."
            )
        return [fit_vector(v, self.dim, source=f"{self.name}:{self.model}") for v in vectors]

    def embed(self, texts: Sequence[str], kind: EmbedKind = "document") -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH_SIZE):
            out.extend(self._embed_batch(list(texts[i : i + BATCH_SIZE]), kind))
        return out

    def _embed_batch(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        raise NotImplementedError

    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.dim, self.prompt_preset)


class OpenAICompatibleProvider(_HTTPProvider):
    """POST {base_url}/embeddings with the OpenAI request/response shape."""

    def _embed_batch(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        body: dict = {"model": self.model, "input": self._apply_prompt(texts, kind)}
        if self.settings.effective_send_dimensions:
            body["dimensions"] = self.dim
        data = self._post(f"{self.base_url}/embeddings", body)
        try:
            items = sorted(data["data"], key=lambda it: it.get("index", 0))
            vectors = [it["embedding"] for it in items]
        except (KeyError, TypeError) as exc:
            raise EmbeddingUnavailableError(
                f"{self.name} returned an unexpected embeddings payload."
            ) from exc
        return self._fit_all(vectors, len(texts))


class OpenAIProvider(OpenAICompatibleProvider):
    pass


class LMStudioProvider(OpenAICompatibleProvider):
    """LM Studio local server. Auto-detects a loaded embedding model when none is configured."""

    def __init__(self, settings: EmbeddingSettings, client: httpx.Client | None = None) -> None:
        super().__init__(settings, client)
        self._resolved = bool(settings.model)

    def _detect_model(self) -> None:
        url = f"{self.base_url}/models"
        try:
            resp = self._client.get(url, timeout=3.0)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            raise EmbeddingUnavailableError(
                f"LM Studio is unreachable at {self.base_url}. Start the LM Studio local server "
                "with an embedding model loaded."
            ) from exc
        models = [m.get("id", "") for m in payload.get("data", []) if m.get("id")]
        chosen = ""
        for m in models:
            low = m.lower()
            if "embeddinggemma" in low or ("gemma" in low and "embed" in low):
                chosen = m
                break
        if not chosen:
            chosen = next((m for m in models if "embed" in m.lower()), "")
        if not chosen:
            raise EmbeddingUnavailableError(
                f"No embedding model found in LM Studio at {self.base_url}. Loaded models: {models}"
            )
        self.model = chosen
        self.prompt_preset = resolve_prompt_preset(
            self.settings.prompt_preset, chosen, self.settings.spec
        )
        self._resolved = True

    def ensure_ready(self) -> None:
        if not self._resolved:
            self._detect_model()

    def _embed_batch(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        self.ensure_ready()
        return super()._embed_batch(texts, kind)

    def identity(self) -> EmbeddingIdentity:
        self.ensure_ready()
        return super().identity()


class OllamaProvider(_HTTPProvider):
    """Ollama native POST {base_url}/api/embed -> {"embeddings": [[...], ...]}."""

    def _embed_batch(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        body: dict = {"model": self.model, "input": self._apply_prompt(texts, kind)}
        if self.settings.effective_send_dimensions:
            body["dimensions"] = self.dim
        data = self._post(f"{self.base_url}/api/embed", body)
        vectors = data.get("embeddings")
        if not isinstance(vectors, list):
            raise EmbeddingUnavailableError("Ollama returned an unexpected embeddings payload.")
        return self._fit_all(vectors, len(texts))


class VoyageProvider(_HTTPProvider):
    """Voyage AI POST {base_url}/embeddings with native input_type=query|document."""

    def _embed_batch(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        body: dict = {
            "model": self.model,
            "input": self._apply_prompt(texts, kind),
            "input_type": kind,
            "truncation": True,
        }
        if self.settings.effective_send_dimensions:
            body["output_dimension"] = self.dim
        data = self._post(f"{self.base_url}/embeddings", body)
        try:
            items = sorted(data["data"], key=lambda it: it.get("index", 0))
            vectors = [it["embedding"] for it in items]
        except (KeyError, TypeError) as exc:
            raise EmbeddingUnavailableError("Voyage returned an unexpected embeddings payload.") from exc
        return self._fit_all(vectors, len(texts))


class NoEmbeddingProvider:
    """Provider `none`: semantic search is disabled on purpose. Never used as a fallback."""

    def __init__(self, settings: EmbeddingSettings) -> None:
        self.settings = settings
        self.name = NO_PROVIDER
        self.model = ""
        self.dim = 0
        self.prompt_preset = "none"

    def embed(self, texts: Sequence[str], kind: EmbedKind = "document") -> list[list[float]]:
        raise EmbeddingUnavailableError(SEMANTIC_DISABLED_MESSAGE)

    def identity(self) -> EmbeddingIdentity:
        raise EmbeddingUnavailableError(SEMANTIC_DISABLED_MESSAGE)


class HashProvider:
    """Deterministic, non-semantic provider for tests only."""

    def __init__(self, settings: EmbeddingSettings) -> None:
        self.settings = settings
        self.name = "hash"
        self.model = PROVIDERS["hash"].default_model
        self.dim = settings.effective_dimensions or DEFAULT_EMBEDDING_DIM
        self.prompt_preset = "none"

    def embed(self, texts: Sequence[str], kind: EmbedKind = "document") -> list[list[float]]:
        return [hash_embedding(t, self.dim) for t in texts]

    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.dim, self.prompt_preset)


_PROVIDER_CLASSES = {
    "lmstudio": LMStudioProvider,
    "ollama": OllamaProvider,
    "openai": OpenAIProvider,
    "voyage": VoyageProvider,
    "openai-compatible": OpenAICompatibleProvider,
}


def build_provider(settings: EmbeddingSettings, client: httpx.Client | None = None):
    """Instantiate the configured provider. Raises (never falls back) on invalid config."""
    settings.validate()
    if settings.provider == "hash":
        return HashProvider(settings)
    if settings.provider == NO_PROVIDER:
        return NoEmbeddingProvider(settings)
    if settings.is_remote and not settings.allow_remote:
        raise EmbeddingConfigError(
            f"Embedding provider '{settings.provider}' at {settings.effective_base_url} is remote: "
            "memory text would leave this machine. Opt in explicitly with "
            "`alfredo embeddings set --allow-remote` or ALFREDO_EMBEDDING_ALLOW_REMOTE=1."
        )
    cls = _PROVIDER_CLASSES[settings.provider]
    return cls(settings, client)


def probe(provider, text: str = "Alfredo embedding probe.") -> dict:
    """Live round trip used by `alfredo embeddings test`. Sends only the fixed probe text."""
    t0 = time.perf_counter()
    q = provider.embed([text], kind="query")[0]
    t1 = time.perf_counter()
    d = provider.embed([text], kind="document")[0]
    t2 = time.perf_counter()
    return {
        "identity": provider.identity(),
        "dim": len(q),
        "query_latency_ms": round((t1 - t0) * 1000, 1),
        "document_latency_ms": round((t2 - t1) * 1000, 1),
        "norm": round(float(np.linalg.norm(np.asarray(q))), 4),
        "query_document_cosine": round(float(np.dot(np.asarray(q), np.asarray(d))), 4),
    }


__all__ = [
    "EmbedKind",
    "EmbeddingConfigError",
    "EmbeddingIdentity",
    "EmbeddingMismatchError",
    "EmbeddingProvider",
    "EmbeddingSettings",
    "EmbeddingUnavailableError",
    "NO_PROVIDER",
    "PROMPT_PRESETS",
    "SEMANTIC_DISABLED_MESSAGE",
    "PROVIDERS",
    "build_provider",
    "fit_vector",
    "get_api_key",
    "hash_embedding",
    "is_loopback_url",
    "load_settings_file",
    "probe",
    "resolve_settings",
    "save_settings_file",
    "settings_path",
    "store_api_key",
]
