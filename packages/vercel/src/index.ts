/**
 * @arango-memory/vercel — thin client middleware for the ArangoDB memory core.
 *
 * Holds NO memory logic. It (1) retrieves context from the Python core and
 * injects it before a turn, (2) durably stores the turn (user + assistant) after,
 * and (3) captures completed tool calls as procedural memory. Every core/network
 * failure degrades to a working turn (DESIGN.md §15, §20), reported through
 * `onDegraded` (retrieval) and `onError` (writes). Every request has a timeout.
 *
 * Also exports standalone `prime` (task briefing, MA-3) and `flush` (read-your-writes
 * barrier, MA-1) helpers for orchestrating multi-agent handoffs (DESIGN.md §14).
 *
 * Tool capture note: a LanguageModel middleware wraps a single model round-trip,
 * so a tool's *outcome* is only known once its result appears in a later call's
 * prompt. We therefore record completed (call + result) pairs read from the
 * prompt, de-duped by toolCallId — so there's a one-call lag, by design. Only the
 * current turn (after the last user message) is read: earlier turns were recorded
 * when they ran, and a server that builds the adapter per request has no memory of
 * having done so.
 */

import type {
  LanguageModelV4CallOptions,
  LanguageModelV4Middleware,
  LanguageModelV4Prompt,
  LanguageModelV4StreamPart,
  LanguageModelV4ToolCallPart,
  LanguageModelV4ToolResultPart,
} from '@ai-sdk/provider';

/** Cap on a stored assistant response — long generations dilute retrieval (§16). */
const MAX_RESPONSE_CHARS = 4096;

const RETRIEVE_TIMEOUT_MS = 2500;
const WRITE_TIMEOUT_MS = 10_000;
const PRIME_TIMEOUT_MS = 10_000;
/** The core's default flush barrier, and what a flush request allows beyond the barrier. */
const FLUSH_BARRIER_MS = 5000;
const FLUSH_MARGIN_MS = 10_000;

/** A core request that failed. `error` is the exception as thrown, unfiltered. */
export interface MemoryFailure {
  operation: 'retrieve' | 'store' | 'step';
  /** `http`: the core answered with an error status. `error`: anything else. */
  reason: 'timeout' | 'http' | 'error';
  status?: number;
  error?: unknown;
}

export interface ArangoMemoryOptions {
  /** URL of the Python core service (DESIGN.md §20). */
  coreUrl: string;
  tenantId: string;
  agentId: string;
  sessionId?: string;
  /** Enrichment mode (DESIGN.md §10). Defaults to the core's configured mode. */
  mode?: 'lite' | 'full';
  maxMemoryTokens?: number;
  /** Read across these agents in one fused pass (MA-2) — e.g. own + shared crew tiers. */
  readAgentIds?: string[];
  /**
   * Commit writes before the turn ends so a handoff reader sees them (MA-1): `generateText`
   * returns, and a stream finishes, only once the core has answered each write. A failed
   * write does not fail the turn; watch `onError`. Default false.
   */
  syncWrites?: boolean;
  /** Abort retrieval if the core is slow, so a turn never hangs on memory. Default 2500. */
  retrieveTimeoutMs?: number;
  /** Give up on a store or tool-step request after this long. Default 10000. */
  writeTimeoutMs?: number;
  /** Called when a write fails or times out. A timed-out write may still commit. */
  onError?: (failure: MemoryFailure) => void;
  /** Called when retrieval fails or times out and the turn runs without memory. */
  onDegraded?: (failure: MemoryFailure) => void;
  /**
   * Serverless hosts may stop a function once it has responded. Pass the platform's
   * `waitUntil` so background writes can finish.
   */
  waitUntil?: (pending: Promise<unknown>) => void;
  /** Record completed tool calls as procedural memory (DESIGN.md §11). Default true. */
  captureToolTraces?: boolean;
  /** Store the model's response as memory too, not just the user turn (MA-4). Default true. */
  captureResponses?: boolean;
  /** Bearer API key for the core (DESIGN.md §17). Omit when the core runs open (keyless). */
  apiKey?: string;
}

/** Core request headers; adds `Authorization: Bearer` only when a key is configured. */
function jsonHeaders(apiKey?: string): Record<string, string> {
  const headers: Record<string, string> = { 'content-type': 'application/json' };
  if (apiKey) headers.authorization = `Bearer ${apiKey}`;
  return headers;
}

type Ctx = { tenant_id: string; agent_id: string; session_id?: string };

type PostResult =
  | { ok: true; data: unknown }
  | { ok: false; failure: Omit<MemoryFailure, 'operation'> };

/** POST JSON to the core with a deadline. Never throws. */
async function post(
  url: string,
  headers: Record<string, string>,
  body: unknown,
  timeoutMs: number,
): Promise<PostResult> {
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!res.ok) return { ok: false, failure: { reason: 'http', status: res.status } };
    return { ok: true, data: await res.json() };
  } catch (error) {
    const timedOut = (error as { name?: string } | null)?.name === 'TimeoutError';
    return { ok: false, failure: { reason: timedOut ? 'timeout' : 'error', error } };
  }
}

/** Run a caller's callback; neither a throw nor a rejection may reach the turn. */
function notify(
  callback: ((failure: MemoryFailure) => unknown) | undefined,
  failure: MemoryFailure,
): void {
  try {
    void Promise.resolve(callback?.(failure)).catch(() => undefined);
  } catch {
    // the callback is the caller's; a fault in it is not the turn's
  }
}

interface CompletedTool {
  toolCallId: string;
  toolName: string;
  args: Record<string, unknown>;
  outcome: 'success' | 'failure';
}

/** Per-middleware state so procedural writes aren't duplicated across turns. */
interface CaptureState {
  seen: Set<string>;
  lastStepKey?: string;
}

/** Extract the most recent user text from a model prompt (the retrieval cue). */
function lastUserText(prompt: LanguageModelV4Prompt): string {
  for (let i = prompt.length - 1; i >= 0; i--) {
    const msg = prompt[i];
    if (msg.role !== 'user') continue;
    if (typeof msg.content === 'string') return msg.content;
    return msg.content
      .filter((p): p is { type: 'text'; text: string } => p.type === 'text')
      .map((p) => p.text)
      .join('\n');
  }
  return '';
}

/** Prepend a system message carrying retrieved memory context. */
function injectContext(
  params: LanguageModelV4CallOptions,
  context: string,
): LanguageModelV4CallOptions {
  if (!context) return params;
  const block = `[MEMORY CONTEXT]\n${context}\n[END MEMORY CONTEXT]`;
  return {
    ...params,
    prompt: [{ role: 'system', content: block }, ...params.prompt],
  };
}

function asArgs(input: unknown): Record<string, unknown> {
  return input !== null && typeof input === 'object' && !Array.isArray(input)
    ? (input as Record<string, unknown>)
    : { value: input };
}

/** An error, or a call the user refused to let run. */
function failed(type: LanguageModelV4ToolResultPart['output']['type']): boolean {
  return type.startsWith('error') || type === 'execution-denied';
}

/** Pair the current turn's tool calls with their results → completed steps. */
function collectCompletedTools(prompt: LanguageModelV4Prompt): CompletedTool[] {
  const calls = new Map<string, LanguageModelV4ToolCallPart>();
  const completed: CompletedTool[] = [];
  let lastUser = -1;
  prompt.forEach((msg, i) => {
    if (msg.role === 'user') lastUser = i;
  });
  for (const msg of prompt.slice(lastUser + 1)) {
    if (!Array.isArray(msg.content)) continue;
    for (const part of msg.content) {
      if (part.type === 'tool-call') {
        calls.set(part.toolCallId, part);
      } else if (part.type === 'tool-result') {
        const result = part as LanguageModelV4ToolResultPart;
        const call = calls.get(result.toolCallId);
        completed.push({
          toolCallId: result.toolCallId,
          toolName: result.toolName ?? call?.toolName ?? 'unknown',
          args: asArgs(call?.input),
          outcome: failed(result.output.type) ? 'failure' : 'success',
        });
      }
    }
  }
  return completed;
}

async function captureToolTraces(
  write: (body: Record<string, unknown>) => Promise<PostResult>,
  ctx: Ctx,
  prompt: LanguageModelV4Prompt,
  state: CaptureState,
  sync: boolean,
): Promise<void> {
  for (const tool of collectCompletedTools(prompt)) {
    if (state.seen.has(tool.toolCallId)) continue;
    state.seen.add(tool.toolCallId);
    const res = await write({
      tool_name: tool.toolName,
      arguments: tool.args,
      outcome: tool.outcome,
      ctx: { ...ctx, access_level: 'write' },
      prev_step_key: state.lastStepKey,
      sync,
    });
    // Stop at a failure, so an unresponsive core costs one timeout rather than one per
    // step. The steps not yet tried are sent with a later model call in the same turn.
    if (!res.ok) return;
    const data = res.data as { step_id?: string } | null;
    state.lastStepKey = data?.step_id ?? state.lastStepKey;
  }
}

/** Concatenate the assistant's text parts from a completed generation (MA-4). */
function assistantText(content: readonly unknown[]): string {
  return content
    .filter((p): p is { type: 'text'; text: string } =>
      typeof p === 'object' && p !== null && (p as { type?: string }).type === 'text')
    .map((p) => p.text)
    .join('');
}

export function arangoMemory(options: ArangoMemoryOptions): LanguageModelV4Middleware {
  const {
    coreUrl,
    tenantId,
    agentId,
    sessionId,
    mode,
    maxMemoryTokens,
    readAgentIds,
    syncWrites = false,
    retrieveTimeoutMs = RETRIEVE_TIMEOUT_MS,
    writeTimeoutMs = WRITE_TIMEOUT_MS,
    onError,
    onDegraded,
    waitUntil,
    captureToolTraces: capture = true,
    captureResponses = true,
    apiKey,
  } = options;
  const ctx: Ctx = { tenant_id: tenantId, agent_id: agentId, session_id: sessionId };
  const headers = jsonHeaders(apiKey);
  const state: CaptureState = { seen: new Set() };

  /** One write request; reports a failure. */
  const write = async (
    operation: 'store' | 'step',
    body: Record<string, unknown>,
  ): Promise<PostResult> => {
    const res = await post(`${coreUrl}/v1/${operation}`, headers, body, writeTimeoutMs);
    if (!res.ok) notify(onError, { operation, ...res.failure });
    return res;
  };

  // durability of a queued write lives in the core (DESIGN.md §15)
  const store = async (content: string): Promise<void> => {
    if (!content) return;
    await write('store', { content, ctx: { ...ctx, access_level: 'write' }, sync: syncWrites });
  };

  /** Start the writes that don't depend on the reply: the user turn and tool steps. */
  const startTurn = (prompt: LanguageModelV4Prompt) => {
    const user = store(lastUserText(prompt));
    const steps = capture
      ? captureToolTraces((body) => write('step', body), ctx, prompt, state, syncWrites).catch(
          (error: unknown) => notify(onError, { operation: 'step', reason: 'error', error }),
        )
      : Promise.resolve();
    return { user, all: Promise.all([user, steps]) };
  };

  /** Store the reply after the user turn, so the two are written in order. */
  const storeReply = async (user: Promise<void>, text: string): Promise<void> => {
    if (!captureResponses || !text) return;
    await user;
    await store(`[assistant] ${text.slice(0, MAX_RESPONSE_CHARS)}`);
  };

  const keepAlive = (pending: Promise<unknown>): void => {
    try {
      waitUntil?.(pending);
    } catch {
      // e.g. called outside a request scope; the write is still running
    }
  };

  /** Wait for writes (`syncWrites`), or leave them running in the background. */
  const settle = async (pending: Promise<unknown>): Promise<void> => {
    if (syncWrites) await pending;
    else keepAlive(pending);
  };

  return {
    specificationVersion: 'v4',

    // BEFORE the model call: retrieve + inject. Failures → unchanged params.
    transformParams: async ({ params }) => {
      const query = lastUserText(params.prompt);
      if (!query) return params;
      const res = await post(
        `${coreUrl}/v1/retrieve`,
        headers,
        {
          query,
          ctx: { ...ctx, access_level: 'read', read_agent_ids: readAgentIds },
          opts: { mode, max_memory_tokens: maxMemoryTokens },
        },
        retrieveTimeoutMs,
      );
      if (!res.ok) {
        notify(onDegraded, { operation: 'retrieve', ...res.failure });
        return params; // memory-less turn
      }
      const data = res.data as { context?: string } | null;
      return injectContext(params, data?.context ?? '');
    },

    // AFTER generateText: store user + assistant turns + capture tools.
    wrapGenerate: async ({ doGenerate, params }) => {
      const result = await doGenerate();
      const turn = startTurn(params.prompt);
      const reply = storeReply(turn.user, assistantText(result.content ?? []));
      await settle(Promise.all([turn.all, reply]));
      return result;
    },

    // AFTER streamText: start the user/tool writes at once; tap the stream to store the
    // assistant response when it ends. Text is never delayed; with `syncWrites` the
    // stream's end waits for the writes.
    wrapStream: async ({ doStream, params }) => {
      const out = await doStream();
      const turn = startTurn(params.prompt);
      keepAlive(turn.all); // covers a stream that is never read to its end
      if (!captureResponses && !syncWrites) return out;
      let assistant = '';
      const tap = new TransformStream<LanguageModelV4StreamPart, LanguageModelV4StreamPart>({
        transform(part, controller) {
          if (part.type === 'text-delta') assistant += part.delta;
          controller.enqueue(part);
        },
        flush: () => settle(Promise.all([turn.all, storeReply(turn.user, assistant)])),
      });
      return { ...out, stream: out.stream.pipeThrough(tap) };
    },
  };
}

// ── Standalone handoff helpers (not middleware) ────────────────────────────

/** Shared connection options for the client helpers. */
export interface CoreConnection {
  coreUrl: string;
  apiKey?: string;
}

export interface PrimeOptions extends CoreConnection {
  task: string;
  tenantId: string;
  agentId: string;
  /** Read across these agents (MA-2) — e.g. own + shared crew tiers. */
  readAgentIds?: string[];
  mode?: 'lite' | 'full';
  k?: number;
  maxMemoryTokens?: number;
  include?: { episodic?: boolean; semantic?: boolean; procedural?: boolean };
  /** Give up and return an empty briefing after this long. Default 10000. */
  timeoutMs?: number;
}

export interface PrimeResult {
  context: string;
  hits: Array<{ text: string; score: number; source: string; agent_id: string }>;
  entities: Array<Record<string, unknown>>;
  steps: Array<Record<string, unknown>>;
  tokens_injected: number;
}

/**
 * Assemble a task briefing for a handoff (MA-3): retrieved history + key entities +
 * prior tool runs, spanning `readAgentIds`. On any fault returns an empty briefing.
 */
export async function prime(opts: PrimeOptions): Promise<PrimeResult> {
  const empty: PrimeResult = { context: '', hits: [], entities: [], steps: [], tokens_injected: 0 };
  const res = await post(
    `${opts.coreUrl}/v1/prime`,
    jsonHeaders(opts.apiKey),
    {
      task: opts.task,
      ctx: { tenant_id: opts.tenantId, agent_id: opts.agentId, read_agent_ids: opts.readAgentIds },
      opts: {
        mode: opts.mode,
        k: opts.k,
        max_memory_tokens: opts.maxMemoryTokens,
        include: opts.include,
      },
    },
    opts.timeoutMs ?? PRIME_TIMEOUT_MS,
  );
  return res.ok ? (res.data as PrimeResult) : empty;
}

export interface FlushOptions extends CoreConnection {
  tenantId: string;
  agentId: string;
  /** How long the core waits for the queue to drain (default 5000). The request itself
   *  gives up 10 s after that. */
  timeoutMs?: number;
}

export interface FlushResult {
  status: 'flushed' | 'timeout';
  pending?: number;
}

/**
 * Block until this tenant's queued writes have committed and the search view reflects
 * them (MA-1) — the barrier an orchestrator calls between agent stages. On a transport
 * fault returns `{ status: 'timeout' }` so callers branch uniformly.
 */
export async function flush(opts: FlushOptions): Promise<FlushResult> {
  const res = await post(
    `${opts.coreUrl}/v1/flush`,
    jsonHeaders(opts.apiKey),
    {
      ctx: { tenant_id: opts.tenantId, agent_id: opts.agentId },
      timeout_ms: opts.timeoutMs,
    },
    (opts.timeoutMs ?? FLUSH_BARRIER_MS) + FLUSH_MARGIN_MS,
  );
  return res.ok ? (res.data as FlushResult) : { status: 'timeout' };
}

export default arangoMemory;
