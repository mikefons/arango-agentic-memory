"""Core retrieval (DESIGN.md §9) — Step 2a.

Parallel BM25 + vector search → RRF fusion → MMR diversity → tiered token-budget
assembly. Vector search scans the memories in scope exactly, up to
`vector_exact_max_memories`; past that it uses the Faiss IVF index once trained (§7, §15).
Embeddings live on the documents regardless of index state, so MMR diversity
always applies. HyDE / adaptive gate (full mode) land in
Step 2b; graph expansion (needs entities/edges) lands in Step 3.
"""

from __future__ import annotations

import dataclasses
import math
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, cast

import tiktoken
from arango.cursor import Cursor
from arango.database import StandardDatabase
from arango.exceptions import AQLQueryExecuteError

from ..client import ArmRunner
from ..config import settings
from ..embedding import FAKE_MODEL, Embedder, get_embedder
from ..embedding_cache import embed_batch_cached, embed_cached
from ..generation import Generator, get_generator
from ..lifecycle.decay import recency_boost, reset_access
from ..models import display_event_time, utcnow_iso
from ..schema.collections import (
    SEARCH_VIEW,
    STALE_VECTOR_ENTRY,
    forget_vector_state,
    has_vector_index,
    vector_index_ready,
    vector_index_state,
    vector_training_threshold,
)
from ..telemetry import StageTimer, metrics, span
from ..telemetry.logging import logger
from .dates import date_window
from .decompose import decompose
from .enrich import QueryCache, hyde, should_skip_retrieval
from .rerank import Reranker, get_reranker

VectorMode = Literal["index", "exact", "off"]


def _recency_aql(age_days: str) -> str:
    """Bounded recency multiplier (§11) for an AQL age-in-days expression: 1 + w·(f − ½), f
    falling linearly from 1 to 0 over `@rec_h` days. Mirrors `lifecycle.decay.recency_boost`."""
    return f"(1 + @rec_w * (MAX([0, MIN([1, 1 - ({age_days}) / @rec_h])]) - 0.5))"


def _recency_binds(now: str) -> dict[str, Any]:
    return {"now": now, "rec_w": settings.recency_weight, "rec_h": settings.recency_horizon_days}


# Recency (§11) is folded into the ranking SORT so it shapes *candidate selection* (pool
# membership), not only the post-fusion reorder. It is bounded: an exponential age decay
# here outvoted relevance and pushed out old-but-needed evidence. `@now` is the reference
# instant. A pinned memory counts as just read.
_DECAY = "NOT_NULL(doc.strength, 1.0) * " + _recency_aql(
    'doc.pinned == true ? 0 : DATE_DIFF(NOT_NULL(doc.accessed_at, @now), @now, "s") / 86400.0'
)

_BM25_QUERY = f"""
FOR doc IN {SEARCH_VIEW}
  SEARCH ANALYZER(doc.text IN TOKENS(@query, "text_en")
                  OR doc.prospective_queries IN TOKENS(@query, "text_en"), "text_en")
     AND doc.tenant_id == @tenant_id
     AND doc.agent_id IN @agent_ids
  FILTER doc.invalid_at == null
  SORT BM25(doc) * ({_DECAY}) DESC
  LIMIT @pool
  RETURN {{ key: doc._key, text: doc.text, score: BM25(doc), agent_id: doc.agent_id,
            type: doc.type, kind: doc.kind, event_time: doc.event_time, pinned: doc.pinned,
            strength: doc.strength, accessed_at: doc.accessed_at, created_at: doc.created_at }}
"""

# Force the ArangoSearch view to index pending commits before returning, so a write
# is immediately visible to BM25 retrieval (MA-1 read-your-writes). arangosearch's
# `waitForSync` query option triggers the view commit; scoped to the tenant to keep
# it cheap. (Graph reads hit collections and are already immediately consistent; the
# vector arm updates on the Faiss index's own cadence and is not covered here.)
_VIEW_SYNC = f"""
FOR doc IN {SEARCH_VIEW}
  SEARCH doc.tenant_id == @tenant_id OPTIONS {{ waitForSync: true }}
  LIMIT 1 RETURN 1
"""


def force_view_sync(db: StandardDatabase, tenant_id: str) -> None:
    """Block until the BM25 search view reflects committed writes for this tenant."""
    db.aql.execute(_VIEW_SYNC, bind_vars={"tenant_id": tenant_id})

# APPROX_NEAR_COSINE requires the vector index; tenant/agent scoping is applied
# in the same loop so the shared index stays logically isolated (§7).
_VECTOR_QUERY = """
FOR doc IN memories
  FILTER doc.tenant_id == @tenant_id
     AND doc.agent_id IN @agent_ids
     AND doc.invalid_at == null
  // nProbe = IVF cells searched (§7). ArangoDB defaults to 1 when omitted, which loses
  // recall badly once the index trains (RCV-1 found ~30% vs the exact pre-train scan); pass
  // settings.n_probe so more of the trained index is searched. Higher = better recall, slower.
  LET score = APPROX_NEAR_COSINE(doc.embedding, @qvec, {nProbe: @nprobe})
  SORT score DESC
  LIMIT @pool
  RETURN { key: doc._key, text: doc.text, score: score, agent_id: doc.agent_id,
           type: doc.type, kind: doc.kind, event_time: doc.event_time, pinned: doc.pinned,
           strength: doc.strength, accessed_at: doc.accessed_at, created_at: doc.created_at }
"""

# The vector arm without the index: exact cosine over one tenant. Used for small scopes
# (see `_vector_mode`), and when the index holds an entry for a document revision that no longer
# exists (see `_vector_arm`). An embedding of another size, or all zeros, has no cosine: skipped.
_VECTOR_EXACT_QUERY = """
FOR doc IN memories
  FILTER doc.tenant_id == @tenant_id
     AND doc.agent_id IN @agent_ids
     AND doc.invalid_at == null
     AND doc.embedding != null
  LET score = COSINE_SIMILARITY(doc.embedding, @qvec)
  FILTER score != null
  SORT score DESC
  LIMIT @pool
  RETURN { key: doc._key, text: doc.text, score: score, agent_id: doc.agent_id,
           type: doc.type, kind: doc.kind, event_time: doc.event_time, pinned: doc.pinned,
           strength: doc.strength, accessed_at: doc.accessed_at, created_at: doc.created_at }
"""

# Memories an exact scan would read, counted from the scope index and stopping past the limit.
_SCOPE_COUNT_QUERY = """
RETURN LENGTH(
  FOR doc IN memories
    FILTER doc.tenant_id == @tenant_id
       AND doc.agent_id IN @agent_ids
       AND doc.invalid_at == null
    LIMIT @stop
    RETURN 1
)
"""

# Date arm: the memories dated inside the span a question names ("four weeks ago"), ranked by
# closeness to the query, or listed by date without a query vector (the reranker then orders
# them). Exact cosine over one tenant's window, so it needs no trained index.
_DATE_QUERY = """
FOR doc IN memories
  FILTER doc.tenant_id == @tenant_id
     AND doc.agent_id IN @agent_ids
     AND doc.invalid_at == null
     AND doc.event_time >= @start AND doc.event_time < @end
  LET score = LENGTH(@qvec) > 0 ? COSINE_SIMILARITY(doc.embedding, @qvec) : 0
  SORT score DESC, doc.event_time DESC
  LIMIT @pool
  RETURN { key: doc._key, text: doc.text, score: score, agent_id: doc.agent_id,
           type: doc.type, kind: doc.kind, event_time: doc.event_time, pinned: doc.pinned,
           strength: doc.strength, accessed_at: doc.accessed_at, created_at: doc.created_at }
"""

# Graph expansion (§9 stage 4): from seed memories → their entities → relates_to
# neighbours (0..hops) → other memories mentioning those entities. Ranked by the
# minimum relates_to hop distance (closer = stronger).
_GRAPH_QUERY = """
FOR start IN @seed_ids
  FOR entity IN 1..1 OUTBOUND start mentions
    FILTER entity.invalid_at == null
    // BFS + global vertex-uniqueness visits each reachable entity once, not once per
    // path — without it, hub entities cause a combinatorial path fan-out that dominated
    // retrieval latency (~900ms/query at 200 docs → ~110ms). `p` is then each entity's
    // shortest bridging path, which is what the hop/weight ranking below wants anyway.
    FOR related, redge, p IN 0..@hops ANY entity relates_to
      OPTIONS { bfs: true, uniqueVertices: "global" }
      FILTER related.invalid_at == null
      // SC-1c: bound the relates_to fan-out (BFS order) before the memory expansion, so a
      // dense single-tenant graph can't explode the traversal (§23). Global cap across
      // seeds; the top seeds are the highest-ranked hits, so their neighbourhoods win.
      LIMIT @max_neighbors
      // SC-1d: bound the memories expanded per related entity inside a subquery so a single
      // hub cannot consume the entire traversal budget and starve later seeds/neighbors.
      LET mems = (
        FOR mem IN 1..1 INBOUND related mentions
          FILTER mem.tenant_id == @tenant_id
             AND mem.agent_id IN @agent_ids
             AND mem.invalid_at == null
             AND mem._key NOT IN @seed_keys
          LIMIT @max_memories_per_entity
          RETURN { key: mem._key, accessed_at: mem.accessed_at, strength: mem.strength }
      )
      // mean EWA weight of the bridging relates_to edges (§12); 0 for the 0-hop self.
      LET path_w = LENGTH(p.edges) == 0 ? 0 : AVERAGE(p.edges[*].weight)
      FOR mem IN mems
        // Aggregate only the scalar ranking fields — NOT the memory doc. All rows for a
        // given key are the same `mem`, so MAX() of its scalars returns that constant;
        // buffering the whole doc (embedding included) of every path row through the
        // COLLECT blew the AQL memory limit on a real-embedding corpus (MA-8).
        COLLECT key = mem.key AGGREGATE hops = MIN(LENGTH(p.edges)),
                                        belief = MAX(related.belief),
                                        centrality = MAX(related.centrality),
                                        weight = MAX(path_w),
                                        accessed_at = MAX(mem.accessed_at),
                                        strength = MAX(mem.strength)
        // closer hops rank higher, scaled 0.5–1.0 by the bridge's salience —
        // the strongest of corroboration (belief, §12), PageRank centrality (§9),
        // or recency-weighted relation strength (EWA weight, §12) — then scaled by
        // the connected memory's bounded recency (§11).
        LET salience = MAX([NOT_NULL(belief, 0), NOT_NULL(centrality, 0), NOT_NULL(weight, 0)])
        LET age_days = DATE_DIFF(NOT_NULL(accessed_at, @now), @now, "s") / 86400.0
        LET recency = 1 + @rec_w * (MAX([0, MIN([1, 1 - age_days / @rec_h])]) - 0.5)
        LET decay = NOT_NULL(strength, 1.0) * recency
        LET score = (1.0 / (1.0 + hops)) * (0.5 + 0.5 * salience) * decay
        SORT score DESC
        LIMIT @pool
        // Fetch the text only for the surviving pool — a point lookup per row, so it never
        // enters the traversal's memory footprint.
        LET doc = DOCUMENT("memories", key)
        RETURN { key: key, score: score, agent_id: doc.agent_id,
                 text: doc.text, type: doc.type, kind: doc.kind, pinned: doc.pinned,
                 event_time: doc.event_time, created_at: doc.created_at,
                 strength: strength, accessed_at: accessed_at }
"""

# GW-2 rarity scoring (`graph_scoring="rarity"`, §23 rev 111): seed → its entities, rarest
# first → other memories mentioning each entity. A memory scores the sum, over every
# (seed, entity) that reaches it, of 1/(10 + seed rank) × 1/mention_count, so a rare entity
# shared with a top hit outweighs a hub shared with many. No relates_to hops: on
# 2WikiMultiHopQA every memory only the graph found was reached at 0 hops, and hops 1 added
# nothing. The caps sit in subqueries, so they bound each seed and each entity — a LIMIT at
# the top level of nested FORs caps the whole traversal (the structural query above).
_GRAPH_RARITY_QUERY = """
FOR si IN 0..(LENGTH(@seed_ids) - 1)
  LET w_seed = 1.0 / (10 + si)
  LET ents = (
    FOR e IN 1..1 OUTBOUND @seed_ids[si] mentions
      FILTER e.invalid_at == null
      SORT NOT_NULL(e.mention_count, 1) ASC
      LIMIT @max_entities_per_seed
      RETURN { id: e._id, name: e.name, n: NOT_NULL(e.mention_count, 1),
               w: 1.0 / MAX([NOT_NULL(e.mention_count, 1), 1]) })
  FOR ent IN ents
    LET mems = (
      FOR mem IN 1..1 INBOUND ent.id mentions
        FILTER mem.tenant_id == @tenant_id
           AND mem.agent_id IN @agent_ids
           AND mem.invalid_at == null
           AND mem._key NOT IN @seed_keys
        LIMIT @max_memories_per_entity
        RETURN { key: mem._key, accessed_at: mem.accessed_at, strength: mem.strength })
    FOR m IN mems
      COLLECT key = m.key AGGREGATE s = SUM(w_seed * ent.w),
                                    accessed_at = MAX(m.accessed_at),
                                    strength = MAX(m.strength)
        INTO via = { c: w_seed * ent.w, name: ent.name, n: ent.n, seed: @seed_ids[si] }
      LET age_days = DATE_DIFF(NOT_NULL(accessed_at, @now), @now, "s") / 86400.0
      LET recency = 1 + @rec_w * (MAX([0, MIN([1, 1 - age_days / @rec_h])]) - 0.5)
      LET score = s * NOT_NULL(strength, 1.0) * recency
      SORT score DESC
      LIMIT @pool
      LET doc = DOCUMENT("memories", key)
      LET best = FIRST(FOR v IN via SORT v.c DESC LIMIT 1 RETURN v)
      RETURN { key: key, score: score, agent_id: doc.agent_id,
               text: doc.text, type: doc.type, kind: doc.kind, pinned: doc.pinned,
               event_time: doc.event_time, created_at: doc.created_at,
               strength: strength, accessed_at: accessed_at,
               // GW-3: the strongest (seed, entity) that reached it, for bridge-context rerank
               bridge: best.name, bridge_mentions: best.n,
               seed_text: SUBSTRING(DOCUMENT(best.seed).text, 0, 200) }
"""
# Entities read per seed under rarity scoring (the rarest). Tuned on the 2Wiki pilot.
_GRAPH_RARITY_ENTITIES_PER_SEED = 20

# Summarised entities mentioned by the selected memories, most-mentioned-by-the-hits first
# (query relevance), then salience. Only Dream-State-distilled entities carry a summary.
_ENTITY_SUMMARIES = """
FOR mem_key IN @keys
  FOR e IN 1..1 OUTBOUND CONCAT('memories/', mem_key) mentions
    FILTER e.tenant_id == @tenant_id AND e.invalid_at == null
       AND e.summary != null AND e.summary != ""
    COLLECT id = e._key INTO grp = e
    LET rep = grp[0]
    LET salience = MAX([NOT_NULL(rep.belief, 0), NOT_NULL(rep.centrality, 0)])
    SORT LENGTH(grp) DESC, salience DESC, NOT_NULL(rep.mention_count, 0) DESC
    LIMIT @limit
    RETURN { name: rep.name, summary: rep.summary }
"""
_ENTITY_SUMMARY_LIMIT = 5

# GX-2: the memories named by stale hits' `superseded_by`, read-scoped like the arms.
_SUCCESSORS = """
FOR key IN @keys
  LET doc = DOCUMENT("memories", key)
  FILTER doc != null AND doc.tenant_id == @tenant_id AND doc.agent_id IN @agent_ids
     AND doc.invalid_at == null
  RETURN { key: doc._key, text: doc.text, agent_id: doc.agent_id,
           type: doc.type, event_time: doc.event_time, created_at: doc.created_at,
           strength: doc.strength, accessed_at: doc.accessed_at,
           superseded_by: doc.superseded_by, valid_to: doc.valid_to }
"""
# The links themselves, read live from the collection: the BM25 arm reads through the search
# view, whose copy of a memory lags an update (Dream's link) until the view's next commit.
_LINKS = """
FOR key IN @keys
  LET doc = DOCUMENT("memories", key)
  FILTER doc != null
  RETURN { key: key, superseded_by: doc.superseded_by, valid_to: doc.valid_to }
"""
# Hops followed from a stale hit to the statement that is current now (or as of `as_of`).
_SUCCESSOR_HOPS = 5

# Neighbour expansion: the turns within @window positions of each hit, in the hit's session,
# nearest first. A hit stored without a session or a position has none, and a turn at the hit's
# own position is not a neighbour — callers that never set `turn_index` leave every memory at 0.
# idx_mem_turn serves the inner lookup.
_NEIGHBORS = """
FOR key IN @keys
  LET hit = DOCUMENT("memories", key)
  FILTER hit != null AND hit.session_id != null AND hit.turn_index != null
  LET near = (
    FOR n IN memories
      FILTER n.tenant_id == @tenant_id AND n.agent_id == hit.agent_id
         AND n.session_id == hit.session_id
         AND n.turn_index >= hit.turn_index - @window
         AND n.turn_index <= hit.turn_index + @window
         AND n.turn_index != hit.turn_index
         AND n.invalid_at == null AND n.type != "working"
      SORT ABS(n.turn_index - hit.turn_index), n.turn_index
      LIMIT @cap
      RETURN { key: n._key, text: n.text, agent_id: n.agent_id, type: n.type,
               event_time: n.event_time, created_at: n.created_at,
               offset: n.turn_index - hit.turn_index }
  )
  FOR n IN near
    RETURN MERGE(n, { anchor: key })
"""

# The arms don't return embeddings (they are most of a read's bytes); only MMR's diversity
# term reads them, so they are fetched for it alone.
_EMBEDDINGS = """
FOR doc IN memories
  FILTER doc._key IN @keys
  RETURN { key: doc._key, embedding: doc.embedding }
"""

_ENCODER = tiktoken.get_encoding("cl100k_base")

_RRF_K = 60
_GRAPH_SEED_COUNT = 10
# Score gap between successive un-reranked tail candidates placed below the reranked head.
_RERANK_TAIL_STEP = 1e-6

# Tier token budget as fractions of max_memory_tokens (§9: 400/700/300/100 of 1500).
_TIER_FRACTIONS = {"working": 0.267, "episodic": 0.467, "semantic": 0.20, "reasoning": 0.067}
_TIER_ORDER = ("working", "episodic", "semantic", "reasoning")
_TYPE_TO_TIER = {"working": "working", "episodic": "episodic", "semantic": "semantic",
                 "step": "reasoning"}


# Takes the surfaced memory keys, to record their access somewhere else.
AccessSink = Callable[[list[str]], None]


@dataclass
class MemoryHit:
    text: str
    score: float
    source: str = "bm25"
    agent_id: str = ""  # provenance: which agent wrote it (MA-2 multi-agent reads)
    key: str = ""  # memory _key — internal (not exposed over the API); used by prime (MA-3)


@dataclass
class RetrieveResult:
    context: str = ""
    hits: list[MemoryHit] = field(default_factory=list)
    tokens_injected: int = 0


@dataclass
class _Candidate:
    key: str
    text: str
    embedding: list[float]  # empty unless MMR's diversity term needs it
    type: str
    signals: set[str] = field(default_factory=set)
    fused_score: float = 0.0
    strength: float = 1.0
    accessed_at: str = ""
    pinned: bool = False  # never decays (§11)
    agent_id: str = ""
    event_time: str | None = None  # IN-4: surfaced at assembly, never in the matched text
    created_at: str = ""
    superseded_by: str | None = None  # GX-2: the newer memory that updates this one
    valid_to: str | None = None       # GX-2: when it stopped being current
    stale: bool = False               # GX-2: superseded within this query's time view
    anchor: str | None = None         # neighbour expansion: the hit this turn sits next to
    offset: int = 0                   # …and its position relative to that hit
    # GW-3: for a graph row, the entity and the seed hit that reached it ("[via X: seed]")
    bridge: str | None = None
    # GW-5: the graph reached it only through an entity in too many memories to mean much
    common_bridge: bool = False
    kind: str = ""  # "observation" for a consolidated belief (it takes an observation slot)
    date_rank: int = 0  # 1-based rank in the date arm (0 = the date arm didn't return it)


def _common_bridge(row: dict[str, Any]) -> bool:
    """GW-5: whether a graph row's bridge entity is in more memories of the tenant than
    `graph_bridge_max_mentions`. Such a name (a conversation's speaker) links look-alikes, and
    giving them graph slots read behind it lifted them over the evidence (LoCoMo, DESIGN §23
    rev 117)."""
    cap = settings.graph_bridge_max_mentions
    return bool(row.get("bridge")) and cap > 0 and (row.get("bridge_mentions") or 1) > cap


def _candidate(row: dict[str, Any]) -> _Candidate:
    common = _common_bridge(row)
    return _Candidate(
        key=row["key"],
        text=row["text"],
        embedding=row.get("embedding") or [],
        type=row.get("type") or "episodic",
        strength=row.get("strength", 1.0) or 1.0,
        accessed_at=row.get("accessed_at") or "",
        pinned=bool(row.get("pinned")),
        agent_id=row.get("agent_id") or "",
        event_time=row.get("event_time"),
        created_at=row.get("created_at") or "",
        superseded_by=row.get("superseded_by"),
        valid_to=row.get("valid_to"),
        bridge=(f"[via {row['bridge']}: {row.get('seed_text') or ''}]"
                if row.get("bridge") and not common else None),
        common_bridge=common,
        kind=row.get("kind") or "",
    )


def _count_tokens(text: str) -> int:
    return len(_ENCODER.encode(text))


def _assemble_line(cand: _Candidate) -> str:
    """One injected context line — `- [event_time] text` when the memory carries a provenance
    time (IN-4), else `- text`. The time lives in a field, so it never affected retrieval. A
    stale statement (GX-2) is marked with when it was superseded."""
    when = f"[{display_event_time(cand.event_time)}] " if cand.event_time else ""
    stale = f"(superseded {cand.valid_to}) " if cand.stale else ""
    return f"- {when}{stale}{cand.text}"


def _entity_block(
    db: StandardDatabase, keys: list[str], tenant_id: str, budget: int
) -> tuple[str, int]:
    """The `Entity summaries:` section, packed best-first under `budget` tokens."""
    if not keys or budget <= 0:
        return "", 0
    rows = _run(db, _ENTITY_SUMMARIES,
                {"keys": keys, "tenant_id": tenant_id, "limit": _ENTITY_SUMMARY_LIMIT})
    header = "Entity summaries:"
    lines: list[str] = []
    used = _count_tokens(header)
    for row in rows:
        line = f"- {row['name']}: {row['summary']}"
        cost = _count_tokens(line)
        if used + cost > budget:
            break
        lines.append(line)
        used += cost
    if not lines:
        return "", 0
    return "\n".join([header, *lines]), used


def _cos(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _run(db: StandardDatabase, query: str, bind_vars: dict[str, Any]) -> list[dict[str, Any]]:
    cursor = cast(Cursor, db.aql.execute(query, bind_vars=bind_vars))
    return [row for row in cursor]


def _seed_keys(ranked_lists: list[list[dict[str, Any]]]) -> list[str]:
    """Top memory keys across the lexical/vector lists, used as graph seeds."""
    seeds: list[str] = []
    for rows in ranked_lists:
        for row in rows[:_GRAPH_SEED_COUNT]:
            if row["key"] not in seeds:
                seeds.append(row["key"])
    return seeds


def _arm_weight(name: str, graph_weight: float | None = None) -> float:
    """RRF weight per arm (§9).

    RRF assumes every input list ranks by the *same* notion of relevance. These arms don't:

    - **bm25** — ranks by "does this text answer this query". A true relevance ranker (1.0).
    - **vector** — ranks by embedding proximity to the *query*. That's topical similarity,
      which is only relevance when the query looks like the answer. On question→statement
      corpora it ranks noise (see `vector_weight`); HyDE (full mode) is the intended fix,
      since it embeds a hypothetical answer instead.
    - **graph** — ranks by hop distance × salience × decay: query-agnostic. A recall
      *expander*, not a ranker. At equal weight it buries the real hits (measured on
      LoCoMo: recall 0.06 at weight 1.0 vs 0.48 at 0.1).

    A mis-weighted arm doesn't just add noise — it *displaces* correct hits from the top-k,
    so an arm can score worse than useless. Tune per corpus. `graph_weight` overrides the
    graph arm's weight for one call (the reranked path uses `rrf_graph_weight_rerank`).
    """
    return {
        "bm25": settings.rrf_bm25_weight,
        "graph": settings.rrf_graph_weight if graph_weight is None else graph_weight,
        "vector": settings.rrf_vector_weight,
        "date": settings.rrf_date_weight,
    }.get(name, 1.0)


def _rrf_fuse(
    ranked_lists: list[list[dict[str, Any]]], names: list[str],
    graph_weight: float | None = None,
) -> list[_Candidate]:
    """Weighted reciprocal-rank fusion across ranked result lists, keyed by document."""
    by_key: dict[str, _Candidate] = {}
    for rows, name in zip(ranked_lists, names, strict=True):
        weight = _arm_weight(name, graph_weight)
        for rank, row in enumerate(rows, start=1):
            key = row["key"]
            cand = by_key.get(key)
            if cand is None:
                cand = by_key[key] = _candidate(row)
            cand.signals.add(name)
            if name == "date":
                cand.date_rank = rank
            cand.fused_score += weight / (_RRF_K + rank)
    return sorted(by_key.values(), key=lambda c: c.fused_score, reverse=True)


def _embed_query(emb: Embedder, query: str, *, tenant_id: str) -> list[float]:
    """Embed the query; on embedder error degrade to BM25-only (§15).

    Returns an empty vector instead of raising, so the BM25 arm still runs (the
    vector arm is skipped and MMR becomes relevance-blind). Memory must never
    break the turn — an embedder outage just costs the vector signal.
    """
    try:
        return embed_cached(emb, query, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 — §15: embedder down → BM25-only
        metrics.emit("degraded", op="retrieve", reason=type(exc).__name__)
        # Log the full message (MA-8): the class name alone hid the real cause.
        logger.warning(
            "retrieve degraded to bm25-only",
            extra={"reason": type(exc).__name__, "detail": str(exc)},
        )
        return []


def _embed_queries(
    emb: Embedder, queries: Sequence[str], *, tenant_id: str
) -> dict[str, list[float]]:
    """Batch-embed sub-queries for multihop; degrade to empty vectors on error (§15)."""
    try:
        return embed_batch_cached(emb, queries, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 — §15: embedder down → BM25-only
        metrics.emit("degraded", op="retrieve", reason=type(exc).__name__)
        logger.warning(
            "retrieve degraded to bm25-only",
            extra={"reason": type(exc).__name__, "detail": str(exc)},
        )
        return {q: [] for q in queries}


def _mmr(
    candidates: list[_Candidate], k: int, *, lambda_: float | None = None
) -> list[_Candidate]:
    """Maximal-marginal-relevance re-rank (§9). `lambda_` in [0,1] balances relevance vs
    diversity (1.0 = pure relevance → best recall); defaults to `settings.mmr_lambda`.

    Relevance is the **fused RRF score** (min-max normalized), NOT a single arm's query
    cosine — otherwise MMR discards BM25's lexical wins that the fusion earned, collapsing
    recall (measured 0.56 → 0.18 on LoCoMo). Diversity is the max cosine to already-picked
    candidates, so near-duplicates are still spread.
    """
    lam = settings.mmr_lambda if lambda_ is None else lambda_
    if not candidates:
        return []
    lo = min(c.fused_score for c in candidates)
    hi = max(c.fused_score for c in candidates)
    span = (hi - lo) or 1.0
    relevance = [(c.fused_score - lo) / span for c in candidates]
    if lam >= 1.0:
        # The diversity term is multiplied by zero, so skip the cosines (O(k²·n) pure-Python
        # dot products over full embeddings). Stable sort keeps the first-listed on ties,
        # which is what the strict `>` scan below picks.
        order = sorted(range(len(candidates)), key=lambda i: -relevance[i])
        return [candidates[i] for i in order[:k]]
    # Each candidate's max cosine to the picked set only changes by the newest pick, so keep
    # it as a running max instead of recomputing against every pick each round.
    diversity = [0.0] * len(candidates)
    remaining = list(range(len(candidates)))
    selected: list[_Candidate] = []
    while remaining and len(selected) < k:
        best = remaining[0]
        best_val = -math.inf
        for i in remaining:
            val = lam * relevance[i] - (1.0 - lam) * diversity[i]
            if val > best_val:
                best_val, best = val, i
        remaining.remove(best)
        picked = candidates[best]
        selected.append(picked)
        for i in remaining:  # first pick replaces the 0.0 default (cosines may be negative)
            sim = _cos(candidates[i].embedding, picked.embedding)
            diversity[i] = sim if len(selected) == 1 else max(diversity[i], sim)
    return selected


def _load_embeddings(db: StandardDatabase, candidates: list[_Candidate]) -> None:
    """Fill the candidates' embeddings in one query, for MMR with `lambda_ < 1`."""
    rows = _run(db, _EMBEDDINGS, {"keys": [c.key for c in candidates]})
    by_key = {row["key"]: row["embedding"] for row in rows}
    for cand in candidates:
        cand.embedding = by_key.get(cand.key) or []


def _neighbors(
    db: StandardDatabase,
    selected: list[_Candidate],
    window: int,
    *,
    tenant_id: str,
    as_of: datetime | None,
) -> list[_Candidate]:
    """The turns within `window` positions of each selected hit, in its session. Each turn is
    returned once, tied to its best-ranked hit; a turn that is itself a hit is left out. Ordered
    best hit first, nearest turn first — the order the token budget is spent in."""
    rank = {c.key: i for i, c in enumerate(selected)}
    rows = _run(db, _NEIGHBORS, {"keys": list(rank), "tenant_id": tenant_id, "window": window,
                                 "cap": 2 * window})
    rows.sort(key=lambda r: (rank[r["anchor"]], abs(r["offset"]), r["offset"]))
    out: list[_Candidate] = []
    seen = set(rank)
    for row in rows:
        if row["key"] in seen:
            continue
        seen.add(row["key"])
        cand = _candidate(row)
        cand.anchor, cand.offset = row["anchor"], row["offset"]
        cand.signals.add("neighbor")
        cand.fused_score = selected[rank[cand.anchor]].fused_score
        out.append(cand)
    return _as_of_filter(out, as_of) if as_of is not None else out


def _assemble_tiered(
    hits: list[_Candidate], max_tokens: int, neighbors: Sequence[_Candidate] = (),
) -> tuple[str, int, list[_Candidate]]:
    """Tiered token-budget assembly with roll-up of unused budget (§9). Returns the context, its
    token count, and the `neighbors` that fit: they only take budget the hits left, so expansion
    never displaces a retrieved memory, and each is placed next to its hit in turn order."""
    caps = {tier: int(frac * max_tokens) for tier, frac in _TIER_FRACTIONS.items()}
    tier_used = dict.fromkeys(_TIER_FRACTIONS, 0)
    chosen: list[_Candidate] = []
    total = 0

    ordered = sorted(
        hits, key=lambda c: (_TIER_ORDER.index(_TYPE_TO_TIER.get(c.type, "episodic")),
                             -c.fused_score)
    )
    # Pass 1 — respect per-tier caps.
    for cand in ordered:
        tier = _TYPE_TO_TIER.get(cand.type, "episodic")
        cost = _count_tokens(cand.text)
        if total + cost <= max_tokens and tier_used[tier] + cost <= caps[tier]:
            chosen.append(cand)
            tier_used[tier] += cost
            total += cost
    # Pass 2 — roll unused budget up across tiers, by score.
    for cand in sorted(hits, key=lambda c: -c.fused_score):
        if cand in chosen:
            continue
        cost = _count_tokens(cand.text)
        if total + cost <= max_tokens:
            chosen.append(cand)
            total += cost

    chosen.sort(key=lambda c: -c.fused_score)
    chosen_keys = {c.key for c in chosen}
    around: dict[str, list[_Candidate]] = {}
    for cand in neighbors:
        cost = _count_tokens(cand.text)
        if cand.anchor in chosen_keys and total + cost <= max_tokens:
            around.setdefault(cand.anchor, []).append(cand)
            total += cost
    # IN-4: prefix the memory's provenance time (a field, not part of the matched text) into the
    # injected line, so the answerer can reason over *when* without the date diluting retrieval.
    context = "\n".join(
        _assemble_line(c)
        for hit in chosen
        for c in sorted([hit, *around.get(hit.key, [])], key=lambda c: c.offset)
    )
    return context, total, [c for group in around.values() for c in group]


def retrieve(
    db: StandardDatabase,
    *,
    query: str,
    tenant_id: str,
    agent_id: str,
    read_agent_ids: list[str] | None = None,
    k: int = 10,
    max_memory_tokens: int = 1500,
    embedder: Embedder | None = None,
    mode: str = "lite",
    candidate_pool: int | None = None,
    n_lists: int | None = None,
    graph_hops: int | None = None,
    generator: Generator | None = None,
    cache: QueryCache | None = None,
    rerank: bool | None = None,
    reranker: Reranker | None = None,
    rerank_scoring: str | None = None,
    rerank_time_weight: float | None = None,
    record_access: bool = True,
    entity_summaries: bool | None = None,
    supersession: bool | None = None,
    as_of: str | None = None,
    neighbor_turns: int | None = None,
    access_sink: AccessSink | None = None,
    arm_runner: ArmRunner | None = None,
    observation_slots: int | None = None,
    query_time: str | None = None,
) -> RetrieveResult:
    """Instrumented retrieval (DESIGN.md §18): span + metrics + §15 degradation.

    `read_agent_ids` (MA-2) widens the read across multiple agents in one fused pass
    (e.g. own + shared crew tiers); `None` reads just `agent_id`. Writes are unaffected.
    `candidate_pool=None` uses `settings.candidate_pool` (RT-1); `rerank_scoring=None` /
    `rerank_time_weight=None` use their settings (RQ-3 — per-call overrides, so concurrent
    callers never mutate the shared settings). `record_access=False` skips the spaced-repetition
    access refresh — a read-only probe for evals that must not perturb the decay state the next
    query sees. `entity_summaries=None` uses `settings.retrieve_entity_summaries`: append the
    Dream State summaries of the entities the hits mention. `supersession=None` uses
    `settings.fact_supersession` (GX-2): rank a stale statement's current successor above it
    and mark it superseded. `as_of` (ISO date/time) restricts the view to memories that
    existed by then, with supersession judged as of that time. `neighbor_turns=None` uses
    `settings.retrieve_neighbor_turns`: also inject the turns within that many positions of
    each hit, in its session, from whatever budget the hits left. `access_sink` receives the
    surfaced keys instead of the access refresh being written here, so a server can write it
    after responding. `arm_runner` runs the BM25 and vector arms at once when the vector arm
    is on. `observation_slots=None` uses `settings.observation_slots`: the most observations
    added on top of the k memories; they never take a memory's place. With
    `settings.date_window` on, a query that names a span ("four weeks ago") also searches the
    memories dated in it, counted back from `query_time` (ISO; now when omitted). Any failure
    degrades to
    an empty (memory-less) result and a `degraded` event, so a memory fault never breaks the
    turn.
    """
    if as_of and _event_sort_key(as_of) is None:  # a caller error, not a memory fault
        raise ValueError(f"unparseable as_of {as_of!r}; use an ISO date or date-time")
    if query_time and _event_sort_key(query_time) is None:
        raise ValueError(f"unparseable query_time {query_time!r}; use an ISO date or date-time")
    pool = candidate_pool if candidate_pool is not None else settings.candidate_pool
    started = time.perf_counter()
    timer = StageTimer("retrieve")  # /health retrieve.<stage>: where a read's time goes
    try:
        with span("memory.retrieve", mode=mode):
            result = _retrieve_impl(
                db,
                timer=timer,
                query=query,
                tenant_id=tenant_id,
                agent_id=agent_id,
                read_agent_ids=read_agent_ids,
                k=k,
                max_memory_tokens=max_memory_tokens,
                embedder=embedder,
                mode=mode,
                candidate_pool=pool,
                n_lists=n_lists,
                graph_hops=graph_hops,
                generator=generator,
                cache=cache,
                rerank=rerank,
                reranker=reranker,
                rerank_scoring=rerank_scoring,
                rerank_time_weight=rerank_time_weight,
                record_access=record_access,
                entity_summaries=entity_summaries,
                supersession=supersession,
                as_of=as_of,
                neighbor_turns=neighbor_turns,
                access_sink=access_sink,
                arm_runner=arm_runner,
                observation_slots=observation_slots,
                query_time=query_time,
            )
    except Exception as exc:  # noqa: BLE001 — §15: memory failures never break the turn
        metrics.emit("degraded", op="retrieve", reason=type(exc).__name__)
        # Log the full message (MA-8): the class name alone hid the AQL reason (e.g. an
        # under-trained IVF index), which cost a full day of benchmark triage.
        logger.warning(
            "retrieve degraded",
            extra={"reason": type(exc).__name__, "detail": str(exc)},
        )
        return RetrieveResult()
    timer.record()
    metrics.emit(
        "retrieval",
        duration_ms=(time.perf_counter() - started) * 1000.0,
        results_k=len(result.hits),
        tokens_injected=result.tokens_injected,
        mode=mode,
    )
    return result


def _vector_ready(db: StandardDatabase, *, dimensions: int, n_lists: int | None) -> bool:
    return vector_index_ready(
        db,
        dimensions=dimensions,
        n_lists=n_lists or settings.vector_n_lists,
        train_factor=settings.vector_train_factor,
    )


def _vector_mode(
    db: StandardDatabase, *, embedder: Embedder, n_lists: int | None,
    tenant_id: str, agent_ids: list[str],
) -> VectorMode:
    """How this read searches by meaning: an exact scan of a small scope, else the index.

    The index is shared by all tenants and searches only `n_probe` of its cells, so it misses
    much of a small tenant's nearest memories, and takes longer than reading them all. The scan's
    cost grows with the memories in scope, so past `vector_exact_max_memories` it is the index,
    or nothing while there is none. The keyless embedder never scans: nearest by shared words
    only repeats BM25, with noise.
    """
    # Asked first even when the scan will win: this read may be the one that builds the index.
    ready = _vector_ready(db, dimensions=embedder.dimensions, n_lists=n_lists)
    without_scan: VectorMode = "index" if ready else "off"
    limit = settings.vector_exact_max_memories
    if not limit or embedder.model == FAKE_MODEL:
        return without_scan
    binds: dict[str, Any] = {"tenant_id": tenant_id, "agent_ids": agent_ids, "stop": limit + 1}
    in_scope = cast(int, next(iter(cast(Cursor, db.aql.execute(
        _SCOPE_COUNT_QUERY, bind_vars=binds)))))
    return "exact" if in_scope <= limit else without_scan


def _vector_arm(
    db: StandardDatabase, bind_vars: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """The vector arm's rows, or None if the index turns out to be gone: another process can
    drop it while this one still has it cached as ready.

    An index that holds an entry for a document revision that no longer exists fails every
    query whose nearest neighbours include it; that fault outlives the query, so this falls
    back to an exact scan of the tenant rather than losing the whole retrieve. Any other
    failure propagates."""
    try:
        return _run(db, _VECTOR_QUERY, bind_vars)
    except AQLQueryExecuteError as exc:
        if STALE_VECTOR_ENTRY in str(exc):
            metrics.emit("degraded", op="vector", reason="stale_vector_entry")
            logger.warning(
                "vector index has a stale entry; exact scan used. "
                "Run `arango-memory-ops vector-rebuild`",
                extra={"detail": str(exc)},
            )
            exact = {k: v for k, v in bind_vars.items() if k != "nprobe"}
            return _run(db, _VECTOR_EXACT_QUERY, exact)
        forget_vector_state(db)
        if has_vector_index(db):
            raise
        return None


def _gather_fused(
    db: StandardDatabase,
    *,
    query: str,
    query_vec: list[float] | None,
    agent_ids: list[str],
    tenant_id: str,
    candidate_pool: int,
    n_lists: int | None,
    graph_hops: int | None,
    embedder: Embedder,
    decay_binds: dict[str, Any],
    now: str,
    vector_mode: VectorMode | None = None,
    arm_runner: ArmRunner | None = None,
    timer: StageTimer | None = None,
    graph_weight: float | None = None,
    graph_scoring: str = "structural",
    window: tuple[str, str] | None = None,
) -> list[_Candidate]:
    """One query's arms (BM25 + vector + graph, + date when `window` is set) → RRF fusion →
    recency boost.

    The per-query core of retrieval, sorted by the recency-decayed fused score.
    Multihop (RQ-1) calls this once per sub-query and fuses the results a second time.

    When `query_vec` is `None` (lite mode), embedding runs inside `vector_arm` so it overlaps
    with `bm25_arm` whenever `arm_runner` is supplied. When `vector_mode` is also `None` on a
    real embedder with exact-scan enabled, `_vector_mode` and `_embed_query` both overlap with
    `bm25_arm` so BM25 never waits on the vector check or the embedding provider.
    """
    t = timer if timer is not None else StageTimer("retrieve")
    scope = {"tenant_id": tenant_id, "agent_ids": agent_ids, "pool": candidate_pool}
    # Overlap vector_mode + embed with bm25 when a real embedder can use exact scan and we have
    # parallel arm handles. Keyless / scan-disabled paths check vector_mode first so we never
    # spawn parallel arms or embed when the vector arm is off.
    defer_mode_to_arm = (
        vector_mode is None
        and arm_runner is not None
        and embedder.model != FAKE_MODEL
        and settings.vector_exact_max_memories > 0
    )
    if vector_mode is None and not defer_mode_to_arm:
        with t.stage("vector_check"):
            vector_mode = _vector_mode(
                db, embedder=embedder, n_lists=n_lists,
                tenant_id=tenant_id, agent_ids=agent_ids,
            )
    # Explicit empty query_vec → embedder already failed/degraded, BM25-only (§15).
    # `None` means embed lazily inside vector_arm once we know the vector arm will run.
    use_vector = bool(
        defer_mode_to_arm
        or (vector_mode != "off" and (query_vec is None or bool(query_vec)))
    )
    resolved_vec: list[float] = query_vec or []
    resolved_mode: VectorMode = vector_mode or "off"

    def bm25_arm(handle: StandardDatabase) -> list[tuple[str, list[dict[str, Any]]]]:
        with t.stage("bm25"):
            return [("bm25", _run(handle, _BM25_QUERY, {"query": query, **scope, **decay_binds}))]

    def vector_arm(handle: StandardDatabase) -> list[tuple[str, list[dict[str, Any]]]]:
        nonlocal resolved_vec, resolved_mode
        mode = vector_mode
        vec = query_vec
        if mode is None and vec is None:
            # Overlap the OpenAI/remote embed call with the ArangoDB vector-mode check so
            # neither blocks the other (and both overlap with bm25_arm on handle 1).
            def _embed() -> list[float]:
                with t.stage("embed"):
                    return _embed_query(embedder, query, tenant_id=tenant_id)

            with ThreadPoolExecutor(max_workers=1) as pool:
                embed_fut = pool.submit(_embed)
                with t.stage("vector_check"):
                    mode = _vector_mode(
                        handle, embedder=embedder, n_lists=n_lists,
                        tenant_id=tenant_id, agent_ids=agent_ids,
                    )
                vec = embed_fut.result()
        else:
            if mode is None:
                with t.stage("vector_check"):
                    mode = _vector_mode(
                        handle, embedder=embedder, n_lists=n_lists,
                        tenant_id=tenant_id, agent_ids=agent_ids,
                    )
            if mode == "off":
                resolved_mode = "off"
                return []
            if vec is None:
                with t.stage("embed"):
                    vec = _embed_query(embedder, query, tenant_id=tenant_id)
        resolved_mode = mode
        resolved_vec = vec
        if mode == "off" or not vec:
            return []
        with t.stage("vector"):
            if mode == "exact":
                return [("vector", _run(handle, _VECTOR_EXACT_QUERY, {"qvec": vec, **scope}))]
            rows = _vector_arm(
                handle, {"qvec": vec, "nprobe": settings.n_probe, **scope}
            )
        return [] if rows is None else [("vector", rows)]

    arms = [bm25_arm]
    if use_vector:
        arms.append(vector_arm)
    # With the vector arm on, a caller that has spare handles runs the arms at once.
    if arm_runner is not None and use_vector:
        results = arm_runner(db, arms)
    else:
        results = [arm(db) for arm in arms]
    names = [name for result in results for name, _ in result]
    ranked_lists = [rows for result in results for _, rows in result]

    # Graph expansion (§9 stage 4) + optional date-window arm. The date arm runs after the
    # graph seeds are drawn (so it never alters graph seeds), and when both run with spare
    # handles they execute in parallel.
    seed_keys = _seed_keys(ranked_lists)
    second_stage: list[Callable[[StandardDatabase], list[tuple[str, list[dict[str, Any]]]]]] = []
    if seed_keys:
        def graph_arm(handle: StandardDatabase) -> list[tuple[str, list[dict[str, Any]]]]:
            with t.stage("graph"):
                graph_binds: dict[str, Any] = {
                    "seed_ids": [f"memories/{k}" for k in seed_keys],
                    "seed_keys": seed_keys,
                    "tenant_id": tenant_id,
                    "agent_ids": agent_ids,
                    "max_memories_per_entity": settings.graph_max_memories_per_entity,
                    "pool": candidate_pool,
                    **decay_binds,
                }
                if graph_scoring == "rarity":
                    graph_query = _GRAPH_RARITY_QUERY
                    graph_binds["max_entities_per_seed"] = _GRAPH_RARITY_ENTITIES_PER_SEED
                else:
                    graph_query = _GRAPH_QUERY
                    graph_binds["hops"] = (
                        graph_hops if graph_hops is not None else settings.graph_hops
                    )
                    graph_binds["max_neighbors"] = settings.graph_max_neighbors
                graph_rows = _run(handle, graph_query, graph_binds)
            return [("graph", graph_rows)] if graph_rows else []

        second_stage.append(graph_arm)

    if window is not None:
        start, end = window
        qvec = resolved_vec if resolved_mode != "off" else []

        def date_arm(handle: StandardDatabase) -> list[tuple[str, list[dict[str, Any]]]]:
            with t.stage("date"):
                date_rows = _run(
                    handle, _DATE_QUERY, {**scope, "start": start, "end": end, "qvec": qvec}
                )
            return [("date", date_rows)] if date_rows else []

        second_stage.append(date_arm)

    if second_stage:
        stage_results = (
            arm_runner(db, second_stage)
            if arm_runner is not None and len(second_stage) > 1
            else [arm(db) for arm in second_stage]
        )
        for result in stage_results:
            for name, rows in result:
                ranked_lists.append(rows)
                names.append(name)
    with t.stage("fuse"):
        fused = _rrf_fuse(ranked_lists, names, graph_weight)

        # Recency/access boost (§9 stage 5, §11): a bounded multiplier on the fused score
        # by time since last access. (The AQL arms above also fold it into candidate
        # *selection*; this uniform pass weights final magnitude — RRF discards per-arm
        # score magnitude.) A pinned memory counts as just read.
        for cand in fused:
            accessed = now if cand.pinned else (cand.accessed_at or now)
            cand.fused_score *= cand.strength * recency_boost(
                accessed, now, settings.recency_weight, settings.recency_horizon_days
            )
        fused.sort(key=lambda c: -c.fused_score)
    return fused


def _fuse_candidate_lists(lists: list[list[_Candidate]]) -> list[_Candidate]:
    """Second-level RRF across sub-query candidate lists (RQ-1 multi-hop).

    Each list is already a full relevance ranking (bm25/vector/graph fused + recency),
    so all fuse at weight 1.0 — unlike the per-arm weighting inside `_gather_fused`. A
    document surfaced by several sub-questions accumulates RRF mass, which is exactly the
    multi-hop signal to reward. The merged candidate's fused_score is recomputed from
    rank alone; arm provenance (signals) is unioned for the hit `source`.
    """
    by_key: dict[str, _Candidate] = {}
    for cands in lists:
        for rank, cand in enumerate(cands, start=1):
            merged = by_key.get(cand.key)
            if merged is None:
                merged = dataclasses.replace(cand, signals=set(cand.signals), fused_score=0.0)
                by_key[cand.key] = merged
            else:
                merged.signals |= cand.signals
            merged.fused_score += 1.0 / (_RRF_K + rank)
    return sorted(by_key.values(), key=lambda c: c.fused_score, reverse=True)


_EVENT_TIME = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:\D{1,12}?(\d{1,2}):(\d{2}))?")


def _event_sort_key(event_time: str | None) -> datetime | None:
    """Sortable content time from an `event_time` string (IN-4), else None. Handles ISO and
    LongMemEval's `2023/05/20 (Sat) 02:21` (date + optional time); `parse_explicit_time` can't be
    used here — it reads that format as a bare year, collapsing a whole year of sessions."""
    if not event_time:
        return None
    m = _EVENT_TIME.search(event_time)
    if not m:
        return None
    year, month, day, hour, minute = m.groups()
    try:
        return datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0))
    except ValueError:
        return None


def memory_time_key(event_time: str | None, created_at: str | None) -> datetime | None:
    """A memory's content time: its `event_time` when parseable, else its write time."""
    return _event_sort_key(event_time) or _event_sort_key(created_at)


def _as_of_filter(cands: list[_Candidate], as_of: datetime) -> list[_Candidate]:
    """Only memories that existed by `as_of` (GX-2 point-in-time view)."""
    out = []
    for c in cands:
        t = memory_time_key(c.event_time, c.created_at)
        if t is None or t <= as_of:
            out.append(c)
    return out


def _supersession(
    db: StandardDatabase,
    selected: list[_Candidate],
    k: int,
    *,
    tenant_id: str,
    agent_ids: list[str],
    as_of: datetime | None,
) -> list[_Candidate]:
    """GX-2: for each selected memory superseded within the time view, mark it stale and rank
    its current successor (followed along the chain) just above it — pulling the successor in
    when retrieval missed it. Selection stays at k: pulled-in successors displace the lowest
    others. Nothing is dropped for being stale; the old statement keeps its place below."""

    def in_view(t: str | None, created: str | None = None) -> bool:
        if as_of is None:
            return True
        key = memory_time_key(t, created)
        return key is not None and key <= as_of

    by_key = {c.key: c for c in selected}
    for link in _run(db, _LINKS, {"keys": list(by_key)}):
        cand = by_key[link["key"]]
        cand.superseded_by, cand.valid_to = link["superseded_by"], link["valid_to"]
    pulled: set[str] = set()
    cache: dict[str, _Candidate | None] = {}

    def fetch(key: str) -> _Candidate | None:
        if key not in cache:
            rows = _run(db, _SUCCESSORS,
                        {"keys": [key], "tenant_id": tenant_id, "agent_ids": agent_ids})
            cache[key] = _candidate(rows[0]) if rows else None
        return cache[key]

    for cand in list(selected):
        if not cand.superseded_by or not in_view(cand.valid_to):
            continue
        current: _Candidate | None = None
        nxt: str | None = cand.superseded_by
        for _ in range(_SUCCESSOR_HOPS):
            succ = by_key.get(nxt) if nxt else None
            succ = succ or (fetch(nxt) if nxt else None)
            if succ is None or not in_view(succ.event_time, succ.created_at):
                break
            current = succ
            if not succ.superseded_by or not in_view(succ.valid_to):
                break
            nxt = succ.superseded_by
        if current is None:
            continue
        cand.stale = True
        if current.key not in by_key:
            current.signals.add("supersession")
            by_key[current.key] = current
            pulled.add(current.key)
        current.fused_score = max(current.fused_score, cand.fused_score + _RERANK_TAIL_STEP)

    ranked = sorted(by_key.values(), key=lambda c: -c.fused_score)
    while len(ranked) > k:
        drop = next((c for c in reversed(ranked) if c.key not in pulled), None)
        if drop is None:
            break
        ranked.remove(drop)
    return ranked


def _newness(event_times: Sequence[str | None]) -> list[float]:
    """Rank-scaled content-time newness in [0, 1] (oldest distinct time 0, newest 1). Rank-based
    so no time-scale knob is needed; equal times share a value. Unparseable/missing times, or a
    head with fewer than two distinct times, get the neutral 0.5 (no push either way)."""
    keys = [_event_sort_key(t) for t in event_times]
    distinct = sorted({k for k in keys if k is not None})
    if len(distinct) < 2:
        return [0.5] * len(keys)
    pos = {k: i / (len(distinct) - 1) for i, k in enumerate(distinct)}
    return [pos[k] if k is not None else 0.5 for k in keys]


def _head_scores(
    head: list[_Candidate], ce: list[float], *, scoring: str, time_weight: float
) -> list[float]:
    """Final score per head candidate under an RQ-3 scoring mode. `head` arrives in fused order,
    so a candidate's position is its fused rank."""
    if scoring == "replace":
        return ce
    if scoring == "rrf":
        # Rank-level blend: no calibration between RRF and cross-encoder scores is needed, and
        # the fused rank carries back the arm consensus + recency that "replace" discards.
        # Stable sort → cross-encoder ties keep fused order.
        ce_rank = [0] * len(ce)
        for r, i in enumerate(sorted(range(len(ce)), key=lambda i: -ce[i]), 1):
            ce_rank[i] = r
        return [1.0 / (_RRF_K + ce_rank[i]) + 1.0 / (_RRF_K + i + 1) for i in range(len(ce))]
    if scoring == "event_time":
        # Reranker scores are already relevance probabilities in [0, 1] (the `Reranker`
        # contract), so β adds on that scale directly — no squashing.
        newness = _newness([c.event_time for c in head])
        return [s + time_weight * n for s, n in zip(ce, newness, strict=True)]
    raise ValueError(f"unknown rerank_scoring {scoring!r}")


def _rerank_scores(rk: Reranker, query: str, head: list[_Candidate]) -> Sequence[float]:
    """Cross-encoder scores for `head`.

    GW-3: a memory only the graph found is also read behind its bridge — the entity and the
    seed hit that link it to the query — and scored as the mean of the two readings. A
    pointwise reranker can't see that a hop-2 passage answers the question without the
    passage that leads to it; the mean (not the max) keeps a weak bridge from lifting it
    over a direct hit.
    """
    bridged = ([i for i, c in enumerate(head) if c.bridge and c.signals == {"graph"}]
               if settings.graph_rerank_bridge else [])
    via_texts = [f"{head[i].bridge} {head[i].text}" for i in bridged]
    # One batch for both readings: a second predict call costs more than its pairs.
    out = list(rk.score(query, [c.text for c in head] + via_texts))
    if len(out) != len(head) + len(via_texts):
        raise ValueError(f"reranker returned {len(out)} scores for "
                         f"{len(head) + len(via_texts)} texts")
    scores, via = out[: len(head)], out[len(head):]
    for i, v in zip(bridged, via, strict=True):
        scores[i] = (float(scores[i]) + float(v)) / 2
    return scores


def _rerank(
    candidates: list[_Candidate],
    query: str,
    *,
    reranker: Reranker | None,
    top_n: int,
    scoring: str = "replace",
    time_weight: float = 0.0,
    graph_slots: int = 0,
) -> list[_Candidate]:
    """Cross-encoder rerank of the top-N fused candidates (RQ-2b), scored per `scoring` (RQ-3):
    "replace" (the RQ-2b default) sets `fused_score` to the reranker's joint (query, text)
    relevance, so MMR selects by relevance rather than fusion rank — the fix for
    in-pool-but-unranked golds (§23); "rrf" and "event_time" blend fused rank / content time
    back in (see `_head_scores`).

    Only the top-N are re-scored; the rest follow *below* the reranked block in their fused
    order, so `k > top_n` still returns k hits instead of silently truncating. Any reranker
    error degrades to the fused order (§15) — memory never breaks.

    GW-3: the best `graph_slots` memories only the graph found join the head too. The graph
    arm's low fusion weight leaves them below the window, where the reranker never sees them.
    GW-5: not those reached only through a common entity (`common_bridge`).
    """
    head, tail = candidates[:top_n], candidates[top_n:]
    if graph_slots:
        slotted = [c for c in tail
                   if c.signals == {"graph"} and not c.common_bridge][:graph_slots]
        if slotted:
            ids = {id(c) for c in slotted}
            head = head + slotted
            tail = [c for c in tail if id(c) not in ids]
            candidates = head + tail
    if not head:
        return candidates
    try:
        rk = reranker or get_reranker()
        scores = _rerank_scores(rk, query, head)
        if len(scores) != len(head):
            raise ValueError(f"reranker returned {len(scores)} scores for {len(head)} texts")
        final = _head_scores(
            head, [float(s) for s in scores], scoring=scoring, time_weight=time_weight
        )
    except Exception as exc:  # noqa: BLE001 — §15: a rerank fault falls back, never breaks
        metrics.emit("degraded", op="rerank", reason=type(exc).__name__)
        logger.warning("rerank failed; using fused order",
                       extra={"reason": type(exc).__name__, "detail": str(exc)})
        return candidates
    for cand, score in zip(head, final, strict=True):
        cand.fused_score = score
    head.sort(key=lambda c: c.fused_score, reverse=True)
    # The tail's RRF scores (~0.01–0.05) aren't comparable to cross-encoder logits (often
    # negative), so appending them raw could rank a tail item above the reranked head.
    # Re-score the tail just under the head's minimum instead: a tiny step keeps its fused
    # order without stretching the min-max span MMR normalizes relevance over.
    floor = head[-1].fused_score
    for i, cand in enumerate(tail, 1):
        cand.fused_score = floor - i * _RERANK_TAIL_STEP
    return head + tail


def _observation_floor(
    selected: Sequence[_Candidate], observed: list[_Candidate], rank: int,
) -> list[_Candidate]:
    """Keep the observations that score at least as well as the `rank`-th best memory (0 = keep
    all). A broad summary ("the user's hobbies are …") is loosely near most open questions, so
    without a floor it fills its slot and pulls off-topic interests into the answer."""
    if not rank or not observed or not selected:
        return observed
    scores = sorted((c.fused_score for c in selected), reverse=True)
    floor = scores[min(rank, len(scores)) - 1]
    return [c for c in observed if c.fused_score >= floor]


def _retrieve_impl(
    db: StandardDatabase,
    *,
    query: str,
    tenant_id: str,
    agent_id: str,
    read_agent_ids: list[str] | None = None,
    k: int = 10,
    max_memory_tokens: int = 1500,
    embedder: Embedder | None = None,
    mode: str = "lite",
    candidate_pool: int = 100,
    n_lists: int | None = None,
    graph_hops: int | None = None,
    generator: Generator | None = None,
    cache: QueryCache | None = None,
    rerank: bool | None = None,
    reranker: Reranker | None = None,
    rerank_scoring: str | None = None,
    rerank_time_weight: float | None = None,
    record_access: bool = True,
    entity_summaries: bool | None = None,
    supersession: bool | None = None,
    as_of: str | None = None,
    neighbor_turns: int | None = None,
    access_sink: AccessSink | None = None,
    arm_runner: ArmRunner | None = None,
    timer: StageTimer | None = None,
    observation_slots: int | None = None,
    query_time: str | None = None,
) -> RetrieveResult:
    """BM25 (+ vector when trained) → RRF → (rerank) → MMR → tiered token-budget assembly.

    Full mode adds the adaptive gate (may skip retrieval) and HyDE (embeds a
    hypothetical answer instead of the raw query) ahead of the core stages (§9).
    Multihop mode (RQ-1) decomposes the query into independent sub-lookups, gathers
    each *plus the original query*, and fuses the results a second time before the
    shared MMR/assembly tail — so it is a superset of the single-shot result.
    """
    emb = embedder or get_embedder()
    t = timer if timer is not None else StageTimer("retrieve")

    # Reference instant + decay rate shared by the AQL arms and the post-fusion pass.
    now = utcnow_iso()
    decay_binds = _recency_binds(now)
    # Multi-agent read (MA-2): a 1-element list on the default path keeps the same plan.
    agent_ids = [agent_id] if read_agent_ids is None else read_agent_ids

    use_rerank = settings.rerank_enabled if rerank is None else rerank
    # A reranked read may lift the graph arm so its finds land inside the rerank window.
    graph_weight = settings.rrf_graph_weight_rerank if use_rerank else None
    # Unset: rarity on reranked reads (where graph rerank slots and bridge context use it),
    # structural otherwise (§23 rev 112).
    graph_scoring = settings.graph_scoring or ("rarity" if use_rerank else "structural")
    span_days = None
    if settings.date_window:
        ref = _event_sort_key(query_time or now)
        span_days = date_window(query, ref) if ref is not None else None

    def gather(
        q: str, vec: list[float] | None, vector_mode: VectorMode | None = None
    ) -> list[_Candidate]:
        """Run the per-query arm gather with this call's shared scope bound."""
        return _gather_fused(
            db,
            query=q,
            query_vec=vec,
            agent_ids=agent_ids,
            tenant_id=tenant_id,
            candidate_pool=candidate_pool,
            n_lists=n_lists,
            graph_hops=graph_hops,
            embedder=emb,
            decay_binds=decay_binds,
            now=now,
            vector_mode=vector_mode,
            arm_runner=arm_runner,
            timer=t,
            graph_weight=graph_weight,
            graph_scoring=graph_scoring,
            window=span_days,
        )

    if mode == "multihop":
        # RQ-1: split into independent sub-lookups; ≤1 falls back to single-shot on the
        # original query (decompose() returns [query]), so a mis-fire never regresses.
        gen = generator or get_generator()
        subqueries = decompose(query, generator=gen, cache=cache)
        if len(subqueries) > 1:
            # Always fuse the *original* query's list alongside the sub-queries, so multihop
            # is a superset of single-shot: decomposition can only add evidence, never lose
            # a hit the full question would have found (RQ-1d). Check vector_mode once and
            # batch-embed all queries in one provider call instead of N sequential ones.
            queries = [query, *subqueries]
            with t.stage("vector_check"):
                mh_mode = _vector_mode(
                    db, embedder=emb, n_lists=n_lists,
                    tenant_id=tenant_id, agent_ids=agent_ids,
                )
            if mh_mode != "off":
                with t.stage("embed"):
                    vecs = _embed_queries(emb, queries, tenant_id=tenant_id)
            else:
                vecs = {q: [] for q in queries}
            lists = [gather(q, vecs[q], mh_mode) for q in queries]
            fused = _fuse_candidate_lists(lists)
        else:
            fused = gather(query, None, None)
    else:
        # Full-mode enrichment (§9 stages 1–2). The query vector is computed once
        # here and reused for both vector search and MMR relevance.
        if mode == "full":
            gen = generator or get_generator()
            if should_skip_retrieval(query, generator=gen, cache=cache):
                return RetrieveResult()
            try:
                query_vec = hyde(query, generator=gen, embedder=emb, cache=cache).embedding
            except Exception as exc:  # noqa: BLE001 — §15: skip HyDE, fall back to query text
                metrics.emit("degraded", op="retrieve", reason=type(exc).__name__)
                logger.warning(
                    "hyde failed; using query text", extra={"reason": type(exc).__name__}
                )
                query_vec = _embed_query(emb, query, tenant_id=tenant_id)
            fused = gather(query, query_vec, None)
        else:
            # Lite mode: defer embedding (and on real embedders with arm_runner, vector_mode)
            # into `_gather_fused` so `embed` + `vector_check` overlap with `bm25_arm`.
            fused = gather(query, None, None)

    as_of_key = _event_sort_key(as_of) if as_of else None
    if as_of_key is not None:
        fused = _as_of_filter(fused, as_of_key)

    # Observations get their own slots on top of the k memories. Competing for the same slots,
    # they took ~7 of 20 on multi-session questions and pushed out the turns they summarise.
    slots = settings.observation_slots if observation_slots is None else observation_slots
    observed = [c for c in fused if c.kind == "observation"]
    fused = [c for c in fused if c.kind != "observation"]
    if not slots:
        observed = []

    if not fused and not observed:
        return RetrieveResult()

    # Cross-encoder rerank (RQ-2b): re-score the top-N fused candidates by joint relevance
    # before MMR. Opt-in via the `rerank` flag or `settings.rerank_enabled`; off the lite
    # default. Degrades to the fused order on any reranker error (handled in `_rerank`).
    if use_rerank:
        with t.stage("rerank"):
            fused = _rerank(
                fused, query, reranker=reranker, top_n=settings.rerank_top_n,
                graph_slots=settings.graph_rerank_slots,
                scoring=rerank_scoring or settings.rerank_scoring,
                time_weight=(settings.rerank_time_weight if rerank_time_weight is None
                             else rerank_time_weight),
            )
            if observed:
                observed = _rerank(
                    observed, query, reranker=reranker, top_n=settings.rerank_top_n,
                    scoring=rerank_scoring or settings.rerank_scoring,
                    time_weight=(settings.rerank_time_weight if rerank_time_weight is None
                                 else rerank_time_weight),
                )
    observed = observed[:slots]

    if settings.mmr_lambda < 1.0:
        with t.stage("mmr_embeddings"):
            _load_embeddings(db, fused)
    with t.stage("mmr"):
        selected = _mmr(fused, k)
        selected.sort(key=lambda c: -c.fused_score)
    if settings.fact_supersession if supersession is None else supersession:
        with t.stage("supersession"):
            selected = _supersession(db, selected, k, tenant_id=tenant_id,
                                     agent_ids=agent_ids, as_of=as_of_key)
    observed = _observation_floor(selected, observed, settings.observation_floor_rank)
    # The best memories from inside the named span join on top of the k hits. The reranker scores
    # wording alone, so the turn a question finds only by its date ("what did I buy four weeks
    # ago?") lands just below the cut (rank 21–23 of k=20 on LongMemEval).
    if settings.date_window_slots:
        chosen = {c.key for c in selected}
        dated = [c for c in fused if c.date_rank and c.key not in chosen]
        selected = [*selected, *dated[:settings.date_window_slots]]
    # Entity summaries take up to the semantic tier's share of
    # the budget first; the memories fill the rest, so the total stays within max_memory_tokens.
    entities, entity_tokens = "", 0
    if settings.retrieve_entity_summaries if entity_summaries is None else entity_summaries:
        with t.stage("entities"):
            entities, entity_tokens = _entity_block(
                db, [c.key for c in selected], tenant_id,
                int(_TIER_FRACTIONS["semantic"] * max_memory_tokens),
            )
    window = settings.retrieve_neighbor_turns if neighbor_turns is None else neighbor_turns
    with t.stage("neighbors"):
        nearby = (
            _neighbors(db, selected, window, tenant_id=tenant_id, as_of=as_of_key)
            if window > 0 else []
        )
    with t.stage("assemble"):
        context, tokens, nearby = _assemble_tiered(
            [*selected, *observed], max_memory_tokens - entity_tokens, nearby
        )
    if entities:
        context = f"{context}\n\n{entities}" if context else entities
        tokens += entity_tokens

    # Spaced repetition (§11): refresh the memories actually surfaced (Δt → 0).
    if record_access:
        keys = [c.key for c in [*selected, *observed]]
        if access_sink is not None:
            access_sink(keys)
        else:
            with t.stage("access"):
                reset_access(db, keys)

    hits = [
        MemoryHit(text=c.text, score=round(c.fused_score, 6),
                  source="+".join(sorted(c.signals)), agent_id=c.agent_id, key=c.key)
        for c in [*selected, *observed, *nearby]  # observations, then neighbours, follow the k hits
    ]
    return RetrieveResult(context=context, hits=hits, tokens_injected=tokens)


def diagnose_pool(
    db: StandardDatabase,
    *,
    query: str,
    tenant_id: str,
    agent_id: str,
    read_agent_ids: list[str] | None = None,
    candidate_pool: int = 100,
    n_lists: int | None = None,
    graph_hops: int | None = None,
    embedder: Embedder | None = None,
) -> list[MemoryHit]:
    """The full ranked fused candidate pool (BM25 ∪ vector ∪ graph → RRF → recency),
    *before* MMR and token-budget truncation — the lite single-shot pool `retrieve` picks
    its top-k from. Read-only, off the hot path; used by the RQ-2a miss diagnostic to tell
    whether a gold that missed top-k is still in the pool (a ranking failure) or absent
    entirely (a first-stage recall failure). Mirrors `diagnose_vector`.
    """
    emb = embedder or get_embedder()
    now = utcnow_iso()
    decay_binds = _recency_binds(now)
    agent_ids = [agent_id] if read_agent_ids is None else read_agent_ids
    query_vec = _embed_query(emb, query, tenant_id=tenant_id)
    fused = _gather_fused(
        db,
        query=query,
        query_vec=query_vec,
        agent_ids=agent_ids,
        tenant_id=tenant_id,
        candidate_pool=candidate_pool,
        n_lists=n_lists,
        graph_hops=graph_hops,
        embedder=emb,
        decay_binds=decay_binds,
        now=now,
    )
    return [
        MemoryHit(text=c.text, score=round(c.fused_score, 6),
                  source="+".join(sorted(c.signals)), agent_id=c.agent_id, key=c.key)
        for c in fused
    ]


def diagnose_vector(
    db: StandardDatabase,
    *,
    query: str = "diagnostic probe",
    tenant_id: str = "diag",
    embedder: Embedder | None = None,
) -> dict[str, Any]:
    """Vector-arm diagnostic (MA-8) — surfaces the *raw* failure the normal retrieve path
    swallows, for triaging a `retrieve degraded`.

    Reports corpus size vs. the training threshold and the index state, then runs the real
    retrieval via `_retrieve_impl` (which does not swallow, unlike `retrieve`). On failure
    it captures the exact exception string (e.g. the AQL reason for an under-trained IVF
    index) instead of the bare class name. Read-only apart from a lazy index build.
    """
    emb = embedder or get_embedder()
    n_lists = settings.vector_n_lists
    factor = settings.vector_train_factor
    corpus = cast(int, db.collection("memories").count())
    forget_vector_state(db)  # probe the live index, not a cached answer
    report: dict[str, Any] = {
        "corpus": corpus,
        "n_lists": n_lists,
        "train_factor": factor,
        "training_threshold": vector_training_threshold(n_lists, factor),
        "index_state": vector_index_state(db),
        "dimensions": emb.dimensions,
    }
    try:
        result = _retrieve_impl(
            db, query=query, tenant_id=tenant_id, agent_id=tenant_id, embedder=emb
        )
        report["ok"] = True
        report["hits"] = len(result.hits)
    except Exception as exc:  # noqa: BLE001 — the whole point is to expose the raw error
        report["ok"] = False
        report["error_type"] = type(exc).__name__
        report["error"] = str(exc)
    return report
