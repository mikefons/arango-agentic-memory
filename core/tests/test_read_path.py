"""PF-1c/d: arms return no embeddings; the vector-index state is cached on request paths."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import pytest
from arango.collection import StandardCollection
from arango.database import StandardDatabase
from arango.exceptions import AQLQueryExecuteError, IndexCreateError
from arango.request import Request
from arango.response import Response

from arango_memory.config import settings
from arango_memory.embedding import FakeEmbedder
from arango_memory.embedding_cache import embedding_cache
from arango_memory.ingest.store import store
from arango_memory.retrieve import search
from arango_memory.retrieve.search import RetrieveResult, retrieve
from arango_memory.schema import collections
from arango_memory.schema.collections import (
    drop_vector_index,
    ensure_vector_index,
    has_vector_index,
    vector_index_ready,
    vector_index_state,
)
from arango_memory.telemetry import metrics

_N_LISTS = 16
_CTX = {"tenant_id": "t_read", "agent_id": "a"}


class _CountingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        super().__init__(dimensions=settings.embedding_dimensions)
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        return super().embed(text)

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        return [FakeEmbedder.embed(self, t) for t in texts]


def _seed(db: StandardDatabase, wait: Callable[..., RetrieveResult], n: int) -> None:
    for i in range(n):
        store(db, content=f"memory {i} about Alice and subject {i}", turn_index=i, **_CTX)
    wait(db, query="Alice subject", **_CTX)


def _build_index(db: StandardDatabase) -> None:
    assert ensure_vector_index(db, dimensions=settings.embedding_dimensions, n_lists=_N_LISTS)


def _count_index_lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = collections.has_vector_index

    def counting(db: StandardDatabase, collection: str = "memories") -> bool:
        seen.append(collection)
        return real(db, collection)

    monkeypatch.setattr(collections, "has_vector_index", counting)
    return seen


def _reject_index_builds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    attempts: list[int] = []

    def rejected(self: StandardCollection, data: dict[str, Any], **_: Any) -> None:
        attempts.append(1)
        response = Response("post", "/_api/index", {}, 400, "Bad Request", "")
        raise IndexCreateError(response, Request("post", "/_api/index"))

    monkeypatch.setattr(StandardCollection, "add_index", rejected)
    return attempts


def test_arm_rows_carry_no_embedding(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(db, wait_for_searchable, 40)
    _build_index(db)
    returned: dict[str, list[dict[str, Any]]] = {}  # rows by query text
    real = search._run

    def recording(*args: Any) -> list[dict[str, Any]]:
        out = real(*args)
        returned.setdefault(args[1], []).extend(out)
        return out

    monkeypatch.setattr(search, "_run", recording)
    assert retrieve(db, query="Alice subject 7", **_CTX).hits

    # Assert on what each arm returned: graph rows rank low (a small RRF weight), so none
    # need reach the final hits.
    for query in (search._BM25_QUERY, search._VECTOR_QUERY, search._GRAPH_QUERY):
        assert returned[query]
    assert not any("embedding" in row for rows in returned.values() for row in rows)


def test_mmr_loads_embeddings_only_below_lambda_one(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(db, wait_for_searchable, 5)
    seen: list[list[int]] = []
    real = search._mmr

    def spying(candidates: list[Any], k: int) -> list[Any]:
        seen.append([len(c.embedding) for c in candidates])
        return real(candidates, k)

    monkeypatch.setattr(search, "_mmr", spying)
    retrieve(db, query="Alice subject", **_CTX)
    monkeypatch.setattr(settings, "mmr_lambda", 0.5)
    assert retrieve(db, query="Alice subject", **_CTX).hits

    assert set(seen[0]) == {0}
    assert set(seen[1]) == {settings.embedding_dimensions}


def test_query_is_embedded_only_when_something_reads_it(
    db: StandardDatabase, wait_for_searchable: Callable[..., RetrieveResult]
) -> None:
    _seed(db, wait_for_searchable, 40)
    emb = _CountingEmbedder()

    embedding_cache.clear()
    assert retrieve(db, query="Alice one", embedder=emb, n_lists=1000, **_CTX).hits
    assert emb.calls == 0  # no index → BM25 only, nothing to embed for

    _build_index(db)
    result = retrieve(db, query="Alice three", embedder=emb, **_CTX)
    assert emb.calls == 1
    assert any("vector" in h.source for h in result.hits)


def test_index_state_is_looked_up_once(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store(db, content="Alice keeps bees", **_CTX)
    collections.forget_vector_state(db)
    lookups = _count_index_lookups(monkeypatch)

    for _ in range(3):
        retrieve(db, query="bees", **_CTX)
    assert vector_index_state(db) == "deferred"

    assert lookups.count("memories") == 1


def test_rejected_build_waits_out_the_backoff(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        store(db, content=f"doc {i}", turn_index=i, **_CTX)
    attempts = _reject_index_builds(monkeypatch)
    dims = settings.embedding_dimensions
    monkeypatch.setattr(collections, "VECTOR_STATE_TTL_SECONDS", 0.0)

    for _ in range(3):
        assert vector_index_ready(db, dimensions=dims, n_lists=2) is False
    assert len(attempts) == 1  # the backoff outlives the ordinary state TTL

    monkeypatch.setattr(collections, "VECTOR_BUILD_BACKOFF_SECONDS", 0.0)
    collections.forget_vector_state(db)
    for _ in range(2):
        assert vector_index_ready(db, dimensions=dims, n_lists=2) is False
    assert len(attempts) == 3


def test_drop_clears_the_cached_state(
    db: StandardDatabase, wait_for_searchable: Callable[..., RetrieveResult]
) -> None:
    _seed(db, wait_for_searchable, 40)
    _build_index(db)
    assert vector_index_state(db) == "trained"

    assert drop_vector_index(db)

    assert vector_index_state(db) == "deferred"


def test_index_dropped_elsewhere_does_not_break_retrieval(
    db: StandardDatabase, wait_for_searchable: Callable[..., RetrieveResult]
) -> None:
    _seed(db, wait_for_searchable, 40)
    _build_index(db)
    assert vector_index_state(db) == "trained"  # cached
    memories = db.collection("memories")
    for index in memories.indexes():  # as another process would: our cache isn't told
        if index["type"] == "vector":
            memories.delete_index(index["id"])
    assert not has_vector_index(db)

    result = retrieve(db, query="Alice subject 7", **_CTX)

    assert result.hits
    assert not any("vector" in h.source for h in result.hits)


def test_reranked_read_lifts_the_graph_arm_weight(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(db, wait_for_searchable, 10)
    seen: list[float | None] = []
    real = search._rrf_fuse

    def spy(lists: Any, names: list[str], graph_weight: float | None = None) -> Any:
        seen.append(graph_weight)
        return real(lists, names, graph_weight)

    monkeypatch.setattr(search, "_rrf_fuse", spy)
    retrieve(db, query="Alice subject", rerank=True, **_CTX)
    monkeypatch.setattr(settings, "rrf_graph_weight_rerank", 0.7)
    retrieve(db, query="Alice subject", rerank=False, **_CTX)
    retrieve(db, query="Alice subject", rerank=True, **_CTX)
    assert seen == [None, None, 0.7]  # unset, or unreranked → rrf_graph_weight


def _stale_entry_error() -> AQLQueryExecuteError:
    response = Response("post", "/_api/cursor", {}, 404, "Not Found", "")
    response.error_code = 1202
    response.error_message = (
        "AQL: failed to materialize document _mm8fqfK--A (1885031438482407426) for "
        "collection memories: NotFound:  [node #11: EnumerateNearVectorNode]")
    return AQLQueryExecuteError(response, Request("post", "/_api/cursor"))


def test_stale_vector_entry_falls_back_to_an_exact_scan(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An index entry for a revision that no longer exists fails every ANN query near it.
    The vector arm then scans the tenant exactly instead of failing the whole retrieve."""
    _seed(db, wait_for_searchable, 40)
    _build_index(db)
    real = search._run

    def poisoned(handle: StandardDatabase, query: str, bind_vars: dict[str, Any]) -> Any:
        if query is search._VECTOR_QUERY:
            raise _stale_entry_error()
        return real(handle, query, bind_vars)

    monkeypatch.setattr(search, "_run", poisoned)
    seen: list[dict[str, Any]] = []
    metrics.on("degraded", lambda **p: seen.append(p))
    try:
        result = retrieve(db, query="Alice subject 7", **_CTX)
    finally:
        metrics.clear()

    assert any("vector" in h.source for h in result.hits)
    assert {"op": "vector", "reason": "stale_vector_entry"} in seen
    assert not any(p.get("op") == "retrieve" for p in seen)
    assert vector_index_state(db) == "trained"  # the index is kept, not forgotten


def test_exact_scan_matches_the_ann_arm_on_a_healthy_index(
    db: StandardDatabase, wait_for_searchable: Callable[..., RetrieveResult]
) -> None:
    _seed(db, wait_for_searchable, 40)
    _build_index(db)
    qvec = FakeEmbedder(dimensions=settings.embedding_dimensions).embed("Alice subject 7")
    binds = {"qvec": qvec, "agent_ids": ["a"], "tenant_id": _CTX["tenant_id"], "pool": 5}

    ann = search._run(db, search._VECTOR_QUERY, {**binds, "nprobe": _N_LISTS})
    exact = search._run(db, search._VECTOR_EXACT_QUERY, binds)

    # Fake embeddings tie, so compare scores; among ties either arm may list any key first.
    assert [round(r["score"], 4) for r in exact] == [round(r["score"], 4) for r in ann]
    top = round(ann[0]["score"], 4)
    assert exact[0]["key"] in {r["key"] for r in ann if round(r["score"], 4) == top}


class _MeaningEmbedder(FakeEmbedder):
    """Texts about reaching someone share one direction; everything else shares another."""

    def __init__(self, dimensions: int = settings.embedding_dimensions) -> None:
        super().__init__(dimensions)
        self.model = "meaning"

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        vec[0 if any(w in text.lower() for w in ("contact", "email")) else 1] = 1.0
        return vec


def _store_preferences(db: StandardDatabase, embedder: FakeEmbedder) -> None:
    for i, text in enumerate(["Prefers email over phone.", "Lives in Lisbon."]):
        store(db, content=text, turn_index=i, embedder=embedder, **_CTX)


def test_a_small_store_is_searched_by_meaning_without_an_index(db: StandardDatabase) -> None:
    emb = _MeaningEmbedder()
    _store_preferences(db, emb)
    assert vector_index_state(db) == "deferred"

    result = retrieve(db, query="How to contact them?", embedder=emb, k=1, **_CTX)

    assert [h.text for h in result.hits] == ["Prefers email over phone."]
    assert "vector" in result.hits[0].source


def test_exact_scan_stays_in_the_callers_scope(db: StandardDatabase) -> None:
    emb = _MeaningEmbedder()
    _store_preferences(db, emb)

    for scope in ({"tenant_id": "other", "agent_id": "a"},
                  {"tenant_id": _CTX["tenant_id"], "agent_id": "other"}):
        assert not retrieve(db, query="How to contact them?", embedder=emb, **scope).hits


@pytest.mark.parametrize(("limit", "found"), [(2, True), (1, False), (0, False)])
def test_exact_scan_stops_at_its_limit(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch, limit: int, found: bool
) -> None:
    emb = _MeaningEmbedder()
    _store_preferences(db, emb)
    monkeypatch.setattr(settings, "vector_exact_max_memories", limit)

    result = retrieve(db, query="How to contact them?", embedder=emb, **_CTX)

    assert bool(result.hits) is found


@pytest.mark.parametrize(
    ("limit", "embedder", "mode"),
    [(2, _MeaningEmbedder(), "exact"), (1, _MeaningEmbedder(), "index"),
     (0, _MeaningEmbedder(), "index"),
     (2, FakeEmbedder(settings.embedding_dimensions), "index")],
    ids=["small-scope", "past-the-limit", "scan-disabled", "keyless"],
)
def test_a_trained_index_serves_only_scopes_past_the_limit(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
    limit: int, embedder: FakeEmbedder, mode: str,
) -> None:
    _store_preferences(db, embedder)
    monkeypatch.setattr(settings, "vector_exact_max_memories", limit)
    monkeypatch.setattr(search, "_vector_ready", lambda *_args, **_kwargs: True)

    assert search._vector_mode(
        db, embedder=embedder, n_lists=None, tenant_id=_CTX["tenant_id"],
        agent_ids=[_CTX["agent_id"]],
    ) == mode


def test_exact_scan_skips_embeddings_of_another_size(db: StandardDatabase) -> None:
    _store_preferences(db, _MeaningEmbedder(dimensions=8))
    emb = _MeaningEmbedder()

    assert not retrieve(db, query="How to contact them?", embedder=emb, **_CTX).hits


def test_the_keyless_embedder_never_scans(db: StandardDatabase) -> None:
    store(db, content="Prefers email over phone.", **_CTX)

    assert not retrieve(db, query="How to contact them?", **_CTX).hits
