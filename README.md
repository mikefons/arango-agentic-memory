# ArangoDB Agentic Memory

Persistent, relational memory for AI agents — built on ArangoDB (graph + vector + full-text in one engine), with a Python core and a thin Vercel AI SDK adapter.

**Why it matters for multi-agent systems.** Agents forget between turns, and a *team* of agents has no shared ground truth — each reasons from its own context window, so they can't build on each other's work, reconcile contradictions, or hand off cleanly. This is the shared, persistent memory that makes a team of agents smarter than any one of them.

- **One memory, many agents** — per-agent provenance + read-your-writes handoffs, so the whole team reasons from everything the team found, not one context window.
- **Truth over time** — bi-temporal history with explicit supersession; similar entities are flagged for review, and Dream State with a real model supersedes the weaker of two it judges contradictory. Belief is weighted by source reliability.
- **A knowledge graph beside the text** — entities, typed relations, salience, and communities in the same engine as vector and BM25 search. [What the graph is proven to do](#benchmarks) is narrower than what it stores.
- **Maintenance passes** — recency-weighted ranking, plus decay, Dream State consolidation and ontology proposals that [you schedule](docs/ops.md#scheduled--maintenance-jobs).

See [`docs/DESIGN.md`](docs/DESIGN.md) — the authoritative spec — and [`docs/api.md`](docs/api.md) — the core API reference.

## Architecture (v1)

```
┌─────────────────────┐     HTTP       ┌──────────────────────────┐     AQL     ┌───────────┐
│  Vercel AI SDK app  │ ─────────────▶ │   Python core (FastAPI)  │ ──────────▶ │ ArangoDB  │
│  @arango-memory/    │  /v1/store     │  ingest · retrieve ·     │             │ graph +   │
│  vercel middleware  │  /v1/retrieve  │  lifecycle · security ·  │             │ vector +  │
│  (LanguageModelV4)  │  /v1/step …    │  telemetry               │             │ BM25      │
└─────────────────────┘                └──────────────────────────┘             └───────────┘
```

- **Python-first core** (`core/`) — all memory intelligence: schema, ingestion, retrieval, lifecycle, security, telemetry.
- **Thin TypeScript client** (`packages/vercel/`) — a `LanguageModelV4Middleware` (`ai@7`) that retrieves-and-injects before a turn, durably stores after, and captures tool calls as procedural memory. No memory logic of its own.
- **Example apps** (`examples/`) — [`vercel-agent`](examples/vercel-agent/), a minimal `generateText` loop on the adapter; [The Guild](examples/dungeon/), a game where agents hand off through shared memory; [The Due-Diligence Room](examples/diligence-room/), specialist agents cross-examining each other's claims.

v1 ships the core + Vercel adapter. v2 adds three in-process adapters (the core API is adapter-neutral, so they're additive): an **MCP server** (`arango_memory/mcp/`, 11 tools over stdio or Streamable HTTP — worked example in [`examples/mcp-memory/`](examples/mcp-memory/)), a **LangChain/LangGraph adapter** (`arango_memory/langchain/` — `ArangoMemoryRetriever`, `ArangoChatMessageHistory`, `ArangoMemoryNode`), and a **CrewAI adapter** (`arango_memory/crewai/` — `ArangoCrewStorage` + `crew_memory()` G-Memory 3-tier + `to_crewai_storage()` shim).

## What's implemented

- **Ingestion** — pattern-based redaction of credentials and some personal data (§17), pluggable entity + **typed-relation** extraction → entity/edge knowledge graph (spaCy / GLiNER+GLiREL / Haiku tiers, layered with escalation), explicit `valid_time` parsing, write-time conflict detection, prospective indexing (full mode), idempotency-keyed **durable async write path** (queue + worker + dead-letter).
- **Retrieval** — BM25 + Faiss vector + graph expansion, fused via RRF → MMR → tiered token budget; HyDE + adaptive gate (full mode); recency/decay ranking. Optional **multi-hop mode** (decompose → retrieve each sub-lookup → re-fuse) and an opt-in **cross-encoder reranker** for multi-evidence questions (see DESIGN §23). Per-tenant fan-out is bounded (ANN entity resolution once the index trains, capped graph traversal): in the scaling profile, store and retrieve p50 stayed flat from 500 to 3,000 memories in one tenant. Degrades to a memory-less turn on any fault (never breaks the agent).
- **Lifecycle** — Ebbinghaus decay + spaced repetition + soft-deprecation sweep; bi-temporal edges + `Supersedes`; Dream State consolidation (conflict confirmation + summary distillation + circuit breaker).
- **Security** — redaction, WORM episodes, right-to-be-forgotten (soft-delete + purge), ABAC (read/write, agent-bound credentials); **authentication** (open by default) via static bearer keys *or* OIDC/JWT (claims → tenant/scope), with per-tenant **rate limiting** + request-size caps.
- **Observability** — OpenTelemetry spans **+ `memory.*` meters** (no-op without a configured backend) + a `MemoryMetrics` event emitter; **structured JSON/text logging** with `X-Request-ID` correlation; in-process p50/p95/p99 **latency percentiles on `/health`**; `GET /v1/stats`. Sample collector + Grafana dashboard in `deploy/observability/`.
- **Operations** — idempotency-keyed durable write path with a pluggable queue (in-memory or **ArangoDB-backed**) + dead-letter/replay; an `ops` CLI (`vector-rebuild`, `embeddings-migrate`, `replay`, `explain`); several instances can share one queue and database ([with limits](#known-limits)), with an optional **Redis** layer (`REDIS_URL`) for a cross-instance rate-limit budget and embedding cache.

HTTP surface: `/health`, **`/docs`** (OpenAPI), `/v1/store`, `/v1/retrieve`, `/v1/prime`, `/v1/flush`, `/v1/step`, `/v1/steps`, `/v1/forget`, `/v1/stats`, `/v1/entity`, `/v1/entities`, `/v1/graph`, `/v1/seed`, `/v1/supersede`, `/v1/dream`, `/v1/decay`, `/v1/salience`, `/v1/community`, `/v1/ontology/*`.

## Benchmarks

**LongMemEval-S**, end-to-end answer accuracy on 91 questions that were not used to build the
answer prompt. One ingest, mean of three answer passes:

| measure | result |
|---|---|
| All 91 questions | **0.875** (passes: 0.868–0.879) |
| 78 answerable questions | 0.868 |
| 13 unanswerable questions, correctly declined | 12 of 13 in each pass |
| Multi-session answerable questions (the weakest type) | 6–8 of 13 |
| Evidence recall@20 (79 labelled questions) | 0.941 |

Read the numbers with their conditions:

- **Not the default settings.** The run retrieves 20 memories into an 8,000-token context, with
  the cross-encoder reranker on and one Dream State pass. The product defaults are 10 memories,
  1,500 tokens, reranker off and fake (keyless) providers.
- **Models:** lite mode, spaCy extraction, OpenAI `text-embedding-3-small`,
  `BAAI/bge-reranker-base`, and Claude Haiku 5.5 as both answerer and judge. The judge follows the
  benchmark's per-type rules but is not the GPT-4o it specifies, so don't compare these numbers
  with other published results.
- **The prompt and judge matter.** The earlier harness (10 memories, 1,500 tokens, a stricter
  answer prompt and a generic judge) scored 0.747 on the same ingest and sample. Figures published
  here before (0.411 and 0.522) came from an older pipeline and harness on a different sample.
- **Small sample.** Re-answering identical retrieval changes 2 to 11 of the 91 verdicts. The
  sample file and per-question results are not in the repository.

**The entity graph.** It backs entity resolution, entity-level supersession and the entity and
graph APIs. **On the data tested so far, it has not been shown to improve retrieval:**

| data tested | effect of the graph arm |
|---|---|
| Two LongMemEval-S samples (91 and 90 questions), reranker on, top 20 | same evidence recall with it off |
| MuSiQue, 200 two-hop questions, reranker on, top 10 | identical results with it off |
| The same MuSiQue questions, reranker off | +0.02 recall with it on, not significant (p = 0.20) |

An earlier LongMemEval run credited the graph with +0.089 accuracy; that did not reproduce on the
current pipeline. Nor do these results show that the graph can't help: each tenant was small (about
500 turns, or 20 paragraphs), and on MuSiQue the candidate pool already held the whole tenant, so
the graph could only reorder it.

**Recommended next tests** (not yet run): an open-corpus multi-hop set in one large tenant,
including three- and four-hop questions; LoCoMo; a graph extracted by a language model instead of
spaCy; and answer accuracy with no entity extraction at all.

Method, per-type tables and negative results: [DESIGN §23](docs/DESIGN.md) (rev 104–109).

## Known limits

- **Some features are experimental.** They are off by default and unproven:
  [which ones](docs/ops.md#experimental-features).
- **Vector search is conditional.** A read that may see up to 5,000 memories compares the query with
  each of them. Larger ones need the vector index: ArangoDB must run with `--vector-index`, and by
  default the index trains once there are 2,560 memories. Without it, and on managed services that
  can't set the flag, `/health` reports `vector: deferred` and those reads are BM25 + graph. The default keyless embedder can't search
  by meaning at all: set `EMBEDDING_PROVIDER=openai` for that.
- **The decay sweep is not scheduled.** Nothing runs it for you; call `POST /v1/decay` per tenant,
  or `decay_sweep` from your own job. Ranking still weights recent memories without it.
- **Several processes need care.** The `arango` queue backend lets instances share work, but
  schema setup has no cross-process lock, maintenance passes and inline (`sync`) writes are
  serialized only within a process, and forget or purge can't reach another process's in-memory
  caches or wait for its inline writes.
- **Redaction is a safety net.** Lite mode keeps names, phone numbers and postal addresses. Full
  mode with a real model removes people's names, phone numbers and postal addresses from memory
  text *before* entities are extracted, so they also stay out of the entity graph. Organization
  names are kept. Details: [ops.md](docs/ops.md#security-ops-17).

## Install

```bash
pip install arango-memory              # the core: HTTP service, in-process Python API, ops CLI
npm install @arango-memory/client      # typed TypeScript client for the core's HTTP API
npm install @arango-memory/vercel ai   # Vercel AI SDK middleware
```

The core needs Python 3.11+ and an ArangoDB 3.12 it can reach (the quick start below runs one). Point
it there with `ARANGO_URL` and `ARANGO_PASSWORD`, then start it:

```bash
uvicorn arango_memory.api.app:app --port 8080
```

Extras: `langchain`, `crewai`, `mcp`, `rerank`, `redis` (for example `pip install "arango-memory[mcp]"`).
Guides: [Vercel](docs/adapters/vercel.md) · [LangChain](docs/adapters/langchain.md) ·
[CrewAI](docs/adapters/crewai.md) · [MCP](docs/adapters/mcp.md).

## Quick start (local dev)

```bash
cp .env.example .env          # runs as is; see below for real models
docker compose up -d          # ArangoDB (Enterprise) + Python core sidecar
# core API: http://localhost:8080  ·  ArangoDB UI: http://localhost:8529
```

> Uses the ArangoDB **Enterprise** image (`arangodb/enterprise:3.12.9.1`) for
> vector-index auto-training. Set `ARANGO_LICENSE_KEY` in `.env`; it runs in
> evaluation mode without one.

**Real models.** The defaults are keyless: embeddings, extraction and generation are deterministic
fakes, so search matches words, not meaning. An API key alone changes nothing; set the provider too:

```bash
EMBEDDING_PROVIDER=openai        # with OPENAI_API_KEY: search by meaning
GENERATION_PROVIDER=anthropic    # with ANTHROPIC_API_KEY: full mode and Dream State
```

Choose the embedder before storing data you want to keep: changing it later means re-embedding
([how](docs/ops.md)).

### Secret-scanning hook (one-time per clone)

A gitleaks pre-commit hook blocks commits containing hardcoded secrets.

```bash
brew install gitleaks pre-commit   # or: pip install pre-commit
pre-commit install                 # activates the hook for this clone
```

Manual scan: `gitleaks dir . --redact`

### Core (Python, uv)

```bash
cd core
make sync     # install deps into the relocated venv
make dev      # run the core API with autoreload on :8080
make ci       # lint (ruff) + type (mypy --strict) + test (pytest/testcontainers)
```

See [`core/README.md`](core/README.md) for the Makefile rationale and connection targets.

### Vercel adapter (TypeScript, npm)

```bash
cd packages/vercel
npm install
npm run typecheck && npm run build && npm test
```

### Reference agent

```bash
cd examples/vercel-agent   # see its README: needs the core running + an Anthropic key
```

## Testing & CI

CI runs on every push and pull request:
- **Core** — `make ci` on Python 3.11 and 3.14: ruff + mypy --strict + pytest. Integration tests spin a real ArangoDB Enterprise container via **testcontainers** (evaluation mode, no license); deterministic and keyless (fake embedder/generator/extractor).
- **CrewAI** — the adapter against the real `crewai` package.
- **Adapter and demos** — typecheck and tests for the Vercel adapter, typecheck and build for both demos.
- **Image and docs** — core image build with an MCP smoke test, and an offline link check.

Plus a **deterministic simulation harness** (`core/src/arango_memory/sim/`) that drives the core's HTTP surface through a multi-session agent loop with tool calls — the regression gate for memory *and* actions.

## Repository layout

```
docs/DESIGN.md         Authoritative design spec
docs/api.md            Core API reference (/v1 HTTP + in-process Python)
docs/ops.md            Operations runbook (run · config · jobs · security)
docs/adapters/         Per-adapter guides (vercel · langchain · crewai · mcp)
core/                  Python core (uv): ingest · retrieve · lifecycle ·
                       security · telemetry · sim · eval
packages/client/       Typed TS client for the HTTP API + vitest
packages/vercel/       Thin TS client middleware (npm) + vitest
examples/vercel-agent/ Minimal reference agent (adapter → core → ArangoDB)
examples/dungeon/      The Guild: multi-agent handoff as a game (Next.js)
examples/diligence-room/ Multi-agent due-diligence demo (Next.js)
examples/mcp-memory/   MCP demo — persistent memory across sessions/clients
deploy/observability/  Sample OTel collector + Grafana dashboard
docker-compose.yml     ArangoDB (Enterprise) + core for local dev
.github/workflows/     CI, release and gitleaks
```

## License

[Apache-2.0](LICENSE).
