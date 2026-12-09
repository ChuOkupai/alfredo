"""Embedding engine facade (pluggable providers, no silent fallback) + reranking & ACT-R decay."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Sequence

from alfredo.config import AlfredoConfig, DEFAULT_EMBEDDING_DIM, SENSITIVITY_ORDER
from alfredo.embedding_providers import (
    SEMANTIC_DISABLED_MESSAGE,
    TOKEN_RE,
    EmbedKind,
    EmbeddingConfigError,
    EmbeddingIdentity,
    EmbeddingMismatchError,
    EmbeddingSettings,
    EmbeddingUnavailableError,
    build_provider,
    fit_vector,
    hash_embedding,
    normalize_text,
    resolve_settings,
)

__all__ = [
    "EmbeddingConfigError",
    "EmbeddingEngine",
    "EmbeddingMismatchError",
    "EmbeddingUnavailableError",
    "activation_from_access",
    "compute_actr_activation",
]

# Backward-compatible private aliases.
_normalize_text = normalize_text


def _fit_vector(raw: Sequence[float], dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    return fit_vector(raw, dim, source="vector")


def _hash_embedding(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    return hash_embedding(text, dim)


class EmbeddingEngine:
    """Facade over the configured EmbeddingProvider.

    The provider is built lazily so that a misconfigured or unreachable provider never prevents
    FTS-only features (status, Studio UI listing) from working, but every embedding call fails
    loudly instead of degrading to another vector space.
    """

    def __init__(self, config: AlfredoConfig, settings: EmbeddingSettings | None = None) -> None:
        self.config = config
        self.settings = settings or resolve_settings(config)
        self._provider = None

    @property
    def provider(self):
        if self._provider is None:
            self._provider = build_provider(self.settings)
        return self._provider

    @property
    def dim(self) -> int:
        dim = self.settings.effective_dimensions
        if dim is None:
            return self.provider.dim
        return dim

    @property
    def is_remote(self) -> bool:
        return self.settings.is_remote

    def identity(self) -> EmbeddingIdentity:
        """Resolved identity (may contact the provider once to auto-detect the model)."""
        return self.provider.identity()

    @property
    def semantic_enabled(self) -> bool:
        """False when the `none` provider is configured (explicit FTS-only mode)."""
        return self.settings.semantic_enabled

    @property
    def backend(self) -> str:
        if self.settings.provider == "hash":
            return "test-hash"
        if not self.semantic_enabled:
            return f"none ({SEMANTIC_DISABLED_MESSAGE})"
        try:
            ident = self.identity()
        except EmbeddingUnavailableError as exc:
            return f"{self.settings.provider} (unavailable: {str(exc)[:160]})"
        remote = " [remote]" if self.is_remote else ""
        return f"{ident.provider}:{ident.model} {ident.dim}d{remote}"

    def can_embed(self, sensitivity: str) -> bool:
        """Privacy gate: may text of this sensitivity be sent to the provider?"""
        if sensitivity == "secret" or not self.semantic_enabled:
            return False
        limit = SENSITIVITY_ORDER[self.settings.max_embed_sensitivity]
        return SENSITIVITY_ORDER.get(sensitivity, 3) <= limit

    def embed(self, text: str, kind: EmbedKind = "document") -> list[float]:
        return self.provider.embed([text], kind=kind)[0]

    def embed_many(self, texts: Sequence[str], kind: EmbedKind = "document") -> list[list[float]]:
        if not texts:
            return []
        return self.provider.embed(list(texts), kind=kind)

    def rerank(
        self, query: str, candidates: Sequence[dict], top_k: int = 8
    ) -> list[dict]:
        """Fast lexical-overlap + dense-score reranker."""
        if not candidates:
            return []
        q_tokens = set(TOKEN_RE.findall(_normalize_text(query)))
        scored: list[tuple[float, dict]] = []
        for item in candidates:
            base = float(item.get("score", 0.0))
            hay = _normalize_text(f"{item.get('title', '')} {item.get('content', '')}")
            doc_tokens = set(TOKEN_RE.findall(hay))
            overlap = len(q_tokens & doc_tokens) / max(1, len(q_tokens))
            exact_phrase = 0.25 if _normalize_text(query).strip() in hay else 0.0
            final_score = base + 0.35 * overlap + exact_phrase
            enriched = dict(item)
            enriched["score"] = round(final_score, 4)
            scored.append((final_score, enriched))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:top_k]]


def compute_actr_activation(
    access_count: int, days_since_last_access: float, decay: float = 0.5
) -> float:
    """Simplified ACT-R base-level activation combining frequency and recency."""
    t = max(0.25, days_since_last_access)
    freq = max(1, access_count)
    raw = math.log(freq) - decay * math.log(t)
    return round(max(0.1, 1.0 + raw * 0.25), 4)


def activation_from_access(
    access_count: int | None, last_accessed_at: str | None, now: datetime | None = None
) -> float:
    """ACT-R activation of a row from its stored `access_count` and `last_accessed_at`.

    Used lazily by search for each candidate and in bulk by `alfredo decay`.
    An unreadable timestamp counts as 7 days old.
    """
    now = now or datetime.now(timezone.utc)
    try:
        last_dt = datetime.fromisoformat(str(last_accessed_at))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        days = max(0.0, (now - last_dt).total_seconds() / 86400.0)
    except (TypeError, ValueError):
        days = 7.0
    return compute_actr_activation(int(access_count or 1), days)
