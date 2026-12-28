/**
 * @arango-memory/client — typed calls to the memory core's HTTP API.
 *
 * Holds no memory logic and no fallback: a failed call throws `ArangoMemoryError`, and the
 * caller decides what a turn does without memory. Server-side only — it carries the API key.
 */

import type { components, operations } from './schema.js';

type Schemas = components['schemas'];
type Query<Op extends keyof operations> = NonNullable<operations[Op]['parameters']['query']>;

export type AccessContext = Schemas['AccessContext'];
export type StoreRequest = Schemas['StoreRequest'];
export type StoreResponse = Schemas['StoreResponse'];
export type StoreManyItem = Schemas['StoreManyItem'];
export type StoreManyRequest = Schemas['StoreManyRequest'];
export type StoreManyResponse = Schemas['StoreManyResponse'];
export type FlushRequest = Schemas['FlushRequest'];
export type FlushResponse = Schemas['FlushResponse'];
export type RetrieveRequest = Schemas['RetrieveRequest'];
export type RetrieveResponse = Schemas['RetrieveResponse'];
export type RetrieveOptions = Schemas['RetrieveOptions'];
export type MemoryRecord = Schemas['MemoryRecord'];
export type MemoriesResponse = Schemas['MemoriesResponse'];
export type PrimeRequest = Schemas['PrimeRequest'];
export type PrimeResponse = Schemas['PrimeResponse'];
export type StepRequest = Schemas['StepRequest'];
export type StepResponse = Schemas['StepResponse'];
export type StepsResponse = Schemas['StepsResponse'];
export type ForgetRequest = Schemas['ForgetRequest'];
export type ForgetResponse = Schemas['ForgetResponse'];
export type StatsResponse = Schemas['StatsResponse'];
export type EntityResponse = Schemas['EntityResponse'];
export type EntitiesResponse = Schemas['EntitiesResponse'];
export type MergesResponse = Schemas['MergesResponse'];
export type SeedRequest = Schemas['SeedRequest'];
export type SeedResponse = Schemas['SeedResponse'];
export type SupersedeRequest = Schemas['SupersedeRequest'];
export type SupersedeResponse = Schemas['SupersedeResponse'];
export type GraphResponse = Schemas['GraphResponse'];
export type DreamRequest = Schemas['DreamRequest'];
export type DreamResponse = Schemas['DreamResponse'];
export type DecayRequest = Schemas['DecayRequest'];
export type DecayResponse = Schemas['DecayResponse'];
export type SalienceResponse = Schemas['SalienceResponse'];
export type CommunityResponse = Schemas['CommunityResponse'];
export type OntologyScanResponse = Schemas['OntologyScanResponse'];
export type OntologyDecisionRequest = Schemas['OntologyDecisionRequest'];

export interface HealthResponse {
  status: string;
  [key: string]: unknown;
}

export interface ReadyResponse {
  status: 'ready' | 'unavailable';
  arango: boolean;
}

/** A request body whose `ctx.access_level` the client fills in with `write`. */
type Writing<T extends { ctx: AccessContext }> = Omit<T, 'ctx'> & {
  ctx: Omit<AccessContext, 'access_level'> & { access_level?: AccessContext['access_level'] };
};

export interface MemoryClientOptions {
  /** URL of the core service, e.g. `http://127.0.0.1:8080`. */
  baseUrl: string;
  /** Bearer API key. Omit when the core runs open. */
  apiKey?: string;
  /** Per-request deadline. Default 10000. */
  timeoutMs?: number;
  /** Replaces the global `fetch`, e.g. to set a framework's cache options. */
  fetch?: typeof fetch;
}

export interface CallOptions {
  /** Overrides the client's deadline for this call. */
  timeoutMs?: number;
  /** Cancels the call; the deadline still applies. */
  signal?: AbortSignal;
}

export class ArangoMemoryError extends Error {
  override readonly name = 'ArangoMemoryError';
  constructor(
    /**
     * `http`: the core answered with an error status. `timeout`: the deadline passed (a write
     * may still commit). `aborted`: the caller's signal. `network`: anything else.
     */
    readonly reason: 'http' | 'timeout' | 'aborted' | 'network',
    readonly path: string,
    readonly status?: number,
    /** The core's `detail` field, when it sent one. */
    readonly detail?: unknown,
    options?: { cause?: unknown },
  ) {
    super(`memory core ${path}: ${status ?? reason}`, options);
  }
}

const DEFAULT_TIMEOUT_MS = 10_000;
/** The core's default flush barrier, and what a flush request allows beyond the barrier. */
const FLUSH_BARRIER_MS = 5000;
const FLUSH_MARGIN_MS = 10_000;

type Params = Record<
  string,
  string | number | boolean | readonly string[] | null | undefined
>;

export class MemoryClient {
  readonly #baseUrl: string;
  readonly #apiKey?: string;
  readonly #timeoutMs: number;
  readonly #fetch: typeof fetch;

  constructor(options: MemoryClientOptions) {
    this.#baseUrl = options.baseUrl.replace(/\/+$/, '');
    this.#apiKey = options.apiKey;
    this.#timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    // Bound late, so a `fetch` patched after construction is still used.
    this.#fetch = options.fetch ?? ((input, init) => fetch(input, init));
  }

  // ── system ──
  health(call?: CallOptions): Promise<HealthResponse> {
    return this.#get('/health', {}, call);
  }

  /** Resolves for a not-ready core too (HTTP 503), with `status: 'unavailable'`. */
  ready(call?: CallOptions): Promise<ReadyResponse> {
    return this.#send('/ready', { method: 'GET' }, call, [503]);
  }

  // ── ingestion ──
  store(body: Writing<StoreRequest>, call?: CallOptions): Promise<StoreResponse> {
    return this.#write('/v1/store', body, call);
  }

  storeMany(body: Writing<StoreManyRequest>, call?: CallOptions): Promise<StoreManyResponse> {
    return this.#write('/v1/store_many', body, call);
  }

  flush(body: FlushRequest, call?: CallOptions): Promise<FlushResponse> {
    const timeoutMs = (body.timeout_ms ?? FLUSH_BARRIER_MS) + FLUSH_MARGIN_MS;
    return this.#post('/v1/flush', body, { timeoutMs, ...call });
  }

  recordStep(body: Writing<StepRequest>, call?: CallOptions): Promise<StepResponse> {
    return this.#write('/v1/step', body, call);
  }

  /** Erases memory. `access_level` is never filled in: pass `'write'` yourself. */
  forget(body: ForgetRequest, call?: CallOptions): Promise<ForgetResponse> {
    return this.#post('/v1/forget', body, call);
  }

  // ── retrieval ──
  retrieve(body: RetrieveRequest, call?: CallOptions): Promise<RetrieveResponse> {
    return this.#post('/v1/retrieve', body, call);
  }

  memories(
    query: Query<'memories_endpoint_v1_memories_get'>,
    call?: CallOptions,
  ): Promise<MemoriesResponse> {
    return this.#get('/v1/memories', query, call);
  }

  prime(body: PrimeRequest, call?: CallOptions): Promise<PrimeResponse> {
    return this.#post('/v1/prime', body, call);
  }

  steps(
    query: Query<'steps_endpoint_v1_steps_get'>,
    call?: CallOptions,
  ): Promise<StepsResponse> {
    return this.#get('/v1/steps', query, call);
  }

  stats(tenantId: string, call?: CallOptions): Promise<StatsResponse> {
    return this.#get('/v1/stats', { tenant_id: tenantId }, call);
  }

  // ── entities and graph ──
  entity(
    query: Query<'entity_endpoint_v1_entity_get'>,
    call?: CallOptions,
  ): Promise<EntityResponse> {
    return this.#get('/v1/entity', query, call);
  }

  entities(
    query: Query<'entities_endpoint_v1_entities_get'>,
    call?: CallOptions,
  ): Promise<EntitiesResponse> {
    return this.#get('/v1/entities', query, call);
  }

  entityMerges(
    query: Query<'merges_endpoint_v1_entities_merges_get'>,
    call?: CallOptions,
  ): Promise<MergesResponse> {
    return this.#get('/v1/entities/merges', query, call);
  }

  graph(tenantId: string, call?: CallOptions): Promise<GraphResponse> {
    return this.#get('/v1/graph', { tenant_id: tenantId }, call);
  }

  seed(body: Writing<SeedRequest>, call?: CallOptions): Promise<SeedResponse> {
    return this.#write('/v1/seed', body, call);
  }

  supersede(body: Writing<SupersedeRequest>, call?: CallOptions): Promise<SupersedeResponse> {
    return this.#write('/v1/supersede', body, call);
  }

  // ── lifecycle ──
  dream(body: Writing<DreamRequest>, call?: CallOptions): Promise<DreamResponse> {
    return this.#write('/v1/dream', body, call);
  }

  decay(body: Writing<DecayRequest>, call?: CallOptions): Promise<DecayResponse> {
    return this.#write('/v1/decay', body, call);
  }

  salience(
    body: Writing<Schemas['SalienceRequest']>,
    call?: CallOptions,
  ): Promise<SalienceResponse> {
    return this.#write('/v1/salience', body, call);
  }

  community(
    body: Writing<Schemas['CommunityRequest']>,
    call?: CallOptions,
  ): Promise<CommunityResponse> {
    return this.#write('/v1/community', body, call);
  }

  // ── ontology (404 unless the core has it enabled) ──
  ontologyScan(
    body: Writing<Schemas['OntologyScanRequest']>,
    call?: CallOptions,
  ): Promise<OntologyScanResponse> {
    return this.#write('/v1/ontology/scan', body, call);
  }

  ontologyProposals(
    query: Query<'ontology_proposals_endpoint_v1_ontology_proposals_get'>,
    call?: CallOptions,
  ): Promise<Array<Record<string, unknown>>> {
    return this.#get('/v1/ontology/proposals', query, call);
  }

  ontologyApprove(
    body: Writing<OntologyDecisionRequest>,
    call?: CallOptions,
  ): Promise<Record<string, unknown>> {
    return this.#write('/v1/ontology/approve', body, call);
  }

  ontologyReject(
    body: Writing<OntologyDecisionRequest>,
    call?: CallOptions,
  ): Promise<Record<string, unknown>> {
    return this.#write('/v1/ontology/reject', body, call);
  }

  // ── transport ──
  #get<T>(path: string, params: Params, call?: CallOptions): Promise<T> {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null) continue;
      if (Array.isArray(value)) {
        for (const item of value) query.append(key, String(item));
      } else {
        query.set(key, String(value));
      }
    }
    const suffix = query.size ? `?${query}` : '';
    return this.#send(path, { method: 'GET' }, call, [], suffix);
  }

  #post<T>(path: string, body: unknown, call?: CallOptions): Promise<T> {
    return this.#send(path, { method: 'POST', body: JSON.stringify(body) }, call);
  }

  #write<T>(path: string, body: Writing<{ ctx: AccessContext }>, call?: CallOptions): Promise<T> {
    const ctx = { ...body.ctx, access_level: body.ctx.access_level ?? 'write' };
    return this.#post(path, { ...body, ctx }, call);
  }

  async #send<T>(
    path: string,
    init: RequestInit,
    call: CallOptions = {},
    alsoOk: number[] = [],
    suffix = '',
  ): Promise<T> {
    const deadline = AbortSignal.timeout(call.timeoutMs ?? this.#timeoutMs);
    const headers: Record<string, string> = {};
    if (init.body !== undefined) headers['content-type'] = 'application/json';
    if (this.#apiKey) headers.authorization = `Bearer ${this.#apiKey}`;

    let status: number | undefined;
    try {
      const res = await this.#fetch(`${this.#baseUrl}${path}${suffix}`, {
        ...init,
        headers,
        signal: call.signal ? AbortSignal.any([call.signal, deadline]) : deadline,
      });
      status = res.status;
      if (!res.ok && !alsoOk.includes(res.status)) {
        const error = (await res.json().catch(() => undefined)) as { detail?: unknown } | undefined;
        throw new ArangoMemoryError('http', path, res.status, error?.detail);
      }
      return (await res.json()) as T;
    } catch (cause) {
      if (cause instanceof ArangoMemoryError) throw cause;
      const reason = call.signal?.aborted ? 'aborted' : deadline.aborted ? 'timeout' : 'network';
      throw new ArangoMemoryError(reason, path, status, undefined, { cause });
    }
  }
}
