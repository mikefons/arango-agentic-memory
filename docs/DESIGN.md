# ArangoDB Agentic Memory System — Design Specification

> **Status:** ✅ **v1 build sequence complete (Steps 0–7).** v2: all §21 adapters shipped (MCP, LangChain/LangGraph, CrewAI) + full §19 entity API + **Step 3e heavy extraction tier done**, hardened into a deployable service. Authoritative reference.
> **Last updated:** 2026-12-23 (rev 119 — MemHop, short dialogue turns: the graph lowers top-10 recall slightly, 0.460 → 0.448; §23)
>
> The **rev-by-rev build log** lives in [`HISTORY.md`](HISTORY.md); user-visible changes are in
> [`CHANGELOG.md`](../CHANGELOG.md); the doc map is [`docs/README.md`](README.md). This file is
> the current architecture + decisions.

## Table of Contents

1. [Purpose and Scope](#1-purpose-and-scope)
2. [Architecture Decisions (Rev 2)](#2-architecture-decisions-rev-2)
3. [Monorepo Structure](#3-monorepo-structure)
4. [Core Concepts](#4-core-concepts)
5. [Graph Schema](#5-graph-schema)
6. [ArangoDB Infrastructure](#6-arangodb-infrastructure)
7. [Vector Index Tenancy and Cold Start](#7-vector-index-tenancy-and-cold-start)
8. [Ingestion Pipeline](#8-ingestion-pipeline)
9. [Retrieval Pipeline](#9-retrieval-pipeline)
10. [Lite vs Full Enrichment Modes](#10-lite-vs-full-enrichment-modes)
11. [Memory Lifecycle](#11-memory-lifecycle)
12. [Conflict Resolution](#12-conflict-resolution)
13. [Consolidation and Dream State](#13-consolidation-and-dream-state)
14. [Multi-Agent and Multi-Tenant Design](#14-multi-agent-and-multi-tenant-design)
15. [Write Durability and Graceful Degradation](#15-write-durability-and-graceful-degradation)
16. [Operational Cost Model](#16-operational-cost-model)
17. [Security Layer](#17-security-layer)
18. [Observability](#18-observability)
19. [The Core API (language-agnostic contract)](#19-the-core-api-language-agnostic-contract)
20. [Vercel AI SDK Adapter (v1)](#20-vercel-ai-sdk-adapter-v1)
21. [Deferred Adapters (v2)](#21-deferred-adapters-v2)
22. [Testing and Eval Harness](#22-testing-and-eval-harness)
23. [Benchmarking Strategy](#23-benchmarking-strategy)
24. [Build Sequence](#24-build-sequence)
25. [Development, Tooling & Infrastructure](#25-development-tooling--infrastructure)

---

## 1. Purpose and Scope

### What This Is

A universal agentic memory backend built on ArangoDB, giving AI agents persistent, relational memory across sessions — combining the semantic richness of a knowledge graph, the fuzzy recall of vector search, and the temporal precision of bi-temporal edge tracking.

### Why ArangoDB

The only production database combining documents, graph, full-text (BM25), and vector search in a single query language (AQL):

| Memory Need | ArangoDB Primitive |
|---|---|
| Fuzzy semantic recall | Faiss IVF vector index |
| Keyword / phrase search | ArangoSearch + BM25 |
| Relational reasoning | Named graph + AQL traversal |
| Temporal fact tracking | Edge documents with bi-temporal fields |
| Tenant isolation | Collection-level scoping via AQL bind vars |

### v1 Scope (decided Rev 2)

**v1 ships the Python core + the Vercel AI SDK adapter only.** This matches the project's stated end goal — an agentic memory plugin for the Vercel agent SDK. LangChain/LangGraph, CrewAI, and the MCP server are explicitly deferred to v2. The core API is kept language- and adapter-neutral so v2 adapters are additive, not refactors.

### What This Is Not

- Not a general-purpose RAG/document-chunking system
- Not a vector database replacement — graph traversal is first-class
- Not opinionated about the LLM

### Research Grounding

Grounded in: Neo4j agent-memory, Memgraph, FalkorDB, RushDB, Kumiho, SCM, GAM, G-Memory, AriGraph, Letta/MemGPT, MemoryBank, Graphiti/Zep, A-Mem, ALMA, RAGA, Memoria. NotebookLM: "Agentic knowledge memory graph" (40 sources).

---

## 2. Architecture Decisions (Rev 2)

These three decisions, made after a critical reassessment of rev 1, shape the rest of this document.

### Decision 1 — Python-first core, thin TypeScript client

The core (schema, ingestion, retrieval, consolidation, decay) is **Python**. Rationale:

- The extraction pipeline (spaCy, GLiNER2, GLiREL) is Python-only.
- The broader memory ecosystem we reference (Graphiti, mem0, research systems) is Python-first.
- The Vercel adapter's job is thin — intercept, retrieve, inject, write — and is naturally a client over a boundary. Keeping it thin also helps latency.

The **Vercel adapter is a thin TypeScript client** that calls the Python core across a transport boundary:

- **Local dev:** the Python core runs as a sidecar process exposing a local HTTP API; the Next.js app calls `http://localhost:<port>`.
- **Production:** the Python core is deployed as a service (container) the middleware calls over HTTP.

This isolates all cross-language complexity at one well-defined seam. It is also a clean stepping-stone to a fully language-agnostic service core later, if multi-language crews demand it.

### Decision 2 — v1 is Vercel-only

See §1. Core + Vercel adapter. LangChain/CrewAI/MCP deferred to v2 (§21).

### Decision 3 — Walking skeleton first, then harness, then thicken

Build the thinnest end-to-end loop before any breadth. Prove the architecture (and the TS↔Python seam, and the latency/cost envelope) serves a single real turn, then add the test/eval harness, then thicken each layer. See §24.

---

## 3. Monorepo Structure

```
arango-agentic-memory/
├── docs/
│   ├── DESIGN.md          ← this file
│   ├── api.md             ← core API reference (✅ /v1 + in-process surface)
│   ├── ops.md             ← operations runbook (✅)
│   └── adapters/          ← per-adapter guides (✅ vercel/langchain/crewai/mcp)
├── core/                  ← Python core (the heart of the system)
│   ├── pyproject.toml     ← uv-managed
│   ├── Makefile           ← dev tasks; bakes in relocated venv + PYTHONPATH (§25)
│   ├── Dockerfile         ← uv-based image (PYTHONPATH=/app/src)
│   └── src/arango_memory/
│       ├── client.py      ← ArangoDB client + connection abstraction (TLS, targets)
│       ├── config.py      ← env-driven Settings (target, mode, tls, budgets)
│       ├── models.py      ← record helpers (idempotency_key, timestamps)
│       ├── check.py       ← connection/round-trip probe CLI (both targets)
│       ├── schema/        ← collection/view/index definitions, migrations
│       ├── ingest/        ← PII redaction, extraction, prospective indexing, writes
│       ├── retrieve/      ← HyDE, hybrid search, fusion, reranking, budget
│       ├── lifecycle/     ← decay, consolidation, Dream State worker
│       ├── api/           ← local/service HTTP API (FastAPI) — the boundary
│       └── telemetry/     ← OpenTelemetry instrumentation
├── packages/
│   ├── client/            ← typed HTTP client; types generated from the core's OpenAPI schema
│   └── vercel/            ← thin TypeScript client (LanguageModelV4Middleware)
│       └── package.json   ← pnpm (npm in practice; pnpm not installed locally)
├── examples/
│   └── vercel-agent/      ← reference Next.js agent app: demo + simulation SUT (§22)
├── sim/                   ← deterministic agentic simulation harness (§22)
├── .github/workflows/     ← gitleaks + core CI (lint/type/test) (§25)
├── docker-compose.yml     ← ArangoDB (Enterprise) + Python core sidecar for local dev
├── .env.example
├── .pre-commit-config.yaml ← gitleaks pre-commit hook (§25)
└── README.md

# Deferred to v2 (not created in v1):
#   packages/mcp/          ← MCP server
#   adapters/langchain/    ← Python LangChain/LangGraph adapter
#   adapters/crewai/       ← Python CrewAI adapter
```

**Package managers:** `uv` for Python, `pnpm`/`npm` for TypeScript.
**Publishing (v1):** `arango-memory` (PyPI, the core), `@arango-memory/vercel` (npm).
**Dev venv:** lives at `$HOME/.venvs/arango-memory` (outside iCloud), driven by the `core/Makefile` — see §25.

---

## 4. Core Concepts

### Memory Types

| Type | Stores | Lifetime | ArangoDB Home |
|---|---|---|---|
| **Working** | Current session context, active entities | Session TTL | `memories` (TTL index) |
| **Episodic** | Past interactions, events, observations | Decays over time | `memories` |
| **Semantic** | Facts, entities, domain knowledge | Permanent (soft-deprecate only) | `entities` + graph |
| **Procedural** | Tool traces, reasoning patterns | Permanent | `steps` |

### The Episode as Provenance Anchor

Every memory traces back to a raw **episode** (the original input). Episodes are write-once (WORM). When derived facts are later deprecated/contradicted, the source episode remains for audit.

```
Episode (raw input)
  └── produces → Entity nodes (semantic)
  └── produces → Interaction nodes (episodic)
  └── produces → Step nodes (procedural)
```

### Bi-Temporal Edges

Every edge carries two time dimensions:

- `valid_time` — when the fact is/was true in the real world
- `ingestion_time` — when the system learned about it

**`valid_time` derivation (resolved Rev 2):** The extraction stage attempts to extract an explicit real-world time from the source text (e.g., "since March", "last year"). If found, `valid_time` is set to that. If not found, `valid_time` defaults to `ingestion_time`. A boolean `valid_time_explicit` records which path was taken, so downstream reasoning knows whether the time is asserted or assumed.

---

## 5. Graph Schema

### Collections (Document)

```
episodes          WORM. Raw input provenance. Never modified.
                  Fields: episode_id, idempotency_key (unique), content,
                          source_type, agent_id, tenant_id, session_id,
                          ingested_at

memories          Episodic and working memory.
                  Fields: memory_id, idempotency_key (unique), text,
                          embedding, embedding_model, embedding_version,
                          type (working|episodic), strength, created_at,
                          accessed_at, expires_at (TTL), source_episode_id,
                          agent_id, tenant_id, schema_version,
                          prospective_queries (array, full mode only)

entities          Semantic nodes — the long-term knowledge graph.
                  Fields: entity_id, label (Person|Organization|Location|
                          Event|Object|Concept), name, summary,
                          mention_count, confidence, source (observed|seed),
                          valid_time, valid_time_explicit, ingestion_time,
                          invalid_at, embedding, embedding_model,
                          embedding_version, agent_id, tenant_id,
                          schema_version, merged_into (a retired
                          short name, §12)

steps             Procedural memory — tool traces and reasoning patterns.
                  Fields: step_id, tool_name, arguments, outcome
                          (success|failure), pattern_summary, use_count,
                          agent_id, tenant_id

sessions          Conversation/task sessions.
                  Fields: session_id, agent_id, tenant_id, started_at,
                          ended_at, topic_embedding

agents            Agent identities. Fields: agent_id, tenant_id, name, role
tenants           Tenant isolation root. Fields: tenant_id, name, config
_meta             Single doc. schema_version for migration runner.
```

**Idempotency (resolved Rev 2):** `episodes` and `memories` carry an `idempotency_key` with a unique persistent index. The key is a hash of `(tenant_id, agent_id, session_id, content, turn_index)`. Re-running a turn or retrying a failed write cannot create duplicates. Entities are deduped per tenant by **name**: the words, ignoring case, spacing and a trailing legal suffix, and not the type (§8 Stage 3).

### Edge Collections

```
produced_by    entity/memory/step → episode (provenance)
mentions       memory → entity
relates_to     entity ↔ entity (caused_by | occurred_during | subtopic_of | associated_with),
               or entity → entity for a type added in RELATION_LABELS (directed, an edge per type)
Supersedes     entity → entity (contradiction resolution, new→old)
TOUCHED        step → memory (reasoning trace → triggering message)
TRANSITION     step → step (procedural workflow sequencing)
memory_of      session → memory
appeared_in    entity → session
owned_by       memory/entity/step → tenant
```

### Edge Fields (all edges)

```json
{
  "valid_time":          "ISO8601 — when fact is/was true",
  "valid_time_explicit": "bool — asserted in source vs defaulted",
  "ingestion_time":      "ISO8601 — when system learned this",
  "invalid_at":          "ISO8601 | null — soft-deprecation, never deleted",
  "weight":              "float 0.0–1.0 — EWA-computed relevance",
  "relationship":        "string — typed label",
  "_rev":                "ArangoDB native — optimistic locking"
}
```

**Idempotency implementation (Step 0):** `idempotency_key = sha256(tenant_id ⨂ agent_id ⨂ session_id ⨂ turn_index ⨂ content)`. For `episodes`/`memories` this hash is used as the document `_key` (memory uses `{key}-mem`), and inserts use `overwrite_mode="ignore"` — so a retried/duplicate write is a no-op rather than a duplicate. A unique persistent index on `idempotency_key` backs this.

### ArangoSearch View

The view indexes memory `text` (and entity `name`/`summary`) for BM25, plus
`tenant_id`/`agent_id` with the `identity` analyzer so tenant scoping is applied
inside the `SEARCH` clause (not as a post-filter). Step 0 links `memories`;
`entities` links are added when semantic retrieval lands.

```json
{
  "name": "memory_search_view",
  "type": "arangosearch",
  "links": {
    "memories": { "fields": { "text":      { "analyzers": ["text_en"] },
                              "tenant_id": { "analyzers": ["identity"] },
                              "agent_id":  { "analyzers": ["identity"] } } },
    "entities": { "fields": { "name":    { "analyzers": ["text_en"] },
                              "summary": { "analyzers": ["text_en"] } } }
  },
  "primarySort": [{ "field": "ingestion_time", "direction": "desc" }],
  "commitIntervalMsec": 1000,
  "consolidationIntervalMsec": 10000
}
```

---

## 6. ArangoDB Infrastructure

### Image & Version (decided Rev 3)
**`arangodb/enterprise:3.12.9.1`.** Findings from Step 0:
- The **3.12.9.x line is published only as `arangodb/enterprise`** — the Community image (`arangodb/arangodb`) tops out at `3.12.4.3` on Docker Hub.
- The Enterprise image **starts in evaluation mode without a license** ("ready for business"); set `ARANGO_LICENSE_KEY` (via `.env`) for licensed/full use. Never commit the key.
- **Vector-index startup flag renamed** `--experimental-vector-index` → `--vector-index` in 3.12.9 (the old name still works with a deprecation warning). Compose uses `--vector-index=true`; startup logs confirm the `VectorIndex` column family is created.
- 3.12.9+ is the target because it gives vector-index auto-training (create index before data load).

### Connection Targets (decided Rev 3)
Two configurable targets, selected entirely via environment — same code path for both:

| `ARANGO_TARGET` | Where | Auth | TLS |
|---|---|---|---|
| `local` (default) | Docker container (`docker-compose`) | basic (root/password) | plain http |
| `arangograph` | Arango's managed cloud | basic **or** bearer/JWT token | https, `ARANGO_TLS_VERIFY=true` |

- `client.py` passes `verify_override` (from `ARANGO_TLS_VERIFY`) to the ArangoDB client, with its own HTTP transport (`transport.py`: request and connect/send timeouts, a warning for each slow or failed call); chooses bearer-token auth if `ARANGO_BEARER_TOKEN` is set, else basic.
- **Connection probe:** `python -m arango_memory.check` connects, bootstraps schema, runs a real store→retrieve round-trip under an isolated `__healthcheck__` tenant, then cleans up. Works against either target; used to validate cloud connectivity.
- **ArangoGraph caveat:** it's managed, so the `--vector-index` startup flag is **not user-settable** there — confirm vector-index availability on the chosen tier before relying on it for production (the BM25 path works regardless; §7).

### Startup Sequence
1. Connect, verify database (auto-create if missing)
2. Migration runner — check `_meta.schema_version`, apply pending scripts
3. Ensure collections exist
4. Ensure ArangoSearch view exists
5. Ensure vector indexes exist (create + await training trigger)
6. Verify graph definition

---

## 7. Vector Index Tenancy and Cold Start

*(Resolved Rev 2 — was a rev 1 blocker.)*

### Tenancy: shared index, logical isolation

A **single shared Faiss IVF index** per embedding field (`memories.embedding`, `entities.embedding`), with **tenant isolation enforced logically** at query time via `FILTER doc.tenant_id == @tenant_id`. Rationale:

- Per-tenant physical indexes are useless for new/small tenants until they reach the `nLists` training threshold (≥256 docs) — an unacceptable cold-start cliff.
- A shared index trains on the aggregate corpus, so every tenant — including brand-new ones — gets a well-trained index immediately.
- Centroids are derived from vectors only; combined with strict query-time `tenant_id` filtering and the security layer (§17), no tenant can retrieve another's documents.

**Privacy note:** centroid positions are influenced by aggregate data but expose no document content. For deployments requiring physical isolation (regulated tenants), a per-tenant-database deployment is the escape hatch — documented in `ops.md`, not the default.

### Cold-start ramp

The vector arm **scans exactly** when the caller's tenant and agents have at most `VECTOR_EXACT_MAX_MEMORIES` (5,000) memories: cosine similarity against every one, whether or not the index exists. At that size it is as fast as the shared index and misses nothing, while the index probes only some of its cells and finds 57–84% of a small tenant's true top 10 (measured, `ops.md`). Larger scopes use the index once it is trained. Until then, or with the keyless `fake` embedder, whose vectors carry no meaning and are never scanned, retrieval is keyword + graph expansion only. This is the same degradation path used when the vector index is unavailable (§15).

### nLists tiers

| Tier | nLists | Suitable for |
|---|---|---|
| `small` (default) | 256 | ≤ 300K documents |
| `medium` | 1024 | ≤ 5M documents |
| `large` | 4096 | ≤ 75M documents |

`nProbe` defaults to 10, configurable per query. Rebuild threshold: 10× growth from training size (`vector:rebuild` ops command).

---

## 8. Ingestion Pipeline

Five stages before the graph is touched.

```
Raw Input
  │
  ▼
Stage 1: PII Redaction
  Regex for credentials/keys/SSN/PAN (before the write is queued); Haiku pass for
  complex PII (full mode, at commit). Redacted content is what gets persisted.
  │
  ▼
Stage 2: Entity Extraction (multi-stage, NOT LLM-only)
  A — spaCy NER: fast, free, ~80% of entities
  B — GLiNER2 / GLiREL: zero-shot NER + relationship extraction
  C — claude-haiku-4-5: fallback for ambiguous cases only
  Also extracts valid_time when explicitly present in text (§4).
  Batched (store_many): per-memory extraction runs on EXTRACTION_CONCURRENCY
  threads only for an I/O-bound (LLM) extractor (IN-7); A/B are CPU-bound and
  GIL-held, so they run sequentially — threads only contend.
  │
  ▼
Stage 3: Write-Time Conflict Detection
  Cosine similarity of each new entity vs existing:
    > 0.9  → duplicate → merge via UPSERT
    0.6–0.9 → likely contradiction → flag for Dream State review
    < 0.6  → new entity → create
  │
  ▼
Stage 4: Prospective Indexing  [FULL MODE ONLY]
  Generate 2–3 hypothetical future queries this memory answers (Haiku),
  store in memories.prospective_queries, include in the search index.
  Skipped entirely in lite mode (§10).
  │
  ▼
Stage 5: Graph Write (concurrent-safe, idempotent, durable)
  - Episode: INSERT ... with idempotency_key (unique) — dedupe on retry
  - Entities: an existing entity of the same name (type, legal suffix and a trailing "(as of …)"
    ignored) is corroborated; a new one is
    UPSERTed under a key derived from (tenant_id, name), so concurrent writers converge
  - Memory: INSERT with idempotency_key; TTL if working
  - Edges: INSERT; _rev optimistic locking for updates;
           stream transaction for atomic multi-step writes
  - Writes flow through the durable write path (§15), not fire-and-forget
```

### Concurrency Strategy

| Operation | Strategy |
|---|---|
| Entity create | AQL `UPSERT` — idempotent |
| Edge update | `_rev` optimistic locking + retry |
| Multi-step atomic write | ArangoDB stream transaction |
| Dream State worker | CAS `consolidation_lock` flag — one worker at a time |
| Duplicate suppression | `idempotency_key` unique index on episodes/memories |

### Embedding (pluggable)

```python
class Embedder(Protocol):
    model: str
    version: str
    dimensions: int
    async def embed(self, text: str) -> list[float]: ...

# Default: OpenAI text-embedding-3-small (1536 dims)
```

---

## 9. Retrieval Pipeline

> **Step 2 status:** Stages 1 (adaptive gate) and 2 (HyDE) are implemented (full mode, Step 2b); stages 3 (vector + BM25), 5 (RRF + MMR), and 6 (tiered token budget) are implemented, with vector self-healing to BM25 on cold start (§7). Stage 4 (graph expansion) is implemented (Step 3b): a relates_to traversal from the top hits' entities, fused as a third RRF signal.

Six stages. **Latency note:** stages 1–2 involve LLM calls and are part of the *augmented* latency budget, not the *core* retrieval budget (§23). Lite mode skips them entirely (§10).

```
Query Text
  │
  ▼
Stage 1: Adaptive Gate (fast-slow)         [FULL MODE ONLY]
  Quick draft (no memory). High confidence → skip retrieval.
  Low confidence → continue. Result cached per (query hash).
  │
  ▼
Stage 2: HyDE                              [FULL MODE ONLY]
  Generate hypothetical answer (Haiku), embed that not the question.
  Hypothetical+embedding cached per (query hash) to avoid repeat calls.
  │
  ▼
Stage 3: Parallel Search                   [CORE — always on]
  A) Faiss IVF vector search (if trained; else skipped — see §7)
     APPROXIMATE_NEAR_NEIGHBORS(doc.embedding, @qVec, @nProbe), top-20
  B) ArangoSearch BM25, top-20
  Both filtered: tenant_id, agent_id, invalid_at == null
  In lite mode the query embedding is used directly (no HyDE).
  │
  ▼
Stage 4: Graph Expansion                   [CORE]
  1–2 hop traversal from seed entities (relates_to, mentions). 3 hops max.
  │
  ▼
Stage 5: Fusion + Reranking                [CORE]
  RRF merge (vector + BM25 + graph) → recency/access boost
  → [cross-encoder rerank, opt-in — RQ-2b] → MMR diversity. Hard cap k ≤ 10.
  │
  ▼
Stage 6: Context Assembly (token budget)   [CORE]
  Tiered (configurable maxMemoryTokens, default 1500):
    working 400 · episodic 700 · semantic 300 · reasoning 100
  Sort by score within tier; unused budget rolls up. tiktoken counting.
  [neighbour expansion, opt-in: the turns next to each hit, in its session,
   fill whatever budget the hits left and sit beside their hit in turn order]
```

### Multi-hop mode (RQ-1)

`mode="multihop"` addresses the category-bound recall ceiling (DESIGN §23): a
multi-hop question needs evidence from turns that don't co-locate near one query
embedding, so no single top-k pass can gather the chain. It wraps the six stages:

```
Query Text
  │
  ▼
Decompose (one LLM call)   split into independent sub-lookups (≤ DECOMPOSE_MAX_SUBQUERIES)
  │                        0/1 lookups → [query], i.e. transparent single-shot fallback
  ▼
For [original query] +     run Stages 3–5 (arms → RRF → recency) → a fused candidate list
each sub-query:            per query. The original query is always included, so multihop
  │                        is a superset of single-shot (RQ-1d).
  ▼
Second-level RRF           fuse the lists at weight 1.0; a doc corroborated across
  │                        queries accumulates rank mass (the multi-hop signal)
  ▼
Stages 5–6 tail            MMR diversity → tiered token budget (unchanged)
```

Because the original query is one of the fused lists (and a ≤1-lookup decomposition
runs the *exact* single-shot path), the mode does not drop hits the full question
would have found on its own. Cost is N sub-queries = N
retrievals + 1 decompose call, so it is an *augmented* path (like HyDE), off the lite
hot path. It composes with neither the adaptive gate nor HyDE — decomposition is its
only LLM step.

### Cross-encoder rerank (RQ-2b)

The RQ-2a diagnostic showed the residual recall gap is a **ranking** failure, not a
first-stage one (100% of MuSiQue misses were in the fused pool, ranked below top-k, §23).
The `rerank=true` flag inserts a **cross-encoder** between fusion and MMR: it scores each
`(query, passage)` pair *jointly* — true relevance, not the lexical (BM25) / proximity
(vector) / hop-distance (graph) signals the arms fuse — over the top `rerank_top_n` fused
candidates, **replaces** each candidate's fused score with the rerank score, and reorders.
MMR + assembly then run on that order.

- **Composable, not a mode:** orthogonal to `lite`/`full`/`multihop`, so it stacks on any of
  them. Off by default; off the lite hot path (it loads/runs a model).
- **Superset-safe by scope:** only the top-N are reranked (candidates below the pool cutoff
  can't reach top-k anyway); replace-scoring means MMR selects by pure relevance.
- **Degrades** to the fused order if the reranker is unavailable or errors (§15) — memory
  never breaks the turn.
- **Provider:** a pluggable `Reranker` (keyless `FakeReranker` for tests; a local
  sentence-transformers cross-encoder, default `bge-reranker-base`, via the `rerank` extra).

---

## 10. Lite vs Full Enrichment Modes

*(New in Rev 2 — directly addresses the latency and cost concerns.)*

A single `mode` setting controls which expensive enrichments run. This is the primary lever for the latency/cost envelope.

| Capability | Lite | Full |
|---|---|---|
| Adaptive gate (draft LLM call) | ❌ | ✅ |
| HyDE (hypothetical answer LLM call) | ❌ | ✅ |
| Prospective indexing (write-time LLM calls) | ❌ | ✅ |
| Haiku extraction fallback | ❌ (spaCy/GLiNER2 only) | ✅ (LayeredExtractor, Step 3e) |
| Vector + BM25 + graph + RRF + MMR | ✅ | ✅ |
| Tiered token budget | ✅ | ✅ |

- **Lite mode** has **zero LLM calls in the retrieval hot path** and minimal calls at write time → predictable low latency and cost. It is the default for the walking skeleton and a supported production mode for latency-sensitive deployments.
- **Full mode** enables all recall-boosting enrichments for quality-sensitive deployments, with caching to amortize repeat LLM calls.

Default: **lite**. Opt into full explicitly. A third mode, **multihop** (§9, RQ-1),
is orthogonal to this axis: it decomposes the query for multi-hop recall and does not
enable HyDE / the gate / write-time enrichments.

---

## 11. Memory Lifecycle

### Working Memory ✅ (rev 51)
- `type: "working"`, `expires_at` = `created_at + working_session_ttl_seconds`; a TTL
  index on `memories.expires_at` auto-deletes (episodic memories store `null` → ignored).
- Max `working_capacity` (default 7) active per (tenant, agent, session) — the SCM
  cap; overflow promotes the **oldest** working memory to `episodic` (clears its TTL).
- Written via `store(memory_type="working")` / `POST /v1/store {"memory_type":"working"}`;
  ephemeral scratch **mints no entities**. Retrieval already routes `working`-type hits
  into the working token-budget tier (§9).

### Episodic Memory
- Promoted from working at session end or topic shift
- Ranking uses a **bounded** recency multiplier instead: `1 + w·(f − ½)`, with
  `f = clamp(1 − days_since_access / horizon, 0, 1)` (`RECENCY_WEIGHT` 0.2, so 0.9–1.1;
  `RECENCY_HORIZON_DAYS` 365). The exponential, applied in ranking, outvoted relevance: a
  read-age replay of LongMemEval lost 6.4 points of evidence recall@10 (−32 at a year-long
  history), mostly knowledge-update and temporal evidence. Bounded recency recovered all of it.
  Stale facts are handled by supersession (§12, GX-2), scoped to the same fact, not by age.
- `accessed_at` resets on retrieval (spaced repetition)
- The scheduled decay sweep soft-deprecates (`invalid_at` set, never deleted) a memory only
  when a newer statement superseded it (GX-2) and neither its last read nor the supersession is
  newer than `SWEEP_SUPERSEDED_AFTER_DAYS` (180), and its successor is still live. Age alone
  never retires a memory: an old fact can still be the current one, and the read-age replay
  above showed old memories are still needed. Superseded memories stay valid until then because
  temporal questions need the earlier statement. With supersession off, nothing is retired.
- **Pinned** (`store(pin=True)` / `POST /v1/store {"pin": true}`): a note the agent wants
  kept. `pinned: true` ranks it as just read and exempts it from the sweep. It skips
  entity extraction, so it adds nothing to the graph; PII redaction still runs. Pinning
  text already stored marks that memory pinned. Removed only by `forget`. At most
  `pin_capacity` (100) pins per (tenant, agent): pinning past it unpins the oldest by
  `pinned_at` and restarts its read clock, so one agent can't exempt everything.

### Semantic Memory (Entities)
- Promoted via consolidation (§13); `mention_count` increments
- Never auto-deleted — only soft-deprecated via `Supersedes` when contradicted
- `confidence`: 1.0 observed, 0.6 seeded

### Procedural Memory (Steps)
- Written at tool completion: name, args, outcome
- TOUCHED edge links step → triggering message; `use_count` on reuse

### Cold Start
```python
await memory.seed(
    tenant_id=..., agent_id=...,
    profile={"role": "...", "domain": "...", "preferences": [...]},
)
# Writes directly to entities; source="seed", confidence=0.6
# Overwritten easily by observed facts (confidence=1.0)
```
Episodic cold start is accepted as natural; semantic cold start is mitigated by `seed()` and the shared-index strategy (§7).

---

## 12. Conflict Resolution

```
New fact B contradicts existing fact A
  ├── Write-time detection (sim 0.6–0.9) → flag for Dream State
  ▼
Dream State confirms contradiction:
  1. Insert B (valid_time, ingestion_time)
  2. Supersedes edge B → A
  3. Move `latest` tag pointer to B
  4. A.invalid_at = now()  (excluded from retrieval)
  5. A retained for audit — never hard-deleted
```

- **EWA weights:** ✅ (rev 53) each corroboration updates the `relates_to` edge
  `weight` via a **recency-decayed EWA** in the `_RELATE` upsert —
  `weight = α·1 + (1−α)·OLD.weight·exp(−λ·Δdays(last_seen→now))` (seed = α). Stale
  relations decay toward 0; recently/frequently confirmed ones approach 1. The graph
  retrieval arm folds the bridging edges' mean weight into the bridge salience
  (`MAX(belief, centrality, weight)`), so the agent prioritizes recently-confirmed
  relations; surfaced in `/v1/graph` edges. Knobs: `weight_ewa_alpha`, `weight_lambda`.
- **Deterministic override:** human-edited config wins over LLM-extracted facts (checked first at retrieval).
- **Short names (`lifecycle/short_forms.py`, behind `MERGE_SHORT_FORMS`, default off):** which
  longer names exist depends on what has arrived, so "Ridgeline" and "Ridgeline Ventures" are
  joined by Dream State, not at write time, and without an LLM call.
  - **Rule:** a one-word name merges into a longer name that begins with it when exactly one
    live name of the tenant qualifies: the added words are capitalised and not acronyms (so
    "Northwind ARR" and "Halcyon deal" don't qualify), ignoring a legal suffix. Two qualifying
    names ("Northwind Robotics", "Northwind Logistics LLC") leave it alone. Types are ignored,
    as in write-time name matching.
  - **Record:** the short entity is retired (`invalid_at`) with `merged_into` naming the longer
    one. That pointer is the alias: a later write of the short name, or of a name close enough
    to it to merge, goes to the longer entity. `/v1/graph` leaves retired short names out.
  - **Move:** mention counts and reliability are added to the longer entity, and its
    `mentions`, `produced_by` and `relates_to` edges move over; relations both had are
    combined, and one between the two is dropped. Every statement does nothing when repeated,
    and each run finishes what an interrupted run or a late write left.
  - **Review:** a moved `mentions` edge records the retired entity in `merged_short`, and
    `/v1/entities/merges` lists the merges, with any memories using either name. Names stay out of
    the logs, as they can be people's. Links moved before this field existed, and later
    writes, are found by text alone (exact case, substring).
  - **Limits:** a memory naming both forms counts twice; a merge stays when a second longer
    name appears later; there is no undo (purging the longer entity restores the short one);
    a relation updated while it is being moved can lose that one update.
- **Confirmed duplicates:** when Dream State finds a flagged pair to be one thing (§13), the
  weaker entity is merged into the other in the same way: `merged_into`, links and counts moved,
  later writes redirected, listed by `/v1/entities/merges`. An entity merged into one that is
  itself merged later is pointed at the last of them. No `Supersedes` edge is written: that is
  for `POST /v1/supersede`, where one entity replaces a different one.
- **Memory-level fact supersession (GX-2):** the diagram above is *entity* conflict
  (two entities that are the same thing). A changed *fact* — "Sam lives in Boston", later
  "Sam moved to Denver" — is handled at the memory level, without hiding
  anything (`lifecycle/supersession.py`, behind `FACT_SUPERSESSION`, default off):
  - **Detect (Dream State, batched):** each not-yet-checked memory is compared with up to 3
    older memories of the same agent that share an entity with it and reach
    `SUPERSESSION_MIN_SIMILARITY` (0.5) embedding cosine. One LLM call per memory that has
    candidates; memories are processed oldest-first, so a chain links each statement to the
    next. Incremental via `supersession_checked_at`. Measured at ~43 calls / ~43k input tokens
    per ~500-turn LongMemEval history.
  - **Record:** the old memory gets `superseded_by` and `valid_to` (the newer memory's time).
    `invalid_at` stays null: RQ-3 showed temporal reasoning needs the old statements.
  - **Retrieve:** when a hit is superseded, its current successor (following the chain) is
    ranked directly above it, pulled in if retrieval missed it (k is kept), and the stale line
    is annotated `(superseded <time>)`. This is the newness signal *scoped to conflicting
    statements of the same fact* that RQ-3 called for, instead of a global recency prior.
    Links are read live from the collection, not through the search view, which lags updates.
  - **Point-in-time (`as_of`):** retrieval can be restricted to memories that existed by a
    date; supersession is then judged as of that date (a link made later is ignored).

---

## 13. Consolidation and Dream State

### Trigger: GAM Semantic Boundary ✅ (rev 52)
Consolidation does **not** run per turn. `store()` tracks a per-session running
`topic_embedding` (in the `sessions` collection, EWA-blended each turn). On each turn
with a `session_id`, it compares the turn vector to that running topic; if
cosine < `topic_shift_threshold` (0.7) it's a **topic shift**: the session's working
buffer is **flushed to episodic** (promote-relabel) and the session is flagged
`consolidation_due` (a `topic_shift` metric is emitted). The "consolidation check" is
**signal-only** — Dream State stays a separate scheduled/triggered pass, so the write
path never blocks on an LLM. First turn seeds the topic; idempotent replays are skipped.

### Consolidation Check
Per referenced entity: if `mention_count >= threshold` (default 5) → queue for Dream State; else update strength and leave episodic.

### Dream State Worker (async, background)
```
For each queued entity:
  1. Gather all episodic memories mentioning it
  2. Haiku review: stable fact? contradicts existing? distilled summary?
  3. Promote → UPSERT entity + produced_by/mentions edges
  4. Same thing as a flagged lookalike → merge the weaker entity into the stronger (§12)

Circuit breaker: if >50% of entities flagged for deprecation in one run,
  halt, alert, require manual review (poisoning safeguard).
```

### Observations (opt-in, `OBSERVATIONS`; measured, no significant gain)

Entity summaries are one sentence per entity and showed no reproducible gain (GX-1).
Observations are a different unit: statements drawn from *several* memories that the answering
model would otherwise have to assemble itself. Examples are a preference ("the user prefers
aisle seats"), a dated list ("the user went to 3 concerts in 2023: …") and a change ("the
user moved from Boston to Denver in May 2023"). The pass is `lifecycle/observations.py`, run by
Dream State when `OBSERVATIONS=true`:

- **Subjects.** An agent's new memories are grouped by subject: `user` (the user's own turns:
  by the episode's recorded role, `user`/`human`, or by first-person wording where no role was
  recorded) and each entity with at least `CONSOLIDATION_MENTION_THRESHOLD` mentions. One LLM call per
  subject and batch (`OBSERVATIONS_BATCH`, 30 memories). The prompt shows the subject's current
  observations nearest the new memories by embedding (`OBSERVATIONS_MAX_CURRENT`, 10) and
  the new memories, numbered and dated. It asks for every fact the user states about their own
  life, passing remarks included, grouped into one observation per kind.
- **Evidence.** The reply is JSON; every observation must cite memory numbers, and an item with
  no valid citation is dropped. The observation is a `memories` document with `type: semantic`,
  `kind: observation`, `subject`, `evidence` (keys), `proof_count`, `evidence_from` /
  `evidence_to`, and `event_time` set to its latest evidence. An `evidence` edge links it to each
  evidence memory.
- **Refinement.** An item may replace a current observation (`replaces: "O2"`). The new one
  inherits the old one's evidence; the old one gets `invalid_at` and `superseded_by`, so it
  stays as history but leaves every read.
- **Reads.** The BM25 and vector arms find observations like any memory, but they don't compete
  for the k memory slots: `retrieve` sets them aside after fusion, reranks them on their own, and
  adds the best `OBSERVATION_SLOTS` (3; 0 leaves them out of reads) on top of the k memories.
  Competing for the same slots, they took about 7 of 20 on LongMemEval multi-session questions
  and pushed out the turns they summarise (evidence recall 0.90 → 0.78). An observation takes a
  slot only if it scores at least as well as the read's `OBSERVATION_FLOOR_RANK`-th best memory
  (5; 0 = no floor): a broad summary ("the user's hobbies are …") is loosely near most open
  questions and otherwise pulls off-topic interests into preference answers. The context line
  shows the evidence date like any memory.
- **Isolation and erasure.** An observation belongs to one agent and cites only that agent's
  memories, so whoever can read it can read its evidence. Forgetting a memory
  (`forget_memories`) invalidates the observations that cite it; forgetting or purging an
  agent or tenant removes its observations with the rest. Observations are never evidence for
  other observations.
- **Bounds.** `OBSERVATIONS_MAX_PER_RUN` (500) caps writes per tenant per pass; memories not
  processed because of the cap or an unreadable reply stay unobserved for the next pass.
  Incremental via `observed_at`.
- **Measured.** No significant change in LongMemEval answer accuracy, so it stays off by default:
  §23, "LongMemEval: observations".

---

## 14. Multi-Agent and Multi-Tenant Design

### Tenant Isolation
Every AQL query binds `@tenant_id`; no cross-tenant traversal. Embedding caches namespaced per tenant (timing-attack defense).

```aql
FOR e IN entities
  FILTER e.tenant_id == @tenant_id
     AND e.agent_id == @agent_id
     AND e.invalid_at == null
  ...
```

### Multi-Agent (G-Memory 3-Tier) — *schema-ready in v1, adapters in v2*
```
interaction_graph  agent-to-agent logs (private working+episodic per agent)
query_graph        meta-links between tasks/goals (shared, read by all)
insight_graph      distilled strategies (shared, written only by Dream State)
```
The schema supports this in v1; the CrewAI adapter that exercises it shipped in v2 (§21) — the three tiers are realised via `agent_id` namespacing within a tenant (`interaction` = the agent's own id; `query` = `<crew_id>::query`; `insight` = `<crew_id>::insight`), with no schema change.

**Cross-agent reads are first-class (MA-2).** `retrieve` accepts
`read_agent_ids: [...]` (on `AccessContext`) and filters every arm (BM25, vector,
graph) with `agent_id IN @agent_ids`, so one **fused** pass (RRF/MMR/decay/belief all
apply) spans an agent's private memory + shared crew tiers — no N-call stitching. Each
`MemoryHit` carries its writer's `agent_id` as **provenance**. Writes are unchanged:
`agent_id` stays the sole write identity, and every id is tenant-scoped by the AQL
(a cross-tenant id simply returns nothing). Per-agent read *restrictions* on a key are
a separate concern (MA-7).

`POST /v1/prime` (MA-3) is the handoff verb over this: given a task it composes one
budgeted briefing — retrieved history + the entities those memories mention + the read
agents' most-reused tool runs — so the next agent starts warm instead of hand-crafting
a query. See the [orchestration guide](orchestration.md) for the end-to-end pipeline
pattern (naming, per-harness recipes, the orchestrator/brain seam).

---

## 15. Write Durability and Graceful Degradation

*(New in Rev 2 — closes the "fire-and-forget" correctness gap and the missing degradation story.)*

### Durable write path
Memory writes from the adapter are **asynchronous but durable**, not fire-and-forget:

- The adapter enqueues a write intent (idempotency-keyed) and returns immediately — the agent turn never blocks on memory.
- A core-side worker **claims** an intent, commits to ArangoDB with retry + exponential backoff, then **acks** it (claim→ack, not a destructive pop, so a crash between claim and ack redelivers — rev 57).
- Persistent failures land in a **dead-letter** record (`failed_writes`; the leading underscore from earlier revs is dropped — ArangoDB reserves `_*` for system collections) for inspection/replay via `ops`.
- Because writes are idempotency-keyed, replays/redeliveries cannot duplicate (at-least-once is safe).
- **Queue backend** (rev 57, `WRITE_QUEUE_BACKEND`): `memory` (in-process, default — dev/CI; loses unacked work on crash) or `arango` (a durable `write_intents` collection — leased claims, survives restarts, multi-instance-safe via an exclusive-locked claim; **set in production**). Both sit behind the `WriteQueue` Protocol (`enqueue`/`claim`/`ack`/`nack`); **Redis/SQS** are drop-in adapters (roadmap).

For the walking skeleton, the "queue" may be in-process; production uses a durable queue (e.g., Redis/SQS) — the interface is identical.

### Consistency model (read-your-writes) — MA-1
Writes are **asynchronous by default**: `store` returns `"queued"` and a memory becomes
retrievable once the worker commits **and** the ArangoSearch view indexes it (a further
≤`commitIntervalMsec`, default 1 s). This is fine within one agent's turn, but at a
**multi-agent handoff** — agent A writes, agent B immediately reads — B can miss A's
final writes. Two opt-in barriers close that gap:

- **`store(..., sync=true)`** (and `step`): commit **inline** on the request thread
  (bypassing the queue) and force the search view to reflect it before responding
  (`status: "committed"`). Bypassing means a sync commit **does not dead-letter** — a
  failure returns `503` to the caller, who asked to block on the result. Idempotency
  keys make a sync commit and any concurrent async commit converge safely.
- **`POST /v1/flush {ctx, timeout_ms}`**: block until the tenant's queue has drained
  (no unacked intents) and the view is synced → `{"status":"flushed"}`, or
  `{"status":"timeout","pending":n}` (both HTTP 200 — a timeout is caller-branchable).
  "Drained" counts a dead-lettered write as done: flush means the queue emptied, not
  that every write succeeded.

Both force a view commit via arangosearch's `waitForSync` query option, so they cover
**BM25 + graph** (graph reads hit collections, already immediately consistent). The
**vector arm is not covered** — the Faiss index updates on its own cadence — so use
`sync`/`flush` at **stage boundaries, not every turn** (a forced view commit isn't free).

### Graceful degradation (memory must never break the agent)
| Failure | Behavior |
|---|---|
| ArangoDB unreachable (read) | Retrieval returns empty context; agent runs memory-less; turn succeeds |
| ArangoDB unreachable (write) | Write intent queued/dead-lettered; agent turn unaffected |
| Embedder API error | Lite mode: degrade to BM25-only retrieval. Full mode: skip HyDE, fall back to query text |
| Vector index not trained | Small scopes are unaffected (exact scan); larger ones use BM25 + graph (§7) |
| Core service unreachable (adapter) | Middleware passes through to the model with no memory; logs + metric |

Principle: **memory is an enhancement, never a dependency.** Every memory failure degrades to a working, memory-less turn.

---

## 16. Operational Cost Model

*(New in Rev 2 — makes per-turn LLM/embedding spend explicit.)*

### Per-turn operation count

| Operation | Lite | Full |
|---|---|---|
| Retrieval LLM calls (adaptive gate + HyDE) | 0 | 0–2 (cached) |
| Extraction LLM calls (Haiku fallback) | 0 | 0–1 |
| Prospective indexing LLM calls | 0 | 0–3 |
| Embedding calls (query + new memories) | 1–N (cached) | 1–N (cached) |
| Background (Dream State) LLM calls | amortized, not per-turn | amortized |

✅ **Dedicated embedding cache** (rev 54): a process-level LRU
(`embedding_cache.py`, `embed_cached()`) memoizes `embed(text)` so recurring inputs —
above all the **entity names** re-embedded on every mention, plus repeated queries and
idempotent replays — skip the provider. Keyed by `(tenant_id, model, version,
dimensions, sha256(text))` — **per-tenant namespacing** is the §24 timing-attack
defense. Distinct from the `QueryCache` (HyDE/gate LLM results); exposes `hit_rate` +
an `embedding_cache` metric (+ OTEL meter). Knobs: `embedding_cache` (on),
`embedding_cache_size` (10000).

- **Lite:** ~1 embedding call on the hot path, no hot-path LLM calls. Predictable and cheap.
- **Full:** up to ~6 LLM calls per turn worst-case, mitigated by caching (HyDE/adaptive-gate keyed by query hash) and by extraction/prospective indexing being conditional.

### Controls
- `mode: lite | full` (primary cost lever, §10)
- `maxMemoryTokens` (caps injected context tokens)
- All background LLM work uses `claude-haiku-4-5`; the full agent model is reserved for user-facing generation (Kumiho pattern)
- Cost-relevant metrics emitted via OTEL (§18): `tokens_injected`, per-stage LLM call counts

---

## 17. Security Layer

### Agent binding (MA-7)
A credential bound to agents is checked on every `/v1` route that reads or writes data. Per-agent routes
(`store`, `step`, `seed`, `forget`) need an allowed `agent_id`; `supersede` also needs the
agents owning both entities. Routes that change the whole tenant (`dream`, `salience`,
`community`, `ontology/*`) need `consolidate` scope from a bound credential; `forget`
without an `agent_id` is refused for one. Reads: `retrieve`/`prime` filter every id read
(`agent_id` included; an empty result of the filter reads nothing), `steps` and per-agent
`entities` return nothing for other agents, and `graph`/`stats`/`entity`/unfiltered
`entities`/proposals need `consolidate`. `merges` filters its memory samples. `flush` is a
barrier that reports only the tenant's pending count. Entity names and summaries are shared
within a tenant: binding does not isolate them.

### PII Redaction (at ingestion, before write)
Regex (keys/tokens/SSN/PAN) + Haiku pass for complex PII (full mode). Episodes store redacted content only.

- **Where the regex pass runs:** when a write or step intent is built, so the queue and dead
  letters never hold unmatched originals; again in `store()` and `record_step()` for in-process
  callers; and on seed items. Tool arguments are walked recursively, and strings under
  secret-named fields are replaced outright.
- **Idempotency key:** hashes the regex-redacted text in both modes, so the id returned at
  enqueue matches the stored one and doesn't change with the model pass's wording.
- **Organization names are not personal data:** the model pass is told to keep them, so
  companies stay in the entity graph.
- **People's names are a separate choice:** `REDACT_NAMES=false` keeps them in the full-mode model
  pass, because anonymized text has no people for entity extraction. Secrets, e-mail
  addresses, card and social security numbers, postal addresses and phones are still
  redacted. On by default.
- **Steps and seeds:** in full mode the model pass also runs on tool-step arguments, pattern
  summaries and seed items, one call per string. A seed item that is only personal data is
  skipped, so unrelated people don't merge into one placeholder entity.
- **The model pass never shortens by cut-off:** its reply replaces the text, so long text goes
  in pieces with an output budget above their size, and a reply that stops at the limit fails
  the write rather than being stored (or falling back to text that still has names).
- **The model pass only redacts:** the text is sent as tagged data, not as a message to the
  model, which would otherwise answer a stored question or follow a stored request. The reply
  must be the input with short spans replaced by `[REDACTED_PII]` (spacing aside), or the
  write fails. The check cannot tell whether a replaced span was really personal data. An empty reply, which is how a
  refusal arrives, fails it too, since storing the input would keep the names.
- **Limits:** the regex pass has no name, address or phone patterns. Operator notes in ops.md.

### Embedding Security
Defenses against embedding-inversion: **per-tenant cache namespacing** and **embeddings
are never returned in API responses** (both enforced in code). **Encryption at rest is a
storage-layer concern, not application code** — field-level encryption would break vector
search, so rely on ArangoDB Enterprise storage encryption (or disk/volume encryption) at
deploy time; see [ops.md](ops.md). The application layer does not encrypt embedding fields.

### ABAC at Query Time
```python
results = await memory.retrieve(query, ctx=AccessContext(
    tenant_id=..., agent_id=..., access_level="read", session_id=...,
))
```

### Cascade Delete / Right to Be Forgotten
1. **Soft-delete (immediate):** set `invalid_at` on the subject's memories, entities, tool
   steps and episodes → removed from all read surfaces. On an episode that mark is the only
   change (as chat-history `clear()` makes); its content stays until a purge. Decay and
   supersession mark memories alone, so those turns stay in the transcript.
2. **Physical purge:** hard-delete documents, edges and sessions, drop the vector index (it
   rebuilds), clear the tenant's cached embeddings (keys carry a hashed tenant prefix).
3. **Nothing returns:** both remove queued writes, dead letters and ontology proposals.
   `/v1/forget` first drops unclaimed intents and waits for claimed ones (`WriteQueue.discard`
   / `claimed`), then erases while holding the inline-write lock. No tombstones: a write sent
   during the call is a new write. Limits in ops.md.

### WORM Episodes
`episodes` is INSERT-only — no UPDATE/DELETE via application code. Enforced at the client layer.

### Prompt Injection Defense
Dream State operates only on stored structured metadata, never raw user input. Raw input passes through extraction first; only structured output reaches consolidation.

---

## 18. Observability

OpenTelemetry spans + metrics, plus **structured logging** (rev 59): stdlib logging
on the `arango_memory` logger, `LOG_FORMAT=text|json` / `LOG_LEVEL`. A
`RequestLogMiddleware` assigns a correlation id (`X-Request-ID`, honoring an inbound
one and echoing it) and emits one access line per request; every record — including
the worker's dead-letter and a degraded retrieve — carries `request_id` + `tenant`
via contextvars. No built-in dashboard — users plug into their backend.

**Spans:** `memory.retrieve`, `memory.write` (no-op without a configured OTEL provider).

**Metrics (OTEL instruments actually emitted** — recorded centrally from `MemoryMetrics.emit`):
```
memory.writes                  counter    (outcome=ok|dead_lettered)
memory.write.duration          histogram  (ms)
memory.retrievals              counter    (mode tag)
memory.retrieval.duration      histogram  (ms; mode tag — the latency target metric)
memory.retrieval.results       histogram  (hits/turn)
memory.retrieval.tokens        histogram  (context tokens injected — key cost metric)
memory.degraded                counter    (op, reason — memory-less fallbacks)
memory.conflicts               counter    (entity conflicts detected)
memory.decay.pruned            counter
memory.consolidations          counter    (breaker_tripped tag) + memory.consolidation.changes
memory.cache.lookups           counter    (hit tag — HyDE/gate query cache)
memory.embedding_cache.lookups counter    (hit tag — derive hit-rate as a ratio)
```
Names normalize under the OTEL→Prometheus exporter (dots→`_`, `_total` for counters, units
appended) — see `deploy/observability/`. Dead-letter health = `memory.writes{outcome="dead_lettered"}`;
cache hit-rate is `rate(...lookups{hit="true"}) / rate(...lookups)` (no separate gauge).
Per-tenant graph counts are surfaced via `GET /v1/stats` + a `graph` emitter event rather
than as an OTEL gauge.

Programmatic: `MemoryMetrics.on("retrieval", handler)` event emitter.

---

## 19. The Core API (language-agnostic contract)

The Python core exposes a stable API consumed locally (in-process Python) and over HTTP (the boundary for the Vercel adapter and future v2 adapters). Keeping this contract neutral is what makes v2 adapters additive.

```
store(content, ctx)                  → ingestion pipeline, returns ids
retrieve(query, ctx, opts)           → retrieval pipeline, returns assembled context
prime(task, ctx, opts)               → task briefing: history + entities + tool runs (MA-3)
get_entity(entity_id, ctx)           → entity + edges
list_entities(ctx, label?)           → filtered semantic entities
forget(target_id, ctx)               → soft-deprecate
seed(profile, ctx)                   → cold-start seed
stats(ctx)                           → graph health metrics

ctx = { tenant_id, agent_id, session_id?, access_level }
opts = { mode: lite|full, max_memory_tokens, n_probe, k }
```

HTTP surface (FastAPI) mirrors these 1:1 under `/v1/*`. Transport: local sidecar in dev, deployed service in prod.

---

## 20. Vercel AI SDK Adapter (v1)

### Package: `@arango-memory/vercel` (thin TypeScript client)

```typescript
import { wrapLanguageModel } from 'ai'
import { arangoMemory } from '@arango-memory/vercel'

const model = wrapLanguageModel({
  model: anthropic('claude-sonnet-4-6'),
  middleware: arangoMemory({
    coreUrl: process.env.ARANGO_MEMORY_CORE_URL, // Python core endpoint
    tenantId: session.userId,
    agentId: 'assistant',
    mode: 'lite',              // default; 'full' opts into enrichments
    maxMemoryTokens: 1500,
  }),
})

const result = await streamText({ model, prompt }) // drop-in
```

### Middleware type
`ai@7` exposes the middleware as **`LanguageModelV4Middleware`**
(`specificationVersion: 'v4'`); it and the lower-level
`LanguageModelV4CallOptions`/`LanguageModelV4Prompt` types come from
`@ai-sdk/provider@4`. The adapter targeted `ai@5` through 0.2.0.

```
transformParams (BEFORE):
  → POST {coreUrl}/v1/retrieve (timeout, default 2500ms)
  → inject assembled context as a leading system message
  → on core/network failure OR timeout: call onDegraded, pass through with no memory (§15)

wrapGenerate / wrapStream (AFTER):
  → POST {coreUrl}/v1/store, user turn then reply; the core queues them (§15)
  → capture tool traces → procedural memory
  → each request has a timeout (default 10s); an error status or fault calls onError
  → default: return at once, handing the writes to waitUntil when one is given
  → syncWrites: return (or end the stream) only after the core has answered
```

The adapter holds **no memory logic** — all intelligence lives in the Python core. It is a transport + injection shim.

---

## 21. Deferred Adapters (v2)

The schema and core API are designed to support these without refactor.

- **MCP server** ✅ **DONE** — implemented as a Python FastMCP server in the core package (`arango_memory/mcp/`, not `packages/mcp`), wrapping the core's `/v1` HTTP API. Tools (9): `store` / `search` / `record_step` / `list_steps` / `forget` / `stats` / `get_entity` / `list_entities` / `seed` — the full §19 surface. Run via `python -m arango_memory.mcp` (stdio), or `--transport http` for a standalone Streamable HTTP service with pass-through bearer auth (the caller's credential is forwarded to the core, so ABAC applies per caller), or `--auth oauth` for the MCP authorization spec (MCP-1): an OAuth resource server that accepts IdP tokens issued for it and reaches the core through a **delegate key** asserting the verified identity, never passing the user's token through; see [adapters/mcp.md](adapters/mcp.md). Core URL from `ARANGO_MEMORY_CORE_URL`.
- **LangChain / LangGraph** ✅ **DONE** — implemented in-process (no HTTP hop) in the core package at `arango_memory/langchain/` (not `adapters/langchain` — mirrors the MCP placement). Three primitives over the core: `ArangoMemoryRetriever` (`BaseRetriever`), `ArangoChatMessageHistory` (`BaseChatMessageHistory`, durable + WORM-preserving `clear()`), and `ArangoMemoryNode` (LangGraph `recall`/`remember` nodes — retrieve+inject, store turns, capture tool steps). The modern surface replaces the deprecated `BaseMemory`. Requires the `langchain` extra (`langchain-core` + `langgraph`).
- **CrewAI** ✅ **DONE** — implemented in-process at `arango_memory/crewai/` (not `adapters/crewai`; mirrors MCP/LangChain placement). A shared-crew memory store exercising the G-Memory 3-tier (§14) via `agent_id` namespacing: `ArangoCrewStorage` (text-based `save`/`search`/`reset` over the core's hybrid retrieve) + `crew_memory()` (interaction/query/insight tiers) + `to_crewai_storage()` (lazy `crewai.Storage` shim for `Crew(external_memory=…)`, crewai < 1.10). For crewai ≥ 1.10, `arango_crewai_memory()` (CW-1) is a unified-memory `StorageBackend` with a paired embedder so crewai's embedding-only `search()` still runs the core's hybrid retrieval; see [adapters/crewai.md](adapters/crewai.md). Storage logic is crewai-free + tested directly; the `crewai` extra is needed for the shim and the unified backend.

---

## 22. Testing and Eval Harness

*(New in Rev 2 — sequenced immediately after the walking skeleton.)*

### Unit / integration
- **ArangoDB via testcontainers** — spin a real `arangodb/enterprise:3.12.9.1` instance per test session (evaluation mode, no license needed); no mocking the database. Pass `--vector-index=true` for tests that exercise vectors.
- Fixtures for tenants/agents/sessions; deterministic seed data.
- **Concurrency / isolation** (`test_concurrency.py`, rev 63): multiple threads write/read at once (own connections) and tenant scoping is asserted to hold — no cross-tenant leakage through the shared search view; concurrent durable-queue workers process each intent exactly once (the exclusive `claim` lease, §15).
- Contract tests for the core HTTP API (the TS↔Python seam) so the adapter and core can't drift.
- Imports resolve via `pythonpath=["src"]` (pytest config), independent of the editable install (§25).

### Eval harness (dev loop)
- Minimal **LoCoMo-style** runner: load multi-session conversations, ingest, query, score F1 / Recall@k / Deducible Score.
- Runs locally and in CI on a small fixed slice; full benchmark runs are manual/nightly.
- Lite vs full mode compared on the same slice to quantify the quality/cost trade-off.
- **Step 1 status:** the runner is implemented (`arango_memory.eval`) but **lite/BM25-only** and scored on a tiny hand-built smoke slice — it validates the ingest→index→retrieve→score *plumbing*, not real-data quality. Real-data quality is the job of the simulation harness below.
- **Multi-agent handoff eval (MA-5, `eval/handoff.py`).** Scores the coordination layer, not just single-agent recall: a *writer* agent ingests facts + tool runs, then a *reader* (different `agent_id`) `prime`s across `read_agent_ids` (MA-2/MA-3) after a `force_view_sync` barrier (MA-1, zero sleeps) — measuring **context recall** (gold facts in the briefing) and **procedural recall** (gold tool runs surfaced). Scenarios cover clean A→B, a three-stage pipeline, distractor noise under a small budget, and a sync-boundary read. Keyless (BM25/FakeEmbedder) smoke slice runs as a pytest in CI, so reverting the cross-agent read or the barrier turns it red; `make handoff-eval` runs a larger BYO set. `sim/` (below) was folded into `eval/` — there is no separate `sim/` tree.

### Agentic simulation harness (real-data validation) — *requirement; lands as a milestone after Step 3 (§24)*

The smoke eval proves the pipeline runs; it does **not** prove the system serves a real agent well. The simulation harness is the robust, real-data validation of the end-to-end product: **an agentic application on Vercel that uses ArangoDB to capture both agentic *memory* and *actions*** (procedural tool traces), exercised over realistic multi-session workloads and scored against the §23 targets.

It has **two components** (both built):

1. **Deterministic simulation harness (`sim/`, CI-friendly).** Scripts realistic agent behavior — multi-session conversations *and* tool/action calls — directly against the Vercel adapter + Python core, with a **stubbed/recorded model** so runs are deterministic and need no API key. This is the regression gate that can run in CI on the real LoCoMo slice. Must assert:
   - **Memory recall** on the real LoCoMo slice (F1 / Recall@k / Deducible Score vs §23 targets), lite **and** full mode.
   - **Action/procedural memory**: tool traces are written as `steps` with `TOUCHED`/`TRANSITION` edges (§5, §11) and are retrievable/reused on later turns.
   - **Graceful degradation** (§15): core down → memory-less turn still succeeds; embedder/vector failures fall back per the degradation table.
   - **Multi-tenant isolation** holds under concurrent simulated agents.

2. **Reference Vercel agent app (`examples/vercel-agent/`, manual/nightly).** A small real Next.js app wrapping a live model with `arangoMemory()` (§20), driving genuine `streamText` turns through adapter → core → ArangoDB. Doubles as the project demo and as the realistic (non-deterministic) end-to-end check; closes the Step 0 deferred item ("a live end-to-end `streamText` turn through the seam — needs an example app + model key").

**Prerequisites** (why it's a post-Step-3 milestone): full mode (Step 2), procedural/tool-trace ingestion, and the durable write path (Step 3) must exist first. The full benchmark run completes at Step 7.

### CI
- Lint + type (ruff/mypy for Python, eslint/tsc for TS) — locally via `make ci`
- Unit + integration (testcontainers)
- Eval smoke (small slice, regression gate on F1)
- Secret scanning (gitleaks) already runs server-side on every push/PR (§25)

---

## 23. Benchmarking Strategy

### Benchmarks
| Benchmark | Tests |
|---|---|
| LoCoMo / LoCoMo-Plus | Long-term conversational: single/multi-hop, temporal, adversarial |
| HaluMem | Hallucination at operation level |
| LongMemEval | Multi-session consistency |

### Metrics & targets
```
Token-level F1 ≥ 0.65            (SoTA ~0.72 full-context, ~0.61 selective)
Recall@k, Deducible Score, Hallucination Rate, Noise Reduction Rate
Tokens injected / turn ≤ 1,500   (85–90% reduction vs full-context)
```

**Harnesses.** Retrieval-side deterministic metrics (Recall@k, token-F1,
tokens-injected, per-category) → `eval/benchmark.py` (gates a nightly run vs the
targets above). **Hallucination Rate + Noise-Reduction Rate** (rev 55) →
`eval/halu.py`: the full agent loop (retrieve → `generate_answer` → `judge_answer`)
with an **injectable generator + judge** (keyless `FakeGenerator` in CI, Haiku for a
real run). Hallucination Rate = answers with a claim unsupported by retrieved context;
Noise-Reduction Rate = answers that stayed focused on the relevant fact. Report-only
by default (§23 sets no numeric targets for these two); `--max-hallucination` /
`--min-nrr` optionally gate. CLI: `python -m arango_memory.eval.halu <dataset>`.

**Running the real LoCoMo benchmark (rev 70).** The public dataset is bring-your-own
(externally licensed, large — never committed; CI stays on the smoke slice).
`eval/locomo_convert.py` maps the official release into the runner schema, then the
benchmark gate runs as usual:

```bash
# 0. a running ArangoDB (docker compose up) + real providers for a real run:
#    EMBEDDING_PROVIDER=openai GENERATION_PROVIDER=anthropic + OPENAI/ANTHROPIC keys.
# 1. fetch locomo10.json from snap-research/locomo (per its license), then:
python -m arango_memory.eval.locomo_convert locomo10.json converted.json
make benchmark DATASET=converted.json MODE=lite      # then MODE=full; exits nonzero below §23
```

The converter orders `session_N` into the conversation, resolves each QA's first
`evidence` dia-id to the supporting turn text (the `gold_fact` Recall@k checks), and
maps the integer `category` to a name. **Adversarial (category 5) and evidence-less
questions are excluded** from the scored set (no fact to retrieve) and counted in the
conversion stats — so headline Recall@k/F1 stay comparable to the targets. The report
also prints **retrieval p50/p95/p99 latency** (rev 78, from the in-run recorder) against
the §23 targets — informational, since wall-clock is environment-dependent; the quality
metrics remain the pass/fail gate. **Run the full set** (not one sample) so the shared
vector index trains (≥ `VECTOR_N_LISTS` docs) and the vector arm engages. This is a
*retrieval-quality* run; answer-generation quality (Hallucination/NRR) is the separate
`halu.py` harness.

### P1 real-data results (rev 79)

First real LoCoMo run (10 conversations, 1,531 scored questions, `openai` embeddings).
The run surfaced — and we fixed — a chain of retrieval-ranking defects; recall roughly
doubled and the F1 metric was corrected from a construction artifact into a real
end-to-end number.

| Stage | Recall@k | token-F1 | What changed |
|---|---|---|---|
| First real run | 0.215 | — | baseline (post MA-8 index/logging fixes) |
| MMR relevance = fused score (#125) | — | — | MMR ranked by query-cosine, discarding fusion → fixed |
| Graph arm down-weighted in RRF (#126) | 0.31 | — | equal RRF weight let the query-agnostic graph arm bury BM25 (0.06→0.48 in isolation) |
| `MMR_LAMBDA=1.0` default (#127) | 0.44 | — | diversity was gating *what retrieval finds*; relevance-first |
| F1 scores a generated answer (#131) | 0.41 | **0.21** | F1 had compared a raw retrieved turn to a short gold answer — unreachable by construction; now generates then scores |

**Headline (lite + real generator): Recall@k ≈ 0.42, token-F1 ≈ 0.21.** A run on 2026-08-12 measured higher; see below.

**Findings.**
- **BM25 is the dominant relevance signal** for this corpus. The vector and graph arms
  rank by *proximity* / *hop-distance*, not "does this answer the query"; at equal RRF
  weight each **displaces** correct BM25 hits (worse than useless), hence `RRF_GRAPH_WEIGHT`
  (0.1) and `RRF_VECTOR_WEIGHT` (1.0, tunable). Configured via per-arm RRF weights (#130).
- **HyDE (full mode) did not help here** — it rehabilitated the vector arm at high
  influence (0.14→0.36) but still lowered recall vs BM25-led lite (0.44→0.36), because the
  question↔evidence lexical overlap (~0.27) is a *retrieval-content* gap, not a query-form
  one. `ADAPTIVE_GATE` (#129) is toggle-able so full-mode gains aren't masked by the gate.
- **F1 is recall-bounded** (≈ 0.5 × recall): you cannot answer what was never retrieved,
  so the lever for both is recall.

**The plateau is category-bound.** Single-hop ≈ 0.36 and temporal ≈ 0.33 are reachable by
single-shot retrieval; the multi-hop category lagged in the full run, which motivated the
RQ-1 multi-hop-decomposition experiment below. That experiment came back **negative** —
see "LoCoMo — negative" below — so the residual gap to 0.6 is a *retrieval-content* gap
(question↔evidence lexical overlap ≈ 0.27), not one that query decomposition can close.

### LoCoMo: cross-encoder rerank clears the target (measured 2026-08-12)

> A historical measurement, not current performance. It predates later retrieval changes, among
> them passing `n_probe` to the vector search (#236, 2026-09-15), and has not been rerun.

Full LoCoMo re-run on the stack of that date (10 conversations, **1,531 scored questions**,
`openai` embeddings, `bge-reranker-base` local cross-encoder). Two effects: (1) lite recall
has risen from the rev-79 headline (**0.42 → 0.536**) as the retrieval stack matured
(SC-1b ANN entity resolution, embedding cache, per-arm RRF weights); (2) the opt-in
reranker (`rerank=true`, RQ-2b) lifts recall **+0.164 (+31%)** and **clears the 0.60 target**.

| Metric | lite | **lite + rerank** | Δ |
|---|---|---|---|
| Recall@k (all-hops) | 0.536 | **0.700** | +0.164 (+31%) |
| recall-frac | 0.536 | 0.700 | +0.164 |
| token-F1 | 0.281 | 0.355 | +0.074 |
| tokens/turn | 338 | 364 | (≤ 1500 ✓) |

| Category | lite | **+rerank** | n |
|---|---|---|---|
| single-hop | 0.586 | **0.786** | 841 |
| temporal | 0.622 | **0.769** | 320 |
| multi-hop | 0.367 | **0.470** | 281 |
| open-domain | 0.292 | **0.371** | 89 |

**Headline (recommended config, lite + rerank): Recall@k = 0.700 on all 1,531 questions.**

**Reading the run.**
- **Recall@k is the headline; it passes.** The reranker recovers exactly the ranking-bound
  misses RQ-2a diagnosed — every category improves, and it confirms on LoCoMo the same lever
  that lifted MuSiQue (0.430 → 0.565).
- **token-F1 (0.355) stays below its 0.65 target, and that target is unrealistic here.**
  F1 scores the *generated answer* by token overlap; LoCoMo answers are short facts/dates, so
  overlap is structurally low (temporal F1 = 0.092 despite 0.769 recall). It moves with recall
  (F1 is recall-bounded, ≈ 0.5 × recall) but is not the decision metric for this dataset.
- **Latency is embedding-bound, not core-bound.** `retrieval.lite p99 ≈ 1.4 s` reflects a
  live OpenAI embedding round-trip per query (this run used remote embeddings); the 250 ms
  §23 target assumes local/cached embeddings. The core's own retrieval work is a fraction of
  the wall time. Rerank did not raise latency materially (CPU cross-encoder over the top-N).

### LoCoMo: what session dates are worth (measured 2026-12-13)

Since #424 the LoCoMo converter carries each session's date onto its turns as `event_time`, and the
assembled context shows it (`- [2023-05-07 (Sun) 13:00] …`). Since #425 the harness grades answers
with the LongMemEval LLM judge (`--judge`), because token-F1 scores `2023-05-07` against the gold
`7 May 2023` as mostly wrong. Two arms, each in its own database (the store key ignores
`event_time`): **dated**, and **undated** (`--no-event-times`). Same stack otherwise: lite + rerank,
`openai` embeddings, `bge-reranker-base`, Claude Haiku 5.5 as answerer and judge. Three full passes
per arm on all 10 conversations and **1,531 scored questions**. The table shows judged accuracy as
the mean of the three passes. The paired columns count the questions where the dated arm was right
more or less often than the undated arm across the passes; p is a two-sided sign test.

| Category | n | **dated** | undated | dated better / worse | p |
|---|---|---|---|---|---|
| **All** | 1531 | **0.470** | 0.331 | 338 / 69 | 1e-43 |
| temporal | 320 | **0.450** | 0.021 | 172 / 1 | 3e-50 |
| single-hop | 841 | **0.589** | 0.509 | 133 / 52 | 2e-9 |
| multi-hop | 281 | **0.250** | 0.221 | 29 / 11 | 0.006 |
| open-domain | 89 | 0.124 | 0.120 | 4 / 5 | 1.0 |

**Reading the run.**
- **Without dates, "when" questions are nearly unanswerable** (2%). With them, 45% are right.
- **Dates help beyond temporal questions.** Single-hop and multi-hop also gain, likely because a
  date tells apart similar events from different sessions. Open-domain is flat.
- **The passes agree.** Every category stays within about ±1.5 points across passes.
- **Token-F1 understates the gain.** Temporal F1 is 0.291 against 0.450 judged accuracy, and overall
  F1 is 0.431 dated vs 0.344 undated. The judge, not F1, is the decision metric for answers here.

### LoCoMo: the answer prompt and read size (measured 2026-12-21, rev 116)

The dated arm above scored 0.470. Most of the gap to published LoCoMo numbers was in the harness, not
in retrieval. Reading its answers: with the evidence in the top 10 it was right 63% of the time; 28% of
all answers were "unknown", including 11–19% of questions whose evidence was retrieved and 62% of the
open-domain ones; other misses were truncated answers ("A painting"), half-listed items, and relative
dates ("last Saturday") answered with the message's own date. The prompt asked for the shortest phrase
and "unknown" otherwise, and the read was the 10-memory, 1,500-token default (about 375 tokens a
question).

The harness now has `--answer-style reasoned` (the default; `short` keeps the old prompt): the model
lists the relevant excerpts, works out relative dates from each message's date, gives every item,
infers "likely" questions, and ends with an `Answer:` line that is the only part judged.
`--max-memory-tokens` sets the read budget and `--lenient-judge` adds a second, more generous grade,
reported apart from the strict one. Same dataset, stack and models as the dated arm (lite + rerank,
`openai` embeddings, `bge-reranker-base`, Haiku 5.5 answering and judging), one pass per arm, on
0.12.0 code:

| Arm | strict judge | lenient judge | evidence in context |
|---|---|---|---|
| short prompt, k=10 / 1,500 tokens (dated pass 1) | 0.465 | 0.598 | 0.689 |
| reasoned prompt, k=10 / 1,500 tokens | 0.647 | 0.745 | 0.724 |
| reasoned prompt, **k=20 / 8,000 tokens** | **0.704** | **0.799** | 0.796 |

| Category (strict) | n | short, k=10 | reasoned, k=10 | reasoned, k=20 |
|---|---|---|---|---|
| single-hop | 841 | 0.581 | 0.740 | 0.795 |
| temporal | 320 | 0.456 | 0.681 | 0.691 |
| multi-hop | 281 | 0.246 | 0.416 | 0.516 |
| open-domain | 89 | 0.124 | 0.371 | 0.483 |

- **The prompt is the larger effect.** Paired by question, the reasoned prompt was right on 324 that
  the short one missed and wrong on 46 it got (sign test z = 14.5). Temporal gains most from working
  out relative dates, open-domain from being allowed to infer.
- **Reading more helps on top.** k=20 / 8,000 tokens (the LongMemEval setting) against k=10: +138 /
  −50 (z = 6.4), with most of the gain on multi-hop and open-domain, where evidence recall rises most.
- **The judge is worth 10–13 points on its own.** Re-grading the short answers leniently moves 0.465 to
  0.598. The strict judge stays the headline number; the lenient one is for comparison with projects
  that grade generously.
- **Evidence in context at k=10 rose 0.689 → 0.724** between the two runs on the same dataset, from
  the 0.12.0 retrieval changes, so the first comparison is not the prompt alone.
- **Token-F1 is no longer meaningful here.** Full-sentence answers score about 0.25 against the short
  gold, so the harness's F1 target check fails on every reasoned run (exit code 1). The judge is the
  decision metric for answers, as above.

Scripts and per-question results: `core/bench_runs/locomo_v2/`.

**Three passes after GW-5 (2026-12-22, main at the 0.12.1 code).** The k=20 / 8,000-token arm,
rerun three times on fresh databases with the rare-entity bridge limit (rev 117):

| Pass | strict judge | lenient judge | evidence in context |
|---|---|---|---|
| 1 | 0.723 | 0.799 | 0.803 |
| 2 | 0.716 | 0.803 | 0.806 |
| 3 | 0.705 | 0.794 | 0.805 |
| **mean** | **0.715** | **0.799** | **0.805** |

Per category (strict, mean): single-hop 0.804, temporal 0.696, multi-hop 0.551, open-domain 0.461.
Against the single pre-GW-5 pass (0.704), evidence in context rose 0.796 → 0.805, mostly on
multi-hop (0.594 → 0.619). The majority answer of the three passes was right on 62 questions that
pass missed and wrong on 39 it got (sign test z ≈ 2.3); the judge alone moves a pass by up to
±0.009, so the answer gain is small and the recall gain is the firmer result. The README quotes the
three-pass mean.

### LongMemEval — end-to-end answer accuracy (LME-1)

`benchmark.py` scores *retrieval* (Recall@k) on LoCoMo/MuSiQue. **LongMemEval** adds the axis
the long-term-memory field actually reports: **end-to-end answer
accuracy**. [LongMemEval](https://github.com/xiaowu0162/LongMemEval)-S pairs ~500 questions
with long (~115k-token) multi-session histories where evidence hides among distractor
sessions; question types map onto what the memory layer does — `knowledge-update` (bi-temporal
supersession), `temporal-reasoning` (`valid_time`), `single-session-preference`,
`multi-session`.

Harness (`eval/longmemeval.py` + `eval/longmemeval_convert.py`): one question → one tenant
(distractors bounded); ingest → retrieve → answer from memory → an **LLM judge** grades the
answer against gold → accuracy, overall and per question-type. Abstention questions
(unanswerable by construction, `_abs` ids) are judged for a correct *decline*. Answerer and
judge are injectable `Generator`s, so CI runs **keyless** on `FakeGenerator` (smoke slice);
a real run uses the configured provider. Composable with `--rerank` / `--mode multihop`.
Reports QA accuracy only (LongMemEval scores answers, not evidence) — a caveat: the absolute
number partly reflects the answerer/judge model, so report the model + keep retrieval recall
(LoCoMo/MuSiQue) as the companion metric that isolates the memory layer's contribution.

**Status:** harness built + CI-gated keyless; first scored run landed (bring-your-own dataset).
Run: `make longmemeval LME_DATASET=lme.json MODE=lite RERANK=--rerank` after `longmemeval_convert`.

**First scored run — substrate-only (rev 88).** Stratified-90 slice (15 per question-type),
`--mode lite --k 10`, real `openai` embeddings + `anthropic` answerer/judge, **entity graph OFF**
(the fusion substrate: BM25 + vector, no extraction):

| question-type | accuracy | n |
|---|---|---|
| **overall** | **0.411** | 90 |
| single-session-assistant | 0.800 | 15 |
| knowledge-update | 0.533 | 15 |
| temporal-reasoning | 0.533 | 15 |
| single-session-user | 0.467 | 15 |
| multi-session | 0.067 | 15 |
| single-session-preference | 0.067 | 15 |

This is the honest **retrieval-substrate** number — what fusion retrieval alone answers, no graph.
`multi-session` (cross-session fact-linking) and `single-session-preference` are the weak axes, and
`multi-session` is exactly where a *real* entity graph should earn its keep.

**Product run — graph ON + real reranker (LME-1b, rev 89).** Same slice/model, but the full product
configuration: `EXTRACTION_PROVIDER=spacy` (real typed NER → the entity graph), `RERANKER_PROVIDER=local`
(cross-encoder rerank, real this time), `--k 10 --rerank --extract`:

| question-type | substrate (graph OFF) | **product (graph ON + rerank)** | Δ |
|---|---|---|---|
| **overall** | 0.411 | **0.522** | **+0.111** |
| multi-session | 0.067 | **0.267** | **+0.200** |
| single-session-user | 0.467 | 0.600 | +0.133 |
| temporal-reasoning | 0.533 | 0.667 | +0.133 |
| knowledge-update | 0.533 | 0.600 | +0.067 |
| single-session-assistant | 0.800 | 0.867 | +0.067 |
| single-session-preference | 0.067 | 0.133 | +0.067 |

**Every category improved; none regressed.** Overall +0.111 (27% relative), and `multi-session` —
cross-session fact-linking, the graph's whole reason for being — nearly 4×'d (0.067 → 0.267). This is
the product-vs-substrate result: the graph + supersession + reranker earn their keep on a standard
long-term-memory benchmark. (Contrast the earlier confounded run with the default `fake` extractor,
which built a junk `Concept`-per-capitalized-span graph and *lowered* accuracy to 0.367 — why LME-1b
required a real extractor.)

**Attribution — graph vs reranker (LME-1c, rev 90).** The product run flips two switches vs substrate
(graph ON *and* a real reranker — the substrate run's `--rerank` was a no-op `fake`). One isolation run —
graph **OFF** + **real** reranker (`RERANKER_PROVIDER=local`, no `--extract`, fresh DB so no residual
graph) — splits the +0.111:

| configuration | overall | attribution |
|---|---|---|
| substrate — graph OFF, no reranker | 0.411 | — |
| **+ reranker only** — graph OFF, real reranker | **0.433** | reranker: **+0.022** |
| **+ reranker + graph** — the product | **0.522** | graph: **+0.089** |

> **Update (rev 108):** this attribution did not reproduce on the held-out sets under the current
> pipeline; the graph arm no longer changes retrieved evidence. See "Graph-arm ablation (rev 108)"
> below.

**The entity graph is the dominant lever: ~80% of the +0.111 gain (+0.089) is the graph; ~20% (+0.022)
is the reranker.** The graph + supersession does the heavy lifting, not
an off-the-shelf cross-encoder. (Per-type numbers at n=15 are noisy — the non-deterministic answerer/judge
moves a category by ±1–2 questions = ±0.07–0.13 — so read the *overall* three-row split as the robust
result, not per-type deltas; e.g. reranker-only `multi-session` reads 0.400 vs product 0.267, a small-n
artifact, not a real inversion.)

A remaining caveat: the absolute number partly reflects the answerer/judge model, so it's reported with the
model and paired with retrieval recall (LoCoMo/MuSiQue) as the metric that isolates the memory layer.

**Extractor rung — haiku LLM extraction vs spaCy (LME-1d, rev 91).** Same slice/model/reranker as the
product run, but the entity graph is built by the **LLM extractor** (`EXTRACTION_PROVIDER=haiku`,
`background_model=claude-haiku-4-5`) instead of spaCy's typed NER — the question of whether LLM extraction
beats a fast local NER on end-to-end accuracy. Graph ON + real reranker, `--k 10 --rerank --extract`, fresh
DB (`hx1d_haiku`), `EXTRACTION_CONCURRENCY=16`:

| question-type | spaCy (LME-1b/1c) | **haiku (LME-1d)** | Δ |
|---|---|---|---|
| **overall** | 0.522 | **0.589** | **+0.067** |
| single-session-assistant | 0.867 | **1.000** | +0.133 |
| single-session-preference | 0.133 | **0.267** | +0.134 |
| temporal-reasoning | 0.667 | 0.733 | +0.066 |
| knowledge-update | 0.600 | 0.667 | +0.067 |
| multi-session | 0.267 | 0.333 | +0.066 |
| single-session-user | 0.600 | 0.533 | −0.067 |

**Haiku extraction beats spaCy by +0.067 overall (0.522 → 0.589, +13% relative)** — six of seven categories
up, only `single-session-user` down one question (−0.067, within the ±1–2-question n=15 noise band). The
biggest lifts are `single-session-preference` (doubled, 0.133 → 0.267) and `single-session-assistant`
(0.867 → 1.000): richer LLM-extracted entities/relations link preference and assistant facts the flat spaCy
spans miss. So the graph's contribution (LME-1c: +0.089 of the product gain) grows further with a better
extractor — but at a real cost (~$45 / 1h wall vs spaCy's keyless seconds), so spaCy stays the default and
haiku is the accuracy-max option. The run also exercised the #231 fail-soft path (rode through transient
Anthropic 5xx to 90/90 with no crash). Same answerer/judge-model caveat as above.

**Re-measure (rev 97, 2026-10-03).** The product configuration (spaCy graph + local reranker,
`--k 10 --rerank --extract`, OpenAI embeddings, Haiku answerer/judge) was re-run on the same
stratified-90 slice. It now scores **0.633**:

| question-type | product, Aug (LME-1b) | **product, 2026-10-03** | Δ |
|---|---|---|---|
| **overall** | 0.522 | **0.633** | **+0.111** |
| multi-session | 0.267 | **0.533** | +0.266 |
| single-session-user | 0.600 | 0.733 | +0.133 |
| single-session-assistant | 0.867 | 1.000 | +0.133 |
| single-session-preference | 0.133 | 0.267 | +0.134 |
| knowledge-update | 0.600 | 0.667 | +0.067 |
| temporal-reasoning | 0.667 | 0.600 | −0.067 |

The gain is **not attributed**: several retrieval changes landed after LME-1b. The most likely large one
is the vector-search fix (#236: `n_probe` was never passed, so trained IVF searched one cell, about 30%
recall loss); others are the entity-resolution fix (#243) and Haiku answerer/judge drift. Treat 0.633 as
the current number and the LME-1b–1d figures as historical (the haiku-extractor rung was not re-run).

**GX-2 memory-level supersession — knowledge-update ordering (rev 98, 2026-10-04).** The
supersession pass (§12) was measured on the RQ-3 knowledge-update set
(`bench_runs/ku_test.json`, 52 questions, 44 with ordering defined). The run used the product retrieval
configuration (spaCy graph + reranker) and one ingest per question, with Dream State supersession only
(distillation off). It was `--retrieval-only`, so no answer or judge calls. Cost was about $2.50 in
Haiku, with an average of 9.4 links per question.

| metric | `replace` | `replace+supersession` | paired |
|---|---|---|---|
| newest-above-stale | 0.614 | **0.659** | +2 / −0 of 44, p = 0.50 |
| newest-in-top-k | 0.955 | 0.955 | — |
| evidence recall@k | 0.978 | 0.978 | — |

**Positive in direction, small, and not significant. It costs nothing elsewhere:** recall is unchanged
and no question got worse. Unlike the global `event_time` prior (RQ-3), it cannot collapse temporal
reasoning, because it only reorders linked pairs. The 15 questions still failing were diagnosed pair by
pair. The bottleneck is **detection, not ranking**: of 16 stale/new evidence pairs, only 1 was linked.
- **9 share no entity.** spaCy's named entities miss what the fact is about ("27 birds" → "32
  birds", workout days), so the shared-entity gate never offers the pair.
- **2 fall below** the 0.5 cosine threshold (0.39 and 0.46).
- **4 were candidates but not linked.** The LLM said NONE, or the pair was outside the top 3.

Next lever, if pursued: gate candidates on embedding similarity alone (top-N nearest older memories,
dropping the shared-entity requirement), measured the same way. It costs more LLM calls. The default stays
**off**; an accuracy run waits with the GX-1 benchmark. Results: `core/bench_runs/gx2/` (gitignored).

**GX-2 candidate gate on Haiku 5.5: entity vs similarity (rev 99, 2026-10-09).** Rev 98 found that
detection was the limit, so `SUPERSESSION_GATE=similarity` was added. It offers the nearest older
memories by embedding alone, with no shared entity required. A no-LLM simulation on the stored
embeddings put **37/45** labelled stale/new pairs in front of the LLM at cosine ≥ 0.5, top 5, against
**18/45** for the entity gate.

Both gates were then run on Haiku 5.5, now the background model:
- the same 52 knowledge-update questions as rev 98;
- one fresh database per gate, so each run has its own ingest and Dream pass;
- distillation off, `--retrieval-only`;
- about $1 for both runs.

| gate (Haiku 5.5) | links made | newest-above-stale, `replace` → `+supersession` | paired |
|---|---|---|---|
| entity (0.5, top 3) | 40 | 0.614 → 0.636 | +1 / −0 of 44, p = 1.00 |
| similarity (0.5, top 5) | 73 | 0.614 → **0.659** | +2 / −0 of 44, p = 0.50 |

Evidence recall (0.978) and newest-in-top-k (0.955) were unchanged in both runs, and neither gate
made any question worse. The baseline (0.614) matches rev 98's: `replace` makes no LLM calls, so
changing the model doesn't move it. The 0.636 for the entity gate is below rev 98's 0.659 on
Haiku 4.5, but the bigger difference is in links made: **40 links on Haiku 5.5 against 490 on
Haiku 4.5** with the same gate.

**Why the wider gate barely helped: a verdict-format bug, not a judgement failure.** In the
similarity run, every stale evidence statement in the 15 still-failing questions was *unlinked*.
Replaying those 15 pairs directly showed what happened:
- The prompt asks for a bare list of numbers, with thinking off and a 32-token cap. Haiku 5.5
  often answers in prose instead ("The new statement says 30 videos; the older one says 20. That
  is an update…") and runs out of tokens before giving the number, so `_parse` finds nothing
  usable.
- In 6 of the 15 pairs, Haiku 5.5 named the update in that prose and the link was still lost.
- The parser is also unsafe: it accepts any digit in the reply, so prose like "statement 1
  says…" could create a link the model never asked for.

Fixing the format alone ("output only the numbers or NONE") parses cleanly but drops 5.5 to 6/15:
it then answers NONE on pairs it called updates when it could explain, so with thinking off the
prose was doing the reasoning. **Explain-then-answer** works. The prompt asks for one or two
sentences on whether the new statement changes the fact, then a final `ANSWER: <numbers|NONE>`
line; the cap is 256 tokens and only that line is parsed. This marks **13/15** pairs superseded on
Haiku 5.5 (12/15 on Haiku 4.5).

All 15 probe pairs are true updates, so the probe measures recall only; how often the new format
links things that aren't updates is not yet measured. Proposed next step, cheap on Haiku 5.5:
1. adopt explain-then-answer with strict `ANSWER:`-line parsing (it fixes the false-link parse
   risk regardless of gate);
2. re-run both gates on this set;
3. sample the links for false positives before considering a default.

The default stays **off**. Results: `core/bench_runs/gx2b/` (gitignored).

**GX-2 gates re-run with explain-then-answer verdicts (rev 100, 2026-10-30).** Both gates were run
again after #272. Everything matched rev 99 (same 52 questions, Haiku 5.5, one fresh database per
gate, distillation off, `--retrieval-only`) except the verdict prompt, which now asks for a short
explanation and then a strictly parsed `ANSWER:` line, capped at 256 tokens.

| gate (Haiku 5.5) | links made (rev 99) | newest-above-stale, `replace` → `+supersession` | paired |
|---|---|---|---|
| entity (0.5, top 3) | 75 (40) | 0.614 → **0.773** | +7 / −0 of 44, p = 0.016 |
| similarity (0.5, top 5) | 156 (73) | 0.614 → **0.864** | +11 / −0 of 44, p = 0.001 |

Neither gate made any question worse. Evidence recall held: 0.967 → 0.978 with the entity gate,
0.967 → 0.967 with the similarity gate. These are the first GX-2 results that are significant on
this set. The format fix, not the gate, gave most of the gain.

**False positives (hand-judged, 15 random links per gate; a small sample).** *Corrected in rev
101:* these labels were made from 220-character previews of each statement. Re-judged on the full
text, the entity gate's sample is **12 of 14** true updates (one is ambiguous) and the similarity
gate's is **6 of 15**. The counts quoted below are the original, too-low ones.

*Entity gate: about 9 of 15 were true updates.* The true ones gave a new value for the same
fact:
- Instagram followers rising to 600;
- 3 → 4 Korean restaurants tried;
- a Ticket to Ride high score of 124 → 132;
- 3 → 4 weeks of a tidying routine;
- wake-up time moving from 7:30 to 6:15.

The false ones share a topic but not a fact. Examples: a BBQ sauce statement linked to a new
grill, and an old trip itinerary linked to a new trip.

*Similarity gate: about 4 of 15 were true updates.* Examples of true ones: favourite BBQ sauce
changed; 4 → 5 painting projects. Most of its links join statements that are alike in form but
unrelated in fact:
- "I think I've got everything" → "I think I'm good to go now";
- "continue" → "No response is needed";
- one book recommendation request → another;
- a ski-trip question → a sightseeing plan in the same state.

So the similarity gate wins on ordering because it links more, and it does so at low precision.
A false link only reorders: nothing is hidden, and a "superseded" mark is added. The cost of that
reordering does not show on a knowledge-update-only set. On the other question types it could:
- push a still-valid statement below an unrelated "successor";
- label a current statement stale in the context the answerer reads.

**Decision.** The default stays **off**. If it is turned on, the entity gate is the candidate:
roughly 0.6 precision against roughly 0.3, and most of the gain.

Before either becomes a default, two steps:
1. Tighten the verdict to require a *changed value of the same attribute*, since most false
   positives are same-topic, different-fact.
2. Run the paired accuracy measurement on the full LongMemEval mix, not just knowledge-update, to
   price false links on the other question types. It goes with the deferred GX-1 run.

The `unparsed` count is emitted as a metric but was not captured by the harness. Results:
`core/bench_runs/gx2c/` (gitignored).

**GX-2 same-fact verdict and a larger cap (rev 101, 2026-10-30).** Rev 100's false links share a
topic but not a fact, so the verdict prompt was tightened. Rev 100's 30 sampled links were
re-judged on full text and used as a labelled probe: 18 true updates, 11 false, 1 ambiguous and
unscored.

Each link was replayed with its gate's real candidate list (up to 3 older statements for the
entity gate, 5 for similarity), on Haiku 5.5 with thinking off, 2 runs each. This adds two
findings to rev 100:
- **The 256-token cap still truncates.** The explanation runs per older statement, so with 4–5
  candidates the reply often ran out of tokens before its `ANSWER:` line: 5 of 58 replies were
  unparsed. At 640 tokens, none were.
- **A literal "same attribute, changed value" rule overshoots.** Its first draft required the new
  value to be stated. That rejected most of this benchmark's updates, which are implied ("I just
  added a new coin" against "37 coins"; "I finished it" against a reading plan), and cut recall to
  0.78.

The adopted prompt keeps rev 99's explain-then-answer shape and adds three rules:
- the new value may be stated or clearly implied;
- sharing a topic is not enough, it must be the same fact about the same thing;
- a different item, occasion or choice, and requests, questions or small talk that state no fact,
  are not superseded.

| verdict (in context, 2 runs × 28 scored links) | precision | recall | links per call | unparsed |
|---|---|---|---|---|
| rev 99 prompt, 256 cap (shipped in #272) | 0.79 | 0.79 | 1.31 | 5 / 58 |
| rev 99 prompt, 640 cap | 0.76 | 0.91 | 1.47 | 0 / 58 |
| **same-fact prompt, 640 cap (adopted)** | **0.88** | **0.82** | 1.02 | 0 / 58 |

Caveats:
- The sample is small and in-sample: the prompt was written after reading these false links. Its
  wording uses generic examples, not the probe's own.
- Every probe pair was linked in rev 100, so recall here means keeping links the old prompt made.
  It does not measure finding new ones.

Cost: a reply uses only the tokens it needs, so the larger cap costs nothing extra on short
replies.

**Out-of-sample check: no measurable change.** Both gates were re-run on the KU set, set up as in
rev 100 with fresh databases.

| gate (Haiku 5.5) | links (rev 100) | newest-above-stale, `replace` → `+supersession` | sampled links that were real updates (rev 100, full text) |
|---|---|---|---|
| entity | 71 (75) | 0.614 → 0.773, +7 / −0 | 12 / 15 (12 / 14) |
| similarity | 155 (156) | 0.614 → 0.864, +11 / −0 | 4 / 13, 2 ambiguous (6 / 15) |

The ordering numbers are identical, recall is 0.978 in both, and the link counts barely moved. The
new sample was drawn with a different seed and judged on full text.

The similarity gate's false links are still mostly same-topic, different-fact pairs. Examples:
two drafts of the same story; a misplaced screwdriver against a request for one; a beginner trail
against a harder one.

So the replay's precision gain did not carry over: it was in-sample, and on the real pass the
prompt change is neutral. The 640-token cap stays for the truncation it removes.

Prompt wording looks exhausted as a lever for the similarity gate. The next options are
structural:
- a higher similarity floor;
- fewer candidates;
- requiring the entity gate or a shared value-bearing span.

The default stays **off**, and the entity gate (about 0.8 precision on two samples) remains the
candidate if it is ever turned on. Results: `core/bench_runs/gx2d/` (gitignored).

**GX-2 anchored gate (rev 102, 2026-10-31).** Rev 101 showed that prompt wording does not fix the
similarity gate's false links, so the next lever is structural: change which candidates reach the
LLM.

Every link from the rev 100 and rev 101 similarity runs (156 and 155) was classified:
- **gold:** a stale knowledge-update evidence statement linked to the newest one; 29 and 31 links.
  These are what the ordering metric scores.
- **non-gold:** the rest, mostly false but not all.
- **hand-labelled:** the 28 non-ambiguous links sampled in rev 100–101, 10 true and 18 false,
  judged on full text.

A candidate filter only removes candidates, so applying it to existing links estimates what it
keeps. It ignores two effects: a removed candidate can free a slot for a lower-ranked one, and the
LLM may answer differently with a shorter list.

| filter on similarity links (both runs) | gold kept | non-gold kept | hand-true kept | hand-false kept |
|---|---|---|---|---|
| none (similarity gate) | 60 / 60 | 251 / 251 | 10 / 10 | 18 / 18 |
| cosine ≥ 0.6 | 41 | 122 | 6 | 8 |
| cosine ≥ 0.7 | 20 | 33 | 1 | 2 |
| shares an entity | 33 | 99 | 7 | 4 |
| both contain a number | 37 | 85 | 6 | 5 |
| **shares an entity, or both contain a number** | **50** | **125** | **8** | **6** |

Raising the cosine floor cuts gold and false links at about the same rate: the false links are as
alike as the true ones, which is the whole problem. A shared anchor separates them better:
- an update restates its subject, giving a shared entity;
- or it restates its value: counts, scores, times, levels.

"Shares an entity, or both contain a number" keeps 83% of gold links and half of the rest. On the
hand labels it keeps 8 of 10 true links and 6 of 18 false ones, so sampled precision goes from
about 0.36 to about 0.57.

**`SUPERSESSION_GATE=anchored`** implements this: the similarity gate's candidates, keeping only
those that share an entity with the new memory or where both statements contain a digit. The filter
runs before the top-N cap, so a dropped candidate frees its slot.

Two other filters were tried and rejected:
- **Restrict to user turns** (keep a link only when both statements are user turns). It kept every
  gold link, but that follows from LongMemEval marking evidence on user turns, and the product's
  memories have no speaker field to filter on.
- **A cosine floor alone**, which costs gold links at the same rate as false ones (table above).

**Out-of-sample KU run.** The setup matched rev 101: Haiku 5.5, a fresh database, top 5,
cosine ≥ 0.5, `--retrieval-only`.

| gate (Haiku 5.5) | links | gold links | newest-above-stale | paired | sampled links that were real updates |
|---|---|---|---|---|---|
| entity (rev 101) | 71 | — | 0.773 | +7 / −0, p = 0.016 | 12 / 15 |
| similarity (rev 101) | 155 | 31 | 0.864 | +11 / −0, p = 0.001 | 4 / 13 |
| **anchored** | **99** | **26** | **0.818** | **+9 / −0, p = 0.004** | **12 / 15** |

Recall was 0.978 and no question got worse. Compared with the similarity gate, the anchored gate:
- makes 36% fewer links;
- keeps 26 of 31 gold links, close to the offline estimate of 83%;
- reaches the entity gate's sampled precision (12 of 15, judged on full text).

On ordering it lands between the two older gates. The true links sampled include egg stock (30 →
20 dozen), a 5K personal best, signed baseballs (15 → 20), and therapy frequency. The false ones:
an assistant's laptop recommendation against a later storage question, two different trip
itineraries, and two Instagram post drafts.

It costs 2 ordering wins against the similarity gate and has about twice its precision. It gains
2 against the entity gate at the same precision. **The anchored gate is the best balance of the
three and the candidate if supersession is turned on.**

The default stays **off**. Turning it on waits on the full-mix paired accuracy run with GX-1,
which prices any false link on the other question types. Results: `core/bench_runs/gx2e/`
(gitignored).

**GX-1 + GX-2 full-mix paired accuracy (rev 103, 2026-10-31).** This is the run that rev 102
and the GX-1 entry deferred. Setup:
- the 90 stratified LongMemEval-S questions (`lme.json`, 15 per type);
- Haiku 5.5 as the background model, answerer and judge, thinking off;
- spaCy extraction, the local reranker, one fresh database;
- one Dream pass per question with distillation on (default threshold 5) and anchored
  supersession (cosine ≥ 0.5, top 5).

Four variants share that one ingest and Dream pass. Dream wrote 5,522 entity summaries (about 61
per question) and 62 supersession links. The run took about 1 h 12 min at concurrency 8 and cost
an estimated $4: about 63 distill calls and 48 verdict calls per question, about 330k input tokens.

| variant | accuracy | paired vs `replace` | KU | MS | SSA | SSP | SSU | TR |
|---|---|---|---|---|---|---|---|---|
| `replace` (Haiku 5.5 baseline) | 0.644 | — | 0.800 | 0.467 | 0.867 | 0.200 | 0.867 | 0.667 |
| `replace+entities` | **0.700** | +7 / −2, p = 0.18 | 0.867 | 0.600 | 0.867 | 0.267 | 0.867 | 0.733 |
| `replace+supersession` | 0.656 | +2 / −1, p = 1.00 | **0.933** | 0.400 | 0.867 | 0.200 | 0.867 | 0.667 |
| `replace+entities+supersession` | 0.656 | +4 / −3, p = 1.00 | 0.933 | 0.400 | 0.867 | 0.200 | 0.867 | 0.667 |

No answer failed. The baseline (0.644) is the new Haiku 5.5 reference. The rev 97 run's 0.633 used
Haiku 4.5 as answerer and judge, with no Dream pass.

- **Entity summaries (GX-1)** gain in four types: multi-session +2; knowledge-update,
  temporal-reasoning and preference +1 each. They lose nothing on the single-session types, so
  the decision rule's safety condition holds. But +7/−2 is not significant (p = 0.18), so the
  rule is not met.
- **Supersession (GX-2)** lifts knowledge-update from 0.800 to 0.933 (+2) and costs one
  multi-session question.

**The losses are answerer noise, not false links.** In every lost question inspected, the
variants retrieved the same facts and the answer differed in arithmetic or reading. The
multi-session loss, for example, saw the same three purchases ($800, $1,200, $500) in all four
variants: two summed them correctly and two did not. Combining both features scores below entity
summaries alone. Its 4 gains and 3 losses fall on different questions from either feature alone,
which is the same noise, not an interaction.

So a single run's variant-to-variant scatter is about ±3–4 questions, the same size as the
effects being measured.

**Decision.** Both defaults stay **off** for now. The next step measures that noise floor. A new
harness flag, `--answer-only`, reuses this run's ingest and Dream pass and repeats only
retrieve, answer and judge. Several repeats per variant then give a paired comparison with a
known noise level, for a few cents each instead of re-ingesting.

The preference type (0.20–0.27) is still the weakest. GX-1's note stands: about half its misses
are the answerer declining with the memory in context, an answer-prompt issue. Results:
`core/bench_runs/gx1/` (gitignored), database `bench_gx1`.

**Benchmark assessment: the answer step was the bottleneck (rev 104, 2026-11-11).** Rev 103's
0.644 was re-examined on the same ingest, with `--answer-only`-style passes that cost cents.
Evidence labels were rebuilt from the raw dataset, since `lme.json` had been converted without
them.

*Where the misses came from.* 25 of the 32 baseline misses were the answerer declining. The
harness reused the hallucination benchmark's answer prompt: use only the context, otherwise say
"I don't know", add nothing. That prompt:
- refused date arithmetic with both dates in context;
- refused every preference question, which asks for a suggestion.

With all the evidence in context, the answerer still got only 53 of 73 questions right.

*Experiments.* Each row is one pass over `bench_gx1` with the `replace` variant, Haiku 5.5 as
answerer and judge:

| setup | overall | KU | MS | SSA | SSP | SSU | TR |
|---|---|---|---|---|---|---|---|
| rev 103 harness (repeat) | 0.644 | 0.87 | 0.40 | 0.87 | 0.20 | 0.87 | 0.67 |
| + official per-type judge rules | 0.700 | 1.00 | 0.53 | 0.87 | 0.20 | 0.87 | 0.73 |
| + LongMemEval answer prompt | 0.778 | 0.93 | 0.33 | 0.93 | 0.80 | 0.93 | 0.73 |
| + top 20, 8,000-token context | 0.844 | 1.00 | 0.53 | 0.93 | 0.80 | 0.93 | 0.87 |
| + thinking on | 0.867 | 1.00 | 0.47 | 0.93 | 1.00 | 0.93 | 0.87 |
| top 50, 20,000 tokens (no thinking) | 0.833 | 1.00 | 0.53 | 0.87 | 0.87 | 0.93 | 0.80 |

Reading the rows:
- **Judge.** The official grader has per-type rules: off-by-one days are fine for
  temporal-reasoning; an updated answer may mention the old value; preference answers are
  graded against a rubric. Our generic judge matched a recommendation against rubric text.
  This step, about 0.06, is fairer measurement, not a better system.
- **Answer prompt.** It asks the answerer to list the relevant excerpts, reason step by step,
  use the newest statement, personalize suggestions, and decline only when nothing relevant is
  in context. With all the evidence in context it gets 67 of 73 right.
- **Context.** The product's 1,500-token default fits about 8.3 of 10 retrieved turns. All the
  evidence is in context for 73 of 90 questions at top 10 and 80 of 90 at top 20. Top 50 adds
  nothing.
- **Thinking on** is worth 2 questions, within run-to-run scatter, so it is not adopted.

*What remains is retrieval for multi-session questions.* They need about 3 evidence sessions
each ("how many", "total spent"). All of them are retrieved for 6 of 15 questions at top 10 and
10 of 15 at top 20, and accuracy stays near 0.5 under every setup.

Of the 12 misses in the best setup:
- 8 are multi-session: 5 lack evidence, 3 are counting or joining errors;
- 2 are temporal date arithmetic;
- 2 are single-session questions where the user's turn was retrieved but the answer sat in the
  adjacent turn.

Other findings:
- **MMR is slow.** It is pure Python and takes about 20 s per query at k = 50.
- **No abstention questions.** The 90-question sample held none, because they sit at the end of
  each type, so the looser prompt's tendency to guess was unmeasured.

*Adopted in the harness.*
- the LongMemEval answer prompt, with a 1,200-token reply;
- the official per-type judge rules, kept in the one-word CORRECT/INCORRECT reply format;
- defaults of `--k 20` and `--max-memory-tokens 8000`, for the harness only (the product default
  of 1,500 is unchanged);
- converter: evidence labels on by default, abstention questions as their own stratum, and
  `--exclude` to draw a held-out sample.

Caveats:
- The prompt was written after reading these 90 questions' failures, so the table is in-sample.
  The held-out validation below addresses this.
- The judge is Haiku 5.5, not the GPT-4o the benchmark specifies.
- Published scores from other systems are mostly self-reported, with stronger answer models and 7k–30k
  tokens of context.

Ranked next levers for the multi-session gap:
1. round and neighbour expansion;
2. fact-augmented keys;
3. enumeration through the graph for counting questions;
4. event-date resolution and time-aware query expansion;
5. a Dream-maintained observation log;
6. a numpy MMR.

*Held-out validation (2026-11-11).* The table above is in-sample, so the adopted harness was
checked on 91 questions it had never seen: a stratified draw with `--exclude lme.json`, 13 of
them abstention questions (7 multi-session, 6 single-session-user), evidence labels on. One
ingest and Dream pass (anchored gate), then four answer passes over it with `--answer-only`:
one with the rev 103 harness (top 10, 1,500 tokens) and three with the rev 104 harness.

`replace` variant, Haiku 5.5 as answerer and judge:

| harness | overall | answerable (78) | abstention (13) | KU | MS | SSA | SSP | SSU | TR |
|---|---|---|---|---|---|---|---|---|---|
| rev 103 | 0.747 | 0.705 | 13 | 0.85 | 0.70 | 1.00 | 0.15 | 1.00 | 0.69 |
| rev 104, pass 1 | 0.879 | 0.872 | 12 | 1.00 | 0.60 | 1.00 | 0.85 | 1.00 | 0.92 |
| rev 104, pass 2 | 0.868 | 0.859 | 12 | 1.00 | 0.70 | 0.92 | 0.77 | 1.00 | 0.85 |
| rev 104, pass 3 | 0.879 | 0.872 | 12 | 1.00 | 0.65 | 1.00 | 0.77 | 1.00 | 0.92 |

Paired against the rev 103 pass, the three rev 104 passes are +15/−3 (p = 0.008), +15/−4
(p = 0.019) and +14/−2 (p = 0.004).

- **The gain holds out of sample.** Overall 0.747 → 0.875 (mean of three), and 0.705 → 0.868 on
  answerable questions. The overall step is smaller than the in-sample one because the old
  prompt, which declines readily, gets all 13 abstention questions for free.
- **The looser prompt does not guess.** It declines 12 of 13 unanswerable questions in every
  pass. The one miss is the same question each time: the answer says the Master's degree is not
  on record, but still gives a total for the other degrees.
- **Multi-session did not move.** Answerable multi-session questions score 7 of 13 with the old
  harness and 6, 8 and 7 of 13 with the new one. This is the gap the answer step cannot close.
- **What the misses are.** Of the 11–12 misses per pass, 6–9 have all the evidence in context
  (counting and totalling errors, and two preference questions), 2–4 lack evidence, and 1 is the
  abstention question. All the evidence is in context for 72 of 79 labelled questions at top 20
  (68 at top 10).

*GX-1 and GX-2 under the fixed harness.* The same three passes scored all four variants:

| variant | pass 1 | pass 2 | pass 3 | mean | paired vs `replace`, pooled |
|---|---|---|---|---|---|
| `replace` | 0.879 | 0.868 | 0.879 | 0.875 | — |
| `replace+entities` | 0.890 | 0.835 | 0.857 | 0.861 | +9/−13 |
| `replace+supersession` | 0.868 | 0.835 | 0.857 | 0.853 | +8/−14 |
| `replace+entities+supersession` | 0.835 | 0.890 | 0.879 | 0.868 | +9/−11 |

- **Noise floor.** The same variant, answered again over identical retrieval, changes verdict on
  2 to 11 of the 91 questions, and its accuracy moves by up to 0.055. A variant differs from
  `replace` on 7 to 10 questions within a pass, which is the same size.
- **Neither feature shows an answer gain.** No variant beats `replace` on the mean, and rev 103's
  +7/−2 for entity summaries does not reproduce. Both defaults stay off.
- **Supersession still fixes ordering, but the answerer no longer needs it.** Newest-above-stale
  goes from 7 to 10 of 13. Knowledge-update accuracy is 13 of 13 in every rev 104 pass with or
  without it: each excerpt carries its date and the prompt says to use the most recent statement.
- **Sample size.** An effect of one or two questions cannot be read at 91 questions. Deciding
  these defaults by accuracy would need several hundred.

Remaining caveats: the judge is still Haiku 5.5, and both samples come from LongMemEval-S.

Scripts and per-question results: `core/bench_runs/assess/` and `core/bench_runs/fresh/`
(gitignored).

**Neighbour expansion (rev 105, 2026-11-12).** The first lever from the list above. Retrieval
ranks single turns, but the answer to a retrieved question is often in the reply that follows
it. `RETRIEVE_NEIGHBOR_TURNS` / `opts.neighbor_turns` (default 0, off) also injects the turns
within that many positions of each hit:
- only turns of the hit's own session, so it needs memories stored with a `session_id` and a
  `turn_index` (the memory now stores `turn_index`; it was only part of the key before);
- only from the token budget the hits left, best hit first and nearest turn first, so a
  neighbour never displaces a retrieved memory;
- placed next to its hit in turn order, and returned after the k hits with source `neighbor`.

*Measured without an LLM* on both 90-question samples, at the harness defaults (top 20, 8,000
tokens). Existing ingests were given their sessions and turn positions by a backfill. The
count is questions with every labelled evidence turn in the injected context:

| sample | off | ±1 turn | ±2 turns | ±1 with no budget limit | context tokens, off → ±1 |
|---|---|---|---|---|---|
| held-out (79 labelled) | 70 | 73 | 73 | 74 | 4,520 → 7,485 |
| original (90 labelled) | 75 | 79 | 80 | 80 | 4,190 → 7,412 |

- **It does what it was built for.** The gains are single-session questions whose answer sat in
  the adjacent turn. About 13 neighbours fit per question, and no question loses evidence.
- **It is not the multi-session lever.** Multi-session goes from 11 to 11 of 14 on the held-out
  sample and from 8 to 9 of 15 on the original. Those questions miss whole sessions, which the
  neighbours of other sessions' hits cannot supply.
- **It reaches few of the remaining misses.** On the held-out sample the three questions that
  gain evidence were already answered correctly in all three rev 104 passes, and none of the
  ten stable misses gains any. On the original sample four of the fourteen misses gain evidence.
- **It costs context.** The injected context grows by about two thirds.
- **Whole sessions would reach further at a price.** Injecting each hit's whole session puts all
  evidence in context for 76 of 79 and 86 of 90 questions, but needs about 18,000 tokens. Not
  built.

*Answer accuracy (rev 114, 2026-12-10).* Three `--answer-only` passes of
`replace,replace+neighbors` (±1 turn) on both ingests, reranker on, Claude Haiku 5.5 as reader
and judge, no answer errors. A question counts as correct when at least two of its three passes
are:

| sample | off | ±1 turn | questions better / worse |
|---|---|---|---|
| original (91) | 0.857 | 0.890 | +5 / −2 |
| held-out (90) | 0.833 | 0.856 | +4 / −2 |
| both | | | +9 / −4 (sign test p = 0.27) |

- **The gain is not significant.** Single passes range from −2 to +7 points, and the same
  variant run twice moves by up to about 4 points.
- **By type** (mean over all passes): multi-session 0.571 → 0.657, single-session-assistant
  0.964 → 1.000, temporal reasoning 0.821 → 0.845, single-session-preference 0.750 → 0.679;
  knowledge-update and single-session-user unchanged.
- **Evidence in context rises** (recall@k 0.939 → 0.979 original, 0.937 → 0.955 held-out),
  for about two thirds more context and no extra model calls.

The default stays off: it leans positive, but not by enough to pay two thirds more context on
every read. It stays as an opt-in for chat memory, where an answer often sits in the turn after
the question. Unlike FK-1 it never measured worse, so it is kept.

Scripts and per-question results: `core/bench_runs/neighbour/` (gitignored).

**Fact-augmented keys (rev 106, 2026-11-12).** The second lever from the list above. A free
diagnostic (`bench_runs/factkeys/pooldiag.py`) located every labelled evidence turn missing from
the top-20, 8,000-token context in the fused candidate pool (150 deep, before MMR):

| sample | questions | in context | pool rank 50–150 | pool rank under 50 | not in pool |
|---|---|---|---|---|---|
| held-out | 78 | 137 | 8 | 3 | 2 |
| original | 90 | 144 | 9 | 11 | 2 |

The missed multi-session turns state the fact in passing, inside a request about something else
("…I made a whole wheat baguette last Saturday" in a question about bread tips), so BM25 and the
embedding both rank the turn by its main topic. The reranker only sees the top 50, but widening
its window to 100 or 150 recovers nothing (held-out: 137 / 135 / 136 evidence turns found): the
cross-encoder does not rate these turns relevant either.

Fact keys put the stated fact into the index. A Dream State pass (`lifecycle/facts.py`) has the
LLM write each memory's facts as short standalone sentences (relative dates resolved from the
message date) and stores `facts` plus one embedding per fact on the memory. Retrieval gains two
arms, BM25 over `facts` and the best cosine among a memory's fact embeddings (an exact scan of
the tenant's memories, skipped above `FACT_VECTOR_SCAN_MAX`; the shared vector index holds only
`embedding`). Both return the parent memory, so the value stays the original turn. The reranker
scores each candidate as its facts followed by its text, because rating a passing-mention turn by
its text alone pushed it back out of the top 20. Off by default.

*Pilot (2026-11-12, $0.3–0.5 of Haiku 5.5, `FACT_KEYS_PREFIX=user:`).* Facts extracted for the
three held-out multi-session questions that miss evidence: 715 user turns → 1,065 facts (about
half the turns state a fact), 95 s at 8 parallel calls. Dates came out resolved ("last Saturday
(2023/05/20)"). Evidence turns in the top-20 context, 15 labelled across the three questions:

| fact keys | turns found | note |
|---|---|---|
| off | 10 | |
| arms only | 12 | the missed turns reach pool rank 14–18, then lose the rerank |
| arms + reranker sees facts | 13 | |

The context shrinks (3,600–6,000 → 1,300–1,700 tokens), since fact matches are short user turns.
Caveats: these three questions were picked because they miss evidence, so the pilot cannot show
regressions elsewhere (a fact hit displacing an assistant reply, for one); answer accuracy is
not measured. A bug found on the way: updating the search view to add `facts` replaced the whole
link definition instead of merging it, dropping `text` from the index; the migration now sends the
full field set (tested).

*Full measurement (2026-11-12).* Facts were extracted for all 91 held-out questions: 21,516 user
turns → 12,431 with facts, 30,793 facts, about 25 s per question at 12 parallel calls. Three
`--answer-only` passes of `replace` against `replace+facts` (Haiku 5.5 answerer and judge, top 20,
8,000 tokens), first with the arms at RRF weight 1.0, then at 0.3:

| fact-arm weight | `replace` (3 passes) | `replace+facts` (3 passes) | evidence recall@k | single-session-assistant |
|---|---|---|---|---|
| 1.0 | 0.879 / 0.879 / 0.879 | 0.846 / 0.857 / 0.835 | 0.941 → 0.934 | 1.00 → 0.85 |
| 0.3 | 0.890 / 0.868 / 0.879 | 0.857 / 0.879 / 0.879 | 0.941 → 0.951 | 1.00 → 1.00 |

Paired per pass: weight 1.0 gives +4/−7, +6/−8, +3/−7; weight 0.3 gives +3/−6, +6/−5, +5/−5; none
is significant. Multi-session accuracy does not move (0.68 → 0.67 at 1.0, 0.70 → 0.68 at 0.3).

- **At weight 1.0 the arms hurt.** Two single-session-assistant questions lost their evidence
  entirely: the fact arms, which only cover user turns, push many user turns above a long
  assistant reply in fused rank, and the reply drops below the rerank window (top 50) before the
  cross-encoder scores it. This is independent of what the cross-encoder reads: text only, facts
  plus text, and the better of both all lose the same two.
- **A free sweep over all 78 labelled questions** (evidence turns in the top-20 context, base 137
  of 150) picked weight 0.3 with the window left at 50: 140 found, multi-session 42 → 45 of 47,
  3 questions better and 1 worse. A window of 100 at weight 1.0 found 139 (5 better, 3 worse);
  weight 0.3 with window 100 found 137. The default is now 0.3.
- **The extra evidence does not become answers.** Multi-session misses are about half missing
  evidence and half counting errors over complete evidence; fact keys fix part of the first half,
  and the passes show nothing moves. The three evidence turns the pilot recovered were not enough
  to change an answer.

Conclusion: fact keys work as an index (dates resolved, passing mentions found, no regression at
0.3) but are not worth their cost as a retrieval lever: about $8–12 of extraction per 91
questions, for +0.01 evidence recall and no measurable accuracy. Defaults stay off. The stored
facts are the natural input to the next lever (enumeration and counting over facts).

*Removed (2026-12-10).* The counting lever below did not pan out either, so the fact-key code
(`lifecycle/facts.py`, the two arms, `opts.fact_keys` and the `FACT_KEYS*` / `RETRIEVE_FACT_KEYS` /
`RRF_FACT_WEIGHT` / `FACT_VECTOR_SCAN_MAX` settings) was deleted. Memories that already carry
`facts` / `fact_embeddings` keep them; nothing reads them.

**Counting reader probe (rev 107, 2026-11-13) — negative.** The lever above, tested as a reader
change before building anything. The 8 multi-session misses inspected were not retrieval
failures: 7 had every evidence turn in the context. The errors were reading errors — one event
counted twice across excerpts, a "past month" window that dropped last month's order, "last
week" read too strictly, and "I don't know" with the evidence present. Probe: answer-only on
cached k=20 / 8000-token contexts, Haiku 5.5, official per-type judge, 3 passes, ~$3 in all.
Prompts: the current one (`base`); a structured one that lists every candidate with its date,
merges mentions of the same item, filters by the window, then counts (`agg`); `agg` plus a
presence check — if a thing the question names never appears, say it was not mentioned, and
answer 0 only when the category is present but nothing matches (`agg2`); and `agg` with the
stored facts appended (`aggf`).

| set (questions) | prompt | answerable | abstention |
|---|---|---|---|
| bench_fresh, development (13 + 7) | base | 21/39 | 19/21 |
| | agg | 28/39 | 9/21 |
| | aggf | 28/39 | 10/21 |
| | agg2 | 26/39 | 21/21 |
| bench_gx1, validation (15 + 0) | base | 23/45 | — |
| | agg2 | 21/45 | — |

- **Without the presence check the structured prompt answers "0" or a partial total** when the
  asked-about thing was never mentioned; abstention fell from 0.90 to 0.43.
- **The development gain did not replicate.** `agg2` led on bench_fresh (47/60 against 40/60
  overall) and trailed on the untouched bench_gx1 (21/45 against 23/45). Three passes over 15–20
  questions are 15–20 samples; the gain was fitted to them.
- **The stored facts add nothing** over the prompt alone (28/39 both ways).

Conclusion: no reader or prompt change is adopted. The remaining multi-session gap is the
answering model's reasoning over complete evidence, which this project does not ship, and a
measurable test needs several hundred multi-session questions. Counting over facts stays unbuilt;
if it is ever built, make it a user-facing retrieval option (deduplicated, dated facts per
entity), not a benchmark patch. Scripts and results: `core/bench_runs/aggregate/`.

**Graph-arm ablation (rev 108, 2026-11-19) — the LME-1c attribution is not reproduced.** LME-1c
(above) credited the entity graph with +0.089 of the +0.111 product gain. Re-measured on the two
held-out sets with the current pipeline and the rev 104 harness, retrieval is identical with the
graph arm off.

Method: answer-free retrieval through the real harness (`--answer-only --retrieval-only`, k=20,
8000-token budget, `replace` scoring). Graph off means the arm's seed step returns nothing, so no
graph row joins the fused pool; the harness's paired-variant mechanism runs both settings on the
same stored state. `RRF_GRAPH_WEIGHT=0` is not an off switch: the arm still runs and its rows
still enter the pool at weight zero. No LLM calls.

| set | questions with evidence | evidence recall@20, graph on | graph off | questions that differ |
|---|---|---|---|---|
| bench_fresh | 79 | 0.941 | 0.941 | 0 |
| bench_gx1 | 90 | 0.938 | 0.938 | 0 |

The knowledge-update ordering metric (newest above stale) is identical too. On a six-question
spot check the graph arm changed 0–1 of the 20 hits per question; evidence recall did not
change on any question of either set. At the default weight of 0.1 it only reorders the tail.

- **What this shows.** On held-out LongMemEval, the graph arm no longer changes which evidence
  reaches the answerer. The paid answer passes were not run: the context differs by at most one
  non-evidence turn, so any accuracy difference would be answerer noise.
- **Why it may have differed in August (hypothesis, not tested).** LME-1b/1c ran before the
  `n_probe` fix (rev 92, every trained tenant was under-probing the vector arm by about 30% recall),
  at k=10, with the old answer prompt and judge. A graph arm can rescue evidence a weak vector arm
  misses and add nothing once the vector arm is fixed. The August "graph OFF" run also skipped
  extraction entirely, so it removed more than the arm.
- **What it does not show.** Open-corpus and multi-hop sets (MuSiQue, LoCoMo), where traversal
  could matter; the Haiku-extracted graph; Dream-time supersession and entity summaries, which sit
  on top of extraction; and answer accuracy with no extraction at all under the current harness.
  Single LongMemEval tenants hold about 500 turns, the setting where a graph adds least.

Conclusion: treat "the entity graph is the dominant lever" as a historical, unreproduced
statement, not a current result. The graph stays in the product for entity resolution, supersession
and the entity API; its value as a retrieval arm is unproven until a multi-hop set shows it.
Scripts and results: `core/bench_runs/graphoff/`.

**Graph-arm ablation on MuSiQue (rev 109, 2026-11-19) — a small, non-significant gain without the
reranker; none with it.** The multi-hop check rev 108 left open, in the given-context setting.

Method: 200 MuSiQue 2-hop questions, each in its own tenant (about 20 paragraphs per tenant),
ingested once with the spaCy extractor (39,765 entities in all). Each question is retrieved four
ways from the same stored state: reranker off/on × graph arm on/off (graph off = `_seed_keys`
returns nothing, as in rev 108). Lite mode, k=10, 1,500-token budget, the benchmark defaults. No
LLM calls.

| | recall fraction, graph on | graph off | all hops present, on | off | questions that differ (all-hops) | top-10 differs |
|---|---|---|---|---|---|---|
| no reranker | 0.730 | 0.710 | 100/200 | 92/200 | +17 / −9 (sign test p=0.17) | 152/200 |
| cross-encoder rerank | 0.892 | 0.892 | 158/200 | 158/200 | +0 / −0 | 0/200 |

On the graded recall fraction the no-reranker difference is +19 / −11 questions (p=0.20). The
graph arm contributed 316 hits across 150 questions, so it does reorder the top 10; net recall
moves about +0.02. With the reranker the top 10 is identical on every question, because the
reranker re-scores the whole pool and the graph arm adds nothing the reranker keeps.

- **What this shows.** With the default pipeline (reranker on), the graph arm does not change what
  MuSiQue retrieves, matching rev 108 on LongMemEval. Without the reranker it may help a little;
  this run cannot distinguish +0.02 from zero.
- **What it does not show.** A tenant here holds about 20 paragraphs and k=10, so the pool already
  contains the whole tenant: the arm can only reorder, never surface a missing paragraph. A recall
  gain from traversal needs an open corpus. The pooled graph-on ingest of about 3,000 documents
  took roughly 12 hours (O(n²) entity resolution, BX-3), so it was not run. Also untested: the
  Haiku-extracted graph, LoCoMo, and 3–4-hop questions (this subset is all 2-hop).

Conclusion: rev 108's "unproven until a multi-hop set shows it" stands. A given-context multi-hop
set shows no gain with the reranker on and a non-significant gain without it. The graph's value as
a retrieval arm now depends on an open-corpus test. Scripts and results:
`core/bench_runs/graphoff/musique.*`.

**Graph arm on an open multi-hop corpus (rev 110, 2026-12-06) — the graph finds what BM25 and
vector miss, and with the reranker that shows in answers; opt-in.** The open-corpus test rev 109
called for. 2WikiMultiHopQA (HippoRAG 2 release; `eval/twowiki_convert.py`): every question
retrieves against one shared tenant. Hops go through a bridge entity, the case the graph arm is for.
Lite mode, k=10, 1,500-token budget, spaCy-extracted graph, graph off = `_seed_keys` returns nothing
(as in rev 108).

- **Pilot (questions 0–199, their 1,466 context passages).** The graph raised pool recall (100
  candidates) 0.821 → 0.904 (+44 / −0 questions), and 45 gold passages entered the pool only
  through it. It did not change the top 10: at the shipped weight 0.1 those passages sit at pool
  rank ~76–104, below the reranker's `rerank_top_n` = 50 window. At weight 1.0, 33 of 45 move inside
  it (median rank 13). Weight 1.0 was chosen here, so the pilot is not the evidence.
- **Held out (questions 200–999 over the full 6,119-passage corpus), graph off vs weight 1.0:**

| | graph off | weight 1.0 | questions better / worse |
|---|---|---|---|
| pool recall | 0.848 | 0.905 | +123 / −0 |
| top-10 recall, reranker | 0.764 | 0.785 | +52 / −14 (p<0.001) |
| top-5 recall, reranker | 0.733 | 0.742 | +28 / −12 (p=0.017) |
| top-10 recall, no reranker | 0.708 | 0.706 | +56 / −59 |
| answer accuracy, reranker (3 passes, Haiku 5.5 answer + judge) | 0.418 | 0.440 | +39 / −20 by 3-pass score (p=0.018) |

  Each answer pass alone was significant (p 0.011–0.029); 16–24 of 800 answers flipped between
  passes of the same setting. Compositional questions gained most (accuracy ~0.32 → ~0.37). Without
  the reranker the graph's ~45 extra pool rows displace good hits, so the gain needs both.
- **Regression check, weight 1.0 vs 0.1, reranker on.** MuSiQue (rev 109 ingest): identical on all
  200 questions (a tenant fits inside the rerank window). LongMemEval held-out sets (rev 104):
  evidence recall 0.941 → 0.920 and 0.938 → 0.921, 6 questions lost evidence and none gained;
  knowledge-update newest-in-top-k 1.00 → 0.92 / 0.93. In a conversation tenant the graph's rows
  fill the window and push one evidence turn out.

Decision: `RRF_GRAPH_WEIGHT_RERANK` (unset = `RRF_GRAPH_WEIGHT`) sets the graph weight for
reranked reads; the default stays 0.1. Set it to 1.0 for large document corpora queried by
multi-hop questions; leave it unset for conversation memory. This is the first measurement since
rev 108 where the graph arm improves results, and it supersedes rev 109's "unproven". Not measured:
other open-corpus sets, the Haiku-extracted graph, a wider rerank window at weight 0.1. Scripts
and results: `core/bench_runs/twowiki/`, `core/bench_runs/graphw/`.

**Rarity scoring for the graph arm (GW-2, rev 111, 2026-12-08) — rank by rare bridge entities,
not hubs; opt-in.** Rev 110 left graph-only gold below the rerank window at weight 0.1. Reading the
graph query showed two causes. (1) `LIMIT @max_neighbors` and `LIMIT @max_memories_per_entity` sit
at the top level of nested FOR loops, so in AQL they cap the whole traversal: the arm scored only its
first ≤ 50 (memory, path) rows in BFS order, mostly the first seed's direct neighbours. (2) The score
(hop distance × the bridge's belief / centrality / edge weight) is highest for the most-mentioned
entities, so hubs rank first; a multi-hop question needs the rare entity two passages share.
Lifting the cap alone made pool recall worse (0.919 → 0.891 on 149 held-out questions): the extra
slots fill with hub rows. So the two changes go together.

`GRAPH_SCORING=rarity` runs a second query. Each seed (the top hits, in rank order) reads its 20
rarest entities, and each entity its other memories, both capped in subqueries so the caps bound
each seed and entity. A memory scores Σ over every (seed, entity) that reaches it of
1 / (10 + seed rank) × 1 / mention_count, times strength and decay. It takes no `relates_to` hops:
every graph-only gold passage on the pilot was reached at 0 hops, and hops 1 changed nothing.

| 2Wiki, reranker on | graph off | structural, weight 1.0 | rarity, weight 1.0 |
|---|---|---|---|
| pilot pool recall | 0.821 | 0.904 | 0.980 |
| pilot top-10 recall | 0.751 | 0.781 | 0.820 |
| held-out top-10 recall (800 q) | 0.764 | 0.785 | 0.819 (+114 / −7 vs off; +89 / −19 vs structural) |
| held-out top-5 recall | 0.733 | 0.742 | 0.754 |

Compositional questions gained most (top-10 0.726 → 0.813), then bridge-comparison (0.572 → 0.634).
Parameters were picked on the pilot; held out confirms. At weight 0.5 the pilot gain mostly
disappears (0.766), and without the reranker weight 1.0 is badly harmful. Regression check, rarity
at weight 1.0 vs the shipped default, reranker on: MuSiQue identical; LongMemEval evidence recall
0.941 → 0.876 (+2 / −11) and 0.938 → 0.886 (+3 / −8), a larger loss than structural scoring at 1.0
(rev 110); knowledge-update newest-above-stale unchanged. In a conversation tenant almost every
turn shares a rare entity with a hit, so the graph's rows displace evidence turns.

Decision: opt-in (rev 112 makes rarity the default on reranked reads). For a large document corpus queried by multi-hop questions set
`GRAPH_SCORING=rarity`, `RRF_GRAPH_WEIGHT_RERANK=1.0` and the reranker on; leave all three at their
defaults for conversation memory. The structural query is unchanged, global caps included, since
fixing the caps alone regressed. Next: reserve rerank slots for the graph's best rows at weight 0.1,
which might keep the 2Wiki gain without the LongMemEval cost. Not measured: answer accuracy with
rarity scoring, other open-corpus sets.

**Graph rerank slots and bridge context (GW-3, rev 112, 2026-12-08) — the graph's finds reach the
reranker without raising its fusion weight; on by default for reranked reads.** Rev 111 needed
weight 1.0 to get graph-only passages into the rerank window, and that cost LongMemEval. Two
changes to the reranked path instead, both at the default weight 0.1:

- **Slots.** The best `GRAPH_RERANK_SLOTS` (5) memories only the graph found join the reranker's
  window on top of `RERANK_TOP_N`, in graph-arm order (rarity scoring). On the pilot, slots alone
  took top-10 recall 0.759 → 0.797; more than 5 added nothing.
- **Bridge context.** A pointwise reranker can't tell that a hop-2 passage answers the question
  without the passage that leads to it. So a graph-only candidate is read twice: as itself, and
  behind its bridge, "[via <entity>: <first 200 characters of the seed hit>]". The rarity query
  returns the (seed, entity) pair that contributed most to its score. Its score is the **mean** of
  the two readings. The max overrated graph rows: top-5 fell to 0.723 at 10 slots and 0.611 at 20.
  The mean gave top-10 0.873 and top-5 0.833 on the pilot.

Held out (800 questions, full corpus), new defaults vs rev 111 defaults, reranker on:

| | before | after | questions better / worse |
|---|---|---|---|
| 2Wiki top-10 recall | 0.767 | 0.853 | +186 / −14 |
| 2Wiki top-5 recall | 0.733 | 0.798 | +169 / −33 |
| LongMemEval evidence recall (two sets) | 0.941 / 0.938 | 0.939 / 0.937 | +0 / −1, +1 / −1 |
| MuSiQue top-10 recall | 0.892 | 0.892 | identical |

This beats rarity at weight 1.0 (0.819; +117 / −44) without its LongMemEval loss. Bridge-comparison
questions gained most (0.573 → 0.727), then compositional (0.731 → 0.844). Knowledge-update
newest-above-stale is unchanged. Latency, local CPU cross-encoder: MuSiQue p50 1.11 s → 1.09 s
(no change); 2Wiki full corpus p50 3.2 s → 3.7 s, from up to 10 more reranker pairs per query. The
pairs go in the same reranker call as the head.

Decision: on by default for reranked reads. `GRAPH_SCORING` unset now means rarity on reranked reads
and structural otherwise. Reads without the reranker are unchanged. Set `GRAPH_RERANK_SLOTS=0` to
turn the slots off, and `GRAPH_RERANK_BRIDGE=false` to turn the bridge context off. Not measured:
the Haiku-extracted graph.

**Answer accuracy and the remaining ranking gap (rev 113, 2026-12-10).** Same 800 held-out
questions, new defaults vs rev 111 defaults, reranker on. Claude Haiku 5.5 answers from the top 10
and a second Haiku call judges the answer; three runs:

| | before | after | questions better / worse (per run) |
|---|---|---|---|
| judged accuracy (mean of 3) | 0.418 | 0.517 | +99–103 / −21–22 |
| exact match (mean of 3) | 0.342 | 0.425 | |

Every run is significant on its own (sign test p < 0.001). Comparison questions are flat (0.943);
bridge-comparison (0.016 → 0.197) and compositional (0.326 → 0.461) gain. On the 186 questions
whose recall rose, accuracy went 0.016 → 0.522.

After GW-3, pilot recall over the whole fused pool is 0.98 but held-out top-10 recall
is 0.853, so what remains is ranking. Of the held-out gold passages, 10.7% sit outside the
55-wide rerank window, 5.5% are reranked below 10 and 0.9% are not in the pool. Most are hop-2
passages (the director's biography for "where was the director of film X born?"). Three fixes, all
measured on recall only and dropped:

| | pilot top-10 (200) | held-out top-10 (800) | p50 latency |
|---|---|---|---|
| shipped | 0.873 | 0.853 | 2.7 s |
| `RERANK_TOP_N=100` | 0.877 (+4 / −2) | 0.841 (+4 / −25) | 3.4 s |
| `RERANKER_MODEL=BAAI/bge-reranker-v2-m3` | 0.895 (+12 / −2) | 0.844 (+21 / −35) | 13.9 s |
| pair scoring (re-score the head against query + top-2 hit text) | 0.806–0.880 | not run | 3× |

A wider window brings few hop-2 passages in and lets more look-alikes past the reranker. The larger
cross-encoder's pilot gain did not hold out. Pair scoring lifts hop-2 passages and their look-alikes
alike: taking the better of the two scores pushed direct hits out (−45 / +15); averaging them was
neutral (+14 / −10). Defaults unchanged.

**Graph arm on LoCoMo (GW-4, rev 115, 2026-12-21) — the GW-3 defaults lower recall; the bridge context
is the cause.** All 10 conversations (5,882 turns, one tenant each) ingested once with the spaCy
extractor; 1,531 questions retrieved graph off (`_seed_keys` returns nothing) and graph on (shipped
defaults). Lite mode, k=10, 1,500-token budget, `bge-reranker-base`, OpenAI embeddings, no LLM calls.
Recall is over every evidence turn a question cites; the converter used to keep only the first, so
these numbers are not comparable with earlier LoCoMo recall.

| | graph off | graph on | questions better / worse |
|---|---|---|---|
| pool recall | 0.946 | 0.953 | +22 / −0 |
| top-10 recall | 0.729 | 0.703 | +5 / −68 (p<0.001) |
| — multi-hop (281) | 0.491 | 0.458 | +2 / −28 |
| — single-hop (841) | 0.817 | 0.790 | +1 / −26 |
| — temporal (320) | 0.794 | 0.782 | +2 / −8 (p=0.11) |
| — open-domain (89) | 0.416 | 0.370 | +0 / −6 |
| top-5 recall | 0.656 | 0.618 | +3 / −87 (p<0.001) |

- **Little to find, and no rare link to it.** Plain search missed 210 of 2,345 evidence turns. 176 of
  them share an entity with a top-10 hit, but the graph brought 25 into the pool and 2 into the top 10.
  Stored turns start with the speaker's name: in 5,029 of the 5,882 memories no entity has fewer than
  50 mentions, so rarity scoring has nothing to rank by.
- **The bridge context lifts look-alikes.** Recording the reranker's inputs for every question and
  re-scoring them: reading a graph-only memory behind a relevant seed hit raises its mean score from
  0.010 to 0.102. Graph-only memories took 3,282 top-10 places and 2 held evidence.

| rerank variant (scored from the recorded window) | top-10 recall | vs graph off |
|---|---|---|
| shipped | 0.703 | +4 / −66 |
| bridge context off | 0.728 | +2 / −4 |
| no graph slots | 0.730 | +3 / −2 |
| graph-only rows only if their bridge has ≤ 5 / 20 / 50 mentions | 0.730 / 0.727 / 0.723 | +5 / −6, +5 / −11, +5 / −22 |

Rev 112's regression gate missed this: its conversation set, LongMemEval, was run at k=20. Rev 117
rules out k, and fixes it with a limit on the bridge entity's mentions (below). Not measured: answer
accuracy, the Haiku-extracted graph. Scripts and results: `core/bench_runs/gw4/`.

**A rarity limit on the bridge (GW-5, rev 117, 2026-12-22) — 5 mentions keeps the 2Wiki gain and
ends the LoCoMo loss; on by default.** The reranker reads a graph-only memory behind its bridge only if
the bridge entity has at most N mentions; otherwise it reads the memory alone. Each limit ran through
the real `retrieve()` with database rows and reranker scores cached per question (in this first table
LoCoMo is re-scored from the rev 115 trace). Top-10 recall, reranker on, better / worse against graph
off:

| | 2Wiki pilot (200) | 2Wiki held out (800) | LongMemEval, both sets (169) | LoCoMo (1,531) |
|---|---|---|---|---|
| graph off | 0.774 | 0.764 | 0.921 | 0.729 |
| limit 2 | 0.823 (+29 / −2) | 0.845 (+169 / −8) | 0.921 (0 / 0) | 0.728 (+3 / −7) |
| **limit 5** | 0.821 (+32 / −4) | **0.853 (+189 / −12)** | 0.919 (+0 / −1) | **0.728 (+4 / −8)** |
| limit 20 | 0.819 (+32 / −5) | 0.853 (+190 / −14) | 0.918 (+0 / −2) | 0.726 (+4 / −12) |
| no limit (shipped) | 0.819 (+32 / −5) | 0.853 (+190 / −14) | 0.918 (+0 / −2) | 0.703 (+4 / −66) |
| bridge context off | 0.797 (+13 / −0) | 0.801 (+73 / −3) | 0.921 (0 / 0) | 0.728 (+2 / −4) |

- **5 is the lowest limit tested that costs 2Wiki nothing.** Against shipped on held out: +2 / −1 at top 10, +6 / −0
  (p=0.03) at top 5. Limit 2 loses there (+6 / −26, p<0.001).
- **LoCoMo is repaired, not improved.** At top 5 it still trails graph off (0.656 → 0.653, +3 / −11,
  p=0.06), against 0.618 shipped.
- **LongMemEval shows no significant change at k=5, 10 or 20**, with or without a limit. So the k=20 read
  is not why rev 112's check missed the LoCoMo loss.
- Reserving the graph slots for rare bridges too made no significant difference at limit 5.

**What shipped.** The same sweep run on all 1,531 LoCoMo questions (no trace replay) put one more
variant ahead: the limit also on the graph slots, so a graph-only memory reached through a common
entity gets neither a slot nor the bridge reading. Recall, better / worse against graph off:

| LoCoMo (1,531) | top 5 | top 10 | top 20 |
|---|---|---|---|
| graph off | 0.657 | 0.730 | 0.788 |
| shipped before | 0.618 (+3 / −88) | 0.703 (+5 / −68) | 0.777 (+5 / −43) |
| limit 5, bridge reading only | 0.653 (+3 / −13) | 0.729 (+5 / −9) | 0.785 (+7 / −16, p=0.09) |
| **limit 5, slots too** | 0.653 (+3 / −13) | **0.730 (+6 / −7)** | **0.787 (+7 / −10)** |

On 2Wiki held out the two are the same (0.853 at top 10, 0.883 at top 20, as shipped); on LongMemEval
neither moves. So `GRAPH_BRIDGE_MAX_MENTIONS=5` (0 = no limit) gates both. The rarity query returns the
bridge entity's mention count; the real code reproduced the sweep on all 63 LoCoMo questions where the
variant differs from shipped. At top 5 LoCoMo still trails graph off slightly (p=0.02).

The limit is an absolute mention count, tested on tenants of about 400 to 6,100 memories; a rare
entity's count grows with its tenant. Not measured: answer accuracy, larger tenants, other extractors.
Scripts and results: `core/bench_runs/bridgelimit/`.

**A second open corpus: MuSiQue (rev 118, 2026-12-22) — the graph helps, less than on 2Wiki, and only
on 2-hop questions.** 1,000 questions over one shared corpus of 11,656 passages (HippoRAG 2 release),
spaCy entities, version 0.12.1 defaults, nothing tuned. The main measure (top-10 recall, graph on
against off, sign test) was fixed before the run. All variants went through the real `retrieve()` with
the reranker on, sharing database rows and reranker scores per question:

| Recall | graph off | graph on | better / worse |
|---|---|---|---|
| top 5 | 0.581 | 0.592 | +56 / −39 (p=0.10) |
| **top 10** | 0.660 | **0.676** | **+64 / −31 (p<0.001)** |
| top 20 | 0.724 | 0.749 | +84 / −23 (p<0.001) |
| top 10, 2-hop (518) | 0.716 | 0.750 | +41 / −6 (p<0.001) |
| top 10, 3-hop (316) | 0.689 | 0.687 | +12 / −14 |
| top 10, 4-hop (166) | 0.428 | 0.426 | +11 / −11 |

- **The gain at top 10 is 1.7 points** (95% interval 0.9 to 2.4), against 8.6 on 2Wiki held out.
- **The mention limit (GW-5) costs nothing here:** 0.676 with it and without it (+7 / −8).
- **It is not making up for the approximate vector index:** with an exact vector scan the graph gives
  0.664 → 0.679 (+60 / −29).
- The arm reaches memories one shared entity from the top hits, which would explain why longer chains
  gain nothing at top 10; that was not tested.

The earlier MuSiQue check gave each question its own small pool, where the graph had little to add. Not
measured: answer accuracy, the Haiku-extracted graph. Scripts and results:
`core/bench_runs/musique_open/`.

**Multi-step questions over dialogue: MemHop (rev 119, 2026-12-23) — the graph lowers recall slightly.**
MemHop (arXiv 2607.19359, MIT) has 1,000 questions of 1 to 5 steps over ten made-up social groups. All
ten were pooled in one tenant: 2,463 turns of about 20 words, one memory per turn, stored as
"Full Name: text". spaCy entities, version 0.12.2 defaults, reranker on, nothing tuned, the same real
`retrieve()` comparison as rev 118. Mean share of a question's facts found, better / worse in questions
against graph off:

| Recall | graph off | graph on | no mention limit |
|---|---|---|---|
| top 5 | 0.398 | 0.389 (+5 / −28) | 0.379 (+7 / −49) |
| **top 10** | **0.460** | 0.448 (**+6 / −43**, p<0.001) | 0.444 (+9 / −56) |
| top 20 | 0.531 | 0.525 (+13 / −31, p=0.01) | 0.524 (+13 / −37) |
| top 10, 1 step (250) | 0.888 | 0.884 (+0 / −1) | 0.884 (+0 / −1) |
| top 10, 2 steps (250) | 0.402 | 0.390 (+2 / −8) | 0.382 (+4 / −14) |
| top 10, 3 steps (200) | 0.290 | 0.268 (+2 / −15) | 0.263 (+2 / −18) |
| top 10, 4 steps (180) | 0.275 | 0.260 (+1 / −12) | 0.257 (+2 / −15) |
| top 10, 5 steps (120) | 0.248 | 0.238 (+1 / −7) | 0.237 (+1 / −8) |

- **The loss at top 10 is 1.2 points** (95% interval 0.8 to 1.7).
- **The mention limit (GW-5) isn't what holds the graph back.** Many steps run through a speaker, and the
  most-mentioned speakers have 50 to 67 mentions, so the limit blocks those links. Lifting it makes
  recall worse.
- **Rare names link unrelated turns.** In four of five losing questions read by hand, a turn that shared
  a name with a hit, mostly a place, was read behind that hit's text and passed the evidence. Of 1,128
  turns the graph brought into the top 10, 9 were evidence; of the 1,128 it pushed out, 46 were.
- **Both graph features take part.** On the 49 questions whose evidence count changed, the top 10 held 83
  evidence turns with the graph off, 71 with only the graph slots, 73 with only the bridge reading and
  46 with both. Those questions were picked for having changed, so this shows the cause, not the size.
- **Pooling unrelated groups isn't the main cause.** Counting only turns from the question's own group,
  the graph still loses: 0.494 → 0.487 (+9 / −25, on the 854 questions with at least 10 such turns).
- **Multi-step recall is weak with or without the graph:** 0.888 at one step, 0.402 at two.

MemHop labels evidence by session, not by turn. Each fact was matched to a turn of its session by word
overlap and a local cross-encoder; about 40 of 45 checked by hand were right, and the misses were mostly
facts about two people. The result holds on the 964 questions with a confidently matched fact, counting
only those facts (0.484 → 0.470), and on the authors' own session labels (0.681 → 0.666). Not measured:
answer accuracy, so none of this compares with the paper's scores. Scripts and results:
`core/bench_runs/memhop/`.

### LongMemEval: all 500 questions (measured December 2026)

The whole of LongMemEval-S on version 0.11.1 defaults (date window on, no observations), read with
`--mode lite --rerank`, k 20 and an 8,000-token budget. OpenAI `text-embedding-3-small`,
`BAAI/bge-reranker-base`, no entity extraction, no Dream State, Claude Haiku 5.5 answering and
judging. One ingest; pass 1 answered each question right after loading it, passes 2 and 3 answered
from the finished store (`--answer-only`). A fourth answer-only pass had Claude Sonnet 5.5 answer, with
thinking on (`--answer-model claude-sonnet-5-5 --answer-thinking`), still judged by Haiku 5.5. It
ran on 0.12.0 code with `VECTOR_EXACT_MAX_MEMORIES=0`, so its retrieval matches the Haiku passes.

| question type | n | Haiku pass 1 | pass 2 | pass 3 | Haiku mean | Sonnet 5.5 |
|---|---|---|---|---|---|---|
| **all** | 500 | 0.826 | 0.852 | 0.848 | **0.842** | **0.900** |
| single-session-assistant | 56 | 0.982 | 0.982 | 0.982 | 0.982 | 0.964 |
| single-session-user | 70 | 0.943 | 0.957 | 0.971 | 0.957 | 0.943 |
| knowledge-update | 78 | 0.923 | 0.936 | 0.936 | 0.932 | 0.910 |
| temporal-reasoning | 133 | 0.789 | 0.797 | 0.812 | 0.799 | 0.880 |
| single-session-preference | 30 | 0.733 | 0.833 | 0.700 | 0.756 | 0.900 |
| multi-session | 133 | 0.699 | 0.752 | 0.744 | 0.732 | 0.865 |

- **Sonnet vs Haiku.** Sonnet answered 70 questions better than Haiku's three-pass mean and 19
  worse (sign test p < 0.001); against each Haiku pass alone, +54 / −17, +38 / −14 and +39 / −13.
  The gain is in multi-session, temporal-reasoning and preference questions. It lands close
  to the per-type estimate of about 0.91 below.
- **Unanswerable questions:** Haiku correctly declined 25, 25 and 26 of 30; Sonnet 20. Sonnet more
  often answers when the history doesn't support an answer.
- **Evidence recall in the top 20:** 0.941 in Haiku pass 1 and 0.962 in every later pass (479 labelled
  questions). As in the observations runs below, the pass that answers while loading finds less
  evidence and scores lower; the cause has not been established.
- **Where it misses.** Of the 51 questions wrong in every Haiku pass, about half had the evidence in the
  context and slipped on a count or a date; most of the rest had evidence ranked 21–100, mainly on
  questions that count or order things across sessions. Reading 40 memories instead of 20 raised
  context recall from 0.960 to 0.974 and fully covered 5 of the 51.

### LongMemEval: the answering model sets the ceiling (measured December 2026)

A memory layer retrieves; the caller's model answers. To see which part limits the score, the same
ingest and the same retrieval (`--mode lite --rerank`, k 20, no observations, no date window) were
answered by different models, all graded by the same Haiku 5.5 judge with thinking off
(`--answer-model`, `--answer-thinking`, `--judge-model`). Each question type was measured on its
own sample: 148 questions for the first four types, all 189 temporal-reasoning and
single-session-assistant questions for the other two.

| question type | n | evidence recall | Haiku 5.5 (3 passes) | Haiku 5.5 + thinking (2 passes) | Sonnet 5.5 + thinking (1 pass) |
|---|---|---|---|---|---|
| multi-session | 60 | 0.86 | 0.683 | 0.717 | **0.867** |
| single-session-preference | 28 | 0.79 | 0.774 | 0.821 | **0.964** |
| knowledge-update | 30 | 1.00 | 0.978 | 0.950 | 0.933 |
| single-session-user | 30 | 1.00 | 0.956 | 0.967 | 0.967 |
| temporal-reasoning | 133 | 0.93 | 0.827 | not run | **0.880** |
| single-session-assistant | 56 | 0.95 | 0.958 | not run | 0.964 |

- **The answering model is the main limit.** Retrieval was identical in every column, and most
  evidence was already in the context. Sonnet 5.5 beat Haiku on the first four types by 35
  questions to 5, and on the other two by 18 to 4 (both p < 0.01, sign test). The gain is largest
  where the answer has to be put together: counting items across sessions (multi-session) and
  tailoring a suggestion to what the user said (preference).
- **Thinking and self-review don't close the gap for Haiku.** Haiku with thinking (0.845, 0.824 on the
  first four types) stayed inside the spread of plain Haiku's passes (0.770–0.851). Having Haiku check its own draft against the
  context before answering was tried on 18 questions Sonnet got right and Haiku missed: 0.352
  with the review, 0.352 without. The review repeated the same counting mistakes.
- **Whole benchmark, estimated.** Weighting each type by its share of LongMemEval-S gives about
  **0.84 answered by Haiku 5.5** and **0.91 answered by Sonnet 5.5**. Multi-session is the least
  certain part: 60 of its 133 questions were measured.

**What to do with it.** Report LongMemEval accuracy with the answering model named, and compare
memory changes with the answering model held fixed. In use, a stronger answering model is the
largest single lever on answer quality, larger than any retrieval change measured here; the memory
layer's job is to put the evidence in the context, which it does for most questions.

### LongMemEval: observations (measured December 2026)

Do observations (§13) help the answering model? Each question's history was loaded once and
answered without observations, then observations were written to the same database and the
questions answered again. Setup: `--mode lite --rerank`, k 20, no entity extraction (so only the
`user` subject has observations), Claude Haiku 5.5 as writer, answerer and judge. Two samples: 148
questions of four types, and 72 further multi-session questions. "Off" is the mean of two passes,
"on" of three:

| questions | n | off | on | change (95% interval) | better / worse | p |
|---|---|---|---|---|---|---|
| all | 220 | 0.836 | 0.852 | +0.015 (−0.016 to +0.048) | 22 / 24 | 0.38 |
| multi-session | 132 | 0.777 | 0.813 | +0.037 (−0.010 to +0.086) | 18 / 15 | 0.16 |
| single-session-preference | 28 | 0.839 | 0.798 | −0.042 (−0.119 to +0.036) | 3 / 6 | 0.39 |
| knowledge-update | 30 | 0.983 | 0.989 | +0.006 (−0.033 to +0.050) | 1 / 1 | 1.00 |
| single-session-user | 30 | 0.950 | 0.933 | −0.017 (−0.044 to 0.000) | 0 / 2 | 0.50 |

Intervals are bootstrapped over questions; p is a paired sign-flip test on per-question means.

- **No significant gain.** Multi-session, the type observations were built for, leans positive, but
  the interval includes zero. The 72 questions not used to choose the read settings (3 slots, floor
  rank 5) show the same: 0.833 → 0.870, p = 0.30.
- **The pass that loads the data is not a fair baseline.** Three passes were run without
  observations. The first, which answers each question right after loading it, is left out: in both
  samples it found less evidence (multi-session evidence recall 0.86 vs 0.90, and 0.93 vs 0.96) and
  scored lower (0.770 vs 0.838, and 0.764 vs 0.833). The cause was not established. No pass with
  observations was run that way, so counting it flatters them: +0.038 on all questions (p = 0.02)
  and +0.061 on multi-session (p = 0.02).
- **They need their own slots.** Competing with memories for the k slots, observations scored no
  better than none on the 148 questions and pushed out evidence (§13).
- **Cost.** About 27 observations written per ~500-turn history, from one LLM call per 30 new
  memories of a subject, all in the Dream State pass.

Not measured: observations about entities (they need extraction), other answering models, and
histories that grow over many Dream State passes. Decision: opt-in, off by default.

### Recall vs corpus size — the fusion-holds curve (RCV-1)

The project's thesis as a chart: on an **open corpus that grows**, graph+vector+BM25 fusion
should hold recall while a **pure-vector arm degrades** (vector search losing recall as the corpus
grows). Harness `eval/recall_curve.py` + `eval/plot_recall_curve.py`.

Honest design — *fix the scored probe set, grow the distractors* — so the x-axis is size alone,
not the question mix: reserve N probe questions (their gold paragraphs always ingested), then add
distractor paragraphs from other questions in `--step` increments, re-measuring the probe set's
recall-frac at each checkpoint. Three lines isolated by RRF weights (retrieve reads `settings.rrf_*`
live): **fused** (bm25+vector), **bm25-only** (`rrf_vector_weight=0`), **vector-only**
(`rrf_bm25_weight=0` — the new knob this adds; the "VectorDB" baseline). Distractors ingest with
`extract=False` (the BX-3 lever) so entity resolution stays ~O(n) and the sweep runs in minutes;
consequently the graph arm is off and "fused" here means BM25+vector — the meaningful
vector-vs-fusion contrast (a graph-on figure on a capped corpus is a separate exercise). Input is a
**pooled** MuSiQue file (`musique_convert --pooled`).

**Status:** harness built + CI-gated keyless (FakeEmbedder proves the plumbing; the *shape* needs
real embeddings). **First real-embedding run (rev 92, pooled MuSiQue, 3,075 paragraphs / 50 probes,
`openai` embeddings): the scale-degradation chart is NOT demonstrable at this corpus size — and the
run surfaced a retrieval bug instead.** The honest findings:

- **Below the IVF training threshold (`n_lists 64 × train_factor 40 = 2,560` docs) the vector index
  is deferred**, so all three arms are BM25 (identical lines) — the left half of the curve is not a
  three-arm comparison.
- **A latent bug — `settings.n_probe` was never threaded into `APPROX_NEAR_COSINE`** — so once the
  IVF trained, retrieval searched ArangoDB's default **1 cell** and the vector arm collapsed to
  recall-frac **0.40** (below BM25's 0.58), dragging equal-weight fusion to 0.49. This read as
  "vector degrades with scale" but was pure under-probing. **Fixed:** the query now passes
  `{nProbe: settings.n_probe}`. Recovery on the trained 3,075-doc corpus: nProbe 1→0.41, 4→0.55,
  8→0.61, 16→0.63, 64→0.65 (latency is embedding-round-trip-bound, so nProbe is nearly free; recall
  plateaus by ~16, and the shipped default of 10 recovers the bulk).
- **Properly probed (nProbe 64), the vector arm *leads*** at 3,075 docs — vector-only **0.69** >
  fused 0.64 > BM25 0.58. It does not degrade; at this scale the exhaustive-probe search is
  effectively exact. **So the "pure-vector degrades while fusion holds" chart cannot be earned
  here** — showing genuine ANN recall decay needs a corpus large enough (10k–100k+) that a fixed
  reasonable nProbe can't keep up as N grows. That larger-corpus run is **deferred as a future
  item**; publishing the 3,075-doc curve as the thesis figure would be misleading.

The durable win from RCV-1 is the **`n_probe` retrieval fix** (every trained tenant was under-probing
by ~30% recall). Companion to the SC-1 scalability work, which is what would keep ingestion tractable
at the corpus sizes the real degradation chart needs.

### RQ-1 multi-hop decomposition — benchmark-dependent (rev 82)

RQ-1 hypothesized that decomposing a multi-hop question into sub-lookups would lift
multi-hop recall (DESIGN §9, `mode="multihop"`). The result depends entirely on whether the
benchmark's evidence is *actually* multi-turn: **negative on LoCoMo, strongly positive on
MuSiQue.**

**LoCoMo — negative** (281-question multi-hop subset, real `openai` embeddings, `anthropic`
generator):

| Config | Recall@k | token-F1 |
|---|---|---|
| **lite (single-shot)** | **0.317** | 0.257 |
| multihop (decomposition + original-query superset fix) | 0.132 | 0.164 |

Decomposition *hurt* recall by more than half. Root cause is the data: every LoCoMo
multi-hop `gold_fact` is a **single evidence turn** (median 168 chars). These questions are
multi-hop in *reasoning* (e.g. "home country" → *Sweden*), not in *retrieval* — there is one
turn to find, the **full question** matches it best, and splitting the query floods the pool
so second-level RRF outvotes the one gold turn (the superset fix keeps it in the *pool* but
not the top-k). With a single-turn target, decomposition has no headroom to beat single-shot.
(This also corrected the stale "multi-hop ≈ 0.19 anchor": on the clean subset lite multi-hop
is **0.317**, not 0.19.)

> **Correction (rev 115):** the single evidence turn came from our converter, which kept only the
> first one. In the release 276 of these 281 questions cite two or more. The comparison above has not
> been rerun against all of them.

**MuSiQue — positive** (200-question smoke of MuSiQue-Ans dev via BX-1's converter +
multi-evidence metric; same providers). MuSiQue is non-shortcuttable and genuinely
multi-evidence (2–4 supporting paragraphs per question):

| Config | all-hops Recall@k | recall-frac | token-F1 |
|---|---|---|---|
| **lite (single-shot)** | 0.430 | 0.682 | 0.307 |
| **multihop** | **0.595** | **0.777** | **0.376** |
| Δ | **+0.165 (+38%)** | +0.095 (+14%) | +0.069 (+22%) |

Decomposition lifts every metric, and the **strictest one moves most**: all-hops Recall@k
(+0.165, ≈4–5 s.e. at n=200) is literally "did we gather the *complete* chain" — direct
evidence the mechanism works as designed. `recall-frac` recovered ~30% of the missing-support
gap (0.318 → 0.223). F1 tracked recall (recall-bounded). Cost is the expected trade:
multihop p50 ≈ 4.2s vs lite ≈ 1.2s (~3.4×), off the hot path, opt-in.

**Conclusion.** `mode="multihop"` is a **correct, opt-in** retrieval mode that **helps when
recall requires assembling ≥2 evidence turns** (MuSiQue) and is neutral-to-harmful when the
target is a single turn (LoCoMo) — use it accordingly. The original-query superset fix
(#137) is what makes it safe: multihop = single-shot's hits **plus** the extra hops. The
lever for LoCoMo's 0.42 → 0.6 remains retrieval *content* (ROADMAP RQ-2), now measurable on
MuSiQue via BX-1's `recall-frac`. See [ops.md](ops.md) for run steps.

### RQ-2 retrieval-content gap: diagnostic + reranker (rev 83)

RQ-2a's miss diagnostic (`eval.pool_diag`) on the MuSiQue 200-Q set found **100% of recall
misses are *ranking* failures** — the gold evidence is in the fused pool but ranked below
top-k (97/97 misses in-pool, 0 absent). So the lever is a reranker, not query expansion.
*(Caveat: MuSiQue's per-question ~20-paragraph tenants make `pool@100` ⊇ the whole corpus,
so this proves the failure is ranking in the given-context setting; it does not test
first-stage recall on a large open corpus.)*

RQ-2b's cross-encoder reranker (`rerank=true`, local `bge-reranker-base`) delivered the
predicted lift:

| Config | all-hops Recall@k | recall-frac | token-F1 |
|---|---|---|---|
| lite (baseline) | 0.430 | 0.682 | 0.307 |
| rerank | 0.565 | 0.757 | 0.353 |
| multihop | 0.595 | 0.777 | 0.376 |
| **multihop + rerank** | **0.810** | **0.905** | **0.443** |

Each lever helps alone (rerank +0.135, multihop +0.165 all-hops), but **stacking them is
super-additive:** the two gains sum to +0.300, yet the combined config lifts **+0.380** over
baseline (0.430 → 0.810 all-hops; recall-frac 0.682 → 0.905 — ~90% of each evidence chain
retrieved). The synergy is mechanistic: **multihop *fills* the pool** (decomposition
retrieves the extra-hop evidence a single query misses) and **rerank *orders* the pool** (the
cross-encoder promotes the most relevant candidates into top-k). Alone, rerank can only
reorder the limited gold single-shot fused, and multihop's RRF doesn't rank its gathered gold
optimally; together they are complementary stages of one funnel — multihop maximizes
gold-in-pool, rerank cashes it into top-k.

Both are opt-in and off the lite hot path; the reranker does not reach the ~1.0 ceiling
(`bge-reranker-base` is small). The stacked config is the heaviest (decompose + N sub-query
retrievals + cross-encoder, p50 ~9s/question) — the **recommended max-recall setting**
(`MODE=multihop RERANK=--rerank`), traded against latency. See [ops.md](ops.md) for run steps.

### RQ-3 rerank scoring — replace vs blend: `replace` stays (rev 93)

RQ-2b *replaces* the fused score with the cross-encoder's, discarding recency and arm consensus
inside the reranked block. RQ-3 tested whether blending them back helps a memory system: **`rrf`**
(rank-blend of cross-encoder and fused rank) and **`event_time`** (`ce + β × newness` of
the memory's content time, IN-4; see the scale correction below — the runs used `sigmoid(ce)`). The fused score's own recency is *access* time, which is uniform
within a LongMemEval ingest, so only a content-time prior can move knowledge-update.

**Design.** LongMemEval-S, graph-on (spaCy) + local `bge-reranker-base` + `openai` embeddings +
Haiku answerer/judge, `--k 10`. Every variant is scored on **one ingest** per question with
**read-only** retrieval probes (so no variant perturbs another's decay state) and compared
**paired** (exact McNemar). Evidence metrics are deterministic from LongMemEval's `has_answer`
turns: **evidence-in-top-k**, and for knowledge-update — whose 78 questions each carry a stale and
an updated evidence session — **newest-above-stale**. β was tuned on a 26-question KU dev split
(retrieval-only) and reported only on held-out questions.

**Dev sweep (26 KU, retrieval-only):** newest-above-stale `replace` 0.654 → `event_time` 0.923 /
**0.962** / 0.962 / 0.885 at β = 0.05 / **0.1** / 0.2 / 0.5 (β=0.1: +9/−1, p=0.021); `rrf` 0.500.
β = 0.1 chosen (best ordering, least recall cost; also the pre-set default).

**Held-out, judged (52 KU + 133 temporal-reasoning):**

| slice | metric | replace | event_time β=0.1 | rrf |
|---|---|---|---|---|
| KU (52) | newest-above-stale (n=44) | 0.568 | **0.773** (+9/−0, p=0.004) | 0.477 (+1/−5, p=0.22) |
| KU (52) | answer accuracy | 0.692 | 0.635 (+5/−8, p=0.58) | 0.769 (+6/−2, p=0.29) |
| TR (133) | answer accuracy | 0.654 | **0.368** (+8/−46, p<0.001) | 0.639 (+12/−14, p=0.85) |
| TR (133) | evidence in top-k | — | +4/−24 vs replace (p<0.001) | +2/−5 (p=0.45) |
| pooled (185) | answer accuracy | 0.665 | 0.443 (+13/−54, p<0.001) | 0.676 (+18/−16, p=0.86) |

**Guardrail — single-session-user (70, retrieval-only), evidence in top-k vs `replace`:**
`event_time` loses evidence at every β, dose-dependently — β 0.05: +0/−8 (p=0.008), 0.1: +0/−10
(p=0.002), 0.2: +0/−14, 0.5: +0/−34 (recall 0.98 → 0.86 / 0.83 / 0.77 / 0.45); `rrf` +0/−1.

**Findings.**
- **`event_time` wins the metric it targets and loses the ones that matter.** It reliably puts the
  updated statement above the stale one (replicated held-out, p=0.004), but KU *answers* don't
  improve, and it collapses temporal-reasoning (−29 points) and costs single-session recall. The
  newness prior is rank-scaled over the whole head, so it promotes *any* newer passage — not newer
  versions of the same fact — and pushes out older evidence that date-arithmetic questions need.
- **Why better ordering doesn't help KU:** IN-4 already surfaces each memory's date in the
  assembled context (`- [2023/06/02] …`). Under `replace` the update is in top-k 93% of the time, so
  the answerer sees both statements *with their dates* and resolves the supersession at read time.
  Reordering adds nothing; dropping evidence removes information.
- **`rrf` is neutral** on every slice (no significant gain or loss), so it doesn't earn a change.
- **On LoCoMo/MuSiQue** (no `event_time` on any turn) `event_time` is *identical* to `replace` by
  construction (constant newness → a monotone transform of the cross-encoder score), so the planned
  guardrail runs there would only have tested `rrf` — skipped, as neither blend qualified.

**Decision (pre-registered rule): `replace` stays the default.** Both modes remain opt-in knobs
(`RERANK_SCORING`); `event_time` is **not recommended** — if a newness signal is revisited, it must be
scoped to *conflicting statements of the same fact* (entity/supersession-aware), not global recency.

**Run notes.** Threading spaCy extraction (IN-7's pool) was a ~3× GIL-convoy slowdown (fixed
separately: the pool now applies to I/O-bound extractors only), so runs used one process per slice;
two ArangoDB OOM kills (8 GB Docker VM) from the batched ANN entity-resolution query growing with
the shared `entities` collection motivated crash-safe `--checkpoint`/`--resume` (the OOM itself was
fixed in #243, below). Total spend ≈ $4–5 (answer + judge + embeddings).

**Rerun after the entity-resolution fix (#243, rev 94).** #243 changed graph-on ingest: small tenants
now resolve entities by an exact scan, and the batched ANN query's per-batch (not per-entity) LIMIT
was fixed. So the whole experiment was rerun on the same question splits, with a fresh database per
slice, to check that the result didn't depend on the old behaviour. **The conclusion is unchanged.**
- Dev (26 KU, retrieval-only): newest-above-stale is `replace` 0.654, `event_time` 0.962 at β = 0.05,
  0.1 and 0.2, 0.885 at 0.5, and `rrf` 0.462. β = 0.1 still ties for best.
- Held-out KU newest-above-stale is identical: 0.568 → 0.773 (+9/−0, p=0.004).
- TR accuracy collapses again under `event_time`: 0.639 → 0.331 (+6/−47, p<0.001).
- Pooled accuracy: `replace` 0.649, `event_time` 0.438 (+13/−52, p<0.001), `rrf` 0.665 (+15/−12, ns).
- KU accuracy under `event_time` is not significant either way: 0.673 → 0.712 (+7/−5) now, versus
  0.692 → 0.635 before.
- The SSU guardrail matches: evidence lost vs `replace` at β = 0.05 / 0.1 / 0.2 / 0.5 is −8 / −10 / −14 /
  −33 of 64.

Paired against its own pre-#243 run, each variant's evidence retrieval changed on 1 of 178 questions.
Its answer correctness flipped 7–10 times in each direction (ns), which is consistent with
answerer/judge variance. Both lanes (two concurrent run databases, ~2½ h) finished with no OOM; the
`p1` slice (119 questions, ~1.5k entities each, in one database) is the one that was OOM-killed before #243.

**Correction — the tested β was ~4–5× stronger than labelled (rev 95).** Both runs above scored
`event_time` as `sigmoid(ce) + β × newness`, on the assumption that the cross-encoder emits raw
logits. It doesn't: sentence-transformers' `CrossEncoder.predict` already applies a sigmoid to
single-label models, so `ce` was a probability in [0, 1], and the second sigmoid squashed it into
≈[0.5, 0.73] (slope ≈0.20–0.25). Relative to relevance, each β therefore acted like roughly 4–5× its
nominal value — the smallest tested, β = 0.05, behaved like ≈0.2–0.25 on the probability scale. So
the sweep covered only the *strong*-prior regime; a genuinely small prior (≈0.01–0.05 on the probability
scale) was not tested until the re-sweep below. The code now adds β on the probability scale directly (the `Reranker`
contract is a [0, 1] relevance score); `replace` and `rrf` were unaffected. **The decision stands:**
it rests on the KU mechanism above — the answerer already resolves supersession from the dated
context, so even ~perfect ordering didn't lift KU answers — and a global-recency prior of any
strength can only trade older evidence away. The "not recommended; scope newness to same-fact
conflicts" guidance is unchanged.

**Small-β re-sweep on the corrected scale (rev 96).** The correction left the weak-prior regime untested,
so the retrieval-only sweep was rerun on the fixed code (post-#250): `event_time` at β = 0.005–0.2 on the
probability scale, on the same 26-question KU dev split and 70-question SSU guardrail, one fresh ingest per
slice (same stack as above; no LLM calls). The rule was written down before the run: a β is *promising*
only if it significantly improves dev newest-above-stale (p < 0.05) **and** loses at most one SSU evidence
hit with no significant loss. A promising β would have justified a judged held-out run.

| β (probability scale) | KU dev newest-above-stale (26) | KU dev evidence recall | SSU evidence in top-k (64) |
|---|---|---|---|
| `replace` | 0.577 | 1.000 | 63/64 |
| 0.005 | 0.615 (+1/−0, p=1.0) | 1.000 | 62 (+0/−1) |
| 0.01 | 0.769 (+5/−0, p=0.062) | 1.000 | 62 (+0/−1) |
| 0.02 | 0.808 (+6/−0, **p=0.031**) | 1.000 | 61 (+0/−2, p=0.50) |
| 0.05 | 0.808 (+6/−0, p=0.031) | 0.962 | 58 (+0/−5, p=0.062) |
| 0.1 | 0.885 (+8/−0, p=0.008) | 0.962 | 58 (+0/−5, p=0.062) |
| 0.2 | 0.923 (+9/−0, p=0.004) | 0.923 | 56 (+0/−7, **p=0.016**) |

- **No β qualifies.** Ordering gains become significant at β = 0.02, and at that point SSU is already losing
  evidence (−2). Below that, neither effect is detectable at this n. The trade is monotone: every step up in
  β buys ordering and costs evidence, and no β *adds* an SSU hit, as expected for a global prior that can
  only displace.
- **The two scales agree.** β = 0.2 here (−7 SSU) matches the old run's smallest β = 0.05 (−8), which the
  correction put at ≈0.2–0.25 on this scale.
- **Baseline drift.** `replace` dev newest-above-stale came out at 0.577 versus 0.654 in both earlier runs (2 of 26
  questions flipped). `replace` doesn't depend on #250, so the likely cause is the #246 torch/transformers
  upgrade moving near-tied reranker scores. All comparisons above are paired within this one run.

**Decision unchanged: `replace` stays the default.** The weak-prior regime doesn't open a free lunch: the
ordering it buys is the ordering the answerer didn't need (see *Why better ordering doesn't help KU*), and
it already costs evidence. A newness signal still has to be same-fact-scoped to be worth another trial.

### Open-corpus scalability finding (BX-2 pooled run)

All results above are on **given-context** MuSiQue (per-question ~20-paragraph tenants). The
first attempt to test *open-corpus* first-stage recall — BX-2's `--pooled` converter, which
puts all questions' paragraphs in **one tenant** — surfaced a **scalability wall** instead of
a recall number: a 3,075-paragraph pooled corpus took **~12 h to ingest** and then **timed out
on retrieval** (`ReadTimeout` at 60 s). Two limits the 20-doc tenants had masked:

1. **Ingestion ~O(n²):** every `store()` resolves extracted entities against *all existing*
   entities in the tenant (merge/dedup), which grows with corpus size — so per-write cost
   climbs as the tenant fills.
2. **Graph-arm retrieval fan-out:** the `relates_to` traversal over a dense single-tenant
   entity graph blows the 60 s query timeout (the same fan-out tamed at 200 docs, unbounded
   at 3,000).

Neither is a *retrieval-quality* result — they are engineering limits of a single large-corpus
tenant. **BX-3** (ROADMAP) gets the first-stage-recall number anyway by routing around both
(ingest with `extract=False`, probe with `graph_hops=0` — first-stage recall needs neither
entities nor the graph arm). Both underlying limits are now fixed (**SC-1**, ROADMAP): the
**O(N²) ingestion** by **SC-1b** — ANN entity resolution (a Faiss IVF index on
`entities.embedding` → top-k nearest instead of the full tenant scan, §7); the **graph-arm
retrieval fan-out** by **SC-1c** — `GRAPH_MAX_NEIGHBORS` caps the `relates_to` expansion
before the memory join — and **SC-1d** — `GRAPH_MAX_MEMORIES_PER_ENTITY` caps each related
entity's `INBOUND mentions` join, so a dense single-tenant graph can't explode the traversal.

The **SC-1a profiler** (`eval/scaling_profile`, one tenant, 500 → 3,000 entity-rich memories)
gives the before/after empirical proof — **retrieve p50 vs tenant size**, pre- and post-SC-1d:

| tenant size | store p50 (ms) | retrieve p50 — pre-SC-1d | retrieve p50 — post-SC-1d |
|---|---|---|---|
| 500 | ~270 | 798 | 807 |
| 1,500 | ~265 | 2,209 | 683 |
| 3,000 | ~270 | **5,080** | **685** |

**Ingestion is bounded (SC-1b confirmed):** store p50 is flat (~270 ms) across the range — not
the O(N²) climb the pre-fix pooled run showed (~12 h for 3,075). **Retrieval was the residual:**
before SC-1d it climbed 798 → 5,080 ms (6.4×) — SC-1c bounded the *neighbour* breadth (killing
the 60 s timeout) but not the *per-entity* memory fan-out, since a hub entity's mentions grow as
the tenant fills, so `INBOUND mentions` kept scaling. **SC-1d flattens it: retrieve p50 holds at
~685 ms across 500 → 3,000** (total graph work ⇒ `MAX_NEIGHBORS × MAX_MEMORIES_PER_ENTITY`,
tenant-size-independent). Both arms are now flat — the single-large-tenant scalability wall is
closed. Note the profiler's synthetic corpus is *pathologically* dense (50 hub entities shared
across 3,000 memories); real corpora (entities mentioned by a handful of memories) sit far below
the default caps and are untouched by either bound.

### Open-corpus first-stage recall — real gap (BX-3 result)

The BX-3 lightweight probe (`pool_diag --lightweight`, `extract=False` + `graph_hops=0`) ran
the pooled 3,075-paragraph corpus in **minutes, no timeouts**, and answered the question the
given-context runs structurally could not:

| Regime | hit@10 | of misses: ranking (in-pool) | of misses: recall (out-of-pool) |
|---|---|---|---|
| given-context (RQ-2a, ~20-doc tenants) | 76% | 100% | **0%** |
| **open corpus** (BX-3, 3,075-doc tenant, pool@100) | 53% | 67% | **33%** |

**First-stage recall *is* a real gap on an open corpus.** With ~3,000 distractors instead of
~20, BM25 + vector fail to surface the gold into the top-100 pool for **33% of misses** —
invisible in the given-context setup (where the pool *was* the whole corpus, so RQ-2a's "0%
out-of-pool" was an artifact). (hit@10 also fell 76% → 53%: open retrieval is simply harder.)

**Widening the pool characterizes that 33% — mostly a knob, small residual project.** Re-running
at `--pool 500` reclassifies ~half of the recall-misses as in-pool:

| pool | ranking (in-pool) | recall (out-of-pool) |
|---|---|---|
| 100 | 67% | 33% |
| **500** | **82%** | **18%** |

So ~15% of misses were **tail-reachable** (gold at ranks 100–500, just below the cutoff → a
bigger candidate pool + rerank recovers them, cheap), but **~18% of misses (~8.5% of all
support) stay out-of-pool even at 500** — a genuine, irreducible first-stage gap no pool size
or reranker can touch. Takeaways: (1) for open corpora, **widen `candidate_pool` and rerank** —
that captures the bulk; (2) the reranker remains the dominant lever (82% of misses in-pool at
pool@500); (3) a **modest residual first-stage gap (~8.5% of support)** genuinely needs better
first-stage retrieval (query expansion / stronger embeddings / `prospective_queries`) — real
but small ROI, recorded as a future investigation, not scheduled.

### Latency targets (corrected Rev 2 — split by path)
- **Core retrieval** (DB ops only: vector + BM25 + graph + fusion + assembly): **p99 ≤ 200ms**
- **Augmented retrieval** (full mode, incl. adaptive gate + HyDE LLM calls, warm cache): **p99 ≤ 1.5s**
- **Lite mode end-to-end retrieval:** **p99 ≤ 250ms** (1 embedding call + core)

The rev 1 single 200ms target was unachievable with LLM calls in the path; splitting by path makes each target real and measurable.

---

## 24. Build Sequence

Walking skeleton first, then harness, then thicken. Each step is independently runnable.

> **Next phase:** the multi-agent handoff work packages (read-your-writes, cross-agent
> retrieval, `/v1/prime`, output capture, handoff eval, per-agent authz) are scoped in
> [ROADMAP.md](ROADMAP.md) — the coordination layer that turns the single-agent memory
> into the shared "agent brain" (§14) for orchestration pipelines.

### Step 0 — Walking skeleton (lite mode, vertical slice) ✅ DONE
Thinnest end-to-end loop, no breadth. Delivered:
- `docker-compose`: ArangoDB Enterprise 3.12.9.1 + Python core sidecar
- Core: minimal schema (`episodes`/`memories`/`entities` + BM25 view + idempotency indexes), `store` (WORM episode + episodic memory, idempotency-keyed), `retrieve` (tenant/agent-scoped BM25 + tiktoken token-budgeted assembly), FastAPI `/health` + `/v1/store` + `/v1/retrieve`
- Vercel adapter: `arangoMemory()` middleware — retrieve+inject in `transformParams`, best-effort store in `wrapGenerate`/`wrapStream`, memory-less degradation on failure
- Connection probe (`check.py`) and two targets (local + ArangoGraph, §6)
- **Verified** vs real Enterprise 3.12.9.1: store→BM25 retrieve round-trip, idempotency (3 docs from 4 calls), tenant isolation, ruff+mypy clean, adapter typechecks+builds
- *Deferred within Step 0:* LLM-only entity extraction (entities collection exists but is not yet populated); a live end-to-end `streamText` turn through the seam (both halves proven independently — needs an example app + model key → now owned by **Step 3.5**, the agentic simulation harness)
- *Resolved along the way:* uv src-layout editable-install flakiness and iCloud `.venv` corruption (§25)

### Step 1 — Test + eval harness ✅ DONE
testcontainers (Enterprise 3.12.9.1), fixtures, core HTTP contract tests, minimal LoCoMo runner, CI wiring (`make ci`). Delivered:
- **App-factory refactor:** `create_app(client=None)` + `get_client` dependency replaces the import-time client singleton, so tests point the app at an ephemeral container (random port). Module-level `app = create_app()` preserved for `make dev`/prod.
- **`conftest.py`:** session-scoped Enterprise 3.12.9.1 container (`--vector-index=true`, evaluation mode — no license); **fresh per-test database** (created/dropped each test) for isolation; tenant/agent fixtures; a `wait_for_searchable` helper for ArangoSearch eventual consistency.
- **Integration tests:** schema idempotency (+ unique-index assertion), store→retrieve round-trip, idempotency dedupe (4 calls → 1 record), distinct turns, tenant isolation.
- **HTTP contract tests:** `TestClient` over the factory app — health, store/retrieve shapes, empty-tenant, 422 validation — pinning the TS↔Python seam.
- **Eval harness:** minimal LoCoMo-style runner (`arango_memory.eval`) — ingest → query → score **Recall@k + token-F1** — with a smoke dataset and a CI regression gate. **Lite/BM25 only**; lite-vs-full comparison deferred to Step 2 (full mode doesn't exist yet).
- **CI:** `.github/workflows/ci.yml` runs `make ci` (lint + type + test) on a Docker-enabled runner.
- *Resolved along the way:* migrated `add_persistent_index` → `add_index({"type": "persistent", …})` (the former is deprecated).

### Step 2a — Core retrieval ✅ DONE
Vector + RRF + MMR + tiered token budget + mode threading. Delivered:
- **Pluggable embedder** (`embedding.py`): sync `Embedder` Protocol; deterministic `FakeEmbedder` (keyless — tests/sim) and `OpenAIEmbedder`. `get_embedder()` errors if `openai` is selected without a key (no silent degradation).
- **Write-time embeddings** on `memories` (`embedding`/`embedding_model`/`embedding_version`).
- **Lazy Faiss IVF index** (`ensure_vector_index`/`has_vector_index`): builds only once the corpus ≥ `n_lists` (ArangoDB ERR 1555 otherwise; guarded by a doc-count pre-check to avoid a phantom index). Cold start degrades to BM25 (§7); retrieval **self-heals** — the first read after warm-up builds the index.
- **Retrieval pipeline:** parallel BM25 + vector → **RRF fusion** → **MMR diversity** → **tiered token budget** (working/episodic/semantic/reasoning with roll-up). MMR applies in the BM25-only path too, since embeddings live on the docs.
- **Verified:** vector syntax (`add_index type:vector`, `APPROX_NEAR_COSINE`, ≥`nLists` training) probed empirically against 3.12.9.1; 21 tests green (5 embedding + 3 ranking + 2 vector + Step 1's 11).
- *Deferred:* graph expansion → Step 3 (needs entities/edges); HyDE/adaptive gate/caching → Step 2b.

### Step 2b — Full-mode enrichment ✅ DONE
HyDE, adaptive gate, query-hash caching — the lite/full switch is now meaningful. Delivered:
- **Pluggable generator** (`generation.py`): sync `Generator` Protocol; deterministic `FakeGenerator` (scriptable `handler`, keyless — tests/sim) and `AnthropicGenerator` (`claude-haiku-4-5`, system-block prompt caching). `get_generator()` errors if `anthropic` is selected without a key.
- **Adaptive gate** (`should_skip_retrieval`): a memory-less turn when the model is confident no stored context is needed (§9 stage 1).
- **HyDE** (§9 stage 2): embeds a hypothetical answer instead of the raw question; falls back to the raw query when generation is empty, so full mode degrades gracefully to the lite vector path.
- **`QueryCache`**: per-query caching of gate + HyDE results so repeats are free (§16). In-process for now; a durable cache is a later ops concern.
- **Verified:** 34 tests green (4 generation + 6 enrich + 3 full-mode integration + the prior 21). CI stays deterministic via the fake generator (no key).
- *Note:* a *meaningful* lite-vs-full quality comparison needs a real/scripted model → Step 3.5 sim harness.

### Step 3 — Thicken ingestion
Split into four sub-steps (decided rev 8).

#### Step 3a — Extraction → graph ✅ DONE
Pluggable extraction + entity/edge graph + write-time conflict detection. Delivered:
- **Pluggable extractor** (`extract.py`): sync `Extractor` Protocol; deterministic `FakeExtractor` (capitalized-span heuristic, keyless — tests/sim) and `SpacyExtractor` (behind the `extraction` extra). `get_extractor()` factory. **GLiNER/GLiREL + Haiku fallback deferred to 3d** (avoids torch in CI).
- **Schema:** `mentions`/`relates_to`/`produced_by` edge collections, the `memory_graph` named graph, and a unique entity natural-key index `(tenant_id, name, label)`.
- **Entity writes** (`entities.py`): AQL UPSERT (exact dedup + `mention_count`), entity embeddings, idempotent `mentions` (memory→entity) / `produced_by` (entity→episode) / `relates_to` (entity↔entity co-occurrence) edges.
- **Write-time conflict detection** (§8 Stage 3): cosine vs the tenant's entities → ≥ `entity_merge_threshold` (0.9) merge / ≥ `entity_flag_threshold` (0.6) create + flag `needs_review` for Dream State (§13) / else create. Candidate generation is by **ANN** once the tenant warms: a Faiss IVF index on `entities.embedding` (SC-1b) returns the top-k nearest existing entities per write instead of full-scanning the tenant's entities — the fix for the O(N²) ingestion the pooled-corpus run exposed (§23). Below the index's training threshold it falls back to the full scan (fine at small N). The merge/flag decision is unchanged; ANN candidate generation is *approximate* (top-k recall), a deliberate accuracy-for-scale trade, and degrades to the scan on any ANN error. **The ANN path is gated on the *tenant's* entity count, not the collection's** (`ENTITY_RESOLUTION_SCAN_MAX`, 5000): the index is shared across tenants, and `EXPLAIN` on 3.12.9 shows filtered ANN (`EnumerateNearVectorNode` with a pushed-down `tenant_id` `filterExpression`) is not a post-filter of a global top-k. Recall is fine: it widens the search until it finds top-k rows of the tenant. But each candidate is materialized to test `tenant_id`, so the cost grows with 1 / (tenant's share of the collection), i.e. with *other* tenants' entities. Measured at 256-dim with 200 query vectors against a 1.5k-entity tenant: 0.17s at 10k other entities, 1.7s at 100k (4.4s at `nProbe` 4). The exact tenant scan stays flat at ~0.1s (1536-dim: 0.5s at 1.5k entities, 1.9s at 5k). A many-tenant LongMemEval database (~155k entities, ~1.5k/tenant) was OOM-killed on this. `storedValues: ["tenant_id"]` on the vector index removes the per-candidate document fetch (~3× faster) but still scales with other tenants, so it isn't the fix for many small tenants. **It is the fix for one large tenant** (2026-12-22): there the fetch also reads each candidate's 1536-dim embedding, and it was nearly all of the ingest time. The entity index now stores the tenant (migration 3 drops an older index; the next entity write rebuilds it), and a name whose own key is a live entity is resolved by that key, with no vector search. Measured on MuSiQue's shared corpus (one tenant, 51.5k entities, three batches of 25 passages): 105 s → 21 s, with identical entities, mention counts and review flags. The lookup still grows with the tenant, since `ENTITY_VECTOR_N_LISTS` is fixed. The batched ANN query (IN-6) puts each vector's SORT/LIMIT in a **subquery**. At the top level of a nested `FOR` they are global, and the original query returned top-k rows for the *whole* batch. It returns keys only (no DISTINCT over 1536-dim objects), passes `{nProbe: n_probe}`, and runs 64 vectors per round trip, then fetches the distinct rows once for the numpy match. `test_resolution_cost_is_independent_of_other_tenants` and `test_ann_resolution_pool_is_per_query_vector` guard both. A single write (`store()`, the default with `WRITE_BATCH_SIZE=1`) scans through the same embedding cache (PF-1h) and numpy match as the batched path. Before 2026-12-06 it fetched every entity embedding of the tenant on each write and matched in pure Python, so a write cost ~4 s at 4k entities. A 1,466-passage 2Wiki ingest took 55 min before and 18 min after, with identical entity counts at every checkpoint.
- **Idempotency:** extraction runs only on the first store of a turn, so replays don't double-count mentions.
- **Verified:** 45 tests green (4 extract + 7 entities + the prior 34); conflict thresholds tested deterministically via a stub embedder. CI stays torch-free.

#### Step 3b — Graph expansion ✅ DONE
1–2 hop traversal from seed entities over the populated graph, fused into retrieval (§9 stage 4). Delivered:
- **`_GRAPH_QUERY`:** seed memories → entities (`mentions`) → `relates_to` neighbours (0..`graph_hops`) → other memories mentioning them, ranked by minimum hop distance.
- **Fusion:** joins BM25 + vector as a third RRF signal (`source: graph`); seeds are the top hits from the lexical/vector lists. Tenant-scoped; a no-op when a turn produced no entities.
- **Config:** `graph_hops` (default 2, max 3).
- **Verified:** 48 tests green (3 graph-expansion + the prior 45) — connected-memory surfacing, tenant isolation, and the no-entity BM25 fallback.

#### Step 3c — Durable write path ✅ DONE
Async, durable writes so memory failures never block or break the agent turn (§15). Delivered:
- **Queue** (`queue.py`): `WriteIntent` (carries its idempotency `key`), `WriteQueue` Protocol, thread-safe `InProcessQueue` (the seam a Redis/SQS backend slots into later).
- **Worker** (`worker.py`): `WriteWorker` commits via `store()` with exponential backoff (`write_max_retries`, `write_backoff_base`); dead-letters to `failed_writes` on exhaustion; `replay_failed()` re-enqueues. `drain()` (sync, tests) + `start()/stop()` (daemon thread, own DB connection).
- **API**: `/v1/store` enqueues and returns `{status:"queued", episode_id, memory_ids}` (deterministic from the idempotency key; `entity_ids` resolved async). Worker starts/stops in the app lifespan.
- **Naming:** dead-letter collection is `failed_writes` (not `_failed_writes`; ArangoDB reserves `_*`).
- **Verified:** 55 tests (3 queue + 4 worker + the prior 48) — drain commits episode/memory/entities, retry-then-succeed, dead-letter on persistent failure, `replay_failed()`, and the async API round-trip.

#### Step 3d — Procedural + prospective indexing ✅ DONE
Procedural memory (ingestion + retrieval/reuse) and full-mode prospective indexing. Delivered:
- **Procedural** (`procedural.py`): `steps` collection + `TOUCHED` (step→memory) / `TRANSITION` (step→step) edges in `memory_graph` + a step natural-key index. `record_step` UPSERTs by `(tenant, agent, tool_name, outcome)` so a recurring pattern increments `use_count` (the reuse signal), writing `TOUCHED`/`TRANSITION`; `get_steps` lookup (tenant/agent-scoped, most-reused first).
- **Async path**: `StepIntent` joins `WriteIntent` on the durable queue; the worker dispatches by type (dead-letter/replay handle both).
- **Prospective** (`prospective.py`): full-mode `store()` generates hypothetical future questions (Step 2b generator) into `memories.prospective_queries`; the search view indexes the field and BM25 matches it — a memory becomes findable by a question it answers.
- **API**: `POST /v1/step`, `GET /v1/steps`.
- **Verified**: 62 tests (4 procedural + 2 prospective + 1 API step + the prior 55) — reuse/use_count, `TOUCHED`/`TRANSITION`, tenant scope, prospective findability, async step round-trip.

#### Step 3e — Heavy extraction tier ✅ DONE
GLiNER/GLiREL zero-shot NER + typed relation extraction and the Haiku fallback (§8 Stage 2), all behind the `Extractor` Protocol (extended additively with `extract_relations`). Delivered:
- **`GlinerExtractor`** (tier B): GLiNER NER + GLiREL typed relations; NER model + relation function injectable → tested with deterministic fakes (torch stays out of CI, behind the `extraction` extra).
- **`HaikuExtractor`** (tier C): entities + typed relations as JSON via a `Generator`; keyless in CI via `FakeGenerator`; one cached LLM call serves both `extract`/`extract_relations` (§16).
- **`LayeredExtractor`**: the A→B→C chain — spaCy → GLiNER fill → escalate to Haiku only when the cheap tiers yield `< extraction_escalate_below` entities.
- **Typed relations in the graph**: `write_entities` writes the typed `relates_to` label when present, else co-occurrence `associated_with` (typed written first; idempotent edge key).
- **Explicit `valid_time`** (`ingest/temporal.py`): deterministic keyless date parsing → `valid_time`/`valid_time_explicit` on entities + typed edges (closes the Step 4→3e deferral).
- New config (`extraction_provider` += `gliner|haiku|layered`, label/threshold knobs); `glirel` in the `extraction` extra (not `dev`); 10 keyless, torch-free tests.

### Step 3.5 — Agentic simulation harness (real-data validation)
Robust real-data validation of the end-to-end product — an agentic Vercel app using ArangoDB for both memory and actions (§22 "Agentic simulation harness"). Split into 3.5a (deterministic harness) and 3.5b (reference app).

#### Step 3.5a — Deterministic sim harness ✅ DONE
CI-friendly, keyless regression gate (`arango_memory/sim/`). Delivered:
- **Runner** (`runner.py`): `run_scenario` plays a multi-session agent loop with interleaved tool calls against the core's HTTP surface (`/v1/store`, `/v1/step`, `/v1/retrieve`) over a decoupled `HttpClient` Protocol (FastAPI `TestClient` satisfies it). Stubbed models → deterministic. Scoring reuses `eval` metrics.
- **Scenario** (`scenario.py` + `tests/data/sim_scenario.json`): multi-session conversation + tool calls + cross-session QA.
- **Gate** (`tests/test_sim.py`): asserts cross-session **recall** (lite + full), **procedural** memory + `use_count` reuse + `TOUCHED`/`TRANSITION`, graceful **write-failure degradation** (§15), and tenant **isolation**.
- **Placement deviation:** lives at `arango_memory/sim/` (mirroring `eval/`), not root `sim/` (§3), reusing the testcontainers fixtures; runs in the existing `make ci`.
- *Boundary:* a true lite-vs-full quality delta needs a real model → 3.5b.

#### Step 3.5b — Reference app + adapter tool-trace capture ✅ DONE
Adapter procedural capture + a runnable reference agent. Delivered:
- **Adapter** (`@arango-memory/vercel`): captures completed tool calls — pairs `tool-call` + `tool-result` parts from the current turn of the prompt (deduped by `toolCallId`, chained via `prev_step_key`) → `POST /v1/step`; outcome from the result output type (`error-*` → failure). Best-effort/non-blocking; one-call lag is inherent to the LanguageModel middleware layer.
- **vitest** unit tests (mocked fetch + fake model): retrieve/inject, memory-less degradation, store, tool capture (success/failure, dedup, chaining).
- **CI**: new `adapter` job (typecheck + build + test) alongside `core`.
- **`examples/vercel-agent/`**: a minimal `generateText` loop wrapping `arangoMemory` with a `weather` tool — the manual/nightly end-to-end check (adapter → core → ArangoDB), typechecked against `ai@7` + `@ai-sdk/anthropic@4`. Closes the Step 0 deferred live-turn item.

#### Step 3.5c — Memory Dungeon (Next.js reference app) ✅ DONE (Standard scope), since removed
> The app was removed in December 2026 (last in `bce8d05`); this step is kept as build history. The
> reference UI is now `examples/diligence-room`.

The reference UI is **Memory Dungeon** (`examples/dungeon/`): a text-adventure where the world persists across sessions and the **NPCs lie** — catching a lie is the backend's bi-temporal supersession + conflict detection made playable; the map is the knowledge graph; tool calls are procedural memory. Built on Next.js (App Router) + the Vercel **AI SDK** (`streamText` + tools + `useChat` generative UI) + the shipped `arangoMemory()` middleware, in Vercel's Geist aesthetic (dark "candle-lit" + light "dashboard white", both in the locked mockup `docs/mockups/dungeon-ui.html`). **Standard scope** (3.5c-0 scaffold → 3.5c-3 lie engine) complete; host decided later (built against `CORE_URL` + docker-compose).
- **3.5c-0 — scaffold** ✅ App shell, locked dual theme, typed core client (`lib/core.ts`), `/api/health`, `docker-compose.yml` (ArangoDB + core via the existing `core/Dockerfile`); new **`dungeon` CI job** (typecheck + build).
- **3.5c-1 — playable loop** ✅ `/api/chat` runs `streamText` over a `gateway()` model **wrapped with `arangoMemory()`** (retrieve+inject, durable store, procedural-step capture); three tools — `look`/`move`/`take` (`ai` `tool()` + zod) — validate against a static seed world (`lib/world.ts`) and persist each fact to the core (best-effort, §15). The `useChat` client (`DungeonGame.tsx`) tracks `{roomId, inventory}` (localStorage, sent per request via `sendMessage` `body`), folds tool outputs back into state, and renders DM narration / player lines / tool notes. Keyless `vitest` world tests added to the `dungeon` CI job. Verified `next build` + `tsc` + tests clean.
- **3.5c-2 — generative UI + map** ✅ Tool outputs render as **generative-UI cards** (`components/cards.tsx`): a `RoomSceneCard` (per-room procedural art tint + description + exit/item chips) for `look`/`move`, and a pickup note for `take`, interleaved with the DM's serif narration. The **map pane is the live knowledge graph** (`DungeonMap.tsx` ← `/api/graph` ← `lib/graph.ts` `buildGraph`): entities are classified as **rooms** (matched to known room names → prominent, labelled, current-room highlighted) vs **lore** (faint strays the extractor caught), with `relates_to` edges fetched for room nodes (deduped) and a stable deterministic ring layout + CSS edge-draw/node-fade. Refetches after every turn. Keyless `vitest` graph tests (classification, edge dedup). Built on existing `/v1` endpoints — no core change. *(Refinement, rev 33: the room card's art panel is now a **memory glimpse** — a per-room subgraph (`roomMemory`) drawn as the room node + its remembered neighbours, an honest window into the graph instead of a decorative tint; the graph fetch is lifted to `DungeonGame` and shared by the map + cards.)*
- **3.5c-3 — the lie engine** ✅ NPCs with claims (`lib/world.ts`) — `talk(npc)` persists testimony + mints a claim entity per claim (via `seed`); `confront(npc, about)` resolves the claim, checks **exposability** (player holds the refuting item *or* heard the contradicting claim), and on a caught lie **supersedes the false fact** in the core (seeds the corrected fact, then the new endpoint). The **Dossier** (`Dossier.tsx`) computes, from world + game state, **trust meters** (drop sharply when caught lying) and a **Contradiction Ledger** (pending = exposable, caught = confronted → strikethrough + `superseded · valid_time invalidated`); the superseded lie entity then vanishes from the live map on the next refetch — bi-temporal supersession made visible. Two small **additive core endpoints**: **`POST /v1/supersede`** (`{new_key, old_key}`, write-only ABAC, wraps `lifecycle/conflict.supersede`) and `conflict_with` added to the entity projection (pytest-covered; **153 core tests**). Keyless `vitest` lie-engine tests (exposability, ledger, trust). This completes the **Standard scope**.

- **Graph Explorer tab** ✅ (rev 34) A dedicated `/graph` route (a **Play · Graph** tab) that visualizes the tenant's full **semantic graph** from ArangoDB with **React Flow** (`@xyflow/react`) + **elk** force layout. New additive core read **`GET /v1/graph`** (`graph_api.py`): entities (incl. **superseded**, carrying `invalid_at`) + `relates_to`/`Supersedes` edges, embeddings excluded (§17), pytest-covered (**156 core tests**). Themed `EntityNode` (Geist pill; superseded → struck/dim, `needs_review` → amber ring); pan/zoom + minimap; **click-to-inspect** drawer (label, `valid_time`, status, mentions), **edge-type filter** (per relationship), **supersession toggle** (show/hide `invalid_at` entities + `Supersedes` — the before/after-the-lie view), and **search/center**. Pure transforms (`lib/explorer.ts`) unit-tested keyless. The room-scoped mini-map stays in the play view.

- **Direct-provider fallback** ✅ (rev 35) `lib/model.ts` `resolveModel()` — prefers the AI Gateway, but when `AI_GATEWAY_API_KEY` is unset and `ANTHROPIC_API_KEY` is present it calls Anthropic directly (`@ai-sdk/anthropic`), so the dungeon is play-testable without a Gateway account. Pure `chooseProvider()` selection unit-tested keyless.

- **Dungeon dreams (Dream State)** ✅ (rev 36) New additive core read **`POST /v1/dream`** (write-only ABAC) wrapping `lifecycle/dream.run_dream_state` — reviews flagged/well-attested entities, confirms conflicts → supersede, distills summaries, with the circuit breaker; returns a `{reviewed, superseded, consolidated, cleared, breaker_tripped}` report. pytest-covered (**158 core tests**). A **✦ dream** button in the play header ("the keep dreams") POSTs `/api/dream`, shows the report as a transient toast, and refreshes the graph; a **Vercel Cron** route (`/api/cron/dream` + `vercel.json`, daily) runs it automatically on deploys. With a real background model on the core (`ANTHROPIC_API_KEY`) the Haiku conflict-confirm + distillation are exercised; with the keyless default it still reviews + clears.

- **OG share cards** ✅ (rev 37) `app/api/og/route.tsx` renders a shareable "Dungeon Run" image (1200×630) via **`next/og`** `ImageResponse` (built into Next, no dep) — entities/relations counted live from the core (`GET /v1/graph`) + items/lies/room from the client run. A **⧉ share** button (play header) opens it with the current stats (`lib/share.ts` `buildShareUrl`, unit-tested). Renders locally; no external service.

- **Feature toggles (Edge Config)** ✅ (rev 38) `lib/flags.ts` — all features **off by default**; opt in via env (`SCENE_ART`, `DUNGEON_HINT`) or override at runtime via **Vercel Edge Config** (a `dungeon` key, read only when `EDGE_CONFIG` is set; `@vercel/edge-config` dynamically imported). `GET /api/flags` exposes them to the client. First knob: **`hint`** — when on, the chat route appends a hint instruction to the DM system prompt (off → prompt unchanged). Pure `flagsFromEnv` unit-tested.

- **Scene art** ✅ (rev 39) `GET /api/scene?room=` — gated behind the `sceneArt` flag: generates a dark-fantasy room image (`experimental_generateImage`, OpenAI image model) and caches it in **Vercel Blob** (keyed by room slug, generated once), returning the URL. Heavy deps (`ai`/`@ai-sdk/openai`/`@vercel/blob`) are **dynamically imported** so they stay inert when off; returns `204` (cards keep the memory glimpse) unless the flag + `OPENAI_API_KEY` + `BLOB_READ_WRITE_TOKEN` are all set. `RoomSceneCard` uses the image as the card backdrop (with a scrim) under the memory-glimpse constellation when enabled. Pure `roomSlug`/`scenePrompt` unit-tested.

**Step 3.5c Showcase follow-up is complete** — every deferred item shipped as a config-gated toggle (Cron dreams, OG cards, feature flags/Edge Config, scene art), all off by default.

The *full* benchmark run still completes at Step 7; this milestone establishes the harness and its regression gates.

### Step 4 — Lifecycle
Split into three sub-steps (decided rev 14).

#### Step 4a — Memory decay ✅ DONE
Episodic decay + spaced repetition (`lifecycle/decay.py`). Delivered:
- **Lazy decay** (since replaced in ranking by bounded recency — see §11 Episodic Memory): `effective_strength = strength · exp(-λ · Δdays)` applied as a ranking multiplier in retrieval (recency/access boost, §9 stage 5) — always fresh, no batch. Folded into the **BM25 + graph AQL arm SORTs** (rev 48) so freshness shapes candidate *selection* (pool membership), plus a uniform post-fusion pass for final magnitude; the vector arm stays index-pure (`APPROX_NEAR_COSINE` can't combine without losing acceleration), reached via the post-fusion pass.
- **Scheduled sweep** (since replaced by the supersession-gated sweep — see §11 Episodic Memory): `decay_sweep` soft-deprecates memories below `decay_floor` (`invalid_at`; never deletes). Callable now; scheduling is an ops concern (Step 7). `POST /v1/decay` runs it for one tenant (write; `consolidate` for agent-bound keys; `dry_run`; rate and floor are server settings).
- **Spaced repetition**: surfaced memories get `accessed_at` reset + `access_count++` (Δt → 0).
- **Config**: `decay_lambda`, `decay_floor`. **Verified**: 70 tests (3 decay + prior 67) — recency ranking, access refresh, sweep soft-deprecation.
- *Deferred*: working-memory type + session TTL + SCM 7-item cap (separable feature).

#### Step 4b — Bi-temporal + Supersedes ✅ DONE
Conflict-resolution foundations (§5, §12), machinery-only. Delivered:
- **Bi-temporal fields**: entities + all edges carry `valid_time` (= ingestion_time), `valid_time_explicit` (false), `invalid_at` (null); edges also carry `weight` (1.0).
- **Supersedes**: new edge collection + `lifecycle/conflict.py:supersede(new_key, old_key)` — writes `Supersedes` (new→old) + soft-deprecates `old` (`invalid_at`), idempotent.
- **Conflict-aware traversal**: graph expansion filters `entity.invalid_at`/`related.invalid_at`, so a superseded entity no longer bridges the graph.
- **Verified**: 74 tests (4 + prior 70). *Deferred*: `needs_review` consumption → 4c (with confirmation); explicit temporal parsing → 3e (**done**, Rev 28); EWA `weight` → later.

#### Step 4c — Consolidation + Dream State ✅ DONE
Threshold-driven consolidation pass (§13) — completes Step 4. Delivered:
- **`lifecycle/dream.py:run_dream_state`**: reviews flagged (`needs_review`) + well-attested (`mention_count ≥ threshold`) entities; two-phase (decide → circuit-breaker → apply).
- **Conflict confirmation** (consumes `needs_review`): the model is shown the flagged entity and its `conflict_with` target, each with the latest 5 memories that mention it, and asked whether they are one thing. `SAME` ⇒ merge the weaker into the stronger (§12) + clear; `DIFFERENT` ⇒ clear. When the memories don't settle it, it is told to keep them apart, since a merge has no undo. Two names that state different sums of money or percentages (`$2M annually`, `$1.4M`) are cleared as distinct without a model call.
- **Distillation**: well-attested entities get a one-sentence `summary` + `consolidated_at` (new entity fields). `summary_source` fingerprints what the summary was made from (model, prompt, memories), so an unchanged entity is skipped; a reply cut off at the token limit is not stored.
- **Failed model calls**: one costs only its own entity. The rest is applied, then the error is raised; the next run does what is left.
- **Circuit breaker**: halts the whole run (applies nothing) if planned supersessions exceed `dream_breaker_threshold` (poisoning safeguard).
- **Verified**: 78 tests (4 + prior 74). *Deferred*: GAM session-topic trigger (separable); callable pass — scheduling → ops/Step 7; multi-tenant = caller iterates.

### Step 5 — Security
Split into two sub-steps (decided rev 17).

#### Step 5a — PII redaction + WORM ✅ DONE
Write-path security (§17). Delivered:
- **PII redaction** (`security/redact.py`): conservative regex for email/SSN/card/API-keys/bearer → typed placeholders, always on; a full-mode generator pass for contextual PII. Applied in `store()` **before** anything is hashed/persisted, so the original is never stored.
- **WORM** (`security/worm.py`): `worm_guard`/`WORM_COLLECTIONS`/`WormViolation` — client-layer enforcement primitive for insert-only `episodes`.
- **Config**: `redact_pii`. **Verified**: 84 tests (6 + prior 78).
- *Note*: embedding encryption-at-rest is a DB-deployment concern (would break vector search if app-level), not built here.

#### Step 5b — Right-to-be-forgotten + ABAC ✅ DONE
Access/deletion security (§17) — completes Step 5. Delivered:
- **`security/forget.py`**: `forget(tenant_id, agent_id?)` soft-deletes (sets `invalid_at` on the subject's memories + entities); `purge(tenant_id, agent_id?)` hard-deletes vertices + touching edges (episodes via the sanctioned WORM bypass) and drops the vector index (self-heal rebuilds). `drop_vector_index` added to the schema module.
- **API**: `POST /v1/forget` (soft-delete, write-only); `purge` stays an ops callable.
- **ABAC**: `store`/`step`/`forget` require `access_level == "write"` (else `403`); `retrieve` allows read. Adapter already ABAC-compliant (3.5b).
- **Verified**: 90 tests (6 + prior 84).

### Step 6 — Observability
Split into two sub-steps (decided rev 19).

#### Step 6a — Telemetry facade + core instrumentation ✅ DONE
OTEL spans (no-op default) + `MemoryMetrics` emitter (§18). Delivered:
- **`telemetry/`**: `MemoryMetrics` (`on`/`emit`/`clear` + singleton `metrics`) and `span(name, **attrs)` (otel-api, no-op without a configured provider).
- **Instrumented**: `retrieve` (`memory.retrieve` span + `retrieval` event: duration_ms/results_k/tokens_injected/mode; + try/except → empty + `degraded` event, completing core-side §15 read-degradation); `store` (`memory.write` span + `write` event); worker `write{dead_lettered}`.
- **Verified**: 95 tests (5 + prior 90), incl. an OTEL span asserted via an in-memory exporter.
- *Follow-on shipped (rev 45)*: OTEL **meter instruments** — counters/histograms (`memory.*`) recorded centrally from `metrics.emit(...)`, so every emit site feeds any otel backend with no call-site changes (no-op without a `MeterProvider`).

#### Step 6b — Lifecycle metrics ✅ DONE
Remaining §18 metrics via the 6a facade — completes Step 6. Delivered:
- **Counters**: `decay{pruned}` (sweep), `consolidation{promoted,superseded,cleared,breaker_tripped}` (Dream State), `conflict{detected}` (write-time detection).
- **Cache hit-rate**: `QueryCache` tracks hits/lookups + `hit_rate`, emits `cache{hit,hit_rate}`. (Dedicated *embedding* cache + its hit rate = future feature.)
- **Graph gauge + stats**: `stats(db, tenant_id)` per-tenant counts + `graph` gauge; `GET /v1/stats` (implements the §19 `stats` contract).
- **Verified**: 101 tests (6 + prior 95).

### Step 7 — Hardening + ops
Split into three sub-steps (decided rev 21); the final v1 step.

#### Step 7a — Migration runner ✅ DONE
Versioned schema migrations on top of the idempotent baseline (§6). Delivered:
- **`schema/migrations.py`**: `Migration(version, name, apply)` + `MIGRATIONS` registry + `run_migrations(db)` — `meta` collection tracks `schema_version`; pending migrations apply in order, exactly once.
- **Wiring**: `ensure_schema` runs migrations after the baseline. `MIGRATIONS` empty at v1; future changes register a `Migration`.
- **Verified**: 105 tests (4 + prior 101).

#### Step 7b — Ops CLI ✅ DONE
`python -m arango_memory.ops <cmd>` (`ops.py`) — admin/destructive, off the HTTP API. Delivered:
- `vector-rebuild` (`rebuild_vector_index`): drop + recreate the Faiss index.
- `embeddings-migrate` (`migrate_embeddings`): re-embed only stale docs (`embedding_version != current`) across memories + entities, then rebuild — idempotent.
- `replay` (`replay_dead_letters`): re-enqueue + drain `failed_writes`.
- Importable functions + thin argparse dispatch (env-driven connection). **Verified**: 109 tests (4 + prior 105).

#### Step 7c — Full benchmark runner ✅ DONE
LoCoMo benchmark runner/CLI (`eval/benchmark.py`) — completes Step 7 and the v1 sequence. Delivered:
- `run_benchmark` aggregates per-sample evals → overall Recall@k / mean token-F1 / mean tokens-injected + a per-category (**Deducible**) breakdown; `_evaluate_targets` compares to §23 (F1 ≥ 0.65, tokens/turn ≤ 1500, recall floor).
- CLI `python -m arango_memory.eval.benchmark <dataset> [--mode] [--k]` prints a report and exits nonzero below targets.
- Real LoCoMo data = manual/nightly BYO run; tested on the smoke slice. Hallucination/Noise-Reduction (answer + judge) out of scope.
- **Verified**: 113 tests (4 + prior 109).

---

> ✅ **v1 build sequence complete (Steps 0–7).** v2: **all §21 adapters shipped** — MCP server, LangChain/LangGraph, and CrewAI — plus **Step 3e** (heavy extraction tier) and **Step 3.5c** (Memory Dungeon reference app, Standard scope). The **Step 3.5c Showcase follow-up is also complete** (dreams Cron, OG cards, Edge Config flags, scene art — all config-gated). The project is feature-complete against the spec.

### Roadmap & backlog

> The v1 build sequence, v2 (§21 adapters + G-Memory tiers, entity API, Step 3e),
> and Step 3.5c (Memory Dungeon + Showcase) are all **shipped** — the project is
> feature-complete against the spec. Everything below is enhancement/hardening
> work, **not gaps**. This is the single, prioritized source of future direction.

**Shipped from this list:** ✅ **Corroboration count + source reliability → belief**
(rev 41). `confidence` stays the source prior (observed 1.0 / seed 0.6); a new
**`belief`** = `confidence × (1 − (1−base)^reliability_sum)` blends corroboration
(each independent episode adds its `source_reliability` to `reliability_sum`) with
source trust. Entities accumulate it on every corroborating write; **`relates_to`
edges gained a corroboration counter** (UPSERT-increment, once per pair per
episode); Dream State uses belief as the **conflict-resolution tiebreaker** (the
better-attested entity survives); belief boosts the **graph retrieval signal**;
and `belief`/`corroboration` are surfaced in `/v1/entity`, `/v1/entities`, and
`/v1/graph`. `store(source_reliability=…)` + `POST /v1/store {source_reliability}`
thread the per-source trust. (§8/§12)

✅ **Graph-algorithmic salience — PageRank centrality** (rev 42). **Note:** ArangoDB
**removed Pregel in 3.12**, so centrality is computed **in-process** — a short
PageRank power-iteration (`lifecycle/salience.py`) over the tenant's small entity
subgraph (no Pregel, no license, keyless-testable). `POST /v1/salience` recomputes
+ persists normalized `centrality` (0..1, hub = 1.0); it boosts the **graph
retrieval signal** (max of belief/centrality) and is surfaced in `/v1/entity`,
`/v1/entities`, `/v1/graph`. The dungeon recomputes it on "✦ dream" and sizes
Graph-Explorer node dots by it.

✅ **Core API reference** (rev 43) — [`docs/api.md`](api.md) documents the full
`/v1` HTTP contract (every endpoint, request/response, ABAC, conventions) + the
in-process Python surface + the pluggable providers.

✅ **Operations runbook + per-adapter guides** (rev 44) — [`docs/ops.md`](ops.md)
(run targets, env config, durable write/dead-letter `replay`, scheduled jobs,
vector index, observability, security/forget, schema) + [`docs/adapters/`](adapters/)
(index + one guide each for Vercel AI SDK, LangChain/LangGraph, CrewAI, and the MCP
server).

✅ **OTEL meter instruments** (rev 45) — counters + histograms (`memory.*`:
writes/retrievals + their latency/result/token histograms, degraded, conflicts,
decay, consolidation, cache) recorded centrally inside `metrics.emit(...)`, so all
existing emit sites feed any OpenTelemetry backend (Prometheus/Datadog/Grafana)
with no call-site changes. No-op without a configured `MeterProvider` (keyless CI).

✅ **Graph community detection** (rev 46) — deterministic **label propagation**
(`lifecycle/community.py`) over the tenant's `relates_to` subgraph (in-process,
keyless, like centrality; no Pregel). `POST /v1/community` recomputes + persists a
dense integer `community` label per entity (surfaced in `/v1/entity`,
`/v1/entities`, `/v1/graph`). It **scopes Dream State review**: the conflict-confirm
+ supersede is skipped for a flagged pair in **different** communities (structurally
distant → unlikely the same real-world entity), with a no-op fallback when either is
unlabeled — so prior behavior is preserved until a community pass runs.

✅ **Dungeon community coloring** (rev 47) — the Graph Explorer hues each entity
dot by its `community` label (deterministic golden-angle HSL via `communityColor`),
a sibling to the centrality node-sizing cue; superseded/review keep their status
colors. The ✦ dream flow (and the nightly cron) recompute communities **before**
dreaming so the Dream State scoping gate engages. Always-on, like the centrality cue.

✅ **Ontology evolution** (rev 49, flag-gated v2 research) — `lifecycle/ontology.py`
groups `associated_with` co-occurrence edges by endpoint **label-pair**, and (when
`ontology_evolution` is on) asks the generator to name the relationship a recurring
cluster (≥ `ontology_min_support`) represents, recording a **proposal** in the new
`ontology_proposals` collection — it never mutates the graph on its own. Human-in-loop
API: `POST /v1/ontology/scan` (propose), `GET /v1/ontology/proposals` (review),
`POST /v1/ontology/approve` (relabel the tenant's matching `associated_with` edges to
the proposed type — a scoped data migration; edge "types" are attribute values, not
collections) / `…/reject`. Off + 404 by default; keyless (the Fake generator proposes
nothing).

✅ **Dungeon ontology-review UI** (rev 50) — a **Play · Graph · Ontology** tab
(`/ontology`) surfaces `ontology_proposals` for one-click **approve/reject** (the
human-in-loop step), with a "✦ scan bonds" button to trigger a proposal pass. Reads
through `/api/ontology` → the core's flag-gated endpoints; when `ONTOLOGY_EVOLUTION`
is off the core 404s and the tab shows a disabled note. Closes the ontology feature
end-to-end.

✅ **Working-memory tier** (rev 51) — a session-scoped `working` memory type
(`store(memory_type="working")` / `POST /v1/store`): `expires_at` + a TTL index on
`memories.expires_at` auto-expire it (episodic stores `null` → ignored), the SCM cap
(`working_capacity`, default 7) promotes the oldest overflow back to `episodic`, and
working scratch mints no entities. Retrieval's existing working tier routes the hits.
`memory_type` threads the durable queue → worker. See §11.

✅ **GAM session-topic trigger** (rev 52) — `store()` tracks a per-session running
`topic_embedding` (new `sessions` collection, EWA-blended); when a turn's cosine drops
below `topic_shift_threshold` (0.7) it **flushes the working buffer to episodic** and
flags the session `consolidation_due` (emits a `topic_shift` metric). Signal-only +
inline (reuses the already-computed turn embedding); Dream State stays a separate pass.
See §13.

✅ **EWA edge weights** (rev 53) — `relates_to` edge `weight` is now a recency-decayed
exponentially-weighted average updated in the `_RELATE` upsert (was a constant 1.0):
`α·1 + (1−α)·OLD.weight·exp(−λ·Δt)` (seed α). The graph retrieval arm folds the mean
bridging-edge weight into the bridge salience (`MAX(belief, centrality, weight)`) so
recently-confirmed relations rank higher (§12), and it's surfaced in `/v1/graph` edges.

✅ **Dedicated embedding cache** (rev 54) — a process-level per-tenant LRU
(`embedding_cache.py`, `embed_cached()`) memoizes `embed(text)` so recurring entity
names, repeated queries, and idempotent replays skip the provider. Keyed by
`(tenant_id, model, version, dimensions, text-hash)` (per-tenant = §24 timing-attack
defense); distinct from the HyDE/gate `QueryCache`. Exposes `hit_rate` + an
`embedding_cache` metric (+ OTEL meter). See §16.

✅ **Hallucination / Noise-Reduction eval** (rev 55) — `eval/halu.py` adds the full
agent-loop harness the deterministic LoCoMo runner couldn't: retrieve →
`generate_answer` → `judge_answer`, with an injectable generator + judge (keyless in
CI, Haiku for real). Reports **Hallucination Rate** (unsupported claims) +
**Noise-Reduction Rate** (stayed focused on the relevant fact); report-only with
optional `--max-hallucination` / `--min-nrr` gates. CLI mirrors `benchmark.py`. See §23.

✅ **Lazy decay at query time** (rev 48) — the Ebbinghaus multiplier
`strength·exp(-λ·Δt)` is folded into the **BM25 + graph retrieval arm SORTs** in
AQL, so freshness shapes candidate *selection* (pool membership), not only the
post-fusion reorder it already did. The vector arm stays index-pure
(`APPROX_NEAR_COSINE` must be the sole sort or it loses index acceleration), reached
by the retained uniform post-fusion pass that weights final magnitude (RRF discards
per-arm score magnitude). The scheduled `decay_sweep` remains for hard `invalid_at`
soft-deprecation.

#### Prioritized (next up)

*Empty — all prioritized items shipped. Promote from the backlog as needed.*

#### Backlog (unprioritized)

- **Real-data benchmark run (LoCoMo)** — the harnesses exist ([benchmark.py](../core/src/arango_memory/eval/benchmark.py),
  [halu.py](../core/src/arango_memory/eval/halu.py)); this is the BYO-dataset run + the
  glue around it (§23):
  - ✅ **Dataset converter** `eval/locomo_convert.py` (rev 70) — maps real LoCoMo
    (`session_N` keys, `evidence`/category codes) → our `load_dataset` schema. Derives
    `gold_fact` from the **cited evidence turn** (not the synthesized answer, or Recall@k
    is unfairly punished by paraphrase); maps category codes → single/multi-hop/temporal;
    **adversarial (cat 5) + evidence-less Qs excluded + counted**. Unit-tested on a
    schema fixture; `locomo10.json`/converted output are gitignored. Still: hand-verify
    ~10 converted samples before trusting a run.
  - **Real providers**: `EMBEDDING_PROVIDER=openai` (+ key); full mode + halu need
    `GENERATION_PROVIDER=anthropic` (+ key); a real ArangoDB with the vector index
    trained (LoCoMo crosses `VECTOR_N_LISTS`).
  - **Run + interpret**: lite first (isolates retrieval), then full + halu. Treat
    **Recall@k + tokens-injected** as the primary signals; top-hit token-F1 reads low
    on synthesized answers, so report it as directional. Watch the per-category
    breakdown (multi-hop/temporal vs single-hop).
  - **Repeatability**: `make benchmark` target + `docs/benchmarking.md` (acquisition +
    license note — LoCoMo is BYO/externally licensed, **never commit it**; gitignore
    `eval/datasets/*.json`). Optional: capture core-retrieval p99 latency (§23 targets)
    — the runner doesn't time it yet.
  - First move: converter + a hand-verified 10-sample lite run on real embeddings,
    before spending on full-mode LLM calls. Keyless-testable on a synthetic
    LoCoMo-shaped fixture so the converter lands CI-green without the real dataset/keys.

- **Hardening → deployable service.** The core is feature-complete but carries the
  keyless/demo posture; these turn it production-ready. Suggested order:
  **auth → durable queue → index/latency audit.**
  - **Tier 1 — security + reliability (gates deployability):**
    - ✅ **Authentication** (rev 56) — static **bearer API keys** (`security/auth.py`,
      `API_KEYS` config: `key → {tenant_id, scope}`). Open by default (keyless
      dev/CI/demo); when configured, `/v1` requires `Authorization: Bearer <key>`
      (`401`/`/health` exempt) and `tenant_id` + `access_level` are **derived from the
      verified key**, not the body (`403` on tenant mismatch / read-key write), closing
      the self-assertion hole. Threaded through the Vercel / dungeon / MCP clients.
      *(JWT/OIDC is the follow-on below.)*
    - ✅ **JWT / OIDC authentication** (rev 71) — `jwt_auth.verify_jwt` validates a
      signed token from an external IdP (JWKS, RS256 allowlist, `exp`/`nbf`/`iss`/`aud`,
      claims → tenant/scope) and yields the same `Principal`; `require_principal`
      dispatches JWT-or-static so it coexists with bearer keys. Fail-closed (a JWKS
      error is `401`); revocation by expiry only (short-TTL — no denylist). Hardening
      tests cover `alg:none`/non-allowlisted-alg rejection, JWKS-unreachable, clock-skew
      leeway, and JWT-path multi-tenant isolation (crafted tenant claim → `403`).
    - ✅ **Rate limiting + request-size caps** (rev 58) — a `Content-Length` middleware
      rejects bodies over `MAX_REQUEST_BYTES` (1 MiB, on) with `413`; a `rate_limit`
      dependency (after auth) throttles per tenant / IP over `RATE_LIMIT_PER_MINUTE`
      (`0`=off, opt-in) with `429`+`Retry-After`. In-process by default; **set `REDIS_URL`
      for one shared cross-instance budget** (rev 73, `RedisRateLimiter`, fail-open).
    - ✅ **Durable queue** (rev 57) — `ArangoQueue` (a `write_intents` collection)
      behind the `WriteQueue` Protocol, selected by `WRITE_QUEUE_BACKEND=arango`:
      claim→ack leasing survives a crash between accept and commit (redelivers on
      lease expiry; at-least-once, idempotency-safe). `memory` stays the dev/CI
      default. **Redis/SQS** remain drop-in adapters behind the same Protocol.
    - ✅ **Multi-instance** (rev 59) — the API is stateless; run N instances over a
      shared `arango` queue + DB (exclusive-locked `claim` prevents double-processing).
      The rate limiter + embedding cache are per-instance by default; **`REDIS_URL`**
      shares them across instances (rev 73 — global limiter budget + shared embedding
      cache, both fail-soft). The query cache + `/health` latency window stay
      per-instance. Documented in ops.md.
    - ✅ **Structured logging + correlation IDs** (rev 59) — stdlib JSON/text logs
      (`LOG_FORMAT`/`LOG_LEVEL`) on the `arango_memory` logger; a `RequestLogMiddleware`
      assigns/echoes `X-Request-ID` and access-logs each request; every line (incl.
      worker dead-letter + degraded retrieve) carries `request_id` + `tenant` via
      contextvars. No new dependency. (§18)
  - **Tier 2 — performance & correctness:**
    - ✅ **AQL index audit** (rev 60) — persistent scope indexes back every hot-path
      `tenant_id`/`agent_id`/`invalid_at` filter (memories/entities/episodes/
      write_intents/ontology_proposals); `python -m arango_memory.ops explain` EXPLAINs
      the hot queries and flags any full collection scan.
    - ✅ **Latency percentiles** (rev 61) — an in-process `LatencyRecorder` keeps a
      rolling window of recent op latencies and reports p50/p95/p99 per mode
      (`retrieval.lite`/`.full`/`write`) on `/health.latency_ms`, so tail latency is
      checkable against the §23 targets without an OTEL exporter (the duration
      histograms still feed one when configured). Per-instance window.
    - ✅ **Batch embedding** (rev 62) — a write's distinct entity names are embedded in
      one `embed_batch` provider call via `embed_batch_cached` (cache-aware: only
      misses are sent, per-name hit/miss metrics preserved), instead of one call per
      name. Collapses N provider round-trips per write to ≤1.
  - ✅ **Tier 3 — testing depth** (rev 63–65): concurrency / multi-tenant isolation under
    load (§22); failure injection (embedder outage → BM25-only, DB-unreachable write →
    dead-letter + replay); authz breadth (cross-tenant `403` across every tenant-scoped
    read, `test_auth.py`); a deterministic perf-regression gate (≤1 embed batch/write, AQL
    arm count doesn't grow with the corpus, `test_perf_invariants.py`); FakeEmbedder
    decoupling (shared `StubEmbedder` with explicit geometry for the entity-merge and
    topic-shift threshold bands).
  - ✅ **Tier 4 — release & DX** (rev 66–69): semver + CHANGELOG; FastAPI `/docs` (OpenAPI)
    surfaced (tagged routes, public even under auth); a sample OTEL collector + Grafana
    dashboard (`deploy/observability/`); a **gated release pipeline** (`release.yml`) that
    builds the core wheel + `@arango-memory/vercel` tarball + container image with a
    CycloneDX SBOM + dep-scan each — publishing no-ops until registry credentials are
    added (machinery in place, nothing pushed). Full package metadata + MIT `LICENSE`.

### Production-readiness punch list (rev 74)

A full assessment (2026-06-19) found the project **production-*grade* but not yet
production-*proven***: the engineering (durability, multi-tenant isolation, auth,
observability, graceful degradation) is complete and verified green (306 tests, mypy
`--strict`, ruff, secret scan), but two things stand between it and a confident
"production ready" sign-off — **empirical validation** and a **deploy-hardening pass**.
Open items, prioritized:

- **P1 — material for sign-off:**
  - **Prove the §23 targets on real data.** F1 ≥ 0.65 / Recall@k / tokens ≤ 1500 and the
    latency p99s (core ≤ 200ms, lite ≤ 250ms) have only run on the smoke slice; the perf
    gate is *structural* (call-count invariants), not wall-clock. Do the BYO LoCoMo run
    (`eval/locomo_convert` → `eval/benchmark`, §23) + a real latency measurement on a warm
    vector index. Memory *quality* is currently unproven.
  - ✅ **Container hardening** (rev 76, `core/Dockerfile`): non-root `USER` (uid 10001),
    `HEALTHCHECK` on `/health`, base pinned by digest; a CI image build-smoke catches
    Dockerfile regressions on every PR.
  - ✅ **Liveness vs readiness split** (rev 76): `/health` is liveness (always `200`, not
    DB-gated); new `/ready` is readiness (`200`/`503` on DB reachability). Both public.
- ✅ **P2 — accuracy / robustness** (rev 77):
  - §17 reworded: embedding **encryption-at-rest is a storage-layer concern** (ArangoDB
    Enterprise / disk encryption), documented in ops.md; the app-level defenses are
    per-tenant cache namespacing + never-returning embeddings.
  - §18 metrics block reconciled to the **actually-emitted** OTEL instruments (the spec's
    `memory.retrieval.llm_calls` / `memory.embedding.cache_hit_rate` gauge were never
    emitted; hit-rate is a counter ratio).
  - Cross-field config validation: `create_app` logs a startup **warning** when
    `OIDC_ISSUER` is set without `OIDC_AUDIENCE` (the `aud` claim would be unverified).
- **P3 — nice to have:** a load/soak test (sustained-load latency, not just concurrency
  correctness); a drilled backup/restore (DR) path beyond the documented `arangodump`.

*Deferred by design (not defects):* full Next.js chat UI (Step 3.5c), Redis-backed write
queue, JWT denylist (short-TTL chosen), adapter token-acquisition helper (pass-through chosen).

*Shipped in v2:* MCP server, LangChain/LangGraph, CrewAI (+ G-Memory tiers), the
full §19 entity API, Step 3e extraction tier, the Memory Dungeon reference app.

*Not adopted (from adjacent prior art):* LangGraph for the core (contradicts the
lite-mode zero-hot-path-LLM envelope, §10), a POI-specific domain schema, and a
React/Cytoscape UI baked into the core — out of scope for a domain-agnostic
memory backend.

---

## 25. Development, Tooling & Infrastructure

Decisions about how the project is built, tested, and kept safe.

### Toolchain
- **Python:** `uv` (3.11+), `hatchling` build backend, `src/` layout. Lint `ruff`, types `mypy --strict`.
- **TypeScript:** `pnpm`/`npm`, `tsc` strict. Adapter targets `ai@7` + `@ai-sdk/provider@4`.
- **Containers:** Docker Compose for local ArangoDB + core sidecar.

### Locked image builds
The image runs `uv sync --locked` against `core/uv.lock`, the same versions CI tests, so a
new upstream release cannot break a deploy. The cost: dependency updates and security patches
reach the image only when the lock is updated. Dependabot (`.github/dependabot.yml`) proposes
those updates weekly for the Python and npm locks, the base image and the Actions; ranges in
the manifests and major npm upgrades stay manual. `pip install arango-memory` still resolves within the ranges in
`pyproject.toml`; the `mcp-floor` smoke is the CI check that installs without the lock.

Where a resolver may fall back to a release that is too old for this repo, a floor goes in
`[tool.uv] constraint-dependencies`: it binds the lock and leaves the published ranges alone.
`crewai>=1.15` is the first (the legacy shim keeps `crewai<1.10` open to users).

### Dev venv relocation (resolved)
This repo lives under iCloud-synced `Documents`, which created `name 2.ext`
conflict copies — corrupting both source files and the virtualenv (335 dup files,
incl. a duplicate `tiktoken_ext/openai_public 2.py` that crashed tiktoken).
Decisions:
- The venv is relocated **outside** the synced tree to `$HOME/.venvs/arango-memory`.
- `core/Makefile` bakes in `UV_PROJECT_ENVIRONMENT` (relocated venv) + `PYTHONPATH=src`
  for every task (`sync`/`dev`/`check`/`test`/`lint`/`type`/`ci`/`clean-venv`), so
  commands work regardless of the (flaky) uv src-layout editable `.pth`.
- `.gitignore` ignores iCloud conflict copies (`* [0-9].*`).
- pytest uses `pythonpath=["src"]` so tests never depend on the editable install.
- Recommended (not enforced): move the repo out of iCloud, or keep using the Makefile.

### Editable-install note
uv's editable `.pth` for `src/` layout can intermittently drop off `sys.path`
across re-syncs. We do **not** rely on it for execution — `PYTHONPATH=src`
(Makefile, Dockerfile `ENV PYTHONPATH=/app/src`, pytest config) is the source of truth.

### Secret protection (three layers)
1. **`.gitignore`** — blocks env files, keys/certs, cloud credentials, token files; only `.env.example` is committed.
2. **gitleaks pre-commit hook** (`.pre-commit-config.yaml`) — scans staged content for secrets pasted *inside* files. One-time `pre-commit install` per clone.
3. **gitleaks GitHub Action** (`.github/workflows/gitleaks.yml`) — server-side scan on every push/PR, independent of local setup. Runs a pinned gitleaks binary via `gitleaks git .` (avoids the action's initial-commit diff-range bug).

Never commit `ARANGO_LICENSE_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `ARANGO_BEARER_TOKEN`.

### Git workflow
- Standalone repo: `github.com/mikefons/arango-agentic-memory` (independent of the
  `arango-demo-creator` repo whose checkout it nests inside).
- **Feature branch → PR → squash-merge**; never push directly to `main` (except the
  unavoidable initial bootstrap push). CI (gitleaks, later `make ci`) must be green before merge.

### Versioning & releases (rev 65)
- **SemVer.** During `0.x`, minor versions may carry breaking changes; from `1.0.0`
  the usual major/minor/patch contract holds. The Python core (`arango-memory`), the
  Vercel adapter (`@arango-memory/vercel`) and the TypeScript client
  (`@arango-memory/client`) are **versioned and released together**.
- **Single source of truth:** the version lives once in `core/pyproject.toml`.
  `arango_memory.__version__` reads it at runtime via `importlib.metadata`, and the
  FastAPI app (`/openapi.json`, `/docs`) reports that same value — no hardcoded
  duplicates to drift.
- **`CHANGELOG.md`** (Keep a Changelog) at the repo root is the human release log;
  an `[Unreleased]` section accrues entries that become the next tagged release.
- **Release pipeline** (rev 69, `.github/workflows/release.yml`): a `v*` tag builds the
  core wheel/sdist, the adapter and client npm tarballs, and the container image; emits a
  **CycloneDX SBOM** + a dependency scan (pip-audit / npm audit) for each; and uploads
  them as artifacts. The image is built and scanned natively for `linux/amd64` and
  `linux/arm64`; the version tag is created only after both pass. **Publishing is gated** —
  it needs a `v*` tag (a manual run on a branch is a dry run), PyPI/npm steps no-op until
  `PYPI_API_TOKEN`/`NPM_TOKEN` secrets exist, and the image pushes to GHCR only when
  the `PUBLISH_IMAGE` repo variable is `true`. Both packages carry full metadata
  (license `Apache-2.0`, URLs, classifiers/keywords); the repo `LICENSE` is Apache-2.0.

---

*End of Design Specification (rev 3)*
