"""Right to be forgotten / cascade delete (DESIGN.md §17).

`forget` is the immediate, user-facing soft-delete: it sets `invalid_at` across
the subject's memories, entities, tool steps and episodes, which removes them from
every read surface at once (BM25/vector filter memory `invalid_at`; graph filters
entity `invalid_at`; step reads and the chat transcript filter their own). `purge`
is the destructive follow-up: it hard-deletes the subject's vertices + the edges
touching them — episodes included (the one sanctioned exception to WORM, §17) —
plus its sessions and cached embeddings, and drops the vector index so retrieval
rebuilds it clean (4a/2a self-heal). Both are scoped to a tenant, optionally
narrowed to one agent, and both remove what could bring the data back or show it:
queued writes, dead letters and ontology proposals.

These functions act on what is stored when they run. A write a worker is committing
at that moment can still land afterwards: `/v1/forget` waits for those first
(`WriteQueue.discard`); call it, rather than these, on a core that is serving writes.
"""

from __future__ import annotations

from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..embedding_cache import forget_tenant_embeddings
from ..ingest.vector_cache import entity_vectors
from ..models import utcnow_iso
from ..schema.collections import (
    DEAD_LETTER_COLLECTION,
    EDGE_COLLECTIONS,
    WRITE_QUEUE_COLLECTION,
    drop_vector_index,
)

_VERTEX_COLLECTIONS = ("memories", "entities", "episodes", "steps")
# Episodes are write-once: marking them (as chat-history `clear()` does) is what hides a
# transcript. Their content is only removed by `purge`.
_SOFT_DELETABLE = ("memories", "entities", "steps", "episodes")
# Hold a write's text until it commits; dead letters would replay it.
_PENDING_COLLECTIONS = (WRITE_QUEUE_COLLECTION, DEAD_LETTER_COLLECTION)
# Adapter-owned rows scoped by tenant/agent but outside the graph: no edges touch them, and
# soft-deleted memories already hide them (they join on the memory), so only purge removes them.
_SIDE_COLLECTIONS = ("crewai_records",)

_SOFT = """
FOR doc IN @@coll
  FILTER doc.tenant_id == @tenant_id AND (@agent_id == null OR doc.agent_id == @agent_id)
  FILTER doc.invalid_at == null
  UPDATE doc WITH { invalid_at: @now } IN @@coll
  RETURN 1
"""

_REMOVE_PENDING = """
FOR doc IN @@coll
  FILTER doc.intent.tenant_id == @tenant_id
     AND (@agent_id == null OR doc.intent.agent_id == @agent_id)
  REMOVE doc IN @@coll OPTIONS { ignoreErrors: true }
  RETURN 1
"""

# Proposals are the tenant's, with example entity names. One agent's erasure removes those
# naming its entities; a later scan proposes the rest again.
_REMOVE_PROPOSALS = """
LET names = @agent_id == null ? [] : (
  FOR e IN entities
    FILTER e.tenant_id == @tenant_id AND e.agent_id == @agent_id
    RETURN e.name)
FOR p IN ontology_proposals
  FILTER p.tenant_id == @tenant_id
  FILTER @agent_id == null
      OR LENGTH(INTERSECTION(APPEND(p.examples[*].a, p.examples[*].b), names)) > 0
  REMOVE p IN ontology_proposals
  RETURN 1
"""

_COLLECT_IDS = """
FOR doc IN @@coll
  FILTER doc.tenant_id == @tenant_id AND (@agent_id == null OR doc.agent_id == @agent_id)
  RETURN doc._id
"""

_REMOVE_EDGES = """
FOR e IN @@coll
  FILTER e._from IN @ids OR e._to IN @ids
  REMOVE e IN @@coll
  RETURN 1
"""

_REMOVE_DOCS = """
FOR doc IN @@coll
  FILTER doc.tenant_id == @tenant_id AND (@agent_id == null OR doc.agent_id == @agent_id)
  REMOVE doc IN @@coll
  RETURN 1
"""


# A short name merged into a purged entity stands on its own again: later writes of it would
# otherwise go to an entity that no longer exists.
_UNMERGE = """
FOR doc IN entities
  FILTER doc.tenant_id == @tenant_id AND doc.merged_into IN @keys
  UPDATE doc WITH { invalid_at: null, merged_into: null,
                    merged_mentions: null, merged_reliability: null } IN entities
  RETURN 1
"""


def _run(db: StandardDatabase, query: str, **bind: Any) -> int:
    return len(list(cast(Cursor, db.aql.execute(query, bind_vars=bind))))


def _remove_derived(db: StandardDatabase, tenant_id: str, agent_id: str | None) -> dict[str, int]:
    """Pending writes, dead letters and proposals: removed by soft delete and purge alike.
    Proposals go first, while the subject's entities still name them."""
    subject: dict[str, Any] = {"tenant_id": tenant_id, "agent_id": agent_id}
    counts = {"ontology_proposals": _run(db, _REMOVE_PROPOSALS, **subject)}
    for coll in _PENDING_COLLECTIONS:
        counts[coll] = _run(db, _REMOVE_PENDING, **{"@coll": coll}, **subject)
    return counts


def forget(db: StandardDatabase, *, tenant_id: str, agent_id: str | None = None) -> dict[str, int]:
    """Soft-delete: set `invalid_at` on the subject's memories, entities, tool steps and
    episodes, and remove its pending writes, dead letters and ontology proposals."""
    now = utcnow_iso()
    counts = _remove_derived(db, tenant_id, agent_id)
    for coll in _SOFT_DELETABLE:
        counts[coll] = _run(
            db, _SOFT, **{"@coll": coll, "tenant_id": tenant_id, "agent_id": agent_id, "now": now}
        )
    return counts


_SOFT_KEYS = """
FOR k IN @keys
  LET doc = DOCUMENT(memories, k)
  FILTER doc != null AND doc.tenant_id == @tenant_id AND doc.invalid_at == null
  UPDATE doc WITH { invalid_at: @now } IN memories
  RETURN 1
"""


# An observation drawn from a forgotten memory goes with it; the next pass may write it again
# from the evidence that is left.
_SOFT_OBSERVATIONS = """
LET obs = UNIQUE(
  FOR k IN @keys
    FOR o IN 1..1 INBOUND CONCAT('memories/', k) evidence
      RETURN o._key)
FOR key IN obs
  LET doc = DOCUMENT(memories, key)
  FILTER doc != null AND doc.tenant_id == @tenant_id AND doc.invalid_at == null
  UPDATE doc WITH { invalid_at: @now } IN memories
  RETURN 1
"""


def forget_memories(db: StandardDatabase, *, tenant_id: str, memory_keys: list[str]) -> int:
    """Soft-delete specific memories by key, confined to `tenant_id`, and the observations that
    cite them. Returns the count of memories the caller named."""
    if not memory_keys:
        return 0
    now = utcnow_iso()
    count = _run(db, _SOFT_KEYS, keys=memory_keys, tenant_id=tenant_id, now=now)
    _run(db, _SOFT_OBSERVATIONS, keys=memory_keys, tenant_id=tenant_id, now=now)
    return count


def purge(db: StandardDatabase, *, tenant_id: str, agent_id: str | None = None) -> dict[str, int]:
    """Physical hard-delete of the subject's vertices + touching edges (ops only)."""
    ids: list[str] = []
    for coll in _VERTEX_COLLECTIONS:
        cursor = cast(
            Cursor,
            db.aql.execute(
                _COLLECT_IDS,
                bind_vars={"@coll": coll, "tenant_id": tenant_id, "agent_id": agent_id},
            ),
        )
        ids.extend(cursor)

    counts = _remove_derived(db, tenant_id, agent_id)
    edges = 0
    for coll in EDGE_COLLECTIONS:
        edges += _run(db, _REMOVE_EDGES, **{"@coll": coll, "ids": ids})
    counts["edges"] = edges

    for coll in (*_VERTEX_COLLECTIONS, "sessions", *_SIDE_COLLECTIONS):
        counts[coll] = _run(
            db, _REMOVE_DOCS, **{"@coll": coll, "tenant_id": tenant_id, "agent_id": agent_id}
        )

    gone = [i.split("/", 1)[1] for i in ids if i.startswith("entities/")]
    _run(db, _UNMERGE, tenant_id=tenant_id, keys=gone)

    drop_vector_index(db)
    entity_vectors.drop((db.name, tenant_id))  # this process's copy (PF-1h)
    # Cached vectors aren't kept per agent, so an agent's purge clears the tenant's. Last,
    # and not fail-soft: an unreachable shared cache must show, and a repeat purge is safe.
    forget_tenant_embeddings(tenant_id)
    return counts
