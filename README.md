# ArangoDB Agentic Memory

[![CI](https://github.com/mikefons/arango-agentic-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/mikefons/arango-agentic-memory/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/arango-memory)](https://pypi.org/project/arango-memory/)
[![npm](https://img.shields.io/npm/v/%40arango-memory%2Fclient?label=%40arango-memory%2Fclient)](https://www.npmjs.com/package/@arango-memory/client)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Live Demo](https://img.shields.io/badge/demo-Due--Diligence%20Room-4f8ef7)](https://diligence-room.vercel.app)

Persistent, shared memory for AI agents, built on ArangoDB: graph, vector and full-text search in
one engine. A Python core does the memory work; thin TypeScript, LangChain, CrewAI and MCP adapters
connect agents to it.

**Why it matters for multi-agent systems.** Agents forget between turns, and a *team* of agents has
no shared ground truth. Each reasons from its own context window, so they can't build on each
other's work, reconcile contradictions or hand off cleanly. This is the shared, persistent memory
that lets a team of agents reason from everything the team has found.

**Why one database.** Most agent-memory stacks bolt together a vector DB, a graph DB, and a
full-text store — then fight sync drift across IDs, deletes, and tenant permissions. Putting
vectors, graph edges, and BM25 in ArangoDB gives you one store, one tenant/agent ACL boundary,
and one `forget`/purge path.

- **One memory, many agents.** Every memory records which agent wrote it, and a handoff can read
  what the previous agent just wrote.
- **Truth over time.** Memories keep both when something happened and when it was recorded. Newer
  facts supersede older ones explicitly, and the history stays queryable.
- **Questions about time.** A question that names a span ("what did I buy four weeks ago?", "last
  Saturday") also searches the memories dated in it.
- **A knowledge graph beside the text.** Entities, typed relations and communities live in the same
  database as vector and BM25 search. On multi-hop questions over a document corpus the graph
  [measurably improves answers](#benchmarks); for conversation memory it hasn't been shown to help,
  and in one test it cost a little recall.
- **Built to fail soft.** Any fault in memory gives the agent a turn without memories, never a
  broken turn.

> **Live demo:** Try [**The Due-Diligence Room**](https://diligence-room.vercel.app) — four
> specialist agents, a red-team, and a synthesis agent sharing memory over a Northwind Robotics data
> room (instant replay, no login required). For a step-by-step walkthrough with the exact agent code,
> HTTP requests, and AQL queries, open
> [`/how-it-works`](https://diligence-room.vercel.app/how-it-works).

![The Due-Diligence Room — multi-agent shared memory and evidence graph](docs/assets/diligence-room.jpg)

[`docs/DESIGN.md`](docs/DESIGN.md) is the full design, and [`docs/api.md`](docs/api.md) the API
reference.

## Install

```bash
pip install arango-memory              # the core: HTTP service, in-process Python API, ops CLI
npm install @arango-memory/client      # typed TypeScript client for the core's HTTP API
npm install @arango-memory/vercel ai   # Vercel AI SDK middleware
```

The core needs Python 3.11+ and an ArangoDB 3.12 it can reach (the quick start below runs one). Use
it **in-process** from Python (`arango_memory.ingest.store`, `arango_memory.retrieve.search`,
LangChain, CrewAI, or the MCP server) or run it as an **HTTP service** callable from any language
over `/v1/*` or `@arango-memory/client`. Point it at ArangoDB with `ARANGO_URL` and
`ARANGO_PASSWORD`, then start the service:

```bash
uvicorn arango_memory.api.app:app --port 8080
```

Extras: `langchain`, `crewai`, `mcp`, `rerank`, `redis` (for example `pip install "arango-memory[mcp]"`).
Guides: [Vercel](docs/adapters/vercel.md) · [LangChain](docs/adapters/langchain.md) ·
[CrewAI](docs/adapters/crewai.md) · [MCP](docs/adapters/mcp.md).

### Store & retrieve across agents

**TypeScript** (`@arango-memory/client` against the HTTP core):

```ts
import { MemoryClient } from "@arango-memory/client";

const mem = new MemoryClient({ baseUrl: "http://127.0.0.1:8080" });

// Financial specialist writes a dated, source-weighted claim
await mem.store({
  content: "Audited Q4 filing puts Northwind ARR at $5.2M (down from $8.0M deck).",
  ctx: { tenant_id: "deal:northwind", agent_id: "financial" },
  source_reliability: 0.95,
  event_time: "2026-03-01",
  sync: true,
});

// Red-team reads across specialists in the same tenant
const { context } = await mem.retrieve({
  query: "What is Northwind's ARR?",
  ctx: { tenant_id: "deal:northwind", agent_id: "redteam", read_agent_ids: ["financial", "legal"] },
});
```

**Python** (in-process):

```python
from arango_memory.client import ArangoMemoryClient
from arango_memory.ingest.store import store
from arango_memory.retrieve.search import retrieve
from arango_memory.schema.collections import ensure_schema

db = ArangoMemoryClient().connect()
ensure_schema(db)

store(
    db,
    content="Audited Q4 filing puts Northwind ARR at $5.2M.",
    tenant_id="deal:northwind",
    agent_id="financial",
    source_reliability=0.95,
)
res = retrieve(
    db,
    query="What is Northwind's ARR?",
    tenant_id="deal:northwind",
    agent_id="redteam",
    read_agent_ids=["financial", "legal"],
)
print(res.context)
```

## Quick start

```bash
cp .env.example .env          # runs as is; see below for real models
docker compose up -d          # ArangoDB (Enterprise) + the core
# core API: http://localhost:8080 (OpenAPI at /docs)  ·  ArangoDB UI: http://localhost:8529
```

> **Community vs. Enterprise:** **ArangoDB Community Edition** works free with no license using
> exact vector scan for tenants up to 5,000 memories (`VECTOR_EXACT_MAX_MEMORIES=5000`). The compose
> file uses the **Enterprise** image (`arangodb/enterprise:3.12.9.1`, evaluation mode without a
> license key) for Faiss IVF ANN vector-index auto-training beyond 5,000 memories per tenant. Set
> `ARANGO_LICENSE_KEY` in `.env` for licensed Enterprise deployments, or point at ArangoGraph.

**Real models.** The defaults are keyless: embeddings, extraction and generation are deterministic
fakes, so search matches words, not meaning. An API key alone changes nothing; set the provider too:

```bash
EMBEDDING_PROVIDER=openai        # with OPENAI_API_KEY, or any OpenAI-compatible server via EMBEDDING_BASE_URL
GENERATION_PROVIDER=anthropic    # with ANTHROPIC_API_KEY: full mode and Dream State
EXTRACTION_PROVIDER=haiku        # optional: entity/relation extraction (or keyless spacy)
RERANK_ENABLED=true              # optional zero-torch hosted reranker (cohere | jina | voyage | http)
RERANKER_PROVIDER=cohere         # with RERANKER_API_KEY + RERANKER_MODEL (e.g. rerank-v4.0-fast, ~280 ms)
```

For local or OpenAI-compatible embeddings (Ollama, vLLM, LiteLLM, Azure, OpenRouter, Together), set
`EMBEDDING_BASE_URL` (for example `http://localhost:11434/v1`), `EMBEDDING_MODEL`, and
`EMBEDDING_DIMENSIONS` — `OPENAI_API_KEY` is optional for local servers.

Choose the embedder before storing data you want to keep: changing it later means re-embedding
([how](docs/ops.md)).

**Examples:** [`vercel-agent`](examples/vercel-agent/), a minimal agent loop on the Vercel adapter;
[`mcp-memory`](examples/mcp-memory/), memory shared across MCP clients and sessions; and
[The Due-Diligence Room](examples/diligence-room/), specialist agents cross-examining each other's
claims.

## What it does

- **Store.** Redacts credentials and some personal data, then records the memory. Optionally
  extracts entities and typed relations into a knowledge graph (spaCy, GLiNER or a Claude model),
  merges duplicate entities and flags likely conflicts. Writes can go through a durable queue with
  idempotency keys, retries and a dead-letter list.
- **Retrieve.** Fuses BM25, vector and graph search, then trims the result to a token budget.
  Optional: a cross-encoder reranker (recommended when you can run it), multi-hop query
  decomposition, and HyDE in full mode. Recent memories rank slightly higher, by a capped amount.
- **Maintain.** Dream State consolidates: it confirms or retires conflicting facts and summarises
  much-mentioned entities. A sweep retires superseded memories nobody reads. Both run when you
  [schedule them](docs/ops.md#scheduled--maintenance-jobs).
- **Secure.** Bearer-key or OIDC/JWT authentication, per-tenant isolation and rate limits,
  read/write permissions per agent, write-once episodes, and forget/purge for erasure requests.
- **Operate.** OpenTelemetry traces and metrics, structured logs with request IDs, latency
  percentiles on `/health`, and an `ops` CLI with a `doctor` check, index rebuilds, embedding
  migration and queue replay.

Some features are experimental and off by default:
[which ones](docs/ops.md#experimental-features).

```
┌─────────────────────┐     HTTP       ┌──────────────────────────┐     AQL     ┌───────────┐
│  Your agent         │ ─────────────▶ │   Python core (FastAPI)  │ ──────────▶ │ ArangoDB  │
│  (Vercel AI SDK,    │  /v1/store     │  ingest · retrieve ·     │             │ graph +   │
│  TS client, MCP …)  │  /v1/retrieve  │  lifecycle · security ·  │             │ vector +  │
│                     │  …             │  telemetry               │             │ BM25      │
└─────────────────────┘                └──────────────────────────┘             └───────────┘
```

All memory logic lives in the core. The TypeScript packages only call its HTTP API. The MCP server
(11 tools, stdio or Streamable HTTP) and the LangChain and CrewAI adapters run in-process.

Inside ArangoDB, `episodes`, `memories`, and extracted `entities` live together in the same
`memory_graph` (shown below in the ArangoDB graph viewer after a Due-Diligence Room run: 408
nodes and 747 edges):

![ArangoDB memory_graph showing episodes, memories, and entities connected by edges](docs/assets/arango-memory-graph.jpg)

## Benchmarks

- **93.8% on LongMemEval-S** (500 questions, GPT-4o judge; **90.0%** stricter Haiku 5.5 judge;
  **30/30** abstention) — achieved with **no per-turn extraction LLM and no Dream State** at ingest.
- **+9.9 pts accuracy (`0.418 → 0.517`) and +8.6 pts Recall@10 (`0.767 → 0.853`) on
  2WikiMultiHopQA** (800 held-out questions, `p < 0.001`) — showing where the knowledge graph beats
  BM25 + vector + rerank.
- **71.5% strict / 79.9% lenient on LoCoMo** (1,531 questions) — answered with the small
  **Haiku 5.5** model, not a frontier model.

**LongMemEval-S, all 500 questions:** **0.938** (469/500) with Claude Sonnet 5.5 answering and
**GPT-4o judging** (`temperature=0`, 0 errors), **0.900** (450/500) on the same Sonnet 5.5 answers
with Claude Haiku 5.5 judging, and **0.842** with the smaller Claude Haiku 5.5 answering (mean of
three passes: 0.826, 0.852, 0.848; Haiku 5.5 judge). Same memories and retrieval across all runs.

| question type | n | Sonnet 5.5 (GPT-4o judge) | Sonnet 5.5 (Haiku 5.5 judge) | Haiku 5.5 (mean of 3, Haiku judge) |
|---|---:|---:|---:|---:|
| single-session-assistant | 56 | **0.982** | 0.964 | 0.982 |
| single-session-user | 70 | **0.986** | 0.943 | 0.957 |
| knowledge-update | 78 | **0.962** | 0.910 | 0.932 |
| temporal-reasoning | 133 | **0.895** | 0.880 | 0.799 |
| single-session-preference | 30 | **1.000** | 0.900 | 0.756 |
| multi-session | 133 | **0.910** | 0.865 | 0.732 |
| **all** | 500 | **0.938** | **0.900** | **0.842** |

Evidence recall in the top 20 was 0.94–0.96. Of the 30 questions that can't be answered from the
history, Sonnet 5.5 declined **30/30** under the GPT-4o judge (20/30 under Haiku 5.5) and Haiku
declined 25–26. GPT-4o and Haiku 5.5 agreed on **95.0%** (475/500) of Sonnet answers (447 both true,
28 both false, 22 Haiku-false/GPT-4o-true, 3 Haiku-true/GPT-4o-false).

How it was run: version 0.11.1 with its defaults, plus a read of 20 memories in an 8,000-token
context with the reranker on (the defaults are 10 memories, 1,500 tokens, reranker off). OpenAI
`text-embedding-3-small`, `BAAI/bge-reranker-base`, no entity graph, no Dream State. Sonnet
answered with thinking on, Haiku with it off.

- **The answering model sets the ceiling.** Sonnet's gain comes almost entirely from questions
  that need the answer put together: counting or ordering things across sessions (multi-session,
  temporal) and tailoring a suggestion (preference). It answered 70 questions better than Haiku's
  average and 19 worse (sign test p < 0.001). Evidence was already retrieved for most of them.
- **Comparing with other projects.** Sonnet 5.5 is now graded with both Haiku 5.5 and the
  benchmark's official GPT-4o judge using LongMemEval's per-question-type rules. Published scores
  across projects still vary by answering model, prompt, and retrieval depth — compare like with
  like.

**The knowledge graph on multi-hop questions.** On 2WikiMultiHopQA (800 held-out questions searched
against one shared corpus of 6,119 passages, reranker on), the graph's reranked path raised top-10
recall from 0.767 to 0.853 and judged answer accuracy from 0.418 to 0.517 (Haiku 5.5, three
passes, sign test p < 0.001 in each). It is on by default for reranked reads. On
MuSiQue (1,000 questions, one shared corpus of 11,656 passages) the gain is much smaller: top-10 recall
0.660 to 0.676, all of it on two-step questions. In conversation memory it changed nothing measurable
on LongMemEval or LoCoMo, and on MemHop (1,000 questions over 2,463 short dialogue turns) it lowered
top-10 recall slightly, 0.460 to 0.448.

**LoCoMo** (all 1,531 questions, the same 20-memory, 8,000-token read with the reranker on,
small model: Haiku 5.5 answering and judging, mean of three passes): **0.715** judged accuracy (single-hop 0.804, temporal
0.696, multi-hop 0.551, open-domain 0.461). A more generous judge gives 0.799. Our earlier 0.470 came from
the test harness: a "shortest phrase, else unknown" answer prompt and a 10-memory read.

Method, per-type tables, other datasets and negative results: [DESIGN §23](docs/DESIGN.md).
Harness commands: [ops.md](docs/ops.md).

## Latency & cost

Measured end-to-end timings with parallel BM25, vector, and graph retrieval arms:

| Workload | Setup | Measured time |
|---|---|---|
| Lite retrieval | Local Docker ArangoDB | ~30–60 ms |
| Lite retrieval + hosted rerank | Railway → ArangoGraph + Cohere `rerank-v4.0-fast` | ~1.4 s (~280 ms rerank) |
| Bulk ingest (~100 claims) | `POST /v1/store_many`, `EXTRACTION_PROVIDER=haiku`, `EXTRACTION_BATCH_SIZE=4` | ~15 s extracted & committed |
| Full Due-Diligence campaign | 4 specialists + Dream State + Red-Team + Synthesis (hosted) | ~49 s end-to-end |

Typical marginal API costs: OpenAI `text-embedding-3-small` is ~$0.02 / 1M tokens; entity/relation
extraction is optional (keyless `spacy`, or batched 4× fewer LLM calls with `haiku`); hosted Cohere
`rerank-v4.0-fast` is ~$1–2 / 1k searches.

## Known limits

- **Vector search is conditional.** A read that may see up to 5,000 memories compares the query with
  each of them. Larger ones need the vector index: ArangoDB must run with `--vector-index`, and by
  default the index trains once there are 2,560 memories. Without it, and on managed services that
  can't set the flag, `/health` reports `vector: deferred` and those reads are BM25 + graph. The
  default keyless embedder can't search by meaning at all: set `EMBEDDING_PROVIDER=openai` for that.
- **Maintenance is not scheduled for you.** Call `POST /v1/decay` per tenant for the sweep, or
  `decay_sweep` from your own job; likewise Dream State.
- **Several processes need care.** The `arango` queue backend lets instances share work, but
  schema setup has no cross-process lock, maintenance passes and inline (`sync`) writes are
  serialized only within a process, and forget or purge can't reach another process's in-memory
  caches or wait for its inline writes.
- **Redaction is a safety net.** Lite mode keeps names, phone numbers and postal addresses. Full
  mode with a real model removes people's names, phone numbers and postal addresses from memory
  text *before* entities are extracted, so they also stay out of the entity graph. Organization
  names are kept. Details: [ops.md](docs/ops.md#security-ops-17).

## Development

A gitleaks pre-commit hook blocks commits that contain secrets (once per clone):

```bash
brew install gitleaks pre-commit   # or: pip install pre-commit
pre-commit install
```

Core (Python, uv); see [`core/README.md`](core/README.md):

```bash
cd core
make sync     # install dependencies
make dev      # run the core API with autoreload on :8080
make ci       # ruff + mypy --strict + pytest (spins up ArangoDB with testcontainers)
```

TypeScript packages:

```bash
cd packages/vercel     # or packages/client
npm install
npm run typecheck && npm run build && npm test
```

CI runs on every push and pull request: the core on Python 3.11 and 3.14 against a real ArangoDB
container (keyless, deterministic), the CrewAI adapter against the real `crewai` package, the
TypeScript packages and demos, the core image with an MCP smoke test, and an offline link check. A
deterministic simulation harness (`core/src/arango_memory/sim/`) drives the HTTP API through
multi-session agent loops with tool calls.

## Repository layout

```
docs/                  DESIGN.md (design spec) · api.md · ops.md (run, config, jobs, security) ·
                       adapters/ (vercel · langchain · crewai · mcp)
core/                  Python core: ingest · retrieve · lifecycle · security · telemetry · sim · eval
packages/client/       Typed TypeScript client for the HTTP API
packages/vercel/       Vercel AI SDK middleware
examples/              vercel-agent · mcp-memory · diligence-room
deploy/observability/  Sample OpenTelemetry collector + Grafana dashboard
docker-compose.yml     ArangoDB (Enterprise) + core for local dev
```

## License

[Apache-2.0](LICENSE).
