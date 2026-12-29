# Operations Runbook

How to run, configure, and maintain the memory **core** (the long-lived FastAPI
service + ArangoDB). See [`api.md`](api.md) for the request contract and
[`DESIGN.md`](DESIGN.md) for architecture.

---

## Run targets

- **Local dev** — the root `docker-compose.yml` brings up ArangoDB Enterprise (eval mode
  without a license key) + the core:
  ```bash
  cp -n .env.example .env     # keeps an existing .env
  docker compose up --build      # arango :8529, core :8080
  ```
  The core image is `core/Dockerfile` (uv-based). Rebuild it (`--build`) whenever
  the Python core changes — a `git pull` alone won't update a running image.
- **Production** — the core is **long-lived** (durable write-worker thread +
  persistent DB connection), so run it as a **container on a long-running host**
  (a container platform or a VM), not on serverless. Point it at your own or a
  managed ArangoDB via the `ARANGO_*` env vars. Front it with
  the consumer app (e.g. Next.js on Vercel) over the `/v1` HTTP boundary.

`uvicorn arango_memory.api.app:app --host 0.0.0.0 --port 8080` is the entrypoint
(the module-level `app = create_app()` boots the schema + write worker on startup).

**Container & probes.** The image (`core/Dockerfile`) is digest-pinned, runs as a
**non-root** user (uid 10001), and has a Docker `HEALTHCHECK` on `/health`. Both probes below ask
the database over their own connection and answer within about 1.5 s: if it hasn't replied by
then, `/health` reports `arango: false` and `/ready` returns `503`. A probe waits at most 3 s
to connect and 3 s for an answer. A call that gets no answer isn't repeated; one whose
connection breaks or is refused (an idle connection reset by the far end, for example) is tried
once more. Two probes:
- **liveness → `GET /health`** — always `200` when the process is up (never gated on the
  DB), so a DB blip can't restart the pod. Its `degraded` field counts, per operation, the
  fallbacks since start; a rising count usually means a model provider or index is failing.
  `failed_writes` is the number of dead-lettered writes waiting for a replay, across all
  tenants (`null` when it can't be read).
- **readiness → `GET /ready`** — `200` when the DB is reachable, **`503`** when not, so
  the orchestrator stops routing traffic without restarting. Both are public (no auth).

**Deploys.** Have the platform wait for the new instance before it moves traffic to it, or
requests fail while the app starts (this can take several seconds). Where the platform has a
healthcheck path setting, use `/ready`. If it checks the port named in a `PORT` variable, set
`PORT=8080`, the port the image listens on.

**Multiple instances.** The API is stateless, so scale out by running N instances
against the **same** ArangoDB — required: `WRITE_QUEUE_BACKEND=arango` (the in-memory
queue is per-process), so every instance's worker shares one durable backlog and the
exclusive-locked `claim` prevents double-processing. Set **`REDIS_URL`** (the optional
shared layer, below) so the **rate limiter** enforces one global budget (not N×) and the
**embedding cache** is shared across instances. Without it those two are per-instance
(the limiter's effective cap is N×; caches run cold per process). The query (HyDE/gate)
cache and the `/health` latency window remain per-instance either way. Correlation ids
(`X-Request-ID`) thread requests across instances in your log pipeline.

---

## Experimental features

All are off by default. None has been shown to improve answers (some have not been measured for
that), and their behaviour, settings and stored fields may change or be removed in any release.
Try them on your own data before relying on them.

| Feature | Turned on by |
|---|---|
| Entity summaries in retrieval | `RETRIEVE_ENTITY_SUMMARIES`, `opts.entity_summaries` |
| Neighbour turns | `RETRIEVE_NEIGHBOR_TURNS`, `opts.neighbor_turns` |
| Fact supersession | `FACT_SUPERSESSION`, `opts.supersession` |
| Short-name merging | `MERGE_SHORT_FORMS` |
| Observations | `OBSERVATIONS` |
| Ontology evolution | `ONTOLOGY_EVOLUTION` |
| Alternative rerank scorings | `RERANK_SCORING=rrf` or `event_time` |

Measurements, where there are any, are in [DESIGN §23](DESIGN.md). Observations, for example, had no
significant effect on LongMemEval answers.

---

## Configuration (environment)

Settings are env-driven (pydantic-settings; var = field name, case-insensitive;
also read from a `.env`). Defaults are **keyless** (deterministic fakes) so dev/CI
need no API keys.

**Connection**
| Var | Default | Notes |
|---|---|---|
| `ARANGO_URL` | `http://localhost:8529` | Use `127.0.0.1` locally to avoid IPv6 issues |
| `ARANGO_DB` | `agentic_memory` | Created lazily on first connect |
| `ARANGO_USERNAME` / `ARANGO_PASSWORD` | `root` / `changeme` | Basic auth |
| `ARANGO_BEARER_TOKEN` | — | ArangoGraph token (overrides basic auth) |
| `ARANGO_TLS_VERIFY` | `true` | `true`/CA-path for HTTPS; ignored for http |
| `ARANGO_TARGET` | `local` | `local` \| `arangograph` (informational) |
| `ARANGO_REQUEST_TIMEOUT` | `60` | seconds to wait for the database's answer |
| `ARANGO_CONNECT_TIMEOUT` | `10` | seconds for connecting and for sending the request (never more than the one above); a failed attempt is tried again. Raise it if large write batches go over a slow link |
| `ARANGO_MAX_IDLE_SECONDS` | `30` | a pooled connection idle for longer is reopened before use, because a proxy or load balancer may have dropped it without saying so; `0` reuses it however long it has waited |
| `ARANGO_SILENT_SECONDS` | `10` | a connection whose other end acknowledges nothing for this long is given up and the call sent again; a slow query doesn't count, because the database's side still acknowledges. `0` waits for `ARANGO_REQUEST_TIMEOUT`. Full effect on Linux only |
| `ARANGO_SLOW_CALL_SECONDS` | `5` | log any database call that takes at least this long; `0` turns that off. See *Slow or failed database calls* |

**Providers** (all default `fake` → keyless)
| Var | Default | Real option |
|---|---|---|
| `EMBEDDING_PROVIDER` (+ `OPENAI_API_KEY`, `EMBEDDING_MODEL`, `EMBEDDING_BASE_URL`, `EMBEDDING_DIMENSIONS`) | `fake` | `openai` (works with OpenAI or any OpenAI-compatible `/embeddings` endpoint such as Ollama, vLLM, LiteLLM, Azure, OpenRouter, or Together via `EMBEDDING_BASE_URL`; `OPENAI_API_KEY` is optional when `EMBEDDING_BASE_URL` is set, and `EMBEDDING_DIMENSIONS` sets the vector size for custom models not in `_DIMENSIONS`) |
| `GENERATION_PROVIDER` (+ `ANTHROPIC_API_KEY`, `BACKGROUND_MODEL`, `BACKGROUND_THINKING`) | `fake` | `anthropic` (`claude-haiku-5-5`; `BACKGROUND_THINKING=false` turns thinking off for these short calls in the form the model accepts — set `true` for a model that can't turn it off, e.g. Opus 5.5) |
| `EXTRACTION_PROVIDER` | `fake` | `spacy` \| `gliner` \| `haiku` \| `layered`. The core image includes `spacy` and its small English model; elsewhere install the `extraction-spacy` extra (`make spacy-model` for the model). `gliner` and `layered` need the `extraction` extra, which the image doesn't have; neither is reliable for directed relationship types (see `RELATION_LABELS`). `spacy` drops quantities and times (dates, money, percentages, counts) a short fixed list of business shorthand (ARR, NRR, LOI, CFO, CRM, IP, Q&A, FY/quarter labels and the like) and the document words "Management" and "Letter of Intent" when they are the whole name, with or without an article. It trims a possessive ending, trailing shorthand ("Acme CFO" → "Acme") and an unclosed bracket ("Acme (Series" → "Acme"), splits a name at CEO, CFO, COO or CTO when two or more words follow ("Acme CFO Jane Doe" → "Acme" and the person "Jane Doe"; a company named that way, such as "Acme COO Advisory Group", is split too), splits a comma list whose parts are each two words or more, and reads a spaced dash or slash as a sentence break |
| `GLINER_ENTITY_LABELS` | Person, Organization, Location, Event, Object, Concept | JSON list of the entity types `gliner` and `haiku` may use |
| `RELATION_LABELS` | `caused_by`, `occurred_during`, `subtopic_of`, `associated_with` | JSON list of the relationship types `gliner` and `haiku` may use, in snake_case; anything else becomes `associated_with`. The four defaults share one undirected edge per entity pair. Any other type (`owns`, `customer_of`) is directed and has its own edge, so one pair can hold several. Use `haiku` for directed types: `gliner`, and `layered`, which takes its relations from the same model first, does not tell direction reliably and can store a relation both ways ("A owns B" and "B owns A"). Applies to new writes only |
| `EXTRACTION_CONCURRENCY` | `8` | threads for per-memory extraction in the batched graph pass (IN-7) — **LLM extraction only** (`haiku`, or `layered` with its Haiku tier); raise it there, it's the wall. CPU-bound extractors (`fake`/`spacy`/`gliner`) ignore it and run sequentially: threads just contend for the GIL (spaCy, one 413-turn question: 2m14s at 8 vs 42s at 1). A custom extractor is threaded unless it sets `io_bound = False` |
| `MEMORY_MODE` | `lite` | `full` (adds HyDE + adaptive gate + prospective indexing) |

**Behavior knobs** — retrieval: `MAX_MEMORY_TOKENS` (1500), `K` (10), `GRAPH_HOPS`
(2), `CANDIDATE_POOL` (100 — per-arm candidates before fusion/rerank/MMR; on an open/large
corpus, raise it (e.g. 500) **with rerank** to recover the tail-reachable golds BX-3 found
(§23), at more per-query DB work; also settable per request via `opts.candidate_pool`),
`RETRIEVE_ENTITY_SUMMARIES` (`false` — append Dream State entity summaries to the retrieved
context, within `MAX_MEMORY_TOKENS`; also `opts.entity_summaries`),
`RETRIEVE_NEIGHBOR_TURNS` (`0` — also inject the turns within this many positions of each hit,
in the hit's session, from whatever token budget the hits left; needs memories stored with a
`session_id` and `turn_index`; also `opts.neighbor_turns`),
`GRAPH_MAX_NEIGHBORS` (200 — SC-1c: caps the graph arm's `relates_to` fan-out so a dense
single-tenant graph can't blow up retrieval; the arm is a down-weighted expander so a bounded
neighbourhood costs little), `GRAPH_MAX_MEMORIES_PER_ENTITY` (50 — SC-1d: caps the memories
expanded per related entity, so a hub whose mentions grow as the tenant fills can't drive
retrieval latency unbounded; 50 leaves real corpora untouched and only caps pathological hubs),
`GRAPH_MAX_PAIRS_PER_TURN` (32 — IN-3: caps the co-occurrence `relates_to` edges minted per
turn; a turn with E entities otherwise yields E(E−1)/2 pairs, both an ingestion cost and graph
noise. Typed relations are never dropped; only co-occurrence backfill is bounded. 32 leaves
ordinary turns (≤8 entities) untouched),
`VECTOR_N_LISTS` (64), `VECTOR_TRAIN_FACTOR` (40 — index trains at
`n_lists × factor` docs), `VECTOR_EXACT_MAX_MEMORIES` (5000 — a read that may see at
most this many memories scans them exactly instead of using the index; 0 = never),
`ENTITY_VECTOR_N_LISTS` (32) / `ENTITY_VECTOR_TRAIN_FACTOR` (40) / `ENTITY_RESOLUTION_TOP_K`
(10 — SC-1b: once a tenant accrues `n_lists × factor` entities, write-time resolution matches
a new entity against the **top-k nearest** via a Faiss index on `entities` instead of
full-scanning the tenant — keeps ingestion from going O(N²) as a long-lived tenant fills;
below the threshold it full-scans, which is fine at small N; a name that already has an entity is
found by key and not searched for),
`ENTITY_RESOLUTION_SCAN_MAX` (5000 — a tenant with at most this many entities resolves by an
exact tenant-scoped scan even once the shared index is warm; filtered ANN's cost grows with the
*other* tenants' entities, the scan's only with the tenant's own. `0` = always ANN once warm),
`MMR_LAMBDA` (1.0 — final re-rank relevance↔diversity;
1.0 = pure relevance/fusion order, lower trades recall for a more varied result set),
`RRF_GRAPH_WEIGHT` (0.1 — the graph arm expands recall but ranks by hop distance, not
query relevance, so it stays down-weighted), `RRF_GRAPH_WEIGHT_RERANK` (unset = `RRF_GRAPH_WEIGHT` — the graph arm's
weight on reranked reads. Set 1.0 for a large document corpus queried by multi-hop questions: the
graph's finds then reach the reranker's window (2WikiMultiHopQA answer accuracy 0.418 → 0.440).
Leave it unset for conversation memory, where it cost LongMemEval a little evidence recall;
DESIGN §23 rev 110), `GRAPH_SCORING` (unset — `rarity` on reranked reads, `structural`
otherwise. `structural` ranks what the graph arm reaches by hop distance × the bridge entity's
salience; `rarity` ranks by rare entities shared with the top hits; DESIGN §23 rev 111–112),
`GRAPH_RERANK_SLOTS` (5 — memories only the graph found that join the reranker's window on top of
`RERANK_TOP_N`; 0 turns it off), `GRAPH_RERANK_BRIDGE` (true — the reranker also reads a
graph-only memory behind the entity and top hit that link it to the query, and averages the two
scores. With the slots it raised 2WikiMultiHopQA top-10 recall 0.767 → 0.853 with LongMemEval
unchanged; it adds up to 10 reranker pairs per query, about +0.5 s on a 6,000-passage corpus with a
CPU cross-encoder; DESIGN §23 rev 112), `GRAPH_BRIDGE_MAX_MENTIONS` (5 — the bridge reading is
used only when the linking entity is in at most this many memories of the tenant. A name in most
memories, such as a conversation's speaker, otherwise lifts look-alikes over the evidence; 0 = no
limit; DESIGN §23 rev 117),
`RRF_VECTOR_WEIGHT` (1.0 — lower it if the
vector arm hurts on your corpus: it ranks by proximity to the *query*, which is only
relevance when the query resembles the answer; full mode's HyDE is the intended fix),
`RRF_BM25_WEIGHT` (1.0 — the reference relevance arm; rarely changed in production, exposed so a
benchmark can isolate one arm, e.g. set it to 0 for the vector-only baseline in the RCV-1 recall
curve),
`ADAPTIVE_GATE` (`true` — full mode only:
spend an LLM call to skip retrieval when the turn needs no memory; set `false` when every
turn does, making full mode HyDE-only with no gate call),
`DECOMPOSE_MAX_SUBQUERIES` (4 — multihop mode (§9, RQ-1) only: cap on the sub-lookups a
query is split into; each adds one retrieval, so this bounds the fan-out. Latency is ~N×
a single retrieve plus one decompose LLM call — an augmented path, off the lite hot path),
`DECOMPOSE_MAX_HOPS` (0 — reserved for the iterative read→retrieve→read variant; off),
`RERANK_ENABLED` (`false` — cross-encoder rerank of the fused pool before MMR, RQ-2b; the
diagnosed fix for in-pool-but-unranked golds, §9/§23), `RERANKER_PROVIDER` (`fake` keyless /
`local` sentence-transformers — needs the `rerank` extra / `cohere`, `jina`, `voyage`, or `http`
— zero-torch `httpx` `/rerank` client for hosted APIs or self-hosted TEI/vLLM/Infinity/LiteLLM),
`RERANKER_API_KEY` (required for `cohere`, `jina`, `voyage`; optional for `http`),
`RERANKER_BASE_URL` (optional URL override; required for `http`), `RERANKER_MODEL`
(`BAAI/bge-reranker-base` for `local`; hosted providers default to `rerank-v3.5` /
`jina-reranker-v2-base-multilingual` / `rerank-2` unless overridden — nearly all of a local
reranked read's time is this model: about 2.1 s of
2.2 s on an Apple-silicon GPU, more on CPU. **Faster option:**
`cross-encoder/ms-marco-MiniLM-L6-v2` cuts reranked reads about 5× (median 2.45 s → 0.49 s; about
0.4 s of model time on CPU where the default needs 2.4 s) for about 1.6 points of recall@10
(0.853 → 0.837 on 800 held-out 2WikiMultiHopQA questions; a wider `RERANK_TOP_N` of 100 does not
win it back). Measured on 2Wiki only. It returns raw scores rather than probabilities, so keep
`RERANK_SCORING=replace` with it), `RERANK_TOP_N` (50 — how many top fused candidates to re-score;
cost scales with it. Off the lite hot path; degrades to the fused order if the model is
unavailable), `RERANK_SCORING` (`replace` — how the reranked block is scored, RQ-3: `replace`
= cross-encoder only; `rrf` = rank-blend with the fused rank; `event_time` = cross-encoder +
`RERANK_TIME_WEIGHT` × content-time newness, so an updated fact outranks its stale statement.
**Keep `replace`** — measured in RQ-3, `event_time` hurts temporal-reasoning accuracy and recall and
`rrf` is neutral; DESIGN §23),
`RERANK_TIME_WEIGHT` (0.1 — `event_time` only; the newness prior's weight);
`RECENCY_WEIGHT` (0.2 — retrieval's recency multiplier spans 1 ± weight/2 by access age; 0 turns it
off), `RECENCY_HORIZON_DAYS` (365 — age at which the multiplier bottoms out);
lifecycle: `SWEEP_SUPERSEDED_AFTER_DAYS` (180 — the decay sweep retires a superseded memory once
neither its last read nor its supersession is newer than this; never a memory that is only old),
`CONSOLIDATION_MENTION_THRESHOLD` (5), `DREAM_BREAKER_THRESHOLD` (0.5),
`DREAM_DISTILL_MAX_MENTIONS` (20 — most recent memories one entity summary reads),
`DREAM_CONCURRENCY` (8 — how many of the entity review's model calls run at once),
`MODEL_TIMEOUT_SECONDS` (60 — how long one embedding or language-model call may go unanswered before it
is given up and tried again; a call that allows a long reply gets longer),
`MERGE_SHORT_FORMS` (`false` — Dream State merges a one-word entity name into the one longer name
that begins with it, "Ridgeline" into "Ridgeline Ventures", and later writes of the short name
follow; no LLM call. Types are ignored, so it can join different things, and there is no undo.
Each pass logs `short names merged` with the number newly merged. See DESIGN §12),
`FACT_SUPERSESSION` (`false` — GX-2: Dream State links a memory to the older statements it updates,
one LLM call per new memory with candidates, and retrieval ranks current statements above stale
ones; also `opts.supersession`), `SUPERSESSION_MIN_SIMILARITY` (0.5 — embedding cosine an older
statement needs to be compared), `SUPERSESSION_MAX_CANDIDATES` (3), `SUPERSESSION_GATE` (`entity` —
older statements must share an entity; `similarity` compares the nearest ones by embedding alone,
an exact scan of the agent's memories per new memory, and more memories find candidates, so
expect more LLM comparisons per Dream pass; `anchored` keeps only the similarity candidates that
share an entity or a number with the new memory),
`OBSERVATIONS` (`false` — Dream State writes beliefs drawn from several memories of one agent,
each linked to its evidence; one LLM call per subject and batch of new memories. No significant
accuracy gain measured. See DESIGN §13 and §23),
`OBSERVATIONS_BATCH` (30 — new memories per call), `OBSERVATIONS_MAX_CURRENT` (10 — current
observations shown for refinement), `OBSERVATIONS_MAX_PER_RUN` (500 — writes per tenant per pass),
`OBSERVATION_SLOTS` (3 — observations a read adds on top of its k memories; 0 leaves them out),
`OBSERVATION_FLOOR_RANK` (5 — an observation takes a slot only if it scores at least as well as
that-ranked memory of the read; 0 = no floor),
`DATE_WINDOW` (`true` — a read whose query names a span, such as "four weeks ago" or "last
Saturday", also searches the memories dated in that span, counted back from the call's
`query_time` or now), `RRF_DATE_WEIGHT` (1.0 — that arm's fusion weight), `DATE_WINDOW_SLOTS` (3
— the best memories from the span added on top of the k hits when they missed the cut),
`CORROBORATION_BASE` (0.5), `ONTOLOGY_EVOLUTION` (`false`),
`ONTOLOGY_MIN_SUPPORT` (3); working memory: `WORKING_SESSION_TTL_SECONDS` (3600),
`WORKING_CAPACITY` (7), `PIN_CAPACITY` (100 pinned memories per tenant and agent; pinning
past it unpins the oldest, which then decays normally), `TOPIC_SHIFT_THRESHOLD` (0.7), `TOPIC_EWA_ALPHA` (0.5),
`WEIGHT_EWA_ALPHA` (0.5), `WEIGHT_LAMBDA` (0.02); embedding cache:
`EMBEDDING_CACHE` (`true`), `EMBEDDING_CACHE_SIZE` (10000); entity vector cache:
`ENTITY_VECTOR_CACHE_MB` (64; 0 = off — without the entity ANN index, each batched write scans
the tenant's entities, and this keeps their embeddings in the core's memory so a scan downloads
only new or re-embedded ones. About 12 KB per entity at 1536 dimensions, so 64 MB holds about
5,000, shared by all tenants, least recently used first out. An embedding edited in place without
changing its model, version or `reembedded_at` is not noticed until restart); conflict: `ENTITY_MERGE_THRESHOLD` (0.9),
`ENTITY_FLAG_THRESHOLD` (0.6); durable writes: `WRITE_MAX_RETRIES` (5),
`WRITE_BACKOFF_BASE` (0.5), `WRITE_QUEUE_BACKEND` (`memory`; set `arango` in prod),
`WRITE_LEASE_SECONDS` (60), `WRITE_BATCH_SIZE` (1; see Batch commit below),
`WRITE_BATCH_LINGER_MS` (0; see Batch commit below),
`WRITE_WORKER_CONCURRENCY` (1; see Parallel agent groups below); connections:
`ARANGO_POOL_SIZE` (16; database connections leased to concurrent requests, the same again
for the `arango` write queue, and up to the same again for running retrieval arms in parallel when
the vector index is on; further requests wait for one); security: `REDACT_PII` (`true`), `REDACT_NAMES` (`true`), `API_KEYS` (unset = auth
open), `OIDC_ISSUER` (unset = JWT off; see Authentication below), `MAX_REQUEST_BYTES`
(1 MiB), `RATE_LIMIT_PER_MINUTE` (0 = off); scaling: `REDIS_URL` (unset = per-instance
limiter + cache; see Optional shared layer).

**Authentication (§17)** — bearer API keys. Set `API_KEYS` to a JSON map to enforce:
```bash
API_KEYS='{"k_acme_live":{"tenant_id":"acme","scope":"write"},
           "k_acme_ro":{"tenant_id":"acme","scope":"read"},
           "k_researcher":{"tenant_id":"acme","scope":"write","agent_ids":["research-1","research::*"]},
           "k_curator":{"tenant_id":"acme","scope":"consolidate","agent_ids":["research::*"]}}'
```
Unset → **open** (body-trusted, the keyless default). Set → `/v1` requires
`Authorization: Bearer <key>` (`401` otherwise), and `tenant_id`/`access_level` are
taken from the key, not the request (`403` on tenant mismatch or read-key write).
`/health` stays public.

**Per-agent binding + scopes (MA-7).** A key may add `agent_ids` to restrict which
agents it can act as: a **write** with a `ctx.agent_id` outside the list is `403`, and
cross-agent **reads** are silently filtered to the allowed set (they degrade, never fail).
Entries support a glob-lite suffix (`"research::*"`) for a whole crew tier. Maintenance
that changes the whole tenant (`dream`, `salience`, `community`, `ontology/*`), and reads
that span it (`graph`, `stats`, `entity`, unfiltered `entities`, proposals), need
`consolidate` scope from a bound key, like the curator above. Entity names and summaries are
shared across a tenant's agents, so binding is not a boundary for them; use separate tenants
where agents must not learn of each other. Scope is now
ordered `read < write < consolidate`; writing an **`*::insight`** tier (consolidated
memory, normally Dream-State-only) requires **`consolidate`** scope — a plain `write` key
gets `403`. `agent_ids` omitted → any agent (the pre-MA-7 default; existing keys are
unchanged). **Rotation:** add the new key alongside the old, roll clients over, then drop
the old key. Keep keys in the host env / a gitignored `.env`, never in the image or VCS.

**Delegate keys (MCP-1).** A key with `"delegate": true` belongs to a trusted service that
has *already authenticated* its caller — the MCP server in OAuth mode — and acts **on that
caller's behalf**: every request must assert the caller's identity in `X-On-Behalf-Of-Tenant`
(required), `X-On-Behalf-Of-Scope` (default `read`) and `X-On-Behalf-Of-Agents` (optional,
comma-separated). The key **caps** what it may assert — its `tenant_id` (or `"*"` for any
tenant, allowed only on delegate keys), its `scope` (an asserted scope above it is lowered) and
its `agent_ids` (asserting an agent outside them is `403`). A delegate key that asserts nothing is
`403`, and any *non*-delegate credential sending `X-On-Behalf-Of-*` is `403` — so the headers can't
be used to escalate. Delegation is static-key only (not JWT). Treat a delegate key like a root
credential for the tenants it covers: one per service, kept in that service's env only.
```bash
API_KEYS='{"d_mcp":{"tenant_id":"*","scope":"write","delegate":true}}'
```

**OIDC / JWT (§17)** — for federated/SSO deployments, set `OIDC_ISSUER` to also accept
signed bearer **JWTs** from an external IdP (Auth0/Okta/Cognito/Keycloak/…). Coexists
with `API_KEYS` (a JWT is verified when the bearer is a JWT; otherwise it's matched
against the static keys), so you can migrate incrementally.

| Var | Default | Notes |
|---|---|---|
| `OIDC_ISSUER` | — | Set = enable JWT auth (also flips enforced mode) |
| `OIDC_AUDIENCE` | — | Expected `aud`; when set, `aud` is verified |
| `OIDC_JWKS_URI` | `{issuer}/.well-known/jwks.json` | Signing-key endpoint (cached, `kid`-rotated) |
| `OIDC_ALGORITHMS` | `["RS256"]` | Signature-alg allowlist (blocks `none`/HS confusion) |
| `OIDC_TENANT_CLAIM` | `tenant_id` | Claim mapped to the tenant |
| `OIDC_SCOPE_CLAIM` | `scope` | Claim mapped to read/write/consolidate (highest match wins) |
| `OIDC_AGENT_CLAIM` | — | Optional (MA-7): claim whose value restricts the agents the token may act as (parity with a key's `agent_ids`) |
| `OIDC_LEEWAY_SECONDS` | `60` | Clock-skew tolerance for `exp`/`nbf` |

Verification is **fail-closed** (a JWKS-fetch error is a `401`, never an open pass).
**Revocation is by expiry only** — there's no server-side denylist, so configure the IdP
for **short-lived tokens** (revocation latency = token TTL). **Rotation** is the IdP's
job (signing-key rotation is picked up via JWKS `kid`); you don't edit anything here.
A token with an unknown `kid` forces at most one JWKS refetch per 30 seconds (and a fetch times
out after 5), so unauthenticated tokens with random `kid`s can't keep the IdP busy. A freshly
rotated key may therefore wait up to 30 seconds before tokens signed with it verify.

> **Secrets:** never commit keys. Use the host's environment or a gitignored
> `.env`. The repo's gitleaks hook + CI secret scan guard against leaks.

---

## Durable write path & dead letters (§15)

`/v1/store` and `/v1/step` enqueue idempotency-keyed intents; a worker **claims** one,
commits with exponential backoff (`WRITE_MAX_RETRIES` / `WRITE_BACKOFF_BASE`), then
**acks** it. Persistent failures land in the **`failed_writes`** collection
(dead-letter). Idempotency keys make retries/replays safe — they can't duplicate.

```bash
python -m arango_memory.ops replay      # re-enqueue + commit dead-lettered writes
```

`GET /health` reports how many are waiting (`failed_writes`); alert when it is above zero.

### Batch commit (`WRITE_BATCH_SIZE`)
By default a worker commits one intent at a time with `store()`, about 25–30 database round
trips each. On a core whose database is across a network, at about 90 ms a call,
that is about 2–3 s per write, so a burst of 100 writes takes minutes to drain.
Set `WRITE_BATCH_SIZE` above 1 (16 is a good start) and the worker claims up to that many intents in
one queue round trip, groups them by tenant and agent, commits each group with one bulk
`store_many` call (embeddings and entity writes batched too), and acks them together. On a local
test burst this took the database calls from 31 per write to 1.3.

- **Which writes batch.** Plain episodic writes with no `session_id`, in `lite` memory mode.
  Session-bound writes, `working` memory and `full` mode keep the per-intent `store()` path,
  because the bulk path skips prospective indexing, working-capacity eviction and per-session topic
  tracking.
- **Failure handling.** If a batch fails, its intents are retried one at a time, so retry,
  backoff and dead-lettering still isolate a bad intent. Commits are idempotency-keyed, so this
  is safe after a partial batch.
- **Documented difference.** Within one batch, two differently named but similar *new* entities
  are not merged until consolidation (exact-name repeats still merge); the edge weight folds once
  per batch. See `write_entities_many`.
- **Observability.** `/health` `latency_ms` gains `write_many.embed`, `.insert` (episodes and
  memories, one statement) and `.entities` (and inside it `write_many.entities.extract`, `.embed`,
  `.pool` (the candidate fetch), `.match`, `.increment`, `.upsert` and `.edges` (the `mentions`,
  `produced_by` and `relates_to` edges, one statement)), one sample per batch. The `write` key then
  holds one sample per batch (its `count` is the number of writes it covered), not per write.
- The lease (`WRITE_LEASE_SECONDS`) must outlast a whole batch, not one write; 60 s is ample.

An idle worker takes the first write of a burst as soon as it sees it, so that write commits
alone while the rest wait behind it. `WRITE_BATCH_LINGER_MS` (0 = off; 200 is a reasonable
start) makes the worker wait that long and then claim again before committing. It waits only
when it was idle, so a lone write is delayed by the same amount and a busy queue is not.
Keep it far below `WRITE_LEASE_SECONDS`.

### Parallel agent groups (`WRITE_WORKER_CONCURRENCY`)
A batch round commits one `store_many` per agent, one after another, and each call costs a fixed
number of database round trips (about 2 s at 90 ms a call). Four agents writing at once
therefore drain in about four calls' time. Set `WRITE_WORKER_CONCURRENCY` to the number of agents
you expect to write together (2–4 is typical, max 16) and the groups in a round commit in
parallel instead, each on its own database connection. It only helps with `WRITE_BATCH_SIZE` above
1, and a round with a single agent in it runs as before.

- **Order.** One agent's writes always run in order on one thread; the round is acked after every
  group has finished.
- **Conflicts.** Groups that touch the same entity or edge at the same moment can hit an ArangoDB
  write-write conflict or unique-key violation. A graph write (entities and their edges) is retried
  where it conflicts, with backoff, up to 8 attempts; if all fail, the log says
  `graph write still conflicting` and that write's entity links may be missing. A conflict elsewhere
  retries the whole batch up to three times (`batch hit a write conflict; retrying`), then falls
  back to per-intent commits. Replaying a write whose turn is already stored never rebuilds its
  graph.
- **Failure handling.** If a group raises (for example the database dropped while dead-lettering),
  the other groups finish first, then the round is released and committed again.
- **Extractors.** A CPU-bound extractor (spaCy, GLiNER, the fake one) is serialised by a lock;
  I/O-bound ones (Haiku) run concurrently. The embedder must tolerate concurrent calls, as it
  already does when request threads embed queries while the worker embeds writes.
- **Connections.** Each pool thread opens its own connection, so the core holds up to
  `WRITE_WORKER_CONCURRENCY` more connections to the database.

### Queue backend (`WRITE_QUEUE_BACKEND`)
- **`memory`** (default) — in-process; fast and zero-config for dev/CI. Intents that
  are enqueued but not yet committed are **lost if the process dies** (the client
  already got `{status:queued}`). Fine for a single-instance demo.
- **`arango`** — **set this in production.** Intents persist to a `write_intents`
  collection; `claim` leases an intent (`WRITE_LEASE_SECONDS`, default 60) and `ack`
  deletes it only after commit, so a crash between accept and commit **redelivers**
  after the lease expires (at-least-once; idempotency keys dedupe). Survives restarts.

**Multi-instance:** run N stateless API instances + worker(s) over the **same**
`arango` queue + DB; the exclusive-locked `claim` prevents two workers taking the
same intent (the in-process caches just run cold per instance). The `memory` backend
is single-process only. Limits with several processes: schema setup has no cross-process
lock (start one instance first after an upgrade); maintenance passes and inline (`sync`)
writes are serialized per process; forget and purge don't clear other processes' in-memory
caches or wait for their inline writes.

**Redis/SQS** slot in behind the same `WriteQueue` protocol (`enqueue`/`claim`/`ack`/
`nack`) when queue throughput outgrows ArangoDB — roadmap, not built. (The write queue
stays ArangoDB-backed; `REDIS_URL` below is for the rate limiter + embedding cache only.)

---

## Optional shared layer (Redis)

By default the **rate limiter** and **embedding cache** are per-instance. Set
**`REDIS_URL`** (and install the extra: `pip install 'arango-memory[redis]'`) to share
them across instances — the only state that needs to be common when you scale out:

- **Rate limiter** → one **global** budget (atomic `INCR`+`EXPIRE`), so `RATE_LIMIT_PER_MINUTE`
  means what it says regardless of instance count (vs N× per-instance).
- **Embedding cache** → shared vectors (JSON, 30-day TTL), so a name embedded on one
  instance is reused by all (fewer paid embedding calls; new instances start warm).
  Per-tenant key namespacing (§24) is preserved.

**Fail-soft:** a Redis outage never breaks a request — the limiter **fails open**
(allows) and the cache **falls through** to a direct embed. Set Redis
`maxmemory-policy allkeys-lru` for a hard cache cap. Not shared: the query (HyDE/gate)
cache and the `/health` latency window (both still per-instance). The durable write
queue is unaffected (it's ArangoDB-backed).

---

## Scheduled / maintenance jobs

These are **callable passes**, not background timers — schedule them (cron, a
Vercel Cron hitting the endpoint, or an ops job). `POST /v1/decay` covers one tenant per
call; the Python function can cover every tenant at once:

| Job | Trigger | Effect |
|---|---|---|
| **Decay sweep** (§11) | `POST /v1/decay` (`dry_run` to preview) or `arango_memory.lifecycle.decay.decay_sweep(db, after_days=settings.sweep_superseded_after_days)` | Soft-deprecates superseded episodic memories unread for that long (needs `FACT_SUPERSESSION`; never retires by age alone): the caller's tenant over HTTP; in Python **every tenant** unless `tenant_id` is given |
| **Dream State** (§13) | `POST /v1/dream` or `run_dream_state(...)` | Conflict confirm → supersede, distillation; circuit breaker |
| **Salience** (§9) | `POST /v1/salience` or `compute_centrality(...)` | Recompute PageRank `centrality` |
| **Community** (§9/§13) | `POST /v1/community` or `compute_communities(...)` | Recompute label-propagation `community` labels (scopes Dream State) |
| **Ontology scan** (§13, flag) | `POST /v1/ontology/scan` or `propose_relationship_types(...)` | Propose typed relationships from `associated_with` clusters (needs `ONTOLOGY_EVOLUTION=true` + a real generator; human approves) |

Background LLM work (Dream State distillation) needs a real generator —
set `GENERATION_PROVIDER=anthropic` + `ANTHROPIC_API_KEY` or it no-ops on the fake.

---

## Vector index (§7)

A Faiss IVF index trains lazily once the corpus reaches **`VECTOR_N_LISTS × VECTOR_TRAIN_FACTOR`**
docs (defaults 64 × 40 = 2 560). Only reads of large scopes use it: if a read's tenant and agents
have at most **`VECTOR_EXACT_MAX_MEMORIES`** memories (5000; 0 = never scan), it scans them exactly,
index or not. Past that it uses the index, or BM25 + graph while there is none. The keyless `fake`
embedder never scans: its vectors carry no meaning.

The index is approximate and shared by all tenants, so it serves small tenants worst. Measured on
37,000 memories of 1,536 dimensions, one client, default `N_PROBE` 10:

| Memories in scope | Scan | Index | True top 10 the index finds |
|---|---|---|---|
| 1,095 | 13 ms | 40 ms | 72% |
| 2,606 | 25 ms | 49 ms | 72% |
| 5,079 | 42 ms | 48 ms | 84% |
| 10,375 | 81 ms | 58 ms | 85% |

A first read of memories not yet in the database's memory is slower (up to ~1.5 s seen). The
training factor exists because IVF trains one centroid per list — building at exactly `n_lists`
docs gives ~one point per centroid, which returns garbage (the `n_lists ≪ corpus` rule).
Keep `VECTOR_N_LISTS` well below your expected corpus.

Request paths cache the index state per process for 60 s, so crossing the threshold, or a
rebuild run from another process (`ops vector-rebuild`), can take that long to be noticed. A
build the database rejects is logged as `vector index build rejected` and retried after 10
minutes. While the index is unavailable, lite retrieval skips the query embedding unless fact
keys are on.

```bash
python -m arango_memory.ops vector-rebuild        # drop + recreate the index
python -m arango_memory.ops embeddings-migrate     # re-embed stale docs, then rebuild
python -m arango_memory.ops vector-diag            # probe the arm; print the RAW failure reason
```
Run `embeddings-migrate` after switching `EMBEDDING_PROVIDER`/`EMBEDDING_MODEL`
(dimensions/version change). `purge` (hard delete) drops the index; it self-heals.
`vector-diag` runs a real retrieval and prints the exact `AQLQueryExecuteError` (not the
swallowed "retrieve degraded") plus the corpus/threshold/index-state — use it first when
the vector arm looks off.

**Changing `VECTOR_N_LISTS` needs a wipe or rebuild:** `ensure_vector_index` no-ops when an
index already exists, so a new `n_lists` only takes effect after `ops vector-rebuild` (or
`docker compose down -v`).

### Running the LoCoMo benchmark (§23)

Needs real embeddings (`EMBEDDING_PROVIDER=openai` + `OPENAI_API_KEY`) and the converted
dataset (`core/converted.json`, gitignored — build it with `locomo_convert`).

1. **One clean ArangoDB on 8529** — `docker ps | grep arango` should show exactly the
   root-compose container. `docker compose up` now raises `vm.max_map_count` for you.
2. **Start fresh so the index retrains at the current `n_lists`:** `docker compose down -v && up`.
3. `make benchmark DATASET=converted.json MODE=lite` (from `core/`).
4. **If it degrades:** `python -m arango_memory.ops vector-diag` prints the raw AQL error +
   corpus/threshold/index-state. With defaults the vector index trains at 2 560 docs, so a
   small run may legitimately have no index (`vector: deferred`) — lower `VECTOR_N_LISTS`
   **and** `VECTOR_TRAIN_FACTOR` together for a small-corpus vector run.

**Multi-hop mode (RQ-1).** `MODE=multihop` decomposes each question into sub-lookups for
the multi-hop category (§9). It needs a real generator (`GENERATION_PROVIDER=anthropic` +
`ANTHROPIC_API_KEY`) — with the `fake` generator, decomposition returns one lookup and it
falls back to single-shot. Cost per question is one decompose call + up to
`DECOMPOSE_MAX_SUBQUERIES`× the retrievals, so **smoke a subset first** (build a
multi-hop-only `converted.json`) and estimate token spend before the full 1531-Q run.

### Running the MuSiQue benchmark (BX-1, §23)

LoCoMo's multi-hop `gold_fact` is a single turn, so it can't test multi-hop *retrieval*
(DESIGN §23). [MuSiQue-Ans](https://github.com/StonyBrookNLP/musique) is genuinely
multi-evidence — use it to exercise the multi-evidence recall metric. Bring-your-own
(externally licensed, never committed).

1. Convert (JSONL → runner schema; `--limit` for a smoke subset):
   `python -m arango_memory.eval.musique_convert musique_ans_v1.0_dev.jsonl musique.json --limit 200`
2. Run (real embeddings; add `MODE=multihop` to also re-trial RQ-1 on data with headroom):
   `make benchmark DATASET=musique.json MODE=lite`

Each question becomes its own tenant with its ~20 candidate paragraphs (supporting +
distractors) as the corpus, faithful to MuSiQue's given-context setting. The report adds
**`recall-frac`** (graded mean fraction of the support set retrieved) next to the all-hops
`Recall@k`; read `recall-frac` as the primary multi-evidence signal.

**Pooled corpus (BX-2, open retrieval).** By default each MuSiQue question is its own
~20-paragraph tenant (given-context — every gold is trivially in the pool). Add `--pooled`
to the converter to merge all selected questions' **deduped** paragraphs into **one shared
tenant**, so each query retrieves against the whole corpus (thousands of docs) — the
open-retrieval stress test that can surface *first-stage-recall* misses:

```
python -m arango_memory.eval.musique_convert musique_ans_v1.0_dev.jsonl musique-pooled.json --limit 200 --pooled
python -m arango_memory.eval.pool_diag musique-pooled.json --pool 100 --lightweight   # look for RECALL (out-of-pool) misses
```

**2WikiMultiHopQA (open corpus, graph-arm test).** `twowiki_convert` reads the HippoRAG 2 release
(`osunlp/HippoRAG_2` on Hugging Face: `2wikimultihopqa.json` + `2wikimultihopqa_corpus.json`) into
one shared tenant. By default the corpus is the selected questions' context passages;
`--full-corpus` ingests all 6,119. Each question's gold passages are its supporting titles.

```
python -m arango_memory.eval.twowiki_convert 2wikimultihopqa.json 2wikimultihopqa_corpus.json twowiki.json --limit 200
```

**Use `--lightweight` for a pooled `pool_diag` run (BX-3).** A full pooled corpus stalls
otherwise: per-`store()` entity resolution is ~O(n²) as the single tenant fills (a ~3k-doc
corpus took ~12 h to ingest), and the graph arm fans out and times out retrieval. First-stage
recall only needs BM25 + vector, so `--lightweight` ingests with **no entity extraction** and
probes with the **graph arm off** — completing in minutes. It routes *around* the scalability
limit, it does not fix it (DESIGN §23). Numbers here are **not** comparable to the per-question
runs — a different (harder) regime.

**Cross-encoder rerank (RQ-2b).** Add `RERANK=--rerank` to any run to re-rank the fused
pool with a cross-encoder before MMR — the fix for the ranking-bound misses RQ-2a found.
Needs the local reranker: install the extra and select it, then run:

```
uv pip install -e '.[rerank]'   # sentence-transformers + the model download on first use
RERANKER_PROVIDER=local make benchmark DATASET=musique.json MODE=lite RERANK=--rerank
```

Compare `recall-frac` / all-hops `Recall@k` against the un-reranked baseline on the same
dataset (the reranker is CPU-heavy — expect higher latency; it's off the lite hot path).

**Judged LoCoMo answers.** Token-F1 scores a right date written another way as wrong (context
shows `2023-05-07`, LoCoMo's gold says `7 May 2023`). With a real generator
(`GENERATION_PROVIDER=anthropic`), `--judge` also grades each answer with the LongMemEval judge
and reports accuracy overall and per category. To measure what session dates are worth, run it
twice, once with `--no-event-times` (turns stored undated), each with `--scores-out <file>.jsonl`
to pair the two runs question by question (results of such a run: DESIGN.md, "LoCoMo: what
session dates are worth"):

```
python -m arango_memory.eval.benchmark locomo.json --rerank --judge --scores-out dated.jsonl
python -m arango_memory.eval.benchmark locomo.json --rerank --judge --no-event-times --scores-out undated.jsonl
```

### Running the LongMemEval benchmark (LME-1, §23)

Where LoCoMo/MuSiQue score *retrieval* recall, LongMemEval scores **end-to-end answer
accuracy** — the metric the long-term-memory field reports. Bring-your-own
([longmemeval_s.json](https://github.com/xiaowu0162/LongMemEval), externally licensed, never
committed). Needs real embeddings **and** a real generator (the answerer + the LLM judge):
`EMBEDDING_PROVIDER=openai GENERATION_PROVIDER=anthropic` + keys.

1. Convert (JSONL/JSON → runner schema). LongMemEval-S is **grouped by question type**, so a
   plain `--limit N` returns a single category — use **`--stratified`** to sample `--limit`
   questions evenly across all six types for a representative first pass (it prints the type
   distribution):
   `python -m arango_memory.eval.longmemeval_convert longmemeval_s.json lme.json --stratified --limit 90`
   Abstention questions (`_abs`) are sampled as their own stratum, and evidence labels are
   carried by default (`--no-evidence` drops them). `--exclude lme.json` skips an earlier
   sample's questions, for a held-out set.
2. Run (compose with `--rerank` / `MODE=multihop` as for the other benchmarks):
   `make longmemeval LME_DATASET=lme.json MODE=lite RERANK=--rerank`
   The harness retrieves 20 memories into an 8,000-token context (`--k`, `--max-memory-tokens`;
   `LME_K` in the Makefile). It answers with a LongMemEval prompt and grades with the official
   per-type rules (DESIGN §23 rev 104).

**Ingestion is batched (IN-5).** Each history is ingested in **one `store_many` call** — bulk
record (IN-1) plus, with `--extract`, the **batched graph pass** (IN-2). The old per-turn
`store()` loop (and its ~O(n²) entity-resolution BX-2 wall) is gone, so **`--extract` is now
affordable** — pass it to run with the **graph ON**, which measures the *product* (entity
supersession for `knowledge-update`, cross-session links for `multi-session`), not just the
BM25+vector substrate. Session dates ride as an **`event_time` field** (stored as ISO; the
LongMemEval and LoCoMo converters both carry them) surfaced in the retrieved context (IN-4), never folded into the matched text (an earlier text-prefix version lifted
`temporal-reasoning` but cost `single-session-user` recall). Each chat is stored as its own session
with a turn position, so a `+neighbors` variant can inject the turn before and after each hit. `--limit`/`--stratified` still
recommended for a first pass (each question still embeds its whole history); keep
`EXTRACTION_PROVIDER=fake` + `MEMORY_MODE=lite` unless you specifically want LLM extraction.

Each question becomes its own tenant (its evidence + distractor sessions as the corpus). The
report is **Accuracy** overall + per `question_type`, plus a **correct-decline rate** over the
abstention (`_abs`) questions. `--min-accuracy X` makes the run exit nonzero below a gate.
Note the accuracy partly reflects the answerer/judge model, so record which model was used and
read it alongside the LoCoMo/MuSiQue retrieval-recall numbers (which isolate the memory layer). How
much the answering model moves the score is measured in DESIGN.md ("LongMemEval: the answering
model sets the ceiling"): about 0.84 answered by Haiku 5.5 and 0.91 by Sonnet 5.5, from the same
memories.

**Comparing rerank scorings (RQ-3).** `--rerank-scoring replace,rrf,event_time:0.2` evaluates
each variant against **one** ingest per question (read-only retrieval probes, so variants see
identical state) and adds an exact **McNemar** paired test of each variant against the first.
The converter carries the `has_answer` turns + session dates by default; the report then
adds **evidence recall@k** and, for `knowledge-update`, **newest-above-stale** — is the updated
statement of a fact ranked above the stale one — scored deterministically, no LLM judge.
**`--retrieval-only`** skips the answerer + judge (no LLM spend) and reports only those evidence
metrics — cheap enough to sweep `event_time` weights. `--types` / `--offset` / `--limit` carve
disjoint dev/test splits, e.g. tune on `--types knowledge-update --limit 26` and report on
`--types knowledge-update --offset 26`. Don't re-run a variant into an existing `ARANGO_DB` with
`--extract`: `store_many` would re-count graph beliefs — use a fresh DB per ingest.
To repeat only the answer step, use **`--answer-only`** with the same `ARANGO_DB`. It skips ingest
and Dream and reuses what the earlier run stored, so repeated passes measure answerer and judge
noise cheaply. Give each pass its own `--checkpoint`.
The answering model and the judge are set apart: **`--answer-model`** picks the model that answers
and **`--answer-thinking`** lets it think (with an 8,000-token answer budget, since thinking counts
against it), while **`--judge-model`** picks the grader, which always runs with thinking off. Both
default to `BACKGROUND_MODEL`, so an answerer experiment on one ingest never changes the grading:

```
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only --answer-thinking \
  --checkpoint think_p1.jsonl
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only \
  --answer-model claude-sonnet-5-5 --checkpoint sonnet_p1.jsonl
```
**`--observations`** writes observations (DESIGN §13) for each question after ingest and Dream:
one LLM call per subject and batch of new memories. Without `--extract` only the user subject
has memories. **`--observations-out obs.jsonl`** dumps every observation with the text of its
evidence, for spot checks. To compare with and without observations on one ingest, load once,
answer, then add observations to the same `ARANGO_DB` and answer again:

```
python -m arango_memory.eval.longmemeval q.json --rerank --checkpoint base_p1.jsonl
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only --checkpoint base_p2.jsonl
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only --checkpoint base_p3.jsonl
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only --observations \
  --observations-out obs.jsonl --checkpoint obs_p1.jsonl
python -m arango_memory.eval.longmemeval q.json --rerank --answer-only --checkpoint obs_p2.jsonl
```

`--answer-only --observations` writes observations for memories not yet observed, then answers;
later `--answer-only` passes read them like any memory. Run every baseline pass before it, and
compare only `--answer-only` passes: the pass that ingests found less evidence and scored lower in
both samples measured (DESIGN §23), so leave `base_p1` out of the baseline.
For long runs pass **`--checkpoint scores.jsonl`**: each question's scores are appended as it
finishes, and **`--resume`** (same `ARANGO_DB`) skips scored questions and purges + redoes any
interrupted one — a DB outage an hour in costs one question, not the run. Keep checkpoints out
of `/tmp` (a reboot clears it); `core/bench_runs/` is gitignored for this.

### Recall vs corpus size (RCV-1)

The chart of the project's thesis: does fusion hold recall as an open corpus grows while
vector-only degrades? Uses a **pooled** MuSiQue corpus (one tenant). Fixes a probe set and grows
the distractors, measuring recall of three arms (fused / vector-only / BM25-only) at each step.
Real curve needs real embeddings (`EMBEDDING_PROVIDER=openai` + key); keyless runs prove plumbing
only (FakeEmbedder has no semantics).

```
python -m arango_memory.eval.musique_convert musique_ans_v1.0_dev.jsonl pooled.json --limit 500 --pooled
make recall-curve CURVE_DATASET=pooled.json CURVE_CSV=curve.csv   # sweeps sizes, writes curve.csv
python -m arango_memory.eval.plot_recall_curve curve.csv curve.png   # optional (needs matplotlib)
```

Distractors ingest with `extract=False` (no entity resolution, graph off — the BX-3 lever) so the
sweep runs in minutes; "fused" here is BM25+vector. Tune `--probes` (fixed scored set) and `--step`
(distractors per checkpoint). The CSV (`corpus_size,arm,recall_frac,recall_hit`) is the durable
artifact; the plot just draws it.

**Interpreting the curve (rev 92).** Two caveats the first real run exposed: (1) below the IVF
training threshold (`vector_n_lists × vector_train_factor`, default 2,560 docs) the vector index is
deferred, so all three arms read as BM25 (measured before the exact scan covered small stores) — the size-degradation signal only exists past that point;
(2) a 3,075-doc single-tenant corpus is **not** large enough to show pure-vector ANN decay — properly
probed, the vector arm leads there. The thesis chart needs a much larger corpus (10k–100k+); the
smaller sweep is a plumbing/tuning check, not a result to quote. See DESIGN §23 (RCV-1).
With `RERANKER_PROVIDER=fake` the run uses the keyless token-overlap stand-in (CI/plumbing
only, not a real quality signal).

### Retrieval-miss diagnostic (RQ-2a)

Splits recall misses into **ranking** (gold is in the fused pool but below top-k → a
reranker helps) vs **recall** (gold absent from the pool → first-stage retrieval must
improve). Read-only, no LLM calls; run it on the same converted dataset:

```
python -m arango_memory.eval.pool_diag musique.json --k 10 --pool 100
```

It prints the overall + per-category `ranking / recall` split of the misses and names the
implied RQ-2b lever (reranker vs query expansion). Point it at MuSiQue (which has real
retrieval headroom); on LoCoMo the split is less informative.

### Scaling profiler (SC-1a)

Measures how `store()` and `retrieve()` latency grow as **one tenant** fills, to confirm the
O(N²) ingestion curve (entity resolution full-scans the tenant's entities per write — no
vector index on `entities`) and baseline the SC-1b fix:

```
python -m arango_memory.eval.scaling_profile --max 3000 --step 500 --probes 20
```

Prints a `size / store_p50 / store_p99 / retrieve_p50 / retrieve_p99` table plus the
store-latency growth factor. **It is slow by design** — it's measuring the very slowdown, so
per-`store()` climbs as the tenant grows. Run it against a DB whose vector-index dimension
matches your embedder (the persisted index is built at first ingest: 1536 for `openai`, 256
for `fake` — mixing them errors); `docker compose down -v && up` for a clean run. After SC-1b
the `store_p50` column should stay roughly flat instead of climbing.

---

## Observability (§18)

- **`GET /ready`** — readiness: `200` when the DB is reachable, `503` when not (wire the
  orchestrator's readiness probe here; `/health` stays liveness-only). Public.
- **`GET /health`** — liveness + DB reachability + vector-arm state + process-global
  latency (`{status, arango, vector, mode, latency_ms}`). `vector` is `trained` /
  `deferred` (no index yet → exact scan, see [Vector index](#vector-index-7)) / `unknown` (DB
  unreachable). `write_worker` is `running` while the background write worker's thread is alive and
  `stopped` if it is not (queued writes then pile up undrained until a restart; the response
  stays `200`). `failed_writes` is the number of dead-lettered writes waiting for
  `ops replay`, across all tenants (`null` when it can't be read). `latency_ms` holds p50/p95/p99 (ms) over
  a rolling window per operation (`retrieval.lite`, `retrieval.full`, `write`),
  for checking tail latency against the §23 targets (**core retrieval p99 ≤ 200ms;
  lite end-to-end ≤ 250ms**) without an OTEL exporter. Empty until traffic flows;
  it's a rolling **in-process** window, so it's per-instance.
  Reads are split into per-stage keys, one sample per read: `retrieve.embed` (query
  embedding), `.bm25`, `.vector_check`, `.vector`, `.facts`, `.graph`, `.fuse` (RRF + recency),
  `.rerank`, `.mmr`, `.supersession`, `.entities`, `.neighbors`, `.assemble` and `.access` (the
  spaced-repetition refresh write). A stage that did not run for a read has no sample.
  `write` is split into per-stage keys, one sample per write, so you can see where a commit's
  time goes: `write.redact`, `write.episode`, `write.embed`, `write.session`, `write.memory`,
  `write.entities`, and inside it `write.entities.extract`, `.embed`, `.candidates` (entity
  resolution lookups), `.match`, `.upsert`, `.edges`, `.relations` and `.relate`. A stage that did
  not run for a write (for example `session`, or `entities` for an `extract=false` write or a turn
  with no entities) has no sample for it. The turn and its entity names are embedded in one call,
  timed as `write.embed`; `write.entities.embed` appears only for direct `write_entities` callers.
  `write.entities.extract` runs before the embedding and is not part of `write.entities`; the other
  `write.entities.*` keys are. The stage keys do not sum exactly to `write`.
  On the API, `retrieve.access` is written after the response is sent, so it is not part of the
  request's `retrieval.<mode>` time; a failed write is logged and counted as `degraded`
  (`op="access"`); the access log line's `duration_ms` still includes it. With the vector index on, `retrieve.bm25`, `.vector` and `.facts` overlap.
- **`GET /v1/stats?tenant_id=`** — per-tenant collection counts.
- **OTEL spans** — emitted around `memory.write` / `memory.retrieve`; **no-op
  unless** an OpenTelemetry provider is configured in the host process.
- **OTEL meters** — counters + histograms under the `memory.*` namespace
  (`memory.writes`, `memory.retrievals` + `memory.retrieval.duration`/`.results`/
  `.tokens` histograms, `memory.degraded`, `memory.conflicts`, `memory.decay.pruned`,
  `memory.consolidations`, `memory.cache.lookups`, `memory.embedding_cache.lookups`).
  Recorded automatically from the
  emitter; export them by configuring a `MeterProvider` (e.g. the Prometheus or OTLP
  exporter) in the host process — no-op otherwise. A runnable sample collector +
  Prometheus + Grafana dashboard lives in
  [`deploy/observability/`](../deploy/observability/README.md).
- **`MemoryMetrics`** event emitter — `retrieval`/`write`/`degraded`/`decay`/
  `consolidation`/`conflict`/`cache`/`embedding_cache`/`topic_shift`/`graph` events;
  subscribe in-process.
- **Structured logs** (§18) — stdlib logging on the `arango_memory` logger:
  `LOG_FORMAT=text` (human, dev/CI default) or `json` (one object/line for log
  pipelines), at `LOG_LEVEL` (INFO). Every line carries a **`request_id`**
  (correlation id) + **`tenant`**. A `RequestLogMiddleware` assigns/echoes
  `X-Request-ID` (honoring an inbound one) and logs an access line per request
  (method/path/status/`duration_ms`); the worker's **dead-letter** and **degraded
  retrieve** paths log too, sharing the id. `/health` isn't access-logged.

---

## Security ops (§17)

- **PII redaction** is on by default (`REDACT_PII=true`). A pattern pass replaces
  credentials (API keys and tokens in common vendor formats, JSON Web Tokens, PEM private keys,
  passwords in URLs, `bearer` and `Authorization: Basic` values), e-mail addresses, US social
  security numbers and card numbers. It runs on memory text before the write is queued, on tool
  arguments and pattern summaries (any string under a field such as `password`, `api_key` or
  `authorization` is replaced whatever it looks like), on seeded profile items and on
  dead-letter error text.
  - **What it does not catch:** names, postal addresses, phone numbers, and credentials in a
    format it doesn't know. Treat it as a safety net, not a guarantee.
  - **Full mode** adds a model pass for contextual PII (people's names, addresses, phone numbers) to
    memory text when the write commits. Until then the queue holds the pattern-redacted text,
    and a dead letter keeps it. It also covers tool-step arguments and pattern
    summaries (one model call per string with a letter in it) and seed items; a seed item that
    is nothing but personal data is not stored, and a refused seed returns 503. It does not
    cover `store_many`.
  - Long text goes to the model in pieces of 6,000 characters. If a reply is still cut off,
    the write fails (and is retried, then dead-lettered) rather than storing partial text.
    So does a refusal or empty reply, or a reply that changes more than short spans: a queued
    write lands in `failed_writes` with the reason in `error`, and a `sync` write returns 503.
    Watch the `write dead-lettered` log line; `ops replay` commits what the model now accepts.
  - **Organization names are kept:** companies and other organizations are not treated as
    personal data, so they stay in the text and the memory graph.
  - **Keeping people's names:** replacing names also removes people from the memory graph. Set
    `REDACT_NAMES=false` to have the model pass keep them too while still replacing addresses
    and phone numbers; the pattern pass is unchanged. It is the
    model that follows the instruction, so neither behaviour is guaranteed. Lite mode has no
    model pass and keeps names either way. Text already stored is not rewritten.
  - CrewAI record `metadata`, `categories` and `scope` are stored as given.
  - Rows written before a pattern existed are not rewritten.
- **Right to be forgotten** — `POST /v1/forget`: soft delete, or `"hard": true` to delete
  (vertices + touching edges, episodes via the sanctioned WORM bypass, sessions, cached
  embeddings; drops the vector index to self-heal). What each removes: see `api.md`.
  - Use the endpoint on a running core. The `forget` / `purge` callables act only on what is
    stored when they run; they don't wait for a write that is mid-commit.
  - **Check `in_flight`** in the response. Above 0, a write was still committing after 30 s
    (or its worker died holding it): call again once it finishes.
  - A write sent while the call runs counts as new and may be stored.
  - With several core processes, an inline (`sync: true`) write running in another process is
    not waited for. A write that outlives `WRITE_LEASE_SECONDS` isn't either.
  - Cached embeddings are cleared per tenant (also on an agent's purge), in this process and in
    Redis. Other processes' in-memory caches keep theirs until evicted or restarted. Entries
    cached by an older version aren't found; in Redis they expire within 30 days. If Redis is
    unreachable the purge fails after deleting the documents: repeat it.
  - An agent's erasure covers rows that carry its id. An entity first created by another agent
    stays, including any summary drawn from several agents' memories.
  - Tenant backups and logs are outside the core's reach.
- **ABAC** — mutating endpoints require `access_level: "write"` (see `api.md`).
- **Embeddings** are never returned over the API (inversion defense). They are stored as
  plain vectors — **encryption at rest is a storage-layer responsibility** (the app can't
  encrypt the field without breaking vector search). For sensitive corpora, enable
  **ArangoDB Enterprise encryption-at-rest** (`--rocksdb.encryption-keyfile`) or run on an
  encrypted disk/volume; the per-tenant cache namespacing + never-returned guarantees are
  the app-level defenses (§17).
- **Abuse limits** — `MAX_REQUEST_BYTES` (default 1 MiB, always on) rejects oversized
  bodies with **`413`** before they're buffered. `RATE_LIMIT_PER_MINUTE` (`0` = off)
  throttles per **tenant** (authenticated) or **client IP** (open mode) with **`429`**
  + `Retry-After`; `/health` is exempt. Per-instance by default (N instances → N× the
  cap); set **`REDIS_URL`** (below) for one shared cross-instance budget.

---

## ArangoDB memory (local Docker)

arangod sizes its RocksDB block cache, in-memory cache, write buffers and AQL memory limits from
the RAM it *detects*. In a container that is the whole Docker VM, which it shares with the core
and anything else running there. On a 7.7 GiB Docker Desktop VM an idle, **empty** server after
the RQ-3 LongMemEval rerun held 4.19 GB RSS (it had peaked at 6.08 GB):

| Where | Size | Metric |
|---|---|---|
| RocksDB block cache (full, auto-sized to ~30% of the VM) | 1.85 GB | `rocksdb_block_cache_usage` |
| RocksDB write buffers | 0.39 GB | `rocksdb_size_all_mem_tables` |
| ArangoDB caches, AQL, index estimates | < 20 MB | `*_memory_usage` |
| Untracked: heap the allocator kept after the peak | ~1.95 GB | RSS minus the above |

The Docker VM also has transparent huge pages set to `always` (arangod warns at startup), and 805 MB
of that RSS was in huge pages. The Faiss indexes were **not** a separate cost: measured on a
scratch 3.12.9.1 with 100k 1536-dim entities, an index no query touches adds nothing measurable
after a restart (370 MB vs 408 MB without). Building it peaks at about +650 MB for ~5 s, and the
first ANN query reads roughly `nProbe / nLists` of its lists (+214 MB) through RocksDB.

`docker-compose.yml` therefore sets `ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY` from
**`ARANGO_DETECTED_MEMORY`** (default `4G`). That gives a 512 MiB block cache, a 256 MiB in-memory
cache, and 3.24 GB of total AQL memory (2.4 GB per query). Raise it on a dedicated host. It takes
effect when the container is recreated (`docker compose up -d arangodb`); the data volume is kept.

To see what grows during a long run, sample the server alongside it:
```bash
python -m arango_memory.ops mem-sample --interval 30 >> bench_runs/mem.jsonl
```
Each line holds `rss_mib`, the tracked parts above, `untracked_mib`, and the `entities` /
`memories` / `vector_indexes` held across **all** databases. The command is read-only and keeps
sampling through an outage (it writes an `error` line), so an OOM kill shows up as the last good
sample followed by errors.

---

## Troubleshooting

Start with the health report. It only reads, so it is safe against production:

```bash
arango-memory-ops doctor          # or: python -m arango_memory.ops doctor [--json]
```

It checks, for the database in `ARANGO_DB`:

| Check | Looks for | Fix it points to |
|---|---|---|
| schema | missing collections, view or graph; migrations behind the code | start the core once |
| vector index | no index although the corpus is past the training threshold | `vector-diag`, then `vector-rebuild` |
| embeddings | memories or entities not on the configured embedding model | `embeddings-migrate` |
| write queue | (`WRITE_QUEUE_BACKEND=arango`) writes queued over 10 minutes, expired leases | a running write worker |
| dead letters | writes that ran out of retries, grouped by error | fix the cause, then `replay` |
| decay | over 10% of live episodic memories superseded and due to retire | schedule `POST /v1/decay` |
| graph | entities no memory mentions (over 5%), mention edges whose endpoint is gone | — |

Each line is ✓ ok, ⚠ warn or ✗ fail, with the fix under any that isn't ok. It exits 1 if any
check fails, so it can gate a deploy. A schema failure skips the other checks. The embedding
and graph checks read every memory and entity: about 40 s on a 45,000-memory database.

| Symptom | Cause / fix |
|---|---|
| Retrieval returns hits but **no vector results** | The Faiss IVF index trains only once the corpus reaches `VECTOR_N_LISTS × VECTOR_TRAIN_FACTOR` docs (default 64 × 40 = 2 560); below that, only reads of at most `VECTOR_EXACT_MAX_MEMORIES` (5000) memories search by meaning, by exact scan, and never with the keyless `fake` embedder (set `EMBEDDING_PROVIDER=openai`). Check `GET /health` → `vector: deferred`, or `python -m arango_memory.ops vector-diag`. |
| `ERR 1554/1555 vector index not ready` on rebuild | Corpus below the threshold. Wait for more data, or lower `VECTOR_N_LISTS` **and** `VECTOR_TRAIN_FACTOR` for small deployments — then `ops vector-rebuild` (a plain restart won't rebuild an existing index). |
| Persistent **"retrieve degraded"** with no reason | Run `python -m arango_memory.ops vector-diag` — it prints the raw `AQLQueryExecuteError`. The CLIs now call `configure_logging()`, so `LOG_FORMAT=json` also surfaces the `detail` field. A common cause is an under-trained index built at the old `n_lists`-only threshold; `ops vector-rebuild`. |
| arangod **crashes during index build** / `Connection refused` mid-run | `vm.max_map_count` too low for the Faiss mmap. `docker compose up` now raises it via the `sysctl-init` service; on a rootless/podman host set it manually: `sudo sysctl -w vm.max_map_count=1048576`. |
| arangod **RSS climbs during a benchmark** / OOM-killed in Docker | arangod sizes its caches for the whole Docker VM. Lower `ARANGO_DETECTED_MEMORY` (compose default `4G`) and run `ops mem-sample` alongside the run to see which part grows; see *ArangoDB memory* above. |
| Connection refused / IPv6 weirdness on localhost | Use `ARANGO_URL=http://127.0.0.1:8529` (not `localhost`) to avoid IPv6 resolution issues. |
| `failed_writes` is growing | Writes are exhausting retries (bad data or a downstream outage). Inspect the collection, fix the cause, then `python -m arango_memory.ops replay`. |
| Writes accepted (`status:queued`) but never appear | With `WRITE_QUEUE_BACKEND=memory`, unacked work is **lost on crash** — set `WRITE_QUEUE_BACKEND=arango` in production. Also confirm the write worker thread is running (single process / not blocked). |
| Rate limit feels **N× too high** across instances | The in-process limiter is per-instance. Set `REDIS_URL` for one shared budget (see *Optional shared layer*). |
| `429`s with Redis down, or cache misses spike | Redis is fail-soft: the limiter **fails open** and the cache **falls through** to direct compute — check Redis reachability; behavior is by design, not an error. |
| Real embeddings/generation aren't happening | Defaults are **keyless fakes**. Set `EMBEDDING_PROVIDER=openai` (+ `OPENAI_API_KEY`) and/or `GENERATION_PROVIDER=anthropic` (+ `ANTHROPIC_API_KEY`); full-mode + Dream State distillation need a real generator. |
| `401` after enabling `API_KEYS`/`OIDC_ISSUER` | Enforced mode now requires `Authorization: Bearer <key|jwt>`; `/health` + `/docs` stay public. For JWT, verify `OIDC_AUDIENCE`/issuer match the token. |
| ArangoDB won't start / license prompt | The Enterprise image runs in **evaluation mode** without a license; set `ARANGO_LICENSE_KEY` for unrestricted use. |
| `/docs` or `/openapi.json` returns `401` | They shouldn't — they're auth-exempt. If you see this, a reverse proxy is likely enforcing auth ahead of the core. |

For anything write-durability or degradation related, see [§15](DESIGN.md) and the
**Durable write path** section above.

**Slow or failed database calls.** The core warns about both, with the method, path, seconds
and, for an AQL query, the first 120 characters of its text. Bind values, documents and host
names are left out of these two lines.

| Log line | Meaning |
|---|---|
| `database call failed … reason=ConnectTimeout` | No connection could be made within `ARANGO_CONNECT_TIMEOUT` |
| `database call failed … reason=ReadTimeout` | The request went out and no answer came within `ARANGO_REQUEST_TIMEOUT` |
| `database call failed … reason=ConnectionError` | The connection broke (`cause` says how; `TimeoutError` = the request couldn't be sent in time, `ConnectionSilent` = the other end acknowledged nothing for `ARANGO_SILENT_SECONDS`) |
| `slow database call … status=…` | The call was answered, after `ARANGO_SLOW_CALL_SECONDS` or more |

A failed line is per attempt, and the client may try again, so one can be followed by success.
urllib3 also retries a failed connect inside an attempt and prints its own `Retrying (…)`
warning, which does name the host. With the defaults, an unreachable database takes over two
minutes to raise an error.

**What is sent again.** After a broken connection the driver sends the request again, even if
the database had already received it. A request for a cursor's next batch is the exception: it
raises `CursorBatchLost`, because asking twice would skip rows. Writes are sent again too, and
the ones that count recognise it: entity mention counts and beliefs, relationship
corroboration and tool-step use counts carry an id per write, and each such document keeps its
last 16 in an `ops` field, so a repeat changes nothing. A repeated batch insert still builds
its graph links, a repeated queue claim takes the same intents, and a repeated enqueue is
ignored. Two narrow cases remain: a memory's `access_count` can go up twice, and a queued
write can be added again if a worker finishes it before the resent enqueue arrives (a stored
turn is then recognised as a duplicate; a tool step is counted again). Counts returned by
`forget` can be low after a resend, though the deletion is done.

---

## Schema & upgrades

`ensure_schema(db)` runs at startup: it creates the baseline collections/indexes
and applies registered migrations (`schema/migrations.py`; `MIGRATIONS` is empty at
v1 — future schema changes register a `Migration`). Back up with
`arangodump` / restore with `arangorestore` per ArangoDB's standard tooling.

### Index audit (§6)

Every hot-path query scopes a collection by some prefix of
`(tenant_id, agent_id, invalid_at)` (or a collection-specific key), so each is
backed by a persistent index created in `ensure_schema`: `idx_mem_scope`
(memories), `idx_entity_scope` (entities), `idx_episode_session` (episodes),
`idx_intent_lease` (write_intents), `idx_proposal_scope` (ontology_proposals) —
alongside the unique natural-key/idempotency indexes. The BM25 arm is served by
the ArangoSearch view (`tenant_id`/`agent_id` are indexed view fields).

Verify the planner actually uses them against a live DB:
```bash
python -m arango_memory.ops explain      # ⚠ flags any hot query falling back to a full scan
```
