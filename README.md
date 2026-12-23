# ArangoDB Agentic Memory

Persistent, shared memory for AI agents, built on ArangoDB: graph, vector and full-text search in
one engine. A Python core does the memory work; thin TypeScript, LangChain, CrewAI and MCP adapters
connect agents to it.

**Why it matters for multi-agent systems.** Agents forget between turns, and a *team* of agents has
no shared ground truth. Each reasons from its own context window, so they can't build on each
other's work, reconcile contradictions or hand off cleanly. This is the shared, persistent memory
that lets a team of agents reason from everything the team has found.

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

[`docs/DESIGN.md`](docs/DESIGN.md) is the full design, and [`docs/api.md`](docs/api.md) the API
reference.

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

## Quick start

```bash
cp .env.example .env          # runs as is; see below for real models
docker compose up -d          # ArangoDB (Enterprise) + the core
# core API: http://localhost:8080 (OpenAPI at /docs)  ·  ArangoDB UI: http://localhost:8529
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

**Examples:** [`vercel-agent`](examples/vercel-agent/), a minimal agent loop on the Vercel adapter;
[`mcp-memory`](examples/mcp-memory/), memory shared across MCP clients and sessions;
[The Guild](examples/dungeon/), a game where agents hand off through shared memory; and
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

## Benchmarks

**LongMemEval-S, all 500 questions:** **0.900** answer accuracy with Claude Sonnet 5.5 answering
(one pass), and 0.842 with the smaller Claude Haiku 5.5 (mean of three passes: 0.826, 0.852,
0.848). Same memories and retrieval in both; Haiku 5.5 judges every answer.

| question type | n | Sonnet 5.5 | Haiku 5.5 (mean of 3) |
|---|---|---|---|
| single-session-assistant | 56 | 0.964 | 0.982 |
| single-session-user | 70 | 0.943 | 0.957 |
| knowledge-update | 78 | 0.910 | 0.932 |
| temporal-reasoning | 133 | 0.880 | 0.799 |
| single-session-preference | 30 | 0.900 | 0.756 |
| multi-session | 133 | 0.865 | 0.732 |
| **all** | 500 | **0.900** | **0.842** |

Evidence recall in the top 20 was 0.94–0.96. Of the 30 questions that can't be answered from the
history, Haiku correctly declined 25–26 and Sonnet 20.

How it was run: version 0.11.1 with its defaults, plus a read of 20 memories in an 8,000-token
context with the reranker on (the defaults are 10 memories, 1,500 tokens, reranker off). OpenAI
`text-embedding-3-small`, `BAAI/bge-reranker-base`, no entity graph, no Dream State. Sonnet
answered with thinking on, Haiku with it off.

- **The answering model sets the ceiling.** Sonnet's gain comes almost entirely from questions
  that need the answer put together: counting or ordering things across sessions (multi-session,
  temporal) and tailoring a suggestion (preference). It answered 70 questions better than Haiku's
  average and 19 worse (sign test p < 0.001). Evidence was already retrieved for most of them.
- **Comparing with other projects.** Published LongMemEval and LoCoMo scores use different answering
  models, judges, prompts and retrieval depths, and most are self-reported. Our judge follows the
  benchmark's per-question-type rules but is not the GPT-4o it specifies. Compare like with like.

**The knowledge graph on multi-hop questions.** On 2WikiMultiHopQA (800 held-out questions searched
against one shared corpus of 6,119 passages, reranker on), the graph's reranked path raised top-10
recall from 0.767 to 0.853 and judged answer accuracy from 0.418 to 0.517 (Haiku 5.5, three
passes, sign test p < 0.001 in each). It is on by default for reranked reads. On
MuSiQue (1,000 questions, one shared corpus of 11,656 passages) the gain is much smaller: top-10 recall
0.660 to 0.676, all of it on two-step questions. In conversation memory it changed nothing measurable
on LongMemEval or LoCoMo, and on MemHop (1,000 questions over 2,463 short dialogue turns) it lowered
top-10 recall slightly, 0.460 to 0.448.

**LoCoMo** (all 1,531 questions, the same 20-memory, 8,000-token read with the reranker on, Haiku 5.5
answering and judging, mean of three passes): **0.715** judged accuracy (single-hop 0.804, temporal
0.696, multi-hop 0.551, open-domain 0.461). A more generous judge gives 0.799. Our earlier 0.470 came from
the test harness: a "shortest phrase, else unknown" answer prompt and a 10-memory read.

Method, per-type tables, other datasets and negative results: [DESIGN §23](docs/DESIGN.md).
Harness commands: [ops.md](docs/ops.md).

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
examples/              vercel-agent · mcp-memory · dungeon (The Guild) · diligence-room
deploy/observability/  Sample OpenTelemetry collector + Grafana dashboard
docker-compose.yml     ArangoDB (Enterprise) + core for local dev
```

## License

[Apache-2.0](LICENSE).
