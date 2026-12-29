# The Due-Diligence Room

A multi-agent business demo for the ArangoDB agentic memory core. Four specialist agents
(financial · legal · technical · market) interrogate a target company's data room and write
claims to **shared memory**; a **red-team** cross-examines everyone's claims at once to surface
contradictions no single specialist could see; a **synthesis** agent primes across the whole
team and writes an evidence-chained investment memo. The point it proves: the answer isn't in
any one document or any one agent's context window — it lives in the *reconciled, bi-temporal,
corroboration-weighted* memory of everything the team found.

Design + roadmap: [`docs/DILIGENCE.md`](../../docs/DILIGENCE.md).

This app runs on **:3001** and writes only under **`room:<id>`** tenants.

## Quickest start — no key, no core

The War Room ships with a **deterministic golden replay**, so you can see the entire demo with
nothing configured:

```bash
npm install
npm run dev            # http://localhost:3001
```

Open the page and press **▶ run campaign**. With no provider key set, the campaign SSE stream
serves the canned golden run (the same reference the CI gate checks). You get the full
experience: the pipeline animates, the evidence graph builds, six contradictions land in the
feed, and the investment memo opens.

## Run it live — core + LLM

To run the agents for real against the memory core:

```bash
# 1. configure the core (from the repo root), then add the settings below to .env
cp .env.example .env

# 2. bring up ArangoDB + the Python core
docker compose up -d              # core :8080, arango :8529

# 3. configure the UI (from examples/diligence-room)
cp .env.example .env.local
#    - CORE_URL defaults to http://127.0.0.1:8080 (use 127.0.0.1, not localhost)
#    - set ONE of AI_GATEWAY_API_KEY or ANTHROPIC_API_KEY to run the campaign live
#    - CORE_API_KEY only if the core enforces auth

# 4. start the UI
npm run dev                       # http://localhost:3001
```

The core defaults to keyless stand-ins: search that matches words, not meaning, and a simple
entity extractor that puts words like "Source" in the graph. For a real run, set these in the
core's `.env`:

```bash
EMBEDDING_PROVIDER=openai         # with OPENAI_API_KEY: search by meaning
GENERATION_PROVIDER=anthropic     # with ANTHROPIC_API_KEY: the model behind the extractor
EXTRACTION_PROVIDER=haiku         # entities and typed relationships, one short call per claim
GLINER_ENTITY_LABELS=["Person","Organization","Technology","Metric","Contract","Lawsuit"]
RELATION_LABELS=["owns","shareholder_of","founder_of","officer_of","partner_at","related_party_of","customer_of","contracted_with","party_to","sued","filed_in","audited","competes_with","uses","derived_from","has_metric","associated_with"]
WRITE_QUEUE_BACKEND=arango        # queued claims survive a core restart
WRITE_BATCH_SIZE=64               # commit claims in batches, so the flush steps drain in time
WRITE_WORKER_CONCURRENCY=4        # one per specialist
```

The two label lists are this data room's vocabulary (`GLINER_ENTITY_LABELS` applies to Haiku too).
They let the graph say that Marcus Cole is a `partner_at` Ridgeline Ventures, which `owns` Orion
Retail, a `customer_of` Northwind. Without them the core knows only four generic relationships.
`EXTRACTION_PROVIDER=spacy` needs no key, but finds only names and draws every link unlabelled.
These settings apply to the whole core, so give the demo its own if other apps share it, and reset
the room after changing them.

Change the embedding provider before the first run: stored memories keep the vectors they were
written with ([ops.md](../../docs/ops.md) covers migrating them).

The header pill shows **core online** once the stack is up, and a **⌫ reset room** button plus a
**live** checkbox appear next to the run button. **Reset room** clears just this room's shared
memory (a permanent, tenant-scoped delete via the core's `/v1/forget` — it never touches another tenant
or drops a collection), so each live run starts from a clean, fast graph; run it before a
re-run. Tick it and press **▶ run campaign** to run the real
specialists/red-team/synthesis against the core (writing under the `room:<id>` tenant from
`NEXT_PUBLIC_DILIGENCE_ROOM`, default `northwind`). Leave it unticked — or run with no core/key
— and the campaign serves the canned golden replay. If a live run errors mid-flight, it surfaces
the failure explicitly instead of silently substituting the canned replay.

### Environment

| Variable | Required | Purpose |
|---|---|---|
| `CORE_URL` | live only | Memory core base URL (default `http://127.0.0.1:8080`). |
| `CORE_API_KEY` | if core enforces auth | Bearer key mapped to the Room's tenant + write scope. |
| `AI_GATEWAY_API_KEY` *or* `ANTHROPIC_API_KEY` | live only | LLM for the agents. Neither → canned replay. |
| `DILIGENCE_MODEL` | no | Model override (default `claude-haiku-5-5`). |
| `DILIGENCE_EXTRACT_CONCURRENCY` | no | Documents a specialist extracts in parallel (default `5`). Each doc is an independent LLM call, so this is the main lever on a live run's wall time; lower it if you hit provider rate limits. |
| `NEXT_PUBLIC_DILIGENCE_ROOM` | no | Room id the **live** toggle writes to (default `northwind`). Must match the core key's `room:<id>` tenant when the core enforces auth. |
| `DILIGENCE_PUBLIC_READONLY` | no | Set to `1` on public deployments to hide live/reset controls and return `403` from anonymous `POST /api/campaign/start` and `POST /api/reset`. |
| `DILIGENCE_LIVE_TOKEN` | no | Optional access token for `POST /api/campaign/start` and `POST /api/reset` (`x-diligence-token` header or body `token`). Keeps public UI read-only while allowing authorized runs even when `DILIGENCE_PUBLIC_READONLY=1`. |
| `DILIGENCE_LIVE_COOLDOWN_MS` | no | Optional per-instance cooldown (ms) per `(action, roomId)` returning `429` with `Retry-After` during live start/reset bursts. |
| `GOOGLE_CLIENT_ID` | no | Google OAuth 2.0 Web Client ID for signing in from the UI to unlock live mode. Redirect URI: `https://<your-domain>/api/auth/google/callback`. |
| `GOOGLE_CLIENT_SECRET` | no | Google OAuth 2.0 Web Client secret (paired with `GOOGLE_CLIENT_ID`). |
| `DILIGENCE_ALLOWED_EMAILS` | no | Comma-separated verified Google account emails permitted to unlock live runs and resets (re-checked on every request). |
| `DILIGENCE_AUTH_SECRET` | no | Secret for HMAC-signing session and OAuth state cookies (falls back to `DILIGENCE_LIVE_TOKEN` if unset). |
| `DILIGENCE_BASE_URL` | no | Optional canonical origin override for the OAuth callback URI (defaults to `x-forwarded-proto`/`x-forwarded-host`). |

## What to look for (the demo)

The fictional target **Northwind Robotics** has **seven planted defects**. A competent
shared-memory team surfaces the six contradiction-class ones; the seventh is a *stale* claim
that should stay at moderate belief (not raised as a hard dispute):

1. **ARR overstated ~35 %** — the deck's $8.0M (Jan) is *superseded* by the audited $5.2M (Mar). *(dated claims)*
2. **Undisclosed litigation** — management's "no litigation" is *contradicted* by a court record. *(conflict detection)*
3. **Related-party revenue** — Orion (41 % of revenue) is owned by the lead investor, whose partner is the CFO. *(graph + community)*
4. **NRR overstated** — deck claims 130 %; the CRM churn export shows 84 %. *(conflict detection)*
5. **Rumored deal vs signed contract** — a blog's $2M Halcyon deal vs the signed $400K pilot. *(source reliability)*
6. **IP/uptime overstated** — "proprietary, 99.9 %" vs an audit's open-source fork at 97.5 %. *(source reliability)*
7. **Stale footprint** — "12 distribution centers" is old and uncorroborated. *(belief stays moderate — not a dispute)*

Hover a contradiction in the feed to light up the entities it touches in the evidence graph. On
a live run those are the parties and metrics it names; one that names none leaves the graph as it
is. An arrow is a typed relationship, and a plain line means two entities appeared in one claim. A label
that has no free space is left out: hover its line to read it. Open the memo to see each finding's **evidence
chain** back to the source that grounds it.

## How it works page

The **How it works** button opens `/how-it-works` in a new tab, so a run in progress is not lost. It
follows one claim (the ARR figure) through seven steps, from the documents to the memo, and shows the
agent code, the core request and the AQL behind each. It needs no key and no core. Its search results are a
recording (`lib/fixtures/golden/search.json`), and `test/explainer.test.ts` fails if a snippet no longer
matches the file it names.

## Reliability — the golden run

A live campaign is stochastic. The **golden fixture** (`lib/fixtures/golden/`) is the reliable
reference the stage replays, and `test/golden-run.test.ts` gates it in CI against the
planted-defect oracle (`lib/golden-oracle.ts`) — so the demo can't silently drift from the
contradictions it's supposed to surface. Keyless and pure; runs in the Diligence CI job.

```bash
npm test                 # unit + golden-run oracle
npm run typecheck
npm run build
```

## Architecture

```
Next.js (this app, :3001)  ──HTTP /v1──▶  Python core (FastAPI, container)  ──▶  ArangoDB
  • lib/core.ts — room-scoped client         store · retrieve · flush · prime      (graph +
  • lib/agents/* — AI SDK specialists         graph · conflict/supersede · dream     vector)
  • /api/campaign/stream — SSE (live|canned)
```

The core is the shared brain and stays a long-lived container — its durable write worker and
in-process vector index make it serverless-hostile. The Next.js app is the only part deployed
to Vercel.

## Deploy (Vercel)

`vercel.json` enables **Fluid Compute** (`"fluid": true`) so the SSE campaign stream and the
agent fan-out share warm instances efficiently. Deploy this directory as its own Vercel
project; point `CORE_URL` at a hosted core container (a container platform or a VM — not Vercel) and set a
provider key to run live. With no core/key reachable, the deployed page still runs the canned
replay, so the demo degrades gracefully.
