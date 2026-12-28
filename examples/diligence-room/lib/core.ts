/**
 * The Room's server-side calls to the Python core, over `@arango-memory/client`, scoped to a
 * Due-Diligence **Room** (one tenant == `room:<id>`).
 *
 * Runs only on the server (route handlers / server actions / the campaign worker) —
 * never ship the core URL or raw memory to the browser. The transport is the shared client;
 * the Room's own helpers stay here (docs/DILIGENCE.md).
 *
 * DR-0a ships `health()` + the pure tenant/URL helpers and thin, typed wrappers over
 * the verbs DR-1 needs (`storeClaim`, `retrieve`, `prime`, `flush`, `memoryGraph`).
 */

import { ArangoMemoryError, MemoryClient } from "@arango-memory/client";

import type {
  Claim,
  Ctx,
  FlushResult,
  PrimeResult,
  RetrieveResult,
  StoreManyResult,
  StoreResult,
  TeamBriefing,
} from "./types";
import { SHARED_AGENT, SPECIALIST_AGENTS } from "./types";
import { claimText } from "./claims";

// Default to 127.0.0.1 (not "localhost"): server-side fetch can resolve "localhost"
// to IPv6 ::1, which a Docker-published (IPv4) core won't answer.
const CORE_URL = normalizeCoreUrl(process.env.CORE_URL ?? "http://127.0.0.1:8080");
// Per-request timeout. 8s is fine for a local core, but a hosted core doing extraction +
// embedding on a read/consolidate call can take longer — override with CORE_TIMEOUT_MS.
const DEFAULT_TIMEOUT_MS = Number(process.env.CORE_TIMEOUT_MS ?? 30000);
// The briefing read is the heaviest call (k=40 across every agent) and runs right after the
// write-heavy phases, so give it more headroom than the default. Override with CORE_PRIME_TIMEOUT_MS.
const PRIME_TIMEOUT_MS = Number(process.env.CORE_PRIME_TIMEOUT_MS ?? 60000);
// Dream State runs conflict-confirmation and distillation LLM calls across the Room's entities,
// so give it its own timeout instead of aborting at 30s while the core holds maintenance_lock.
const DREAM_TIMEOUT_MS = Number(process.env.CORE_DREAM_TIMEOUT_MS ?? 120_000);

// A queued write normally answers in about 0.1s, so one still open after this long is stuck.
const QUEUED_WRITE_TIMEOUT_MS = Math.min(10_000, DEFAULT_TIMEOUT_MS);

/** Strip any trailing slashes so `${CORE_URL}/path` never yields `//path` → 404. */
export function normalizeCoreUrl(url: string): string {
  return url.replace(/\/+$/, "");
}

/** Map a Room id to its isolated core tenant. Never collides with other demos' tenants. */
export function roomTenant(roomId: string): string {
  const slug = roomId.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
  return `room:${slug || "untitled"}`;
}

// Callers fall back to empty results, so this log line is how a broken core shows up. It names
// the route and the failure only: no query string, host, key or body.
const loggedFetch: typeof fetch = async (input, init) => {
  const path = String(input).split("?")[0]?.match(/\/(health|ready|v1\/.*)$/)?.[0] ?? "(unknown)";
  try {
    const res = await fetch(input, { ...init, cache: "no-store" });
    if (!res.ok) console.error(`memory core call failed: ${path} status=${res.status}`);
    return res;
  } catch (error) {
    const { name, cause } = error as { name?: string; cause?: { code?: string } };
    console.error(
      `memory core call failed: ${path} error=${name ?? "unknown"}${cause?.code ? ` code=${cause.code}` : ""}`,
    );
    throw error;
  }
};

// Built on first use: the workflow bundle imports this module for its pure helpers.
let client: MemoryClient | undefined;
function memory(): MemoryClient {
  client ??= new MemoryClient({
    baseUrl: CORE_URL,
    apiKey: process.env.CORE_API_KEY, // bearer key when the core enforces auth (§17)
    timeoutMs: DEFAULT_TIMEOUT_MS,
    fetch: loggedFetch,
  });
  return client;
}

/** True when the core is reachable and healthy. Never throws. */
export async function health(): Promise<boolean> {
  try {
    await memory().health({ timeoutMs: 4000 });
    return true;
  } catch {
    return false;
  }
}

/**
 * Store a specialist's claim into the Room's shared memory under its own `agent_id`
 * (MA-2 provenance) with source reliability (CC-*). `sync` forces read-your-writes
 * (MA-1) so a following retrieve/red-team pass sees it. Fleshed out further in DR-0c/DR-1.
 *
 * A queued write that gets no answer is sent once more: a hosted database can drop one without
 * replying, and a single lost write used to end the campaign. If both arrive the core keeps one,
 * since it keys a write by its content. A `sync` write is not repeated: it can just be slow.
 *
 * `note` keeps a conclusion about the evidence (a dispute, the verdict) without mining it for
 * entities. It only rewords what the claims already name, so each run used to add about twenty
 * near-copies ("Gross churn" for "gross revenue churn") to the graph after its duplicates were merged.
 */
export async function storeClaim(
  roomId: string,
  agentId: string,
  claim: Claim,
  opts?: { sync?: boolean; note?: boolean },
): Promise<StoreResult> {
  const sync = opts?.sync ?? true;
  const body = {
    content: claimText(claim),
    ctx: { tenant_id: roomTenant(roomId), agent_id: agentId, access_level: "write" },
    // Reliability weights belief (CC-*); kept out of the text so it doesn't pollute extraction.
    source_reliability: claim.source_reliability,
    ...(claim.as_of ? { event_time: claim.as_of } : {}),
    sync,
    pin: opts?.note ?? false,
  } satisfies Parameters<MemoryClient["store"]>[0];
  if (sync) return (await memory().store(body)) as StoreResult;
  try {
    return (await memory().store(body, { timeoutMs: QUEUED_WRITE_TIMEOUT_MS })) as StoreResult;
  } catch (error) {
    const unanswered =
      error instanceof ArangoMemoryError && (error.reason === "timeout" || error.reason === "network");
    if (!unanswered) throw error;
    console.warn("memory core write got no answer, sending it once more");
    return (await memory().store(body)) as StoreResult;
  }
}

// Matches the core's `/v1/store_many` per-request item cap.
const STORE_MANY_CHUNK = 256;

/**
 * Bulk-store a specialist's (or red-team's) claims in one `/v1/store_many` call per agent
 * instead of 100+ individual `/v1/store` HTTP POSTs. Retries an unanswered async batch once
 * (idempotency-keyed on the core, so resending never duplicates).
 */
export async function storeClaims(
  roomId: string,
  agentId: string,
  claims: Claim[],
  opts?: { sync?: boolean; note?: boolean },
): Promise<StoreManyResult> {
  const sync = opts?.sync ?? true;
  if (claims.length === 0) {
    return { status: sync ? "committed" : "queued", count: 0, episode_ids: [], memory_ids: [] };
  }
  const pin = opts?.note ?? false;
  const ctx = { tenant_id: roomTenant(roomId), agent_id: agentId, access_level: "write" as const };
  const episodeIds: string[] = [];
  const memoryIds: string[] = [];
  let status: StoreManyResult["status"] = sync ? "committed" : "queued";

  for (let i = 0; i < claims.length; i += STORE_MANY_CHUNK) {
    const slice = claims.slice(i, i + STORE_MANY_CHUNK);
    const body = {
      ctx,
      items: slice.map((claim) => ({
        content: claimText(claim),
        source_reliability: claim.source_reliability,
        ...(claim.as_of ? { event_time: claim.as_of } : {}),
        pin,
      })),
      sync,
    } satisfies Parameters<MemoryClient["storeMany"]>[0];

    let res: StoreManyResult;
    if (sync) {
      res = (await memory().storeMany(body)) as StoreManyResult;
    } else {
      try {
        res = (await memory().storeMany(body, { timeoutMs: QUEUED_WRITE_TIMEOUT_MS })) as StoreManyResult;
      } catch (error) {
        const unanswered =
          error instanceof ArangoMemoryError &&
          (error.reason === "timeout" || error.reason === "network");
        if (!unanswered) throw error;
        console.warn("memory core bulk write got no answer, sending it once more");
        res = (await memory().storeMany(body)) as StoreManyResult;
      }
    }
    status = res.status;
    episodeIds.push(...(res.episode_ids ?? []));
    memoryIds.push(...(res.memory_ids ?? []));
  }

  return { status, count: claims.length, episode_ids: episodeIds, memory_ids: memoryIds };
}

/** Retrieve across specialists for the Room (MA-2 `read_agent_ids`); shared tier included. */
export function retrieve(
  roomId: string,
  query: string,
  agentId: string,
  readAgentIds?: string[],
  k = 10,
): Promise<RetrieveResult> {
  const ctx: Ctx = {
    tenant_id: roomTenant(roomId),
    agent_id: agentId,
    read_agent_ids: readAgentIds ?? [agentId, SHARED_AGENT],
    access_level: "read",
  };
  return memory().retrieve({ query, ctx, opts: { mode: "lite", k } });
}

// The red-team puts every claim it reads into one prompt, so the pool needs a bound: a live run
// writes 100+ claims, at most ~40 from one specialist.
const REDTEAM_K_PER_SPECIALIST = Number(process.env.DILIGENCE_REDTEAM_K_PER_SPECIALIST || 40);
const GATHER_QUERY =
  "Northwind Robotics revenue ARR retention churn customers litigation contracts ownership " +
  "related party technology navigation IP proprietary open-source uptime market footprint";

/**
 * Gather the claims all specialists have written for the Room (MA-2) — the red-team's input.
 * Each specialist is read on its own: in one shared read, the few technical claims lost their
 * places to the many financial and market ones, and the red-team never saw them.
 */
export async function gatherClaims(roomId: string): Promise<RetrieveResult["hits"]> {
  const pools = await Promise.all(
    SPECIALIST_AGENTS.map((agent) =>
      retrieve(roomId, GATHER_QUERY, "redteam", [agent], REDTEAM_K_PER_SPECIALIST),
    ),
  );
  return pools.flatMap((p) => p.hits);
}

/** One-line outcome of a flush barrier, for the campaign log: drained, or how much was left. */
export function flushDetail(r: FlushResult): string {
  return r.status === "flushed" ? "drained" : `${r.status} — ${r.pending} write(s) still queued`;
}

/** Read-your-writes barrier for the Room (MA-1): block until queued writes land. */
export function flush(roomId: string, agentId: string, timeoutMs = 8000): Promise<FlushResult> {
  return memory().flush(
    { ctx: { tenant_id: roomTenant(roomId), agent_id: agentId }, timeout_ms: timeoutMs },
    // The core blocks up to timeout_ms draining the queue; the client abort must outlast it.
    { timeoutMs: timeoutMs + 2000 },
  ) as Promise<FlushResult>;
}

// More than a live run finds (9–14), so every dispute is read, not just the best matches.
const DISPUTES_K = 60;
// Every dispute's text carries these words (see `disputeText`).
const DISPUTES_QUERY = "red-team dispute";

/**
 * The briefing the memo is written from: every red-team dispute, then the specialists' findings.
 * The disputes are read on their own because `prime` keeps only the best matches for the task
 * under a token budget, and a dispute that lost out to specialist claims never reached the memo.
 */
export async function teamBriefing(roomId: string, task: string): Promise<TeamBriefing> {
  const [found, primed] = await Promise.all([
    retrieve(roomId, DISPUTES_QUERY, "synthesis", ["redteam"], DISPUTES_K),
    prime(roomId, task),
  ]);
  const disputes = found.hits.map((h) => `- ${h.text}`);
  const context = [
    disputes.length > 0 ? `## Red-team disputes\n${disputes.join("\n")}` : "",
    primed.context,
  ]
    .filter(Boolean)
    .join("\n\n");
  return { context, disputes: disputes.length };
}

/** Assemble a handoff briefing of the specialists' findings (MA-3), packed under a token budget. */
function prime(roomId: string, task: string): Promise<PrimeResult> {
  return memory().prime(
    {
      task,
      ctx: {
        tenant_id: roomTenant(roomId),
        agent_id: "synthesis",
        read_agent_ids: ["synthesis", ...SPECIALIST_AGENTS, SHARED_AGENT],
        access_level: "read",
      },
      opts: { mode: "lite", k: 40, max_memory_tokens: 3000 },
    },
    { timeoutMs: PRIME_TIMEOUT_MS },
  ) as Promise<PrimeResult>;
}

/** The Room's evidence graph (entities + relations) for the war-room UI (DR-3). */
export function memoryGraph(roomId: string): Promise<unknown> {
  return memory().graph(roomTenant(roomId));
}

export interface ResetResult {
  status: string;
  counts: Record<string, number>;
}

/**
 * Reset a Room's shared memory so a live run starts truly clean — a HARD purge (`hard: true`)
 * of every claim + entity under the Room's tenant, via the core's tenant-scoped `/v1/forget`.
 * Hard (not soft) is deliberate: a soft-delete leaves each claim's idempotency key behind, so the
 * next live run re-stores the same deterministic claims, they're skipped as duplicates, and the
 * Room stays empty. Only ever touches `room:<id>` — never another demo's tenant, never drops a
 * collection. Requires the write scope the storeClaim key already has.
 */
export function resetRoom(roomId: string): Promise<ResetResult> {
  return memory().forget({
    tenant_id: roomTenant(roomId),
    access_level: "write",
    hard: true,
  }) as Promise<ResetResult>;
}

// ── Consolidation passes (the campaign's "reconcile" phase, §9/§13) ─────────
function consolidateCtx(roomId: string) {
  return { tenant_id: roomTenant(roomId), agent_id: "synthesis" };
}

/** Recompute PageRank salience over the Room's entities (§9). */
export function salience(roomId: string): Promise<{ entities?: number }> {
  return memory().salience({ ctx: consolidateCtx(roomId) });
}

/** Recompute label-propagation communities — clusters related parties (§9/§13). */
export function community(roomId: string): Promise<{ entities?: number; communities?: number }> {
  return memory().community({ ctx: consolidateCtx(roomId) });
}

/** Run Dream-State consolidation — confirm conflicts, distil summaries (§13). */
export function dream(roomId: string): Promise<unknown> {
  return memory().dream({ ctx: consolidateCtx(roomId) }, { timeoutMs: DREAM_TIMEOUT_MS });
}
