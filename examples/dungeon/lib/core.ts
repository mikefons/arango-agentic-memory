/**
 * The dungeon's server-side calls to the Python core, over `@arango-memory/client`.
 *
 * Runs only on the server (route handlers / server actions) — never ship the
 * core URL or raw memory to the browser. The DM agent's conversational memory
 * is handled by the `arangoMemory()` middleware (3.5c-1); these helpers are for
 * explicit game actions (rooms, NPCs, testimony, the lie engine).
 */

import { MemoryClient } from "@arango-memory/client";
import type { MemoryGraph } from "./explorer";
import type { Proposal } from "./ontology";
import type {
  Ctx,
  DreamResult,
  Entity,
  EntityDetail,
  FlushResult,
  PrimeResult,
  RetrieveOpts,
  RetrieveResult,
  Step,
  StoreResult,
} from "./types";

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

// Default to 127.0.0.1 (not "localhost"): server-side fetch can resolve
// "localhost" to IPv6 ::1, which a Docker-published (IPv4) core won't answer —
// the request then hangs. Forcing IPv4 avoids that.
const memory = new MemoryClient({
  baseUrl: process.env.CORE_URL ?? "http://127.0.0.1:8080",
  apiKey: process.env.CORE_API_KEY, // bearer key when the core enforces auth (§17)
  timeoutMs: 8000, // a slow or unreachable core can't hang the UI (§15)
  fetch: loggedFetch,
});

export async function health(): Promise<boolean> {
  try {
    await memory.health({ timeoutMs: 4000 });
    return true;
  } catch {
    return false;
  }
}

export function store(content: string, ctx: Ctx, opts?: { sync?: boolean }): Promise<StoreResult> {
  return memory.store({ content, ctx, sync: opts?.sync }) as Promise<StoreResult>;
}

export function retrieve(query: string, ctx: Ctx, opts?: RetrieveOpts): Promise<RetrieveResult> {
  return memory.retrieve({ query, ctx: { access_level: "read", ...ctx }, opts });
}

/** Task briefing for a handoff (MA-3): history + key entities + prior tool runs. */
export function prime(task: string, ctx: Ctx, opts?: RetrieveOpts): Promise<PrimeResult> {
  return memory.prime({
    task,
    ctx: { access_level: "read", ...ctx },
    opts,
  }) as Promise<PrimeResult>;
}

/** Read-your-writes barrier (MA-1): block until the tenant's queued writes land. */
export function flush(ctx: Ctx, timeoutMs = 5000): Promise<FlushResult> {
  return memory.flush({ ctx, timeout_ms: timeoutMs }, { timeoutMs: 8000 });
}

export function getEntity(entityId: string, tenantId: string): Promise<EntityDetail> {
  return memory.entity({ entity_id: entityId, tenant_id: tenantId }) as unknown as Promise<EntityDetail>;
}

export function listEntities(
  tenantId: string,
  filter?: { agent_id?: string; label?: string },
): Promise<{ entities: Entity[] }> {
  return memory.entities({ tenant_id: tenantId, ...filter }) as unknown as Promise<{
    entities: Entity[];
  }>;
}

export function recordStep(
  args: {
    tool_name: string;
    arguments: Record<string, unknown>;
    outcome: "success" | "failure";
    prev_step_key?: string;
  },
  ctx: Ctx,
): Promise<{ status: string; step_id?: string | null }> {
  return memory.recordStep({ ...args, ctx });
}

export function getSteps(tenantId: string, agentId: string): Promise<{ steps: Step[] }> {
  return memory.steps({ tenant_id: tenantId, agent_id: agentId }) as unknown as Promise<{
    steps: Step[];
  }>;
}

/** The tenant's full semantic graph (entities + relates_to/Supersedes) for the explorer. */
export function memoryGraph(tenantId: string): Promise<MemoryGraph> {
  return memory.graph(tenantId) as unknown as Promise<MemoryGraph>;
}

/** Mint (idempotently) a named semantic entity and return its key. */
export async function seedEntity(name: string, ctx: Ctx): Promise<string | undefined> {
  const res = await memory.seed({ profile: { preferences: [name] }, ctx });
  return res.entity_ids?.[0];
}

/** Mint several named entities in ONE `/v1/seed` call (preferences → one entity each), instead
 * of a round trip per name. Best-effort + idempotent — used where the keys aren't needed back. */
export async function seedEntities(names: string[], ctx: Ctx): Promise<void> {
  if (names.length === 0) return;
  await memory.seed({ profile: { preferences: names }, ctx }).catch(() => undefined);
}

function writeCtx(tenantId: string, agentId: string) {
  return { tenant_id: tenantId, agent_id: agentId };
}

/** Run Dream State consolidation for the tenant (§13) — the "dungeon dreams". */
export function dream(tenantId: string, agentId: string): Promise<DreamResult> {
  return memory.dream({ ctx: writeCtx(tenantId, agentId) }) as Promise<DreamResult>;
}

/** Recompute PageRank centrality for the tenant's entities (§9). */
export function salience(tenantId: string, agentId: string): Promise<{ entities?: number }> {
  return memory.salience({ ctx: writeCtx(tenantId, agentId) });
}

/** Recompute label-propagation community labels for the tenant's entities (§9/§13). */
export function community(
  tenantId: string,
  agentId: string,
): Promise<{ entities?: number; communities?: number }> {
  return memory.community({ ctx: writeCtx(tenantId, agentId) });
}

/** Ontology evolution (§13) — flag-gated on the core; helpers throw 404 when off. */
export function ontologyScan(
  tenantId: string,
  agentId: string,
): Promise<{ clusters?: number; proposed?: number }> {
  return memory.ontologyScan({ ctx: writeCtx(tenantId, agentId) });
}

export function ontologyProposals(tenantId: string, status?: string): Promise<Proposal[]> {
  return memory.ontologyProposals({ tenant_id: tenantId, status }) as unknown as Promise<
    Proposal[]
  >;
}

export function ontologyDecide(
  tenantId: string,
  agentId: string,
  key: string,
  decision: "approve" | "reject",
): Promise<{ status: string; relabeled?: number }> {
  const body = { ctx: writeCtx(tenantId, agentId), key };
  const call = decision === "approve" ? memory.ontologyApprove(body) : memory.ontologyReject(body);
  return call as Promise<{ status: string; relabeled?: number }>;
}

/** Record `new` superseding `old` (bi-temporal §12) — the "caught a lie" primitive. */
export function supersede(newKey: string, oldKey: string, ctx: Ctx): Promise<{ status: string }> {
  return memory.supersede({ new_key: newKey, old_key: oldKey, ctx }) as Promise<{ status: string }>;
}
