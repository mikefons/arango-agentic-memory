"""Integration tests for graph expansion in retrieval (DESIGN.md §9 stage 4)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from arango.database import StandardDatabase

from arango_memory.ingest.store import store
from arango_memory.retrieve.search import (
    _GRAPH_QUERY,
    _GRAPH_RARITY_QUERY,
    RetrieveResult,
    retrieve,
)


def test_graph_query_bounds_fan_out() -> None:
    # SC-1c: the traversal caps the relates_to fan-out before the memory expansion.
    assert "LIMIT @max_neighbors" in _GRAPH_QUERY
    # the cap is applied before the per-neighbour memory expansion.
    assert _GRAPH_QUERY.index("LIMIT @max_neighbors") < _GRAPH_QUERY.index("INBOUND related")


def test_graph_query_bounds_memories_per_entity() -> None:
    # SC-1d: each related entity's INBOUND memory expansion is capped, so a hub whose
    # mentions grow as the tenant fills can't drive retrieval latency unbounded.
    assert "LIMIT @max_memories_per_entity" in _GRAPH_QUERY
    # the per-entity cap sits inside the memory loop, before the ranking COLLECT.
    assert (
        _GRAPH_QUERY.index("INBOUND related")
        < _GRAPH_QUERY.index("LIMIT @max_memories_per_entity")
        < _GRAPH_QUERY.index("COLLECT")
    )


def test_graph_query_does_not_buffer_embeddings_through_collect() -> None:
    # Regression (MA-8): the graph arm must aggregate scalar ranking fields only and
    # fetch the heavy doc (text/embedding) via a point lookup *after* LIMIT — never
    # `INTO rows = mem`, which buffered a 1536-dim embedding per path row and blew the
    # AQL memory limit on a real-embedding corpus.
    assert "INTO rows" not in _GRAPH_QUERY
    assert 'DOCUMENT("memories", key)' in _GRAPH_QUERY
    # the DOCUMENT lookup must come after the LIMIT, not before.
    assert _GRAPH_QUERY.index("LIMIT @pool") < _GRAPH_QUERY.index("DOCUMENT(")


def test_graph_expansion_surfaces_connected_memory(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
) -> None:
    ctx = {"tenant_id": "t_g", "agent_id": "a"}
    # m1 links Alice + Acme (relates_to); m2 mentions only Acme.
    store(db, content="Alice joined Acme", turn_index=0, **ctx)
    store(db, content="Acme shipped widgets", turn_index=1, **ctx)
    # Ensure m1 is BM25-findable so it becomes a graph seed.
    wait_for_searchable(db, query="Alice joined", **ctx)

    result = retrieve(db, query="Alice", **ctx, k=10)
    connected = [h for h in result.hits if "widgets" in h.text]
    assert connected, "m2 should be reached via the entity graph"
    assert "graph" in connected[0].source  # m2 has no lexical/vector match for 'Alice'


def test_graph_expansion_is_tenant_scoped(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
) -> None:
    store(db, content="Alice joined Acme", turn_index=0, tenant_id="t_a", agent_id="a")
    store(db, content="Acme shipped widgets", turn_index=1, tenant_id="t_a", agent_id="a")
    # Same hub entity name in another tenant — must not bridge across tenants.
    store(db, content="Acme shipped gadgets", turn_index=0, tenant_id="t_b", agent_id="a")
    wait_for_searchable(db, query="Alice joined", tenant_id="t_a", agent_id="a")

    result = retrieve(db, query="Alice", tenant_id="t_a", agent_id="a", k=10)
    texts = [h.text for h in result.hits]
    assert any("widgets" in t for t in texts)
    assert not any("gadgets" in t for t in texts)


def test_low_neighbor_cap_still_retrieves(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: Any,
) -> None:
    # SC-1c: a tiny `graph_max_neighbors` bounds the traversal but must not break retrieval —
    # the LIMIT is valid AQL and the arms still return.
    from arango_memory.config import settings as s
    monkeypatch.setattr(s, "graph_max_neighbors", 1)
    ctx = {"tenant_id": "t_cap", "agent_id": "a"}
    store(db, content="Alice joined Acme", turn_index=0, **ctx)
    store(db, content="Acme shipped widgets", turn_index=1, **ctx)
    result = wait_for_searchable(db, query="Alice joined", **ctx)
    assert result.hits  # capped traversal doesn't error; BM25 (+ bounded graph) still returns


def test_low_memories_per_entity_cap_still_retrieves(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: Any,
) -> None:
    # SC-1d: a tiny per-entity memory cap bounds the INBOUND fan-out but must not break
    # retrieval — the LIMIT is valid AQL and the arms still return.
    from arango_memory.config import settings as s
    monkeypatch.setattr(s, "graph_max_memories_per_entity", 1)
    ctx = {"tenant_id": "t_mcap", "agent_id": "a"}
    store(db, content="Alice joined Acme", turn_index=0, **ctx)
    store(db, content="Acme shipped widgets", turn_index=1, **ctx)
    store(db, content="Acme hired Bob", turn_index=2, **ctx)
    result = wait_for_searchable(db, query="Alice joined", **ctx)
    assert result.hits


def test_retrieve_without_entities_still_works(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
) -> None:
    # No capitalized tokens → no entities → no graph edges; BM25 path must still work.
    store(db, content="just some lowercase text here", tenant_id="t_ne", agent_id="a")
    result = wait_for_searchable(db, query="lowercase text", tenant_id="t_ne", agent_id="a")
    assert result.hits
    assert all(h.source == "bm25" for h in result.hits)


def test_rarity_query_caps_each_seed_and_entity() -> None:
    # GW-2: the caps sit inside subqueries, so they bound each seed's entities and each
    # entity's memories — a top-level LIMIT in nested FORs would cap the whole traversal.
    q = _GRAPH_RARITY_QUERY
    ents = q.index("LET ents = (")
    assert ents < q.index("LIMIT @max_entities_per_seed") < q.index("FOR ent IN ents")
    mems = q.index("LET mems = (")
    assert mems < q.index("LIMIT @max_memories_per_entity") < q.index("FOR m IN mems")
    assert "@hops" not in q and "@max_neighbors" not in q
    assert "INTO rows" not in q
    assert q.index("LIMIT @pool") < q.index('DOCUMENT("memories", key)')
    # GW-3: the bridge collect buffers small scalars per path, never a memory doc.
    assert "INTO via = { c: w_seed * ent.w, name: ent.name, n: ent.n, seed: @seed_ids[si] }" in q


def _store_rare_and_hub(db: StandardDatabase, ctx: dict[str, Any]) -> None:
    # The seed mentions a rare entity (Orion, 2 memories) and a hub (Halcyon, 6 memories).
    store(db, content="Orion merged Halcyon quarterly", turn_index=0, **ctx)
    for i in range(5):
        store(db, content=f"Halcyon sold lamps batch {i}", turn_index=1 + i, **ctx)
    store(db, content="Orion bought tea", turn_index=6, **ctx)


def test_rarity_scoring_ranks_rare_bridge_above_hub(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: Any,
) -> None:
    from arango_memory.config import settings as s
    monkeypatch.setattr(s, "graph_scoring", "rarity")
    ctx = {"tenant_id": "t_rarity", "agent_id": "a"}
    _store_rare_and_hub(db, ctx)
    wait_for_searchable(db, query="quarterly", **ctx)

    result = retrieve(db, query="quarterly", **ctx, k=10)
    graph_only = [h.text for h in result.hits if h.source == "graph"]
    assert len(graph_only) == 6
    assert graph_only[0] == "Orion bought tea"


def test_rarity_scoring_caps_memories_per_entity(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: Any,
) -> None:
    from arango_memory.config import settings as s
    monkeypatch.setattr(s, "graph_scoring", "rarity")
    monkeypatch.setattr(s, "graph_max_memories_per_entity", 1)
    ctx = {"tenant_id": "t_rarity_cap", "agent_id": "a"}
    _store_rare_and_hub(db, ctx)
    wait_for_searchable(db, query="quarterly", **ctx)

    result = retrieve(db, query="quarterly", **ctx, k=10)
    graph_only = [h.text for h in result.hits if h.source == "graph"]
    assert "Orion bought tea" in graph_only
    assert len(graph_only) == 2  # one memory per entity, not the first 1 of the traversal


def test_reranked_read_carries_the_bridge_of_a_graph_only_hit(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
) -> None:
    # GW-3: unset GRAPH_SCORING means rarity on a reranked read; its graph rows name the
    # entity and seed that reached them, and the slotted graph-only hits come back.
    from arango_memory.retrieve.search import _candidate, _run
    ctx = {"tenant_id": "t_bridge", "agent_id": "a"}
    _store_rare_and_hub(db, ctx)
    wait_for_searchable(db, query="quarterly", **ctx)

    result = retrieve(db, query="quarterly", **ctx, k=10, rerank=True)
    assert any(h.text == "Orion bought tea" and h.source == "graph" for h in result.hits)

    seed = next(h for h in result.hits if h.text.startswith("Orion merged"))
    rows = _run(db, _GRAPH_RARITY_QUERY, {
        "seed_ids": [f"memories/{seed.key}"], "seed_keys": [seed.key], "pool": 10,
        "tenant_id": ctx["tenant_id"], "agent_ids": ["a"], "max_entities_per_seed": 20,
        "max_memories_per_entity": 50, "now": "2026-12-08T00:00:00Z",
        "rec_w": 0.0, "rec_h": 365.0,
    })
    tea = _candidate(next(r for r in rows if r["text"] == "Orion bought tea"))
    assert tea.bridge == "[via Orion: Orion merged Halcyon quarterly]"
    # GW-5: the row carries the bridge's mention count, so a common name can be passed over.
    assert next(r for r in rows if r["text"] == "Orion bought tea")["bridge_mentions"] == 2


def test_structural_graph_caps_memories_per_entity_without_starving_other_entities(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
    monkeypatch: Any,
) -> None:
    """Subquery LIMIT bounds each related entity independently instead of capping the query."""
    from arango_memory.config import settings as s

    monkeypatch.setattr(s, "graph_scoring", "structural")
    monkeypatch.setattr(s, "graph_max_memories_per_entity", 1)
    ctx = {"tenant_id": "t_struct_cap", "agent_id": "a"}
    _store_rare_and_hub(db, ctx)
    wait_for_searchable(db, query="quarterly", **ctx)

    result = retrieve(db, query="quarterly", **ctx, k=10)
    graph_only = [h.text for h in result.hits if h.source == "graph"]
    assert "Orion bought tea" in graph_only
    assert len(graph_only) == 2  # 1 memory from Halcyon + 1 from Orion, not 1 total
