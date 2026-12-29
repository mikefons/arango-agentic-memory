"""Environment-driven settings for the memory core."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Access scopes, ordered least → most privileged (MA-7). `consolidate` is a superset
# of `write` (may also do normal writes) and is required to write an `*::insight` tier.
Scope = Literal["read", "write", "consolidate"]
_SCOPE_RANK: dict[str, int] = {"read": 0, "write": 1, "consolidate": 2}


def scope_allows(have: str, need: str) -> bool:
    """True if `have` is at least as privileged as `need` (MA-7 ordered scopes)."""
    return _SCOPE_RANK.get(have, -1) >= _SCOPE_RANK.get(need, 99)


class ApiKeyEntry(BaseModel):
    """What an API key grants (DESIGN.md §17): a tenant, a scope, and optionally the
    set of agents it may act as (MA-7). `agent_ids=None` → any agent (default). Entries
    support a glob-lite suffix (`"research::*"`) to grant a whole crew tier."""

    tenant_id: str
    scope: Scope = "read"
    agent_ids: list[str] | None = None
    # A delegate key (MCP-1) is a trusted service's credential — e.g. the MCP server in OAuth
    # mode — that acts *on behalf of* a caller it has already authenticated, asserting that
    # caller's identity in `X-On-Behalf-Of-*` headers. It must always assert; its `tenant_id`
    # (or "*" for any tenant), `scope` and `agent_ids` cap what it may assert.
    delegate: bool = False

    @model_validator(mode="after")
    def _wildcard_tenant_needs_delegate(self) -> ApiKeyEntry:
        if self.tenant_id == "*" and not self.delegate:
            raise ValueError('tenant_id "*" is only valid on a delegate key')
        return self


class Settings(BaseSettings):
    """Core configuration, populated from environment / .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ArangoDB connection target. "local" = Docker container; "arangograph" =
    # Arango's managed cloud. Informational (drives defaults/telemetry); the
    # actual connection is driven by the url/auth/tls fields below.
    arango_target: Literal["local", "arangograph"] = "local"

    # ArangoDB
    arango_url: str = "http://localhost:8529"
    arango_db: str = "agentic_memory"
    arango_username: str = "root"
    arango_password: str = "changeme"
    arango_bearer_token: str | None = None
    # TLS verification for HTTPS endpoints (ArangoGraph). True verifies certs;
    # may be a CA-bundle path. Ignored for plain-http local connections.
    arango_tls_verify: bool = True
    arango_request_timeout: int = 60
    # Opening a connection and sending the request get their own, shorter limit; waiting for the
    # answer keeps the one above. A failed connect or send is tried again.
    arango_connect_timeout: float = Field(default=10.0, gt=0)
    # Log any database call that takes at least this long (0 = don't). Failures are always logged.
    arango_slow_call_seconds: float = Field(default=5.0, ge=0)
    # A pooled connection idle for longer than this is reopened before use, since a proxy or
    # load balancer may have dropped it without saying so (0 = reuse regardless).
    arango_max_idle_seconds: float = Field(default=30.0, ge=0)
    # A connection whose other end acknowledges nothing for this long is given up and the call
    # sent again (0 = wait for the request timeout). A slow query doesn't count as silent.
    arango_silent_seconds: float = Field(default=10.0, ge=0)
    # Database connections the API leases to concurrent requests (the durable write queue
    # keeps a second pool of the same size). A request past the limit waits for one.
    arango_pool_size: int = Field(default=16, ge=1, le=128)

    # Embeddings
    openai_api_key: str | None = None
    embedding_model: str = "text-embedding-3-small"
    # Optional OpenAI-compatible base URL (Ollama, vLLM, LiteLLM, Azure, OpenRouter, Together).
    # When set, `OPENAI_API_KEY` becomes optional (local servers typically ignore it).
    embedding_base_url: str | None = None
    # "openai" (real, including OpenAI-compatible endpoints via `embedding_base_url`) or "fake"
    # (deterministic, no key — tests/sim). Default "fake" so dev/test/CI run keyless; the
    # reference app/prod set "openai".
    embedding_provider: Literal["openai", "fake"] = "fake"
    # Dimensionality for the fake embedder and for custom OpenAI-compatible models not listed in
    # `OpenAIEmbedder._DIMENSIONS` (e.g. Ollama `nomic-embed-text` = 768).
    embedding_dimensions: int = 256

    # How long one call to the embedding or language model may go without an answer before it is
    # given up and tried again. The model libraries wait 10 minutes. A language-model call that
    # allows a long reply gets longer (`generation.py`).
    model_timeout_seconds: float = Field(default=60.0, gt=0)

    # Background / extraction LLM
    anthropic_api_key: str | None = None
    background_model: str = "claude-haiku-5-5"
    # Every background call is a short single-shot completion (a one-word verdict, a summary,
    # extraction JSON). Haiku 5.5 thinks by default, and thinking counts toward max_tokens, so a
    # small cap can end with no text at all. False sends `thinking: disabled` (accepted by Haiku
    # 5.5 at effort <= high and by Haiku 4.5); set True to leave thinking to the model's default
    # — required for models that reject `disabled` (Opus 5.5, Sonnet 5.5, Fable).
    background_thinking: bool = False
    # "anthropic" (real) or "fake" (deterministic, no key — tests/sim). Used by
    # full-mode enrichment (HyDE, adaptive gate). Default "fake" so dev/CI run keyless.
    generation_provider: Literal["anthropic", "fake"] = "fake"

    # Reranker (RQ-2b): a cross-encoder re-scores the fused candidate pool by joint
    # (query, passage) relevance before MMR — the diagnosed fix for in-pool-but-unranked
    # golds (§9, §23). Opt-in and off the lite hot path; degrades to the fused order if the
    # model is unavailable. "local" needs the `rerank` extra (sentence-transformers);
    # "cohere" / "jina" / "voyage" / "http" call a hosted or self-hosted HTTP `/rerank`
    # service via httpx (zero torch dependency, ~80–150 ms vs 3.3 s on CPU).
    rerank_enabled: bool = False
    reranker_provider: Literal["local", "fake", "cohere", "jina", "voyage", "http"] = "fake"
    reranker_model: str = "BAAI/bge-reranker-base"
    reranker_api_key: str | None = None
    # Optional base URL override for hosted rerankers; required when reranker_provider="http"
    # (e.g. a self-hosted TEI / vLLM / Infinity / LiteLLM `/rerank` endpoint).
    reranker_base_url: str | None = None
    # How many top fused candidates to re-score (cost scales with this); the rest keep their
    # fused order below the reranked block (re-scored under the head's minimum, since RRF
    # scores and cross-encoder logits aren't on the same scale).
    rerank_top_n: int = Field(default=50, ge=1)
    # How the reranked head is scored (RQ-3). "replace" = cross-encoder score only (RQ-2b);
    # "rrf" = rank-blend of cross-encoder rank + fused rank (restores arm consensus/recency);
    # "event_time" = cross-encoder probability + rerank_time_weight × newness of the memory's
    # content time (event_time), so a newer statement of the same fact outranks a stale one.
    # Measured in RQ-3 (DESIGN §23): keep "replace" — "event_time" fixes update ordering but
    # costs temporal-reasoning accuracy and recall; "rrf" is neutral.
    rerank_scoring: Literal["replace", "rrf", "event_time"] = "replace"
    rerank_time_weight: float = Field(default=0.1, ge=0.0)

    # Core service
    core_host: str = "0.0.0.0"
    core_port: int = 8080

    # Durable write path (DESIGN.md §15)
    write_max_retries: int = Field(default=5, ge=1)
    write_backoff_base: float = Field(default=0.5, ge=0.0)

    # Entity extraction (DESIGN.md §8 Stage 2). Tiers behind the `Extractor`
    # Protocol: "fake" (deterministic, no models — tests/sim), "spacy" (NER, the
    # `extraction` extra), "gliner" (GLiNER NER + GLiREL typed relations, torch),
    # "haiku" (LLM via the generator), "layered" (spaCy→GLiNER→Haiku chain).
    extraction_provider: Literal["fake", "spacy", "gliner", "haiku", "layered"] = "fake"
    # Per-memory extraction in the batched graph pass runs under a bounded thread pool (IN-7):
    # independent LLM/NER calls, so concurrency collapses the wall for an I/O-bound extractor
    # (haiku = one LLM call per turn). Helps LLM tiers most; neutral for fake/spaCy.
    extraction_concurrency: int = Field(default=8, ge=1)
    # Memories packed into one LLM extraction call by `HaikuExtractor.extract_batch` during
    # `write_entities_many`. Default 4 hits the latency/cost sweet spot with
    # `extraction_concurrency=8` (up to 32 memories in one parallel wave, ~4x fewer LLM calls,
    # without the 10–12s single-completion output-token stall measured at batch_size=10).
    # Set 1 for one call per memory.
    extraction_batch_size: int = Field(default=4, ge=1, le=32)
    spacy_model: str = "en_core_web_sm"
    gliner_model: str = "urchade/gliner_mediumv2.1"
    # Candidate entity labels GLiNER scores against, and the relation labels
    # GLiREL/Haiku may emit. The four base relation types are stored as one undirected edge per
    # entity pair; any other named here is stored directed, one edge per type. Use "haiku" for
    # those: GLiREL ("gliner", and "layered", which asks it first) does not tell direction
    # reliably and can store one both ways.
    gliner_entity_labels: tuple[str, ...] = (
        "Person", "Organization", "Location", "Event", "Object", "Concept",
    )
    relation_labels: tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], ...] = (
        "caused_by", "occurred_during", "subtopic_of", "associated_with",
    )
    # LayeredExtractor escalates to the Haiku tier only when the cheaper tiers
    # (spaCy + GLiNER) yield fewer than this many entities (0 disables escalation).
    extraction_escalate_below: int = Field(default=1, ge=0)
    # Write-time conflict thresholds (DESIGN.md §8 Stage 3): cosine vs existing
    # entities — ≥ merge → same entity; ≥ flag → create + mark for Dream State.
    entity_merge_threshold: float = Field(default=0.9, ge=0.0, le=1.0)
    entity_flag_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    # Corroboration → belief (DESIGN.md §8/§12): belief = confidence_prior ×
    # (1 − (1 − base)^reliability_sum). Each corroborating episode adds its
    # source_reliability to reliability_sum; `base` is the per-evidence increment.
    corroboration_base: float = Field(default=0.5, gt=0.0, lt=1.0)
    # Consolidation / Dream State (DESIGN.md §13).
    consolidation_mention_threshold: int = Field(default=5, ge=1)
    dream_breaker_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    # Cap on the memories one distillation reads (most recent first), so a heavily
    # mentioned entity can't push an unbounded prompt at the LLM.
    dream_distill_max_mentions: int = Field(default=20, ge=1)
    # How many of the entity review's model calls (conflict checks, summaries) run at once.
    dream_concurrency: int = Field(default=8, ge=1)
    # Dream State merges a one-word name into the one longer name that begins with it
    # ("Ridgeline" → "Ridgeline Ventures"; the added words capitalised, not acronyms), whatever
    # the types; later writes of the short name follow. No LLM call. Off by default: a short
    # name can be a different thing.
    merge_short_forms: bool = False
    # GX-2 memory-level fact supersession: Dream State links a memory to the older statements
    # it updates (`superseded_by`/`valid_to`, nothing hidden), and retrieval ranks the current
    # statement above a stale one it retrieved. One LLM call per new memory that has candidates.
    # Off by default until measured.
    fact_supersession: bool = False
    # Older statements must share an entity AND reach this embedding cosine to be compared.
    supersession_min_similarity: float = Field(default=0.5, ge=-1.0, le=1.0)
    # Most similar older statements shown to the LLM per new memory.
    supersession_max_candidates: int = Field(default=3, ge=1)
    # How older statements become candidates: "entity" = must share an entity with the new
    # memory (cheap, but misses facts whose subject isn't a named entity, DESIGN §23 rev 98);
    # "similarity" = the nearest older memories by embedding alone (an exact scan of the
    # agent's memories per new memory — O(tenant size), so watch it on large tenants);
    # "anchored" = the similarity candidates that also share an entity or a number with it.
    supersession_gate: Literal["entity", "similarity", "anchored"] = "entity"
    # Observations (DESIGN.md §13): Dream State writes beliefs drawn from several memories of one
    # agent (a preference, a dated list, a change), each linked to its evidence. Off by default
    # until measured. One LLM call per subject with new memories.
    observations: bool = False
    # New memories shown per call; a subject with more is processed in several calls.
    observations_batch: int = Field(default=30, ge=1)
    # Current observations about a subject shown for refinement.
    observations_max_current: int = Field(default=10, ge=1)
    # Most observations one pass writes per tenant: a bad prompt or model can't flood the store.
    observations_max_per_run: int = Field(default=500, ge=1)
    # Most observations a read adds on top of its k memories (0 leaves them out of reads).
    observation_slots: int = Field(default=3, ge=0, le=20)
    # An observation takes a slot only if it scores at least as well as this-ranked memory of
    # the read (0 = no floor).
    observation_floor_rank: int = Field(default=5, ge=0, le=100)
    # A read whose query names a span ("four weeks ago", "last Saturday") also searches the
    # memories dated in it, fused as one more arm at `rrf_date_weight`. No model calls; a query
    # that names no span reads as before.
    date_window: bool = True
    rrf_date_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    # The date arm's best memories added on top of the k hits when they didn't make it on rank.
    date_window_slots: int = Field(default=3, ge=0, le=20)
    # Ontology evolution (DESIGN.md §13, v2 research): propose typed relationships
    # from recurring associated_with clusters, human-in-loop. Off by default.
    ontology_evolution: bool = False
    # Min distinct associated_with edges per label-pair to propose a type.
    ontology_min_support: int = Field(default=3, ge=1)

    # Security (DESIGN.md §17): redact PII at ingestion before anything is persisted.
    redact_pii: bool = True
    # Full mode's model pass also replaces people's names (never organizations'). Off keeps them;
    # secrets and other PII are still redacted.
    redact_names: bool = True

    # Enrichment mode (DESIGN.md §10)
    memory_mode: Literal["lite", "full"] = "lite"
    # Full-mode adaptive gate (§9 stage 1): spend an LLM call to decide whether the turn
    # needs memory at all, skipping retrieval when not. Pure cost optimization — a wrong
    # SKIP returns an empty result, i.e. an unrecoverable miss. Set false when every turn
    # needs memory (QA/eval workloads); then full mode is HyDE-only and makes no gate call.
    adaptive_gate: bool = True

    # Retrieval defaults (DESIGN.md §9)
    max_memory_tokens: int = Field(default=1500, ge=0)
    n_probe: int = Field(default=10, ge=1)
    k: int = Field(default=10, ge=1)
    # How many candidates each arm pools before fusion/rerank/MMR. On an open/large-tenant
    # corpus, widening this (+ rerank) recovers the tail-reachable golds BX-3 found (§23) —
    # at more per-query DB work. Default 100 keeps the common (given-context) path cheap.
    candidate_pool: int = Field(default=100, ge=1)
    # Append the Dream State summaries of the entities the hits mention to the retrieved
    # context. Shares max_memory_tokens with the memories.
    # Off by default until measured; needs a Dream State pass to have written summaries.
    retrieve_entity_summaries: bool = False
    # Neighbour expansion: also inject the turns within this many positions of each hit, in
    # the hit's session (the reply to a retrieved question, the question before a retrieved
    # answer). They only fill budget the hits left. 0 = off. Needs memories stored with a
    # session_id and turn_index.
    retrieve_neighbor_turns: int = Field(default=0, ge=0, le=5)
    # MMR relevance↔diversity balance for the final top-k re-rank (§9). 1.0 = pure
    # relevance (fusion order); lower trades relevance for diversity in the returned set.
    # Defaults to pure relevance: diversity is a *context-window* concern (don't feed the
    # model 10 near-duplicates), and it should not gate what retrieval *finds*. Measured
    # on the LoCoMo benchmark (1531 questions), the diversity penalty cost ~30% of recall:
    # lambda 0.5 → recall@10 0.312, lambda 1.0 → 0.443. Lower it if your workload wants a
    # spread of memories more than the single best one.
    mmr_lambda: float = Field(default=1.0, ge=0.0, le=1.0)
    # RRF weight of the graph arm relative to BM25 (1.0). The graph arm ranks by hop
    # distance, not query relevance, so at equal weight it dominates the fusion and buries
    # the real hits (LoCoMo recall@10: 0.06 at 1.0 → 0.48 at 0.1). Keep it low but > 0 so
    # graph-only memories can still be surfaced.
    rrf_graph_weight: float = Field(default=0.1, ge=0.0, le=1.0)
    # The graph arm's weight when the cross-encoder reranker is on; unset = `rrf_graph_weight`.
    # The reranker re-scores only the top `rerank_top_n` fused candidates, so at 0.1 a memory
    # only the graph found sits below that window and never reaches it. 1.0 helps a large
    # document corpus (800 held-out 2WikiMultiHopQA questions: top-10 recall 0.764 → 0.785,
    # answer accuracy 0.418 → 0.440) but costs conversation memory a little (LongMemEval
    # evidence recall 0.941 → 0.920), so it is opt-in (DESIGN §23 rev 110).
    rrf_graph_weight_rerank: float | None = Field(default=None, ge=0.0, le=1.0)
    # RRF weight of the vector arm relative to BM25 (1.0). The vector arm ranks by proximity
    # to the *query* embedding, which is only relevance when the query resembles the answer.
    # At equal weight it helps LoCoMo (1531 questions, OpenAI embeddings, no reranker):
    # recall@10 0.582 without the arm → 0.685 with an exact scan. An early pipeline measured
    # the opposite (0.44 → 0.14); that no longer holds. Lower it only if your corpus shows
    # the arm hurting.
    rrf_vector_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    # RRF weight of the BM25 arm — the reference relevance ranker, so 1.0 by default. Rarely
    # changed in production; exposed so a benchmark can isolate a single arm (e.g. set it to 0
    # for a vector-only "VectorDB" baseline in the recall-vs-scale curve, RCV-1).
    rrf_bm25_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    # Faiss IVF partitions (DESIGN.md §7). Keep well below the corpus size — IVF
    # trains one centroid per list, so `n_lists ≪ docs` (see `vector_train_factor`).
    vector_n_lists: int = Field(default=64, ge=1)
    # Defer index creation until the corpus is `n_lists × factor` documents, so the
    # IVF centroids train on enough points. Building at exactly `n_lists` docs yields
    # one point per centroid — badly under-trained (MA-8).
    vector_train_factor: int = Field(default=40, ge=1)
    # Search by meaning with an exact scan when a read may see (its tenant and agents) at most this
    # many memories; past it, use the vector index, or keyword and graph search while there is none.
    # In a 37k-memory store the index (n_probe 10 of 64) found 57% of a 424-memory tenant's true
    # top 10 and 84% at 5,000, where the two take about as long (~45 ms, 1536-dim); below that the
    # scan is faster. The first read of data not yet in memory is slower. 0 = never scan. Never
    # used with the keyless `fake` embedder, whose vectors carry no meaning.
    vector_exact_max_memories: int = Field(default=5000, ge=0)
    # Entity resolution (SC-1b, DESIGN §7): once a tenant accrues many entities, matching a
    # new entity against *all* of them per write is O(N) → O(N²) ingestion. A Faiss IVF index
    # on `entities.embedding` lets resolution query the top-k nearest instead. Deferred until
    # the collection warms (n_lists × train_factor), below which it full-scans (fine at small N).
    entity_vector_n_lists: int = Field(default=32, ge=1)
    entity_vector_train_factor: int = Field(default=40, ge=1)
    # How many nearest existing entities to consider as merge/flag candidates (the ANN pool).
    entity_resolution_top_k: int = Field(default=10, ge=1)
    # Tenants with at most this many entities resolve by an exact tenant-scoped scan even when
    # the shared index is warm. Filtered ANN widens its search until it finds top-k rows of the
    # tenant, so its cost grows with *other* tenants' entities; the scan's cost is the tenant's
    # own (1536-dim: ~0.5s at 1.5k, ~1.9s at 5k). 0 = always ANN once the index is warm.
    entity_resolution_scan_max: int = Field(default=5000, ge=0)
    # PF-1h: memory for entity embeddings the batched write keeps between scans, so a scan
    # downloads only the new ones (about 12 KB per entity at 1536 dims). 0 = off.
    entity_vector_cache_mb: int = Field(default=64, ge=0)
    # Graph expansion (DESIGN.md §9 stage 4): relates_to hops from seed entities (3 max).
    graph_hops: int = Field(default=2, ge=0, le=3)
    # How the graph arm ranks the memories it reaches (§9 stage 4). "structural": relates_to
    # hop distance × the bridge entity's salience. "rarity" (GW-2): sum over the seeds and
    # entities that reach a memory of 1/(10 + seed rank) × 1/mention_count, no hops, so rare
    # bridge entities beat hubs (DESIGN §23 rev 111). Unset: rarity on reranked reads, which
    # the graph rerank slots below are measured with, structural otherwise (rev 112).
    graph_scoring: Literal["structural", "rarity"] | None = None
    # GW-3: memories only the graph found that join the reranker's window on top of
    # `rerank_top_n`, best graph rank first. At `rrf_graph_weight` 0.1 they otherwise sit below
    # the window and are never re-scored. With `graph_rerank_bridge`, 5 slots lifted held-out
    # 2WikiMultiHopQA top-10 recall 0.767 → 0.853 with LongMemEval unchanged (rev 112). 0 = off.
    graph_rerank_slots: int = Field(default=5, ge=0, le=50)
    # GW-3: the reranker also reads a graph-only memory behind its bridge ("[via <entity>:
    # <first 200 chars of the seed hit>]") and scores it as the mean of the two readings.
    graph_rerank_bridge: bool = True
    # GW-5: graph slots and the bridge reading only for memories whose bridge entity has at most
    # this many mentions in the tenant. A speaker's name in a conversation bridges look-alikes:
    # on LoCoMo the slots lowered top-10 recall 0.730 → 0.703; a limit of 5 brings it back to
    # 0.730 and keeps the 2Wiki gain, 0.764 → 0.853 (DESIGN §23 rev 117). 0 = no limit.
    graph_bridge_max_mentions: int = Field(default=5, ge=0)
    # SC-1c: cap on the `relates_to` neighbours the graph arm expands, so a hub in a dense
    # single-tenant graph can't explode the traversal (the BX-2 retrieval timeout, §23). The
    # graph arm is a down-weighted recall expander, so a bounded neighbourhood costs little.
    graph_max_neighbors: int = Field(default=200, ge=1)
    # SC-1d: cap the memories expanded per related entity. `LIMIT @max_neighbors` bounds the
    # breadth of the relates_to fan-out, but each entity's `INBOUND mentions` grows as the
    # tenant fills (a hub accrues more mentions), which drove residual retrieval scaling (§23).
    # Total graph work is then bounded to max_neighbors × this. Default 50 leaves real corpora
    # (entities mentioned by a handful of memories) untouched; only pathological hubs are capped.
    graph_max_memories_per_entity: int = Field(default=50, ge=1)
    # IN-3: cap the co-occurrence `relates_to` edges minted per turn. A turn with E entities
    # yields E(E−1)/2 pairs (an all-pairs blow-up: 20 entities → 190 edges), which is both an
    # ingestion cost and *graph noise* — a flood of low-signal `associated_with` edges is why
    # the graph arm had to be down-weighted (`rrf_graph_weight` 0.1). Bounding pairs per turn
    # cuts write cost and raises the graph's signal-to-noise. Typed relations are minted first
    # and are never dropped by this cap; only co-occurrence backfill is bounded. Default 32
    # leaves ordinary turns (≤8 entities) untouched; only dense turns are down-sampled.
    graph_max_pairs_per_turn: int = Field(default=32, ge=1)
    # Multi-hop retrieval (RQ-1, DESIGN.md §9): mode="multihop" decomposes the query into
    # independent sub-lookups, retrieves each, and re-fuses. The cap bounds the fan-out
    # (N sub-queries = N retrievals + 1 decompose call); 1 disables decomposition entirely.
    decompose_max_subqueries: int = Field(default=4, ge=1, le=8)
    # Reserved for the iterative read→retrieve→read variant; 0 = off (decomposition only).
    decompose_max_hops: int = Field(default=0, ge=0, le=2)
    # Retrieval recency (DESIGN.md §11): a bounded multiplier, strength · (1 + w·(f − ½)) with
    # f = clamp(1 − Δdays/horizon, 0, 1), so ranking moves at most ±w/2 with access age. An
    # exponential here cost evidence recall once memories had real ages: it outvotes relevance.
    recency_weight: float = Field(default=0.2, ge=0.0, le=1.0)
    recency_horizon_days: float = Field(default=365.0, gt=0.0)
    # Decay sweep (DESIGN.md §11): retires a memory a newer statement superseded (§12) once
    # neither its last read nor its supersession is newer than this. Age alone never retires.
    sweep_superseded_after_days: float = Field(default=180.0, gt=0.0)
    # Working memory (DESIGN.md §5/§14): a `working` type with a session TTL and the
    # SCM cap — overflow beyond `working_capacity` promotes the oldest to episodic.
    working_session_ttl_seconds: int = Field(default=3600, ge=1)
    working_capacity: int = Field(default=7, ge=1)
    # Pinned memories kept per (tenant, agent). Pinning past it unpins the oldest pin, which
    # then decays like any other memory — so one agent can't exempt everything from decay.
    pin_capacity: int = Field(default=100, ge=1)
    # GAM semantic-boundary trigger (DESIGN.md §13): on each turn, compare it to the
    # session's running topic; below the cosine threshold = a topic shift (flush the
    # working buffer + flag consolidation due). EWA blends the running topic otherwise.
    topic_shift_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    topic_ewa_alpha: float = Field(default=0.5, gt=0.0, le=1.0)
    # EWA edge weight (DESIGN.md §12): each corroboration blends in a fresh 1.0 and
    # time-decays the prior, so recently/frequently confirmed relations weigh more.
    weight_ewa_alpha: float = Field(default=0.5, gt=0.0, le=1.0)
    weight_lambda: float = Field(default=0.02, ge=0.0)
    # Dedicated embedding cache (DESIGN.md §16): memoize embed(text) per tenant so
    # recurring entity names / repeated queries skip the provider. Pure perf, safe.
    embedding_cache: bool = True
    embedding_cache_size: int = Field(default=10000, ge=1)
    # API authentication (DESIGN.md §17): a bearer key → tenant + scope map. Empty =
    # auth **off** (body-asserted ABAC, the keyless dev/CI/demo posture). When set,
    # `/v1` requires `Authorization: Bearer <key>`; tenant/scope come from the key.
    # Env (JSON): API_KEYS='{"k_abc":{"tenant_id":"acme","scope":"write"}}'.
    api_keys: dict[str, ApiKeyEntry] = Field(default_factory=dict)
    # OIDC / JWT bearer auth (DESIGN.md §17), additive to api_keys and coexisting with
    # it. Setting `oidc_issuer` enables JWT verification: `/v1` then also accepts an
    # RS256 bearer JWT, verified against the issuer's JWKS (signature + alg allowlist +
    # exp/nbf/iss/aud). Identity maps from claims: `oidc_tenant_claim` → tenant_id,
    # `oidc_scope_claim` → scope ("write" if its value contains "write", else "read").
    # Revocation is by expiry only — use short-lived tokens (no server-side denylist).
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    # JWKS endpoint; defaults to `{issuer}/.well-known/jwks.json` when unset.
    oidc_jwks_uri: str | None = None
    oidc_algorithms: tuple[str, ...] = ("RS256",)
    oidc_tenant_claim: str = "tenant_id"
    oidc_scope_claim: str = "scope"
    # Optional JWT claim (MA-7) whose value (string or list) restricts which agents the
    # token may act as — the OIDC parity of `ApiKeyEntry.agent_ids`. Unset → any agent.
    oidc_agent_claim: str | None = None
    # Clock-skew tolerance (seconds) for exp/nbf validation.
    oidc_leeway_seconds: int = Field(default=60, ge=0)
    # Durable write queue (DESIGN.md §15). "memory" = in-process (fast, zero-config —
    # the dev/CI default; loses unacked work on crash). "arango" = a durable
    # `write_intents` collection that survives restarts (set this in production).
    write_queue_backend: Literal["memory", "arango"] = "memory"
    # How long a claimed intent stays leased before it's reclaimable (crash recovery).
    write_lease_seconds: int = Field(default=60, ge=1)
    # WQ-1b: how many queued writes a worker commits per round (one queue claim, one bulk
    # `store_many` per tenant+agent group, one ack). 1 = one `store()` per intent (the default).
    # Higher cuts the DB round trips per write (~25 → a handful per batch); see ROADMAP WQ-1.
    write_batch_size: int = Field(default=1, ge=1, le=256)
    # WQ-1c: how long an idle worker waits after a burst's first write before committing, so the
    # writes arriving behind it share its batch. 0 = no wait (the default). Only used with
    # `write_batch_size` above 1.
    write_batch_linger_ms: int = Field(default=0, ge=0, le=5000)
    # How many tenant+agent groups one round of claimed intents may commit at the same time.
    # 1 = serial (the default). Each agent's writes still go in order on one thread; the groups of
    # different agents run in parallel, each on its own DB connection. See ROADMAP WQ-1a.
    write_worker_concurrency: int = Field(default=1, ge=1, le=16)
    # Abuse limits (DESIGN.md §17). Request-size cap is always on (a memory turn is
    # far smaller than 1 MiB); rate limiting is opt-in (0 = off — the dev/CI default).
    max_request_bytes: int = Field(default=1_048_576, ge=1)
    rate_limit_per_minute: int = Field(default=0, ge=0)
    # Structured logging (DESIGN.md §18). "text" = human-readable (dev/CI default);
    # "json" = one JSON object per line for log pipelines (set in production).
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    # Optional shared (cross-instance) layer (DESIGN.md §16/§17). Unset = per-instance
    # (the default): the rate limiter + embedding cache live in-process. Set to a Redis
    # URL (needs the `redis` extra) to share them across instances — the limiter then
    # enforces one global budget and the embedding cache is shared. Fail-soft: a Redis
    # outage degrades to allow (limiter) / direct compute (cache), never an error.
    redis_url: str | None = None


settings = Settings()
