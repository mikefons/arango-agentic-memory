# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html) once `1.0.0`
ships. Until then (`0.x`), minor versions may carry breaking changes; see
[Versioning](docs/DESIGN.md#25-development-tooling--infrastructure).

The Python core (`arango-memory`), the Vercel adapter (`@arango-memory/vercel`) and the
TypeScript client (`@arango-memory/client`) are versioned together and released from this
repository.

## [Unreleased]

## [0.13.0] — 2026-12-29

### Added

- **Bulk write endpoint (`POST /v1/store_many`).** Stores a batch of memories in one request via
  `WriteQueue.enqueue_many()`; regenerated in `@arango-memory/client` as `storeMany()`.
- **Direct memory listing endpoint (`GET /v1/memories`).** Reads memories via the `idx_mem_scope`
  index with tenant/agent ABAC filtering; regenerated in `@arango-memory/client` as `memories()`.
- **Zero-torch HTTP reranker.** `RERANKER_PROVIDER=cohere|jina|voyage|http` calls hosted or
  self-hosted `/rerank` services over `httpx` using `RERANKER_API_KEY`, `RERANKER_MODEL`, and
  optional `RERANKER_BASE_URL` (no `torch` / `sentence-transformers` required).
- **OpenAI-compatible embedding endpoints.** `EMBEDDING_BASE_URL` routes `OpenAIEmbedder` to
  Ollama, vLLM, LiteLLM, Azure, OpenRouter, or Together, makes `OPENAI_API_KEY` optional for local
  servers, adds `text-embedding-ada-002` (1536 dims), and honors `EMBEDDING_DIMENSIONS` for custom
  models not in `_DIMENSIONS`.
- **Public demo safety guards (Due-Diligence Room).** Added `DILIGENCE_PUBLIC_READONLY`,
  timing-safe `DILIGENCE_LIVE_TOKEN`, and per-instance `DILIGENCE_LIVE_COOLDOWN_MS` (`429` +
  `Retry-After`) to protect `POST /api/campaign/start` and `POST /api/reset`, with `/api/health`
  reporting `liveEnabled` and `liveTokenRequired`.
- **`SECURITY.md`** at the repository root with private vulnerability reporting instructions and a
  summary of built-in security controls.
- **Relationship types of your own.** Types added to `RELATION_LABELS` (`owns`, `customer_of`, `sued`)
  are stored with a direction and one edge per type, so a customer that also sues its supplier keeps
  both facts. Use the `haiku` extractor for them: `gliner`, and `layered`, which asks it first, does not
  tell direction reliably and can store a relation both ways. The four default types are stored as before.
- **Due-Diligence Room:** a "How it works" page (`/how-it-works`) that follows one claim through the agents, the
  core and ArangoDB, with the code, request and query behind each step. It needs no key and no core.

### Changed

- **Parallelized retrieval arms and batched Dream State.** `bm25`/`vector_check`/`embed` and
  `graph`/`date` arms run in parallel, `multihop` batches embeddings with a single vector-mode
  check, and Dream State batches N+1 database reads and writes.
- **Batched LLM entity extraction.** `HaikuExtractor.extract_batch()` packs multiple memories per
  call (`EXTRACTION_BATCH_SIZE=4` default) with a bounded LRU cache and fail-soft per-item
  fallback.
- **Due-Diligence Room bulk writes & direct reads.** Specialist and red-team claims write via
  `/v1/store_many`, and red-team/briefing reads use `GET /v1/memories` directly instead of
  hardcoded BM25 queries — reducing hosted end-to-end campaign time from ~71 s to ~49 s.
- **Benchmark & test suite hygiene.** Upgraded the LoCoMo harness to `store_many()`,
  `force_view_sync()`, `--no-extract`, `--skip-ingest`, `--concurrency`, and `--max-samples`;
  pinned `core/tests/conftest.py` to keyless `fake` providers by default
  (`ARANGO_MEMORY_TEST_LIVE_PROVIDERS=1` to opt out).
- **Due-Diligence Room (DR-7):** the red-team now splits cross-examination into three parallel category
  calls over the full claim pool (with subject-level deduplication), synthesis cites 1-based `[N]`
  briefing indices expanded verbatim from shared memory instead of repeating claim prose, and
  `gatherClaims` skips the unused `diligence::shared` read.
- **Pinned notes are saved in batches.** With `WRITE_BATCH_SIZE` above 1, queued writes with `"pin": true` were
  still committed one at a time, about four database calls each.
- **`POST /v1/dream` no longer rewrites summaries that would not change.** Every run asked the model again
  about every well-attested entity. It now skips one whose memories, and model, are the same as last time.
- **`POST /v1/dream` is faster on tenants with many entities.** Its conflict checks and entity summaries
  ran one model call at a time; now up to `DREAM_CONCURRENCY` (default 8) run at once. The Due-Diligence
  Room's pass needed about 24 calls and ran past the demo's 30-second limit.
- **Due-Diligence Room:** a live run's evidence graph fills in while claims are being saved, instead of staying
  blank until all of them are. The red-team's disputes and the memo's verdict are kept as notes and add no
  entities, so they no longer put reworded copies in the graph.
- **Due-Diligence Room:** the evidence graph names its relationships and shows which way they run. The
  README's core settings now use the `haiku` extractor with a vocabulary for the data room, and the
  canned graph was captured again with them.

### Fixed

- **Nested `LIMIT` bug in `_GRAPH_QUERY`** inside the per-entity subquery in `retrieve/search.py`.
- **Patched `transformers` high advisory (`5.15.1 → 5.27.1`)** in `core/uv.lock`.
- **Due-Diligence Room:** live failures are no longer hidden and the live evidence graph stays steady.
  A failed red-team call now marks the step failed and skips synthesis instead of returning 0 disputes
  and writing a clean memo; consolidation runs salience and communities in parallel, gives Dream State
  a 120-second timeout (`CORE_DREAM_TIMEOUT_MS`), and reports pass failures instead of swallowing them;
  a broken live campaign stream surfaces an error instead of silently replaying the canned golden run;
  and `EvidenceGraph` avoids redundant fetches, skips ELK re-layout on metric-only updates, fits the
  viewport once, and derives contradiction highlights synchronously so polls never clear them.
- **A dated mention is no longer a second entity.** "CRM export (as of 2026-03-05)" and "CRM export" are one
  name now. Entities already stored under both names stay apart.
- **Dream State checks lookalike entities against what was said about them.** It saw only the two names,
  so "Northwind CRM" could be retired as a duplicate of "Northwind". It now reads the latest memories
  that mention each, and keeps the two apart when those don't settle it.
- **Merging a duplicate entity keeps its links.** The duplicate was retired with its memories and
  relationships still attached, so the graph lost them. They now move to the entity that stays, later
  writes of the old name go there too, and `GET /v1/entities/merges` lists the merge. No `Supersedes`
  edge is written for these any more.
- **A failed model call no longer discards a whole Dream State run.** The replies that arrived are applied
  before the error is returned, and the next run does only what is left. A summary cut off at the token
  limit is no longer stored.
- **Model calls are time-limited.** A call to the embedding or language model that got no answer could wait
  10 minutes, the model libraries' default. It is now given up and tried again after `MODEL_TIMEOUT_SECONDS`
  (default 60).
- **Due-Diligence Room:** the evidence graph fills in as a live run goes. It was read when the run started
  and again when it ended, so after a reset it stayed empty for most of the run. The red-team's reply
  limit is doubled to 8,192 tokens: a live reply had reached 3,271 of 4,096, and one that is cut off
  loses every dispute.
- **A database connection that goes silent no longer holds a call for a minute.** Connections to a hosted
  database can stop answering without being closed, even while in use, and the call then waited out the
  60-second request timeout and failed. The core now gives such a connection up after
  `ARANGO_SILENT_SECONDS` (default 10, 0 = off) and sends the call again on a new one. Slow queries are
  not affected. Full effect on Linux only, which includes the container image.
- **Dream State no longer merges two different amounts.** Its conflict check sees only the two names, and
  it took "$2M annually" and "$1.4M" for one entity and retired the first. Names that state different sums
  of money or percentages are now kept apart without asking the model.
- **`EXTRACTION_PROVIDER=gliner` and `layered` start again** after a clean install of the `extraction`
  extra. It now installs `protobuf` and `loguru`, which the models need, and GLiREL loads with
  `huggingface-hub` 1.0 and later. GLiREL is also given each entity's position in the text instead of its
  bare name, which it rejected, and relations it scores at 0.5 or lower are dropped. Once its models are
  cached, the extractor also loads with `HF_HUB_OFFLINE=1`.
- **Due-Diligence Room:** a claim or dispute that gets no answer from the core within 10 seconds is sent
  once more. One write lost on the way to a hosted database used to end the campaign with no memo.
- **Due-Diligence Room:** the red-team reads each specialist's claims separately. In one shared read the
  few technical claims were crowded out, so it never saw that the "proprietary" navigation is an
  open-source fork. `DILIGENCE_REDTEAM_K_PER_SPECIALIST` (default 40) replaces `DILIGENCE_REDTEAM_K`.
- **Due-Diligence Room:** the memo is written from every red-team dispute. They competed with the
  specialists' claims for room in the briefing, so a live memo could miss one the panel showed.
- **Due-Diligence Room:** a specialist keeps a list from a document as one claim. The pitch deck's three
  top customers could be stored as three "top customer is" claims, which the red-team then reported as a
  contradiction.
- **Due-Diligence Room:** the red-team no longer reports a claim that only lacks support as a
  contradiction with an invented opposing claim, and the memo lists a strength only when a source other
  than management supports it. With no such strength, the memo has no strengths section.
- **Due-Diligence Room:** a live run re-opened from its link shows its own graph, not the canned one.
- **Due-Diligence Room:** labels in the evidence graph no longer overlap each other or cover a box. The
  best supported relationships are placed first; hover a line to read one that did not fit.

## [0.12.2] — 2026-12-22

### Fixed

- **Loading a large tenant no longer slows down as sharply.** Above `ENTITY_RESOLUTION_SCAN_MAX`
  entities, each new name's vector search read every candidate entity in full, embedding included, to
  check its tenant. The entity vector index now holds the tenant, and a name that already has an entity
  is found by key without a search. At 51,500 entities, 75 passages load in 21 s instead of 105 s, with
  the same entities. On upgrade, a migration drops the old entity index and the next entity write
  rebuilds it.

## [0.12.1] — 2026-12-22

### Fixed

- **The graph no longer lowers recall in conversations.** On reranked reads, memories the graph
  reached only through an entity in many memories (a conversation's speaker) took graph slots and
  were read behind that name, and pushed evidence out: LoCoMo top-10 recall fell from 0.730 to 0.703.
  Now only entities in at most `GRAPH_BRIDGE_MAX_MENTIONS` memories (5; 0 = no limit) give a slot
  and the bridge reading. LoCoMo is back to 0.730; 2WikiMultiHopQA keeps its gain (0.764 → 0.853);
  LongMemEval is unchanged (DESIGN §23 rev 117).

### Changed

- **The LoCoMo harness answers with a reasoning prompt.** The old prompt asked for the shortest phrase
  or "unknown", and the model gave up on questions whose evidence it had, cut lists short and
  answered relative dates with the message's own date. `--answer-style reasoned` (now the default;
  `short` keeps the old prompt) lists the excerpts, works out dates, and ends with an `Answer:` line,
  which is all that is judged. New flags: `--max-memory-tokens` for the read budget and
  `--lenient-judge` for a second, more generous grade reported apart from the strict one. With a
  20-memory, 8,000-token read, LoCoMo judged accuracy is 0.715, the mean of three passes (was 0.470;
  DESIGN §23).
- **The LoCoMo converter keeps every evidence turn** (`gold_facts`), not only the first. 276 of the
  281 multi-hop questions cite two or more, so Recall@k on newly converted files needs all of them.

### Documentation

- **README rewritten for new readers.** It leads with install and quick start, reports the full
  500-question LongMemEval-S run (0.900 with Sonnet 5.5 answering, 0.842 with Haiku 5.5;
  DESIGN §23), the graph's 2Wiki result and
  the LoCoMo score, and drops descriptions of removed features (time-based decay).

## [0.12.0] — 2026-12-21

### Added

- **Search by meaning works from the first memory.** The vector index only trains at 2,560 memories,
  and until then `retrieve` matched keywords and graph links only, even with real embeddings. A read
  now scans the memories of its tenant and agents exactly, up to `VECTOR_EXACT_MAX_MEMORIES` (5000;
  0 restores the old behaviour). This also covers managed
  databases that can't build the index. The query is now embedded on those reads, so they make an
  embedding call they didn't before. The keyless `fake` embedder is unaffected.

### Changed

- **Small tenants no longer use the shared vector index.** It is approximate, and found only 57–84%
  of the true nearest memories for tenants of 400 to 5,000 in a 37,000-memory store. Reads of up to
  `VECTOR_EXACT_MAX_MEMORIES` now scan exactly even once the index is trained, which is also faster
  at those sizes.

### Fixed

- **Docs: a fresh install works as written.** The README shows how to install the published packages
  and that an API key alone leaves the keyless fakes on; `.env.example` lists `EMBEDDING_PROVIDER`
  and `GENERATION_PROVIDER`. The LangChain and CrewAI examples create the collections first.
  `@arango-memory/vercel` has a README on npm.

## [0.11.2] — 2026-12-20

### Fixed

- **A stale vector-index entry no longer empties retrieval.** ArangoDB's vector index can keep an
  entry for a memory revision that no longer exists; every vector search whose nearest neighbours
  include it then fails with `failed to materialize document`. That failure used to make
  `retrieve` return no memories at all. The vector arm now falls back to an exact cosine scan of
  the tenant's memories, emits a `degraded` event (`op=vector`, `reason=stale_vector_entry`) and
  logs a hint to run `arango-memory-ops vector-rebuild`.
- **`ops doctor` detects a stale vector-index entry.** The vector index check now reads back every
  entry and fails with a `vector-rebuild` hint when one points at a missing document. The probe's
  cost grows with the corpus (about 10 s at 117k memories, 28 s at 247k).

## [0.11.1] — 2026-12-18

### Added

- **`query_time` on `POST /v1/retrieve`.** `opts.query_time` (ISO date or date-time) sets the
  time a span like "four weeks ago" is counted back from when the date window is on, so API and
  TypeScript-client callers can replay past conversations the way `retrieve()` already could.
  Defaults to now; an unparseable value is a 422, like `as_of`.

### Changed

- **The date window is on by default.** A read whose query names a span ("four weeks ago",
  "last Saturday") now also searches the memories dated in it; set `DATE_WINDOW=false` for the
  old behaviour. It makes no model calls and leaves other queries unchanged. On the 21
  LongMemEval questions that name a span, answer accuracy rose from 0.667 to 0.746 with Haiku
  (three passes) and from 0.667 to 0.857 with Sonnet 5.5 (one pass).

### Documentation

- **The answering model sets the LongMemEval ceiling** (DESIGN.md). From the same memories,
  Haiku 5.5 answers about 0.84 of the benchmark and Sonnet 5.5 about 0.91; report scores with
  the answering model named. `BACKGROUND_THINKING` in ops.md is corrected: Sonnet 5.5 no longer
  needs `true`.

## [0.11.0] — 2026-12-18

### Added

- **Date window (experimental, off by default).** With `DATE_WINDOW=true`, a read whose query
  names a span ("what did I buy four weeks ago?", "last Saturday") also searches the memories
  dated in it, and up to `DATE_WINDOW_SLOTS` of them join on top of the k hits. `retrieve()`
  takes `query_time` to count the span from (now when omitted); the LongMemEval harness passes
  each question's date. On the 21 LongMemEval temporal questions that name a span, evidence
  recall rose from 0.70 to 0.89 (4 better, none worse); other questions are unchanged.
- **Observations (experimental, off by default).** With `OBSERVATIONS=true`, Dream State writes
  beliefs drawn from several memories of one agent: a preference, a dated list, a change. Each
  observation cites its evidence (`evidence` edges, `proof_count`), can be refined (the old
  version is kept but hidden), and is retrieved like any memory. Forgetting a memory
  invalidates the observations that cite it. Not yet measured; see DESIGN §13.
- **The LongMemEval harness can write observations.** `--observations` runs the pass per question
  after ingest, and `--observations-out` dumps each observation with its evidence for review.
  With `--answer-only` it adds observations to an earlier ingest, so a baseline and an
  observations arm can share one.
- **Observations read the user's own turns by role.** The user subject was chosen by first-person
  wording, which let assistant replies in. Where a turn's role is recorded (`message_type`), it
  now decides; the LongMemEval harness records each turn's speaker.
- **Observations no longer take memory slots in a read.** They competed with the k memories and
  pushed out the turns they summarise; a read now adds up to `OBSERVATION_SLOTS` (3) observations
  on top of its k memories, reranked on their own. Set it to 0 to leave observations out of reads.
- **Observations need to be relevant to take a slot.** An observation is added only if it scores
  at least as well as the read's `OBSERVATION_FLOOR_RANK`-th best memory (5; 0 = no floor), so a
  broad profile summary no longer pulls off-topic interests into an answer.
- **The LongMemEval harness sets the answering model apart from the judge.** `--answer-model` and
  `--answer-thinking` change only who answers; `--judge-model` picks the grader, which always runs
  with thinking off. Before, `BACKGROUND_THINKING=true` turned thinking on for the judge too.
  Turning thinking off also works on Claude Sonnet 5.5, which rejects `disabled`.

### Fixed

- **A bulk store no longer fails on the OpenAI embeddings rate limit.** A large `store_many`
  could reach the tokens-per-minute limit, and the client gave up after 2 retries. It now
  retries up to 8 times, waiting as long as the API asks.

## [0.10.0] — 2026-12-13

### Added

- **The LoCoMo harness can judge answers.** `--judge` grades each generated answer with the
  LongMemEval LLM judge and reports accuracy beside token-F1, which scores a right date in
  another format as wrong. `--no-event-times` stores turns undated (a baseline for measuring
  dates) and `--scores-out` writes per-question results for pairing two runs.

### Changed

- **Stored `event_time` values are always ISO 8601.** The HTTP API and MCP already required ISO,
  but the Python `store()` / `store_many()` accepted any string. They now convert the
  LongMemEval (`2023/05/20 (Sat) 02:21`) and LoCoMo (`1:56 pm on 8 May, 2023`) formats to ISO
  and raise `ValueError` for anything else. Schema migration 2 rewrites existing non-ISO values;
  values it can't read are left as they are.
- **Retrieved context shows a memory's date with its weekday**: `[2024-01-31 (Wed)]`, or
  `[2023-05-20 (Sat) 02:21]` with a time, instead of the raw stored string.

### Fixed

- **LoCoMo runs now carry session dates.** The converter dropped `session_N_date_time`, so no
  LoCoMo memory had a date and "when did…" questions couldn't be answered from context. Each turn
  now gets its session's date as `event_time`, and the LoCoMo harness stores it. Over three paired
  passes, judged accuracy rose from 0.331 to 0.470 overall and from 0.021 to 0.450 on temporal
  questions (DESIGN.md, "LoCoMo: what session dates are worth").

## [0.9.0] — 2026-12-13

### Changed

- Retrieval recency is now bounded. Ranking scaled every memory by `exp(-λ · days since last
  read)`, so a memory unread for 100 days kept 13% of its score and lost to weaker matches. In a
  replay of LongMemEval with real read ages, that cost 6.4 points of evidence recall@10 (3.7 with
  the reranker), most of it on knowledge-update and temporal questions. Recency is now a
  multiplier between 0.9 and 1.1 that falls linearly over a year, which recovered all of it. Tune
  it with `RECENCY_WEIGHT` (0.2) and `RECENCY_HORIZON_DAYS` (365).
- **Breaking:** the decay sweep (`POST /v1/decay`, `decay_sweep()`) no longer retires memories
  for age. It retired anything unread for about 115 days at the defaults, including facts that
  were still current. It now retires a memory only when a newer statement superseded it
  (`FACT_SUPERSESSION`), its successor is still live, and neither its last read nor the
  supersession is newer than `SWEEP_SUPERSEDED_AFTER_DAYS` (180). With supersession off, the
  sweep retires nothing. `DECAY_LAMBDA` and `DECAY_FLOOR` are removed; `decay_sweep()` takes
  `after_days` instead of `lambda_per_day` and `floor`. Memories already retired stay retired.

## [0.8.0] — 2026-12-11

### Added

- `pin` on `POST /v1/store`, the MCP `store` tool and `store()`: keeps a note the agent wants
  later. A pinned memory never decays at retrieval and the decay sweep never retires it. It
  skips entity extraction, so it adds nothing to the graph; PII redaction still runs. Pinning
  text that is already stored marks that memory pinned. Each agent keeps at most
  `PIN_CAPACITY` (100) pins; pinning past it unpins the oldest, which then decays normally.

## [0.7.0] — 2026-12-11

### Added

- `arango-memory-ops doctor` (`--json`): a read-only health report for one database. It checks
  the schema and migrations, the vector index, embeddings left on an old model, the durable
  write queue, dead-lettered writes, the decay backlog and graph integrity, and points each
  problem at its fix. Exits 1 if any check fails.

## [0.6.0] — 2026-12-11

### Removed

- Fact-augmented keys (FK-1): the Dream State fact extraction, the two fact retrieval arms and
  `opts.fact_keys`, with the `FACT_KEYS`, `FACT_KEYS_PREFIX`, `FACT_KEYS_MAX_PER_MEMORY`,
  `FACT_KEYS_CONCURRENCY`, `RETRIEVE_FACT_KEYS`, `FACT_KEYS_RERANK`, `FACT_VECTOR_SCAN_MAX` and
  `RRF_FACT_WEIGHT` settings. It was off by default and measured no gain in answer accuracy. A
  request that still sends `opts.fact_keys` is accepted and the field ignored. Memories that already
  carry `facts` / `fact_embeddings` keep them; nothing reads them.

## [0.5.0] — 2026-12-09

### Added

- `RRF_GRAPH_WEIGHT_RERANK` (unset by default = `RRF_GRAPH_WEIGHT`): the graph arm's weight on
  reranked reads. Setting it to 1.0 raised answer accuracy on held-out 2WikiMultiHopQA
  (0.418 → 0.440); it cost LongMemEval a little evidence recall, so it is opt-in.
- `GRAPH_SCORING=rarity` (unset by default: rarity on reranked reads, structural otherwise): the graph arm ranks the memories it reaches by
  the rare entities they share with the top hits, not by hop distance and hub salience, and caps
  each seed's entities and each entity's memories separately. With the reranker on and
  `RRF_GRAPH_WEIGHT_RERANK=1.0` it raised held-out 2WikiMultiHopQA top-10 recall 0.764 → 0.819
  (0.785 with the default scoring). It costs LongMemEval evidence recall (0.941 → 0.876), so it is
  for document corpora and opt-in.
- Reranked reads now give the graph arm's finds a fair hearing: the best `GRAPH_RERANK_SLOTS` (5)
  memories only the graph found join the reranker's window, and the reranker also reads each one
  behind the entity and top hit that link it to the query (`GRAPH_RERANK_BRIDGE`). On by default
  when the reranker is on: held-out 2WikiMultiHopQA top-10 recall 0.767 → 0.853, LongMemEval and
  MuSiQue unchanged, about +0.5 s per query on a 6,000-passage corpus with a CPU cross-encoder.
  Answer accuracy on the same 800 questions (Haiku answering from the top 10, judged) rose
  0.418 → 0.517, the mean of three runs.
- `eval/twowiki_convert.py`: 2WikiMultiHopQA (HippoRAG 2 release) into a shared-corpus dataset.

### Fixed

- A single write no longer downloads every entity embedding of the tenant to resolve its entities:
  it uses the embedding cache and vectorised match the batched path already had. Per-write time no
  longer grows with the tenant's entity count up to `ENTITY_RESOLUTION_SCAN_MAX`; a 1,466-passage
  ingest went from 55 to 18 minutes with the same entities.
- `EXTRACTION_PROVIDER=haiku` (and `layered` when it escalates to Haiku) no longer stores dense
  memories with no entities. Its reply was capped at 512 tokens, so on longer passages the JSON was
  cut off, failed to parse and came back empty, silently: 84 of 124 2WikiMultiHopQA passages. The
  cap is now 2048 (2 of 124 empty), a reply still cut off keeps its complete entity list, and the
  cut is logged and counted as a `degraded` metric with `op=extract`.

## [0.4.0] — 2026-12-05

### Added

- `GET /health` reports `failed_writes`: how many writes ran out of retries and wait for
  `ops replay` (`null` when the database can't be read).
- `WRITE_BATCH_LINGER_MS` (default 0, off): with batch commit on, an idle write worker waits
  this long after a burst's first write so the writes behind it share its batch.

### Changed

- Full mode's model redaction pass is told to keep names of companies and other organizations;
  only people's names are redacted. Text already stored is not rewritten.

### Fixed

- Full mode's model redaction pass could change what was stored: a memory that was a question
  or a request could be answered, or lose its opening. The text is now sent as data, and a
  reply that does more than replace short spans fails the write. Lite mode was not affected.
- Full mode stored a memory with only the pattern-based redaction, so names and street
  addresses stayed in, when the model refused or returned nothing. That write now fails; a
  queued one is retried, then dead-lettered.

### Security

- Full mode's model redaction pass now also covers tool-step arguments, step pattern summaries
  and seed items, which previously got only the pattern-based redaction. This adds model calls
  to those writes. Data already stored is not rewritten.

## [0.3.0] — 2026-12-04

### Added

- `REDACT_NAMES=false` keeps names of people and organizations in full mode's model redaction
  pass, so they reach the memory graph. Secrets and other PII are still redacted. The default
  is unchanged.
- `/v1/store` accepts `event_time` (ISO 8601): when the content happened, if not now. It is shown
  with the memory in retrieved context. The TypeScript client's types and the MCP `store` tool
  take it too.
- LangChain / LangGraph adapter: `read_agent_ids` on the retriever and `ArangoMemoryNode`, an
  `ArangoMemoryNode.prime` node, and `event_time` through a message's `additional_kwargs`.
  A retrieved `Document`'s `agent_id` metadata now names the agent that wrote the memory.

### Changed

- **Breaking: `@arango-memory/vercel` now requires AI SDK 7** (`ai@^7`) and Node 22 or later; it
  is a `LanguageModelV4Middleware`. Projects on AI SDK 5 stay on `@arango-memory/vercel@0.2.0`.
  A tool call the user denied is recorded as a failure.
- The demos and the reference agent run on AI SDK 7.
- The container image installs the versions recorded in `core/uv.lock` instead of the newest
  ones at build time. The lock was refreshed to current releases.

### Fixed

- `ArangoMemoryNode` no longer adds a memory block to the state on every turn: `recall` and
  `prime` each replace their own. `remember` stores only the current turn, so a checkpointed
  thread is not reprocessed on each call and a restarted node does not count earlier tool
  calls again.
- Full mode no longer truncates long memories. The model redaction pass was limited to 512
  output tokens and its reply replaced the text; long text is now redacted in pieces, and a
  cut-off reply fails the write instead of being stored.
- A fresh install could resolve `opentelemetry-api` 1.46.0, which makes FastAPI fail every
  request. OpenTelemetry is now capped below 1.46. Installs of 0.2.0 or earlier need the cap
  added by hand: `"opentelemetry-api<1.46" "opentelemetry-sdk<1.46"`.
- `@arango-memory/vercel` no longer re-sends earlier turns' tool calls when it is created per
  request, which inflated step use counts. It now records only the current turn's results. A
  result no later model call sees (the turn stopped at its step limit) is not recorded, and
  step-to-step links stay within a turn unless the adapter is reused.

## [0.2.0] — 2026-12-04

### Added

- **TypeScript client** (`@arango-memory/client`, first published in this release): one typed
  method per route, types generated from the core's OpenAPI schema, a deadline on every call and one error type.
- **`POST /v1/decay`** runs the decay sweep for the caller's tenant, with `dry_run` to preview.
  It needs write access (`consolidate` for agent-bound keys); the rate and floor stay server
  settings. `decay_sweep` gains optional `tenant_id` and `dry_run` arguments.
- **MCP OAuth mode (MCP-1).** `python -m arango_memory.mcp --transport http --auth oauth` makes the
  MCP server an OAuth 2.1 resource server per the MCP authorization spec, for clients that connect
  to remote servers only through OAuth. It publishes RFC 9728 protected-resource metadata (and points
  to it from the 401), accepts only IdP-issued JWTs whose audience is the MCP resource URL, and
  **never passes that token through**: it calls the core with its own delegate key, asserting the
  verified tenant, scope and agents. A Keycloak reference setup (`core/scripts/keycloak_mcp_realm.py`)
  was verified end to end: dynamic client registration, PKCE login, role-based write access, tenant
  enforcement. `core/scripts/mcp_oauth_e2e.py` reproduces it.
  The server checks that the discovery document's `issuer` equals the configured issuer, and
  limits JWKS refetches for unknown `kid`s the same way the core does.
- **Core delegate keys.** An `API_KEYS` entry with `"delegate": true` acts on behalf of a caller it
  asserts in `X-On-Behalf-Of-Tenant` / `-Scope` / `-Agents`, capped by the key's tenant (or `"*"`),
  scope and agents. A delegate that asserts nothing, or a non-delegate credential sending those
  headers, gets `403`.
- `/health` reports `degraded`: how often each operation has fallen back since the process started.

### Fixed

- In `full` mode, a failed adaptive-gate call (a rejected key, a provider outage) now retrieves
  instead of returning no memories.

### Documentation

- The off-by-default, unproven features are marked as experimental.

## [0.1.0] — 2026-12-03

First public release, published to PyPI (`arango-memory`), npm (`@arango-memory/vercel`)
and GHCR (the core image) from the `v0.1.0` tag.

The core image is published for `linux/amd64` and `linux/arm64`.

### Documentation

- The README reports the held-out LongMemEval-S results with their conditions, says what the
  entity graph has and has not been shown to do, and lists known limits.
- The operations guide gives the decay sweep's real signature: it has no tenant argument and
  covers every tenant.
- Deployment notes describe platforms and databases generically.

### Security

- Agent-bound credentials are now held to their agents on reads. Before, a disallowed
  `agent_id` or `read_agent_ids` was still read by `/v1/retrieve` and `/v1/prime`, and
  `/v1/steps` and `/v1/entities` did not check the agent. They now return nothing for other
  agents. `/v1/graph`, `/v1/stats`, `/v1/entity`, unfiltered `/v1/entities` and
  `/v1/ontology/proposals` need `consolidate` scope from a bound key.
- In-process `retrieve` and `prime` treat `read_agent_ids=[]` as no agents; pass `None` to
  read `agent_id`.
- Agent-bound credentials are now held to their agents on every route that writes:
  `/v1/seed` and `/v1/supersede` refuse (403) other agents (supersede checks the agents that
  own both entities), and `/v1/dream`, `/v1/salience`, `/v1/community` and `/v1/ontology/*`
  writes need `consolidate` scope from a bound key. Writing an `*::insight` tier through seed
  or supersede needs `consolidate` scope from any key, as `/v1/store` already did.
- Forget and purge now reach everything that could show or restore a subject's data:
  - Both remove queued writes, dead letters and ontology proposals, and `/v1/forget` waits for
    writes the worker is committing, so none lands afterwards. The response adds `in_flight`.
  - Soft forget covers tool steps (`/v1/prime` and `/v1/steps` no longer return them) and
    episodes, which hides the turns from the LangChain chat history. A forgotten step
    recorded again starts over.
  - A credential bound to agents can only erase those agents: `/v1/forget` now refuses (403)
    another agent's id, or none (the whole tenant).
  - A reused tool step now holds the latest call's arguments only; keys from earlier calls
    are no longer merged in.
  - Purge deletes sessions and the tenant's cached embeddings. Embedding cache keys now carry
    a hashed tenant prefix, so the cache starts cold after the upgrade.
  - Upgrading: turns soft-forgotten before this change still show in the transcript until
    the forget is run again. Custom `WriteQueue` backends must add `discard` and `claimed`.
- Redaction covers current credential formats: OpenAI project, service and admin keys,
  Anthropic and OpenRouter keys, GitHub fine-grained and server tokens, GitLab, Slack, Google,
  Stripe, npm, PyPI and Hugging Face tokens, temporary AWS key ids, JSON Web Tokens, PEM
  private keys, passwords in URLs and `Authorization: Basic` values.
- Tool-call arguments and pattern summaries (`/v1/step`, the LangGraph node) are now redacted,
  including every string under secret-named fields such as `password` or `authorization`.
- Writes are redacted before they are queued, so the durable queue and dead letters no longer
  hold matched secrets. Seeded profile items and logged write errors are redacted too.
- `/v1/store` now returns the ids the memory is actually stored under when redaction changes
  the text. In full mode the id no longer depends on the model pass's wording.
- The e-mail pattern no longer takes seconds on a long run of dots or hyphens, which matters
  now that redaction runs on the request path.
- Upgrading: rows already stored are not rewritten, and sending again a turn whose redaction
  has changed (a newly covered format, or any full-mode turn the model pass edited) stores a
  new copy.

### Added

- `GET /v1/entities/merges` lists the short names merged into longer ones, with memories using
  each name, so a merge can be judged. A merge is listed even when no sample is found, and
  marked if the longer entity has since been retired. A credential bound to agents sees only
  their memories.
  Moved memory links now record the short name's entity (`merged_short`).
- Merging short entity names, behind `MERGE_SHORT_FORMS` (default off). Dream State merges a
  one-word name into the one longer name that begins with it ("Ridgeline" into "Ridgeline
  Ventures"), moving its counts and links, and later writes of the short name follow.
  `/v1/dream` reports the number as `merged`, and the core logs it (`short names merged`) before
  any model call. There is no undo; see DESIGN §12.
- The spaCy extractor no longer makes one entity of two names set apart by a spaced slash or a
  comma ("Acme Foods, Globex Retail"), trims trailing business shorthand from a name ("Acme
  CFO" becomes "Acme"), and drops "Management" and "Letter of Intent" when they stand alone,
  with or without an article ("a Letter of Intent"). It also cuts a name at a bracket the model
  left unclosed ("Acme (Series" becomes "Acme"), and splits a name at CEO, CFO, COO or CTO when
  two or more words follow ("Acme CFO Jane Doe" becomes "Acme" and the person "Jane Doe").
  Entities already stored are not changed.
- The core logs every database call that fails, and every one that takes
  `ARANGO_SLOW_CALL_SECONDS` (default 5, 0 = off) or longer, with the kind of failure, the
  path, the time taken and the start of the query text (never bind values, documents or the
  host). Connecting and sending a request now give up after `ARANGO_CONNECT_TIMEOUT` (default
  10 s, previously the 60 s request timeout) and are tried again; waiting for the answer is
  unchanged. See ops.md "Slow or failed database calls".
- The core image includes spaCy and its `en_core_web_sm` model (pinned by hash), so
  `EXTRACTION_PROVIDER=spacy` works there. The default stays `fake`, which doesn't load it. The
  `extraction-spacy` extra is now bounded to `spacy<3.9`, the model's minor version. The image's
  installed Python environment grows by about 190 MB.
- `WRITE_WORKER_CONCURRENCY` (default 1 = off): the write worker commits the agent groups of one
  claimed round in parallel, each on its own DB connection, instead of one after another. An
  agent's writes stay in order, a conflict between groups that write the same entity retries the
  batch, and a failing group lets the others finish before the round is released. Pair it with
  `WRITE_BATCH_SIZE` above 1. See ops.md "Parallel agent groups".
- Per-stage read timers on `/health`: `latency_ms` now also reports `retrieve.embed`, `.bm25`,
  `.vector_check`, `.vector`, `.facts`, `.graph`, `.fuse`, `.rerank`, `.mmr`, `.supersession`,
  `.entities`, `.neighbors`, `.assemble` and `.access`, one sample per read, so a slow read can
  be traced to its stage. No behaviour change.
- Batch commit for the write worker (`WRITE_BATCH_SIZE`, default 1 = off). The worker claims up
  to that many queued writes in one round trip, commits each tenant+agent group through the bulk
  `store_many` path, and acks them together, cutting the database round trips per write from about
  31 to about 1.3 in a local burst test. Writes with a session, working memory and full mode keep
  the per-intent path, and a failed batch falls back to per-intent retry. `WriteQueue` gains
  `claim_many` / `ack_many`. `/health` adds `write_many.*` stage timers, including the stages of the
  bulk entity pass (`write_many.entities.*`). See ops.md "Batch commit".
- Per-stage write timers on `/health`: `latency_ms` now also reports `write.embed`, `write.episode`,
  `write.memory`, `write.entities` and the stages inside entity writing (`write.entities.extract`,
  `.embed`, `.candidates`, `.match`, `.upsert`, `.edges`, `.relations`, `.relate`), one sample per
  write, so a slow write can be traced to its stage. No behaviour change.
- Entity summaries in retrieval: `RETRIEVE_ENTITY_SUMMARIES` / `opts.entity_summaries`
  (default off) appends an `Entity summaries:` section to the `/v1/retrieve` context, made
  from the Dream State summaries of the entities the hits mention. It shares
  `max_memory_tokens` with the memories (at most 20% of it).
- Neighbour expansion in retrieval: `RETRIEVE_NEIGHBOR_TURNS` / `opts.neighbor_turns` (default
  0, off) also injects the turns within that many positions of each hit, in the hit's session,
  such as the reply to a retrieved question. Neighbours only use token budget the hits left and
  appear next to their hit in turn order. Memories now store `turn_index`; the feature needs
  it together with a `session_id`, so memories written before this change have no neighbours.
  The LongMemEval harness stores each chat as its own session and gains a `+neighbors` variant.
- Fact-augmented keys (FK-1), behind `FACT_KEYS` (default off). Dream State has the LLM state
  the facts each memory carries, as short standalone sentences with relative dates resolved, and
  stores them with one embedding per fact (`FACT_KEYS_PREFIX=user:` mines only the user's turns).
  Retrieval (`RETRIEVE_FACT_KEYS` / `opts.fact_keys`, default off) then matches the query against
  the facts too, through a BM25 arm and a best-fact-cosine arm, so a turn that mentions something
  in passing is found by it; the memory itself is still what is returned. The search view gains a
  `facts` field (added to existing views at startup). The vector arm is an exact scan, skipped
  above `FACT_VECTOR_SCAN_MAX` memories per tenant. The LongMemEval harness gains a `+facts`
  variant. On the LongMemEval held-out sample it recovers a few more evidence turns but does not
  change answer accuracy, so it stays off.
- Memory-level fact supersession (GX-2), behind `FACT_SUPERSESSION` (default off). Dream State
  links a memory to the older statements it updates (`superseded_by`, `valid_to`; nothing is
  hidden). Retrieval (`opts.supersession`) ranks the current statement directly above a stale
  one it retrieved, pulling it in if missed, and marks the stale line `(superseded <time>)`.
  `/v1/dream` reports `memories_superseded`.
- `SUPERSESSION_GATE=similarity`: GX-2 candidates by embedding similarity alone (default `entity`).
- `SUPERSESSION_GATE=anchored`: GX-2 similarity candidates that also share an entity or a number
  with the new memory. This drops most same-topic, different-fact pairs before any LLM call.
  On the knowledge-update set, newest-above-stale went from 0.614 to 0.818, with 99 links and
  about 0.8 sampled precision. The similarity gate scores 0.864 but makes 155 links at about 0.3
  precision (DESIGN §23 rev 102).
- Point-in-time retrieval: `opts.as_of` (ISO date/date-time) limits retrieval to memories
  that existed by then, with supersession judged as of then.
- LongMemEval harness: `--dream` runs a Dream State pass per question; `+entities` /
  `+supersession` variant suffixes (e.g. `--rerank-scoring replace,replace+supersession`)
  compare those features on one ingest.
- LongMemEval harness: `--answer-only` reuses the ingest and Dream pass an earlier run left in
  `ARANGO_DB`, and only retrieves, answers and judges. Repeat passes measure answerer and judge
  noise for cents rather than a re-ingest. It refuses `--extract`, `--dream` and `--resume`,
  and checks every question's tenant before any LLM call.

### Changed

- Entity names ignore a possessive ending: "Vertex Foods'" and "Acme's" are "Vertex Foods" and
  "Acme". So a name that ends that way by nature ("Sotheby's") loses it too.
- The spaCy extractor no longer makes entities of a fixed list of business shorthand (ARR, CEO,
  CFO, COO, CRM, CTO, EBITDA, ERP, GAAP, IP, KPI, LOI, MRR, MSA, NDA, NRR, Q&A, SOW, SaaS) or of
  period labels (FY2025, Q4). The match is exact, so longer names containing one and other
  acronyms are kept. Entities already stored stay.
- One name is now one entity per tenant, whatever type the extractor gave it: names match ignoring
  case, spacing and a trailing legal suffix ("Acme", "ACME Inc."), including between new entities
  in one batch. Before, each type made its own entity. The entity keeps its first typed form. A new
  entity's key is derived from its tenant and name. Duplicates already stored are not merged. Two
  different things that share a name now share an entity.
- The spaCy extractor no longer makes entities of dates, times, money, percentages, quantities or
  numbers, and reads a spaced dash ("Acme — revenue") as a sentence break, which helps it find the
  name before the dash. Graphs and benchmark numbers produced with `spacy` before this differ.
- The batched write keeps entity embeddings in memory (`ENTITY_VECTOR_CACHE_MB`, default 64, 0 =
  off). Without the entity ANN index (a database that can't build one), resolving a batch downloaded every
  entity's embedding in the tenant; now only new ones come back. At 1536 dimensions with 90 ms of
  database delay: 2,000 entities went from 1.1 s and 65 MB per batch to 0.15 s and 0.2 MB. The
  core uses up to that much more memory.
- A batched write makes about half the database requests (4 instead of 8 for a batch with no
  semantic merges): episodes and memories are recorded in one statement, and the three kinds of
  graph edge in another. Both are all-or-nothing, so a failed edge write is now an error rather
  than silently skipped. On `/health`, `write_many.existing` and `write_many.entities.relate` are
  gone; `.insert` and `.entities.edges` cover them.
- `/v1/retrieve` and `/v1/prime` record memory access after sending the response, one database
  round trip less per request. An access update can be lost if the process dies in between. Library
  callers still write it inline. Requires `fastapi>=0.118.0`.
- A one-by-one write embeds the turn and its entity names in one provider call instead of two.
  Entity extraction now runs before the embedding; if it fails, the memory is still stored.
- With the vector index on, the API runs the BM25, vector and fact arms in parallel on extra
  database connections (up to `ARANGO_POOL_SIZE` more).
- Retrieval reads far less: the arms no longer return stored embeddings (6.7 MB → 0.31 MB per
  retrieve, median, at 1536 dimensions). They are fetched only for MMR when `MMR_LAMBDA` is below
  1.0.
- The vector-index state is cached for 60 s on request paths, and a rejected index build is
  retried and logged once per 10 minutes instead of on every request. An index
  built by *another* process can take up to 60 s to be picked up.
- With the vector index unavailable and fact keys off, lite retrieval no longer embeds the query.
- The core now serves requests in parallel (PF-1a). Handlers that call the database or a model ran
  on the event loop, so one request at a time was served; they now run in a threadpool, each on its
  own leased database connection (`ARANGO_POOL_SIZE`, default 16; the durable queue keeps a second
  pool). `/health` and `/ready` have their own connection and no longer wait behind requests.
  Measured through a 90 ms database round trip: 8 concurrent retrieves went from 7.1 s to 1.2 s,
  and `/health` during them from 7.0 s to about 0.2 s. Inline (`sync`) writes, and the maintenance
  routes (Dream, salience, community, ontology, forget, seed, supersede), still run one at a time
  per process. Concurrent access-count updates on one memory are now ignored rather than raising a
  write conflict. `core/scripts/latency_bench.py` reproduces the measurement.
- Retrieval no longer spends time on MMR diversity it doesn't use. With the default
  `MMR_LAMBDA=1.0` the diversity weight is zero, but `_mmr` still computed every pairwise cosine in
  pure Python over full embeddings. At `1.0` it now sorts by relevance only (same selection order,
  same tie-breaking); below `1.0` it keeps a running max cosine per candidate instead of
  recomputing against every pick. On synthetic 1536-d candidates, 100 candidates and k=40:
  4.5 s to under 1 ms at `1.0`, and 0.25 s at `0.7`. Selection is unchanged (an oracle test checks
  it against the original formulation, ties and negative cosines included).
- LongMemEval harness (DESIGN §23 rev 104):
  - It answers with a LongMemEval prompt in place of the hallucination benchmark's
    "context only, else decline" prompt, which caused 25 of 32 misses.
  - It grades with the official per-type judge rules.
  - It defaults to `--k 20` and a new `--max-memory-tokens 8000`.
  - Scores are not comparable with earlier runs: on the same ingest, 0.644 became 0.844.
  - On a held-out sample of 91 questions it scores 0.875 against 0.747 for the old harness,
    and declines 12 of 13 unanswerable questions.
- `longmemeval_convert`: evidence labels are on by default (`--no-evidence` drops them).
  `--stratified` samples abstention questions as their own stratum. A new `--exclude
  <dataset>` draws a held-out sample.

- The background LLM moves to Claude Haiku 5.5: `BACKGROUND_MODEL` now defaults to
  `claude-haiku-5-5` (was `claude-haiku-4-5`). It is used for HyDE, the gate, Dream State,
  supersession, the Haiku extractor and the eval answerer/judge.
  - Haiku 5.5 thinks by default, so these short calls now send `thinking: disabled`.
    `BACKGROUND_THINKING=true` restores the model's default; use it for models that reject
    `disabled` (Opus 5.5, Sonnet 5.5).
  - The `anthropic` floor rises to `>=0.47.0`, the first SDK version with the `thinking` parameter.
  - The diligence-room demo defaults to `claude-haiku-5-5`.
  - Benchmark figures recorded before this change (LongMemEval 0.633, GX-2's 0.659) used Haiku
    4.5 as answerer and judge. Re-baseline before comparing.

### Fixed

- The container image moves from `python:3.14.7-slim` to `python:3.14.10-slim` (index-digest pinned).
  It fixes CPython advisories, two of them critical, that the release image scan reported.
  One High advisory remains until 3.14.11 and is excepted from the scan: CVE-2026-119170 affects
  only hosts running OpenSSL in FIPS mode. The image does not configure FIPS mode; if your
  deployment requires it, wait for an image built on 3.14.11.
- A request is no longer sent on a database connection that has sat idle for longer than
  `ARANGO_MAX_IDLE_SECONDS` (default 30, 0 = off); the connection is opened again first. Idle
  connections can be dropped on the way without notice, and a request on one was then reset or
  hung until a timeout.
- A write sent again after a dropped connection no longer counts twice. Entity, relationship
  and tool-step counts carry an id per write and ignore a repeat (documents gain an `ops` field
  with the last 16 ids, episodes written in batches an `op` field). A repeated batch insert no
  longer leaves its turns without graph links, a repeated queue claim takes the same intents,
  and a repeated enqueue no longer reports a unique constraint violation. No migration needed.
- A dropped connection can no longer skip rows from a query result. Asking a cursor for its
  next batch was sent again after a broken connection, and the database answered with the batch
  after the lost one, without an error. That request now raises `CursorBatchLost`, except on
  cursors opened with `allow_retry` (the entity fetch is), which get the same batch again.
- urllib3 no longer resends a request by itself after errors such as a TLS connection ending
  early; the driver's own, logged, resend handles them.
- `/health` and `/ready` no longer report the database unreachable because one connection to
  it had been dropped: a probe call whose connection breaks or is refused is tried once
  more. A call that times out is still not repeated.
- A database read that timed out is logged as `ReadTimeout` for `GET` calls too, not as
  `ConnectionError`.
- `/health` and `/ready` no longer stall behind a database call that gets no answer. Probes queued
  one behind another, and the default transport retried each timed-out read (with a 60 s request
  timeout, minutes in all). They now use their own connection with one 3 s attempt per call, share
  a check in progress, and answer within about 1.5 s, reporting `arango: false` (`/ready`: 503)
  if the database hasn't replied by then.

- A write conflict while writing entities no longer drops them. The batch was rerun, found its
  turns already stored and skipped the graph, so the memories were saved with no entity links and
  nothing reported it (the one-by-one retry did the same). Each graph write is now retried where it
  conflicts. Links already lost this way are not restored.

- The write worker no longer dies on a transient error. A DB error while claiming or acking a batch
  (or while dead-lettering) used to kill the background thread for good, so every queued write sat
  undrained until the process restarted, with nothing in `/health` to show it. The worker now logs the
  error with its traceback, hands the leased writes back, backs off (up to 30 s) and carries on.
  `/health` gains `write_worker: "running" | "stopped"`.

- JWT auth: a bearer token with an unknown `kid` made the core refetch the issuer's JWKS before
  the token was authenticated, so unauthenticated requests with random `kid`s could keep the IdP
  busy and tie up request threads. Refetches are now limited to one per 30 seconds and a fetch
  times out after 5. This needs PyJWT 2.14 or later, so the floor rises from `pyjwt>=2.9.0` to
  `pyjwt>=2.14.0`.
- GX-2 supersession verdicts: the LLM now explains in one or two sentences, then ends with an
  `ANSWER: <numbers|NONE>` line (256-token cap, was 32). Only that line is parsed, strictly. The
  bare-number format made Haiku 5.5 reply in prose that the cap cut off before the number, and
  the old parser accepted any digit in a reply, so prose like "statement 1 says…" could create a
  link. Replies without a well-formed answer line link nothing and are counted as `unparsed`.
- GX-2 supersession verdicts: the cap rises from 256 to 640 tokens. The explanation covers each
  older statement, and with 4–5 candidates about one reply in ten was cut off before its answer
  line. The prompt now also requires the *same fact about the same thing*: a shared topic, a
  different item or occasion, or a statement with no fact (a request or small talk) is not an
  update, while a clearly implied new value ("added another one") is. In a labelled replay,
  precision went from 0.79 to 0.88 and recall from 0.79 to 0.82, but on a fresh KU run the
  ordering metric and link counts did not change (DESIGN §23 rev 101).
- The `[crewai]` extra is now marked `python_version < '3.14'`, matching crewai's own cap. On
  Python 3.14, pip skipped every current crewai and fell back to an old, uncapped release that
  crashes on import (chromadb's pydantic-v1 settings). The CrewAI CI job is pinned to Python 3.12,
  since `ubuntu-latest`'s default `python3` moved to 3.14.
- The `[mcp]` extra now requires `mcp>=1.21.1,<2` (was `>=1.14.0`). A fresh install resolved
  mcp 2.x, which renamed FastMCP (`mcp.server.fastmcp` no longer exists), so the MCP server
  failed on import. mcp releases before 1.21.1 also fail to import with pydantic 2.14. `make
  mcp-floor` now smoke-tests both the lowest and the newest allowed release, resolved fresh as a
  user's install would be.
- Dream State distillation reads at most `DREAM_DISTILL_MAX_MENTIONS` (20) of an entity's
  most recent memories. Before, it sent every mentioning memory in one LLM prompt.
- Dependencies: the demos move to Next.js 15.5.29, which fixes advisories in 15.5.27 including a
  remote code execution in the image optimization API. The core lockfile moves `certifi` and
  `opentelemetry-api` to patched versions. The demos still have advisories that need major
  upgrades of `ai`, `workflow` or `zod`; they are not published packages.
- Vercel adapter: `syncWrites` now waits for the writes. `generateText` returns, and a stream
  finishes, only after the core has answered them (user turn, then reply, plus tool steps).
  Before, the turn ended while the writes were still in flight. Those turns now take longer.
- Vercel adapter: a write that gets an error status is no longer treated as stored. Failed
  writes go to the new `onError` option and failed retrievals to `onDegraded`.
- Vercel adapter: stores, tool steps, `prime` and `flush` now have timeouts (`writeTimeoutMs`
  and `timeoutMs`), and the default `retrieveTimeoutMs` is 2500 instead of 800.
- Vercel adapter: new `waitUntil` option so serverless hosts can finish background writes.

### Added — core

- Ingestion write path: episodes (WORM) + memories + entity/relation extraction,
  idempotency-keyed so retries and replays never duplicate.
- Hybrid retrieval: BM25 + Faiss vector + graph traversal → RRF fusion → MMR
  diversity → tiered token-budget assembly. Lite mode (zero hot-path LLM calls)
  and full mode (adaptive gate + HyDE).
- Multi-hop retrieval (RQ-1): `mode="multihop"` decomposes a query into independent
  sub-lookups (one LLM call), retrieves each, and RRF-fuses the results a second time
  so evidence corroborated across sub-questions ranks up — the path to multi-hop-category
  recall. A ≤1-lookup decomposition falls back to the exact single-shot path, so the mode
  cannot regress single-hop. Knobs: `DECOMPOSE_MAX_SUBQUERIES`, `DECOMPOSE_MAX_HOPS`.
  (Benchmark-dependent: neutral/harmful on LoCoMo's single-turn evidence, but +0.165
  all-hops recall on MuSiQue's genuine multi-evidence; see DESIGN §23.)
- Benchmark expansion (BX-1): a **multi-evidence recall metric** (`recall-frac` = fraction
  of a question's support set retrieved, reported alongside all-hops `Recall@k`) and a
  **MuSiQue-Ans converter** (`eval.musique_convert`), so multi-hop *retrieval* can be
  measured on a genuinely multi-evidence benchmark. Backward-compatible: LoCoMo single-fact
  runs are unchanged.
- Cross-encoder reranker (RQ-2b): an opt-in `rerank=true` flag inserts a pluggable
  `Reranker` (keyless `FakeReranker`; a local sentence-transformers cross-encoder via the
  `rerank` extra) between fusion and MMR, re-scoring the top `RERANK_TOP_N` candidates by
  joint (query, passage) relevance — the diagnosed fix for in-pool-but-unranked evidence
  (RQ-2a). Composable with lite/multihop; off the hot path; degrades to the fused order on
  failure. A retrieval-miss diagnostic (`eval.pool_diag`) reports the ranking-vs-recall
  split that motivates it.
- Rerank scoring modes (RQ-3): `RERANK_SCORING` picks how the reranked block is scored —
  `replace` (default, unchanged: cross-encoder only), `rrf` (rank-blend of cross-encoder and
  fused rank, restoring arm consensus/recency), or `event_time` (the cross-encoder
  probability + `RERANK_TIME_WEIGHT` × content-time newness, so an updated statement of a fact
  outranks the stale one). **Measured (DESIGN §23): keep `replace`** — `event_time` fixes update
  ordering but hurts temporal-reasoning accuracy (0.654 → 0.368) and recall; `rrf` is neutral. `retrieve()` takes per-call `rerank_scoring` / `rerank_time_weight`
  overrides and a `record_access=False` read-only probe (skips the spaced-repetition refresh).
- Per-request candidate pool (RT-1): `CANDIDATE_POOL` (default 100) is the per-arm candidate
  count before fusion/rerank/MMR, also overridable per call via `opts.candidate_pool`. Raise it
  (e.g. 500) **with rerank** on an open/large corpus to recover tail-reachable evidence, at more
  per-query DB work (BX-3, DESIGN §23).
- Single-large-tenant scalability (SC-1) — keeps store/retrieve latency flat as one tenant grows
  to thousands of memories, the wall the pooled-corpus run hit:
  - **ANN entity resolution** (SC-1b): write-time entity dedup matches a new entity against the
    **top-k nearest** via a Faiss index on `entities` instead of full-scanning the tenant — fixes
    O(N²) ingestion. Falls back to the scan below the index's training threshold. Knobs:
    `ENTITY_VECTOR_N_LISTS`, `ENTITY_VECTOR_TRAIN_FACTOR`, `ENTITY_RESOLUTION_TOP_K`.
  - **Bounded graph fan-out** (SC-1c/SC-1d): the graph arm caps both the `relates_to` neighbours
    (`GRAPH_MAX_NEIGHBORS`, 200) and the memories expanded per entity
    (`GRAPH_MAX_MEMORIES_PER_ENTITY`, 50), so a dense tenant can't explode retrieval. Defaults
    leave real corpora untouched. Profiler proof (`eval.scaling_profile`, SC-1a): store p50 flat
    ~270 ms and retrieve p50 flat ~685 ms across 500 → 3,000 memories (DESIGN §23).
- Bitemporal validity, PII redaction at ingest, right-to-be-forgotten.
- In-process lifecycle passes (keyless, no Pregel): PageRank salience, label-
  propagation community detection, Dream-State consolidation, Ebbinghaus lazy
  decay, ontology-evolution proposals.
- Working-memory tier (TTL + capacity cap) and GAM session topic-shift trigger.
- HTTP API over `/v1`; entity + graph read APIs; `stats`/`health`.
- Read-your-writes for handoffs (MA-1): `store`/`step` accept `sync: true` (commit
  inline + force search-view visibility before responding), and `POST /v1/flush`
  is a per-tenant barrier that blocks until the queue drains and the view is synced.
- Multi-agent reads (MA-2): `retrieve` accepts `ctx.read_agent_ids` to fuse across
  several agents in one pass (all three arms filter `agent_id IN`); each hit carries
  its writer's `agent_id` as provenance. CrewAI tiers read across all three namespaces
  in one call. Writes and tenant isolation are unchanged.
- Task briefing (MA-3): `POST /v1/prime` composes one budgeted handoff briefing —
  retrieved history + key entities (from the hits' mentions) + prior tool runs across
  `read_agent_ids` — so the next agent starts warm. Read-only; spans MA-2 agents.
- Adapter surface for handoff: the Vercel middleware gains `captureResponses` (stores the
  model's reply, MA-4), `readAgentIds` (MA-2), and `syncWrites` (MA-1), plus standalone
  `prime()`/`flush()` helpers; the MCP server gains `prime` + `flush` tools and
  `read_agent_ids` on `search`.
- Handoff eval (MA-5, `eval/handoff.py` + `make handoff-eval`): scores the multi-agent
  path — a writer ingests facts + tool runs, a reader `prime`s across `read_agent_ids`
  after a barrier — on context + procedural recall. Keyless smoke slice gates CI.
- Orchestration guide (MA-6, `docs/orchestration.md`): the end-to-end handoff pattern —
  naming conventions, a worked planner→researcher→writer pipeline, per-harness recipes,
  and the orchestrator/brain seam.

### Added — durability & operations

- Durable write path: pluggable `WriteQueue` (in-memory default, ArangoDB-backed
  for production) with claim/ack leasing, dead-letter (`failed_writes`), and
  `ops replay`. Multi-instance via a shared `arango` queue.
- `ops` CLI: `vector-rebuild`, `embeddings-migrate`, `replay`, `explain`, and `mem-sample`
  (arangod memory metrics as JSON lines: RSS, block cache, write buffers, the untracked
  remainder, and the entities/memories held across all databases — run it alongside a long
  benchmark to see what grows).
- Persistent scope indexes backing every hot-path tenant/agent/invalid_at filter.

### Added — security

- Bearer API-key auth (`API_KEYS`), open-by-default; tenant/scope derived from the
  key. Per-tenant rate limiting + request-size caps.
- **OIDC / JWT auth** (`OIDC_ISSUER`) — verify signed bearer tokens from an external
  IdP against its JWKS (RS256 allowlist, `exp`/`nbf`/`iss`/`aud`, claims → tenant/scope);
  coexists with static keys, fail-closed, short-TTL revocation.

### Added — observability

- OpenTelemetry spans + meters (`memory.*`), an in-process metrics emitter,
  structured JSON/text logging with `X-Request-ID` correlation, and in-process
  p50/p95/p99 latency percentiles on `/health`.
- Sample OTEL collector + Prometheus + Grafana dashboard (`deploy/observability/`).
- **Liveness/readiness split** — `/health` (always `200`, process liveness) + `/ready`
  (`200`/`503` on DB reachability) for orchestrator probes.

### Added — adapters & apps

- `@arango-memory/vercel` AI SDK middleware client, MCP server, LangChain /
  LangGraph / CrewAI integrations, and the Memory Dungeon reference app.
- **MCP server over Streamable HTTP.** `python -m arango_memory.mcp --transport http` runs the MCP
  server as a standalone network service at `/mcp` (stdio stays the default). Auth is pass-through:
  each request must carry the caller's own bearer credential (401 otherwise), forwarded to the core
  so its ABAC applies per caller; the server's own `ARANGO_MEMORY_API_KEY` is never lent to HTTP
  callers. It binds localhost by default with DNS-rebinding protection, refuses non-local binds
  without `--allowed-hosts`, and is stateless for load balancers. Tool calls now run off the event
  loop, so concurrent clients don't wait on each other. The `mcp` extra's floor rises to `>=1.14.0`,
  the first release this works on, checked by `make mcp-floor` in CI.
- **One image, core or MCP (MCP-2).** The container image now includes the `mcp` extra (+1.5 MB), so
  `python -m arango_memory.mcp --transport http` runs from the same image as the core. The image puts
  its venv first on `PATH`, the Docker healthcheck URL is configurable (`HEALTHCHECK_URL`), the MCP HTTP
  server answers an unauthenticated `GET /health`, and its port falls back to the platform `PORT`. There
  is a `docker compose --profile mcp` service, a TLS reverse-proxy and Railway recipe
  (`docs/adapters/mcp.md`), and a CI smoke test of the image's MCP role.
- **CrewAI ≥ 1.10 unified-memory backend (CW-1).** `arango_crewai_memory(db, tenant_id=…, agent_id=…)`
  returns a crewai `Memory` backed by the core, for `Crew(memory=…)`. crewai's `StorageBackend.search()`
  receives only a query embedding, so the backend ships with a paired embedder (the core's embedder, which
  remembers the text behind each vector): searches recover the query text and run the core's full hybrid
  retrieval (BM25 + vector + graph + rerank), falling back to exact cosine search for a vector it didn't
  produce. crewai's per-record fields (scope, categories, metadata, importance, timestamps, privacy) live in
  a new `crewai_records` collection joined to the core memory, so the text stays single-sourced and
  PII-redacted, and tenant `forget` / `purge` cover it. Scores are cosine similarity, as crewai's Qdrant
  backend reports. The legacy `to_crewai_storage()` shim stays for `crewai<1.10`.
- Core: `forget_memories(db, tenant_id=…, memory_keys=…)` soft-deletes specific memories by key.
- CI: a `crewai` job runs the adapter tests and mypy against a real crewai install (`make test-crewai`),
  so an upstream interface change fails CI instead of slipping past a stub.

### Added — quality

- Embedding cache (per-tenant), batch entity embedding, hallucination / noise-
  reduction eval, LoCoMo-style smoke benchmark + a **real-data LoCoMo converter**
  (`eval/locomo_convert.py`) for the BYO benchmark run.
- Hardening: concurrency / multi-tenant isolation tests, failure-injection +
  graceful-degradation tests, authz-breadth tests, and a deterministic
  perf-regression gate.
- **LongMemEval end-to-end validation** (`eval/longmemeval.py`, stratified-90, real
  `openai` embeddings + `anthropic` answerer/judge): the graph earns its keep — substrate
  (BM25+vector) **0.411** → product (graph ON + reranker) **0.522**, of which the entity
  graph is +0.089 and the reranker +0.022. Extractor rung (LME-1d): the **haiku LLM
  extractor** lifts it further to **0.589** (+0.067 over spaCy), so `haiku` is the
  accuracy-max extractor while spaCy stays the keyless default. See DESIGN §23.
- **Paired rerank-scoring evaluation** (RQ-3) in the LongMemEval harness:
  `--rerank-scoring replace,rrf,event_time:0.2` scores every variant against one ingest with an
  exact McNemar test vs the first; `longmemeval_convert --evidence` carries the `has_answer`
  turns + session dates, adding deterministic **evidence recall@k** and knowledge-update
  **newest-above-stale** metrics; `--retrieval-only` reports just those (no LLM spend);
  `--types` / `--offset` carve disjoint dev/test splits; `--checkpoint` appends each question's
  scores as it finishes and `--resume` continues a crashed run (purging the interrupted tenant). A failed answer call no longer kills a long run — it's
  counted, scored incorrect, and dropped from the paired accuracy test.

### Added — scaling (optional)

- **Optional Redis shared layer** (`REDIS_URL`, the `redis` extra) — a cross-instance
  rate-limit budget (vs per-instance N×) and a shared embedding cache; both fail-soft
  (limiter fails open, cache falls through). The write queue stays ArangoDB-backed.

### Added — packaging & release

- Single version source of truth (`pyproject.toml` → `__version__` → OpenAPI).
- FastAPI **OpenAPI docs** surfaced + grouped by tag (`/docs`, `/redoc`, `/openapi.json`),
  public even under auth.
- **Gated release pipeline** (`.github/workflows/release.yml`): a `v*` tag builds the
  core wheel/sdist, the `@arango-memory/vercel` tarball, and the container image with a
  CycloneDX SBOM + dependency scan each; publishing no-ops until registry credentials
  are added. Full package metadata; **Apache-2.0** `LICENSE` + `NOTICE`.
- **Hardened container** — digest-pinned base, non-root user, `HEALTHCHECK`; a CI image
  build-smoke runs on every PR.

### Changed — dependencies

- **Vercel AI SDK (`ai`) → `5.0.237`** across the `@arango-memory/vercel` adapter and all example
  apps (was `5.0.220`). Latest v5; no breaking changes to `LanguageModelV2Middleware` /
  `@ai-sdk/provider@2`. The adapter's `peerDependency` stays `^5.0.0` (broad consumer compat).
- **`workflow` → `5.0.0-beta.42`** in the Diligence Room example (was `beta.37`) — newest v5 beta;
  `next build` + typecheck + tests verified.

### Changed — examples

- **Diligence Room — "why shared memory" spotlight.** The memo's closing takeaway (the point of the
  demo) is rebuilt from a flat list into a card grid that separates each capability's **value**
  (why, always shown) from its **mechanism** (how — `read_agent_ids`/`/v1/flush`,
  `valid_time`/`Supersedes`, corroboration-weighted belief, source provenance — behind a "How it
  works" disclosure), plus a compact "Why this worked" teaser pinned to the War Room. The verdict,
  Risks, and Strengths are unchanged.
- Diligence Room — per-document claim extraction within a specialist now runs concurrently
  (bounded, `DILIGENCE_EXTRACT_CONCURRENCY`), cutting a live run's slow phase.
- Memory Dungeon — the `talk` tool's memory writes are parallelized and batched: an NPC's
  testimony is enqueued concurrently and all claim subjects are minted in one `/v1/seed` call
  (was a serial store→seed round trip per claim), so the turn no longer blocks on ~2N core hops.
- Reference agent (`examples/vercel-agent`) — reviewed for the same batching/parallelism and
  intentionally left unchanged: a minimal single-turn loop with no per-item fan-out, and its two
  demo turns are sequential by design (turn 2 recalls turn 1's memory).
- MCP memory (`examples/mcp-memory`) — reviewed and intentionally left sequential: parallelizing its
  per-tool calls would misrepresent how MCP hosts drive tools (one at a time per turn) and gain
  little (stores are queued; the flush dominates), and the linear flow is clearer for a teaching demo.

### Fixed — core

- **Batched entity resolution degraded with other tenants' entities and OOM-killed ArangoDB.**
  An RQ-3 LongMemEval run (one tenant per question, ~1.5k entities each) slowed to repeated
  slow-query warnings and was OOM-killed at ~155k shared `entities`. `EXPLAIN` on 3.12.9 showed the
  vector index *is* used with the tenant filter pushed in, but filtered ANN widens its search until
  it finds top-k rows of the tenant, fetching each candidate (a 1536-dim document) to test
  `tenant_id` — so its cost grew linearly with *other* tenants (200 query vectors: 0.17s at 10k
  others → 1.7s at 100k), with `nProbe` never passed. The batch query also had a correctness bug:
  its SORT/LIMIT sat at the top level of the nested `FOR`, so it returned top-k rows for the whole
  batch rather than per entity, and most entities resolved against the wrong candidates (missed
  merges). Tenants with ≤ `ENTITY_RESOLUTION_SCAN_MAX` (5000) entities now resolve by an exact
  tenant-scoped scan, whose cost doesn't depend on other tenants. Larger tenants use a per-vector
  subquery that returns keys only (`{nProbe}` passed, 64 vectors per round trip), then one fetch of
  the distinct rows.
- **Extraction concurrency slowed CPU-bound extractors ~3x.** The IN-7 thread pool
  (`EXTRACTION_CONCURRENCY`, default 8) wrapped every extractor, but spaCy (and the regex/GLiNER
  tiers) mostly hold the GIL, so threads just convoyed: a 413-turn LongMemEval question with
  `EXTRACTION_PROVIDER=spacy` took 2m14s at 8 threads (≈356s system CPU) vs 42s at 1, identical
  output. Extractors now declare `io_bound`; the pool is used only for I/O-bound (LLM) extraction
  — `haiku`, or `layered` with a Haiku tier — and the rest run sequentially. Custom extractors
  without the attribute keep the threaded path; set `io_bound = False` to opt out.
- **Vector retrieval under-probed the trained index.** `settings.n_probe` was defined but never
  passed to `APPROX_NEAR_COSINE`, so once a tenant's Faiss IVF index trained it searched ArangoDB's
  default of a single cell — losing ~30% recall versus the exact pre-training scan (surfaced by the
  RCV-1 recall-vs-corpus sweep: the vector arm collapsed to 0.40 recall-frac at 3,075 docs). The
  query now passes `{nProbe: settings.n_probe}`; recovery is ~0.41 → ~0.61 recall-frac at the
  default (`n_probe=10`), and nProbe is nearly free (retrieval latency is embedding-round-trip-bound).
- **`store_many(extract=True)` double-counted the graph on replay.** The batched graph pass fed
  every item to `write_entities_many` whether or not its episode already existed, so re-running a
  batch (e.g. a benchmark against an existing DB with `--extract`, or a library retry) added again
  to entity `mention_count`/`belief` and `relates_to` `corroboration`. It now checks which episode
  keys already exist in one AQL round trip and graph-reflects only new ones, matching `store()`'s
  `is_new` gate (§8); replayed items return empty `entity_ids`.
- **Rerank silently truncated results when `k > RERANK_TOP_N`.** `_rerank` returned only the
  reranked head, dropping every fused candidate past `rerank_top_n` — contrary to the documented
  "the rest keep their fused order below the reranked block". The tail is now kept below the head
  in its fused order, re-scored just under the head's minimum (RRF scores and cross-encoder logits
  aren't on a common scale, so appending raw scores could rank a tail item above the head). No
  change at the defaults (`k=10`, `rerank_top_n=50`, `MMR_LAMBDA=1.0`); with `MMR_LAMBDA < 1`,
  MMR's diversity term can now also draw from the tail.

- **Local ArangoDB sized its caches for the whole Docker VM.** In `docker-compose.yml` arangod
  auto-sized a 1.85 GB block cache and ~6.7 GB of AQL memory from the 8 GB VM it shares with the
  core, and after the RQ-3 LongMemEval rerun an idle, empty server still held 4.19 GB RSS (6.08 GB
  peak). Compose now sets `ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY` from `ARANGO_DETECTED_MEMORY`
  (default `4G` → 512 MiB block cache, 3.24 GB AQL). The entities Faiss index was ruled out:
  measured at 100k 1536-dim entities, an index no query touches costs nothing measurable at rest.

### Fixed — retrieval

- **`event_time` rerank scoring squashed relevance with a second sigmoid.** It computed
  `sigmoid(ce) + β × newness`, assuming raw cross-encoder logits, but sentence-transformers already
  returns sigmoid probabilities — so relevance was compressed into ~[0.5, 0.73] and `RERANK_TIME_WEIGHT`
  acted ~4–5× stronger than set. β now adds on the probability scale, and the `Reranker` protocol
  documents a [0, 1] score contract. Opt-in mode only (`replace`, the default, and `rrf` are
  unaffected); the RQ-3 write-up (DESIGN §23) is corrected and its decision stands.
- **The local reranker crashed the process under concurrency on Apple Silicon.** `get_reranker()`'s
  `lru_cache` let concurrent first calls each build their own cross-encoder, so N threads loaded N
  copies of the model onto MPS at once. Concurrent `predict()` on one model is also unsafe on MPS. Either
  one killed the process with no Python traceback: a Metal command-buffer assertion or a segfault. Found
  running the LongMemEval harness with `--concurrency 4 --rerank`; the API server's concurrent requests
  were exposed too. The first build now happens under a lock, and each instance serializes `predict()`.

### Fixed — adapters

- **CrewAI `to_crewai_storage()` on crewai ≥ 1.10 now fails with a clear message.** CrewAI 1.10.0
  removed the legacy `crewai.memory.storage.interface.Storage` (and `ExternalMemory`) the shim
  subclasses, so on current crewai it died with an opaque `ModuleNotFoundError` — CI missed it
  because the shim test stubs crewai. It now raises an `ImportError` naming the cause and pointing to
  `ArangoCrewStorage` / `crew_memory()`, which don't import crewai and work on any version. The shim
  supports `crewai<1.10`; crewai ≥ 1.10 uses the new unified-memory backend (`arango_crewai_memory()`, above).

### Fixed — examples

- **Live demos patched for a critical Next.js advisory** (unauthenticated RCE in the Image
  Optimization API, plus SSRF / DoS / cache-confusion advisories): Memory Dungeon and Diligence Room
  move Next.js 15.5.19 / 15.5.21 → **15.5.26** (same major). Diligence Room also overrides
  `@workflow/core`'s exact `nanoid@5.1.6` pin to the patched **5.1.16** — upstream's latest beta still
  pins the vulnerable version, and npm's suggested "fix" was a breaking downgrade of `workflow` to
  2.0.6. Remaining advisories need major upgrades: postcss bundled in Next (fixed only in Next 16) and
  undici under the AI SDK (fixed only in `ai` v7).
- **Demos re-patched after a pre-release audit.**
  - **Next.js 15.5.26 → 15.5.27** in both demos. Next pins an exact, vulnerable **postcss 8.4.31** for its
    build-time CSS processing; an `overrides` entry moves it to 8.5.28 (semver-minor), which clears the
    **postcss highs** without moving to Next 16. Production builds and CSS output were verified.
  - **`@ai-sdk/gateway` ^1 → ^2** in both demos, aligning it with the `ai@5` line it already runs on
    (same provider spec). This drops a vulnerable `@ai-sdk/provider-utils` 3.0.12.
  - **The Diligence Room moves from `workflow` 5.0.0-beta.56 to the 5.0.0 stable release**: 23 steps still
    compile, and the `nanoid` override is still needed.
  - **Result:** production findings drop to 0 critical / 1 high in each demo (Dungeon 2H/8M → 1H/7M,
    Diligence 2H/19M → 1H/3M). Everything left is AI SDK v5's `undici` 5 dependency, which is fixed
    only by the AI SDK v7 migration.
- MCP memory (`examples/mcp-memory`) — the demo now recalls reliably on a **cold core** (fresh
  tenant, `vector: deferred`, BM25-only retrieval). Each recall query carries a light lexical anchor
  that also appears in its target memory (`allergic`, `Mira`, `Munich`), so BM25 alone surfaces the
  right memory even before the vector index trains; real embeddings add semantic matching on top.
  Verified 3/3 against a genuinely cold DB (was 2/3, missing the one pure-semantic query).
- Diligence Room (`examples/diligence-room`) — fixed a red-team phase failure and made failures
  diagnosable. The dispute finder is one large structured-output (`generateObject`) call; without an
  output cap its JSON could **truncate mid-response** and throw, failing the phase (which also
  skipped synthesis and lost the memo). Cap `maxOutputTokens`, and on any failure log the real cause
  and degrade to zero disputes so the run still reaches synthesis. The campaign's `phase()` wrapper
  now also `console.error`s caught errors, so a failed phase shows its cause in the platform logs
  instead of being a black box. Confirmed fixed against the live deployment.

### Security

- **Core runtime dependencies patched** (these ship inside the container image, which installs
  from `uv.lock`): starlette 1.2.1 → 1.7.0 (with FastAPI 0.136 → 0.141), cryptography 48.0.0 →
  50.0.1, anyio 4.13.0 → 4.15.1 — clearing all 13 known advisories in the runtime set (`pip-audit`).
- **PyJWT 2.13.0 → 2.15.1 and urllib3 2.7.0 → 2.8.0** (runtime, so in the image): 12 PyJWT
  advisories, relevant because PyJWT verifies JWT credentials on the core's auth path, plus 3 in
  urllib3. All were published after the first audit. oauthlib 3.3.1 → 4.0.0 in the `crewai` extra's
  chain. The runtime set audits clean again.
- **Image OS layer hardened.** The image build applies Debian security updates newer than the
  pinned base: OpenSSL `3.5.7-1~deb13u2 → deb13u3` (13 advisories each in `openssl` / `libssl3t64` /
  the legacy provider, some High) and libpcre2 (High). It also removes the base image's unused system
  pip (the app runs from its uv venv).
- **Image moved to Python 3.14** (`python:3.14.7-slim`, index-digest pinned). Every CPython line still
  carries some interpreter advisories, but 3.11–3.13 each have a fixable **High** one; 3.14 has only
  Medium/Low. Fixable image findings drop 59 → **4**, all Medium/Low. The published wheel still supports
  Python ≥ 3.11, and CI now runs the core suite on both 3.11 (the floor) and 3.14 (the image).
- **Release gate:** pip-audit only sees Python dependencies, so the release workflow now also runs a
  **Grype scan of the built image** and fails on fixable High/Critical findings before anything is
  pushed. Any exception must be listed with its reason in `.grype.yaml`, which currently has none.
- **Optional extras patched:** crewai 1.14 → 1.15 (clears its pinned mcp / json-repair advisories),
  gliner 0.2.29 + transformers 5.15, torch 2.14, pillow 12.3, aiohttp 3.14.3, datasets, setuptools.
  One residual: **chromadb 1.1.1** (via the `crewai` extra) has advisories with no fixed release and
  is pinned `~=1.1.0` by crewai itself.
- **Release SBOM for the Python package now lists its dependencies.** The release workflow pointed
  syft at the built wheel, which it can't catalog (0 components); it now catalogs the pinned
  runtime export (`uv export --no-dev`, no extras).
- **`core/.dockerignore`** keeps `.env`, benchmark data, and caches out of the Docker build context, so
  a future broad `COPY` can't bake secrets into a published image.

[0.13.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.13.0
[0.12.2]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.12.2
[0.12.1]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.12.1
[0.12.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.12.0
[0.11.2]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.11.2
[0.11.1]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.11.1
[0.11.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.11.0
[0.10.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.10.0
[0.9.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.9.0
[0.8.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.8.0
[0.7.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.7.0
[0.6.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.6.0
[0.5.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.5.0
[0.4.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.4.0
[0.3.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.3.0
[0.2.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.2.0
[0.1.0]: https://github.com/mikefons/arango-agentic-memory/releases/tag/v0.1.0
