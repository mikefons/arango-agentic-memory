"""Pluggable cross-encoder reranking (RQ-2b, DESIGN.md §9).

A reranker re-scores the fused candidate pool by *joint* (query, passage) relevance —
the fix the RQ-2a diagnostic pointed to (misses are in-pool but ranked below top-k, §23).
Sync, like the Embedder/Generator protocols.

Implementations:
  - `FakeReranker` — deterministic token-coverage proxy; no model, keyless (CI/tests).
  - `LocalCrossEncoderReranker` — a sentence-transformers CrossEncoder (default
    `BAAI/bge-reranker-base`; needs the optional `rerank` extra).
  - `HttpReranker` — lightweight `httpx` client for fast hosted or self-hosted `/rerank`
    APIs (`cohere`, `jina`, `voyage`, or generic `http` for TEI/vLLM/Infinity/LiteLLM),
    unlocking GW-2/GW-3/GW-5 graph reranking in production without PyTorch or CPU stalls.

`get_reranker(settings)` selects one from config; selecting a provider without its required
extra/key/URL is a hard error (no silent degradation to the fake reranker).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from functools import lru_cache
from typing import Any, Protocol, runtime_checkable

import httpx

from ..config import Settings, settings

_DEFAULT_LOCAL_MODEL = "BAAI/bge-reranker-base"

# Built-in hosted rerank providers: (endpoint_url, default_model, response_list_key, top_param).
_HOSTED_PROVIDERS: dict[str, tuple[str, str, str, str]] = {
    "cohere": ("https://api.cohere.com/v2/rerank", "rerank-v3.5", "results", "top_n"),
    "jina": (
        "https://api.jina.ai/v1/rerank",
        "jina-reranker-v2-base-multilingual",
        "results",
        "top_n",
    ),
    "voyage": ("https://api.voyageai.com/v1/rerank", "rerank-2", "data", "top_k"),
}


@runtime_checkable
class Reranker(Protocol):
    model: str

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """Relevance per passage as a probability in [0, 1] (higher = more relevant); order
        matches `texts`. `rerank_scoring="event_time"` adds its time prior on this scale."""
        ...


def _tokens(text: str) -> set[str]:
    return set("".join(c.lower() if c.isalnum() else " " for c in text).split())


class FakeReranker:
    """Deterministic reranker: fraction of the query's tokens the passage covers. Keyless.

    Coverage (`|q ∩ d| / |q|`) rather than Jaccard, so a passage that addresses more of the
    query ranks higher regardless of its length — a crude but sensible relevance proxy.
    """

    def __init__(self) -> None:
        self.model = "fake-rerank"

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        q = _tokens(query)
        if not q:
            return [0.0] * len(texts)
        return [len(q & _tokens(text)) / len(q) for text in texts]


class LocalCrossEncoderReranker:
    """Cross-encoder relevance scoring via sentence-transformers (default bge-reranker-base).

    `CrossEncoder.predict` applies a sigmoid to single-label models by default, so scores are
    already probabilities, not raw logits."""

    def __init__(self, model: str = _DEFAULT_LOCAL_MODEL) -> None:
        from sentence_transformers import CrossEncoder

        self._encoder = CrossEncoder(model)
        self.model = model
        # One cached instance is shared across threads (API requests, the eval harness's
        # --concurrency), and concurrent predict() on Apple MPS aborts the process with a Metal
        # command-buffer assertion. Serializing costs nothing on a single device.
        self._lock = threading.Lock()

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        pairs = [(query, text) for text in texts]
        with self._lock:
            scores = self._encoder.predict(pairs)
        return [float(s) for s in scores]


class HttpReranker:
    """Hosted or self-hosted HTTP `/rerank` client (Cohere / Jina / Voyage / generic HTTP).

    Reuses one `httpx.Client` connection pool across calls; returns relevance scores aligned
    to input `texts` order (missing indices default to 0.0).
    """

    def __init__(
        self,
        *,
        url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 30.0,
        response_key: str = "results",
        top_param: str = "top_n",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url
        self.model = model
        self._response_key = response_key
        self._top_param = top_param
        headers: dict[str, str] = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        self._client = httpx.Client(headers=headers, timeout=timeout, transport=transport)

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        payload: dict[str, Any] = {
            "model": self.model,
            "query": query,
            "documents": list(texts),
            self._top_param: len(texts),
        }
        resp = self._client.post(self.url, json=payload)
        resp.raise_for_status()
        body = resp.json()
        # Support both `results` (Cohere/Jina/vLLM/TEI) and `data` (Voyage/OpenAI-style).
        items = body.get(self._response_key)
        if items is None:
            items = body.get("results") or body.get("data")
        if not isinstance(items, list):
            raise ValueError(f"reranker response missing '{self._response_key}' list")
        scores = [0.0] * len(texts)
        for item in items:
            if not isinstance(item, dict):
                continue
            idx = item.get("index")
            val = item.get("relevance_score", item.get("score"))
            if (
                isinstance(idx, int)
                and not isinstance(idx, bool)
                and 0 <= idx < len(texts)
                and isinstance(val, int | float)
            ):
                scores[idx] = float(val)
        return scores


@lru_cache(maxsize=8)
def _build_reranker(
    provider: str,
    model: str,
    api_key: str | None,
    base_url: str | None,
    timeout: float,
) -> Reranker:
    """Construct a reranker, cached by config tuple. The local cross-encoder loads a ~1GB
    model, and the HTTP client keeps a warm connection pool, so both are built once and
    reused. Exceptions are not cached — a failed build retries next time."""
    if provider == "fake":
        return FakeReranker()
    if provider in _HOSTED_PROVIDERS:
        default_url, default_model, resp_key, top_param = _HOSTED_PROVIDERS[provider]
        if not api_key:
            raise RuntimeError(
                f"reranker_provider={provider!r} requires RERANKER_API_KEY; "
                "set the key or use reranker_provider='fake'."
            )
        resolved_model = default_model if model == _DEFAULT_LOCAL_MODEL else model
        return HttpReranker(
            url=base_url or default_url,
            model=resolved_model,
            api_key=api_key,
            timeout=timeout,
            response_key=resp_key,
            top_param=top_param,
        )
    if provider == "http":
        if not base_url:
            raise RuntimeError(
                "reranker_provider='http' requires RERANKER_BASE_URL "
                "(e.g. http://reranker:8080/rerank)."
            )
        return HttpReranker(url=base_url, model=model, api_key=api_key, timeout=timeout)
    try:
        return LocalCrossEncoderReranker(model=model)
    except ImportError as exc:  # optional 'rerank' extra not installed
        raise RuntimeError(
            "reranker_provider='local' needs the 'rerank' extra (sentence-transformers); "
            "install `arango-memory[rerank]` or use reranker_provider='fake'."
        ) from exc


_build_lock = threading.Lock()


def get_reranker(config: Settings | None = None) -> Reranker:
    """The configured reranker (cached per provider/model/endpoint). Missing extra, key, or
    URL is a hard error."""
    cfg = config or settings
    # lru_cache doesn't stop concurrent first calls from each building their own instance —
    # N threads would load N copies of the model at once (and each copy's predict lock would
    # guard nothing). Holding a lock across the lookup makes the first build happen once.
    with _build_lock:
        return _build_reranker(
            cfg.reranker_provider,
            cfg.reranker_model,
            cfg.reranker_api_key,
            cfg.reranker_base_url,
            cfg.model_timeout_seconds,
        )
