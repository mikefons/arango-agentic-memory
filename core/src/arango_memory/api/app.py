"""FastAPI app exposing the core memory API (DESIGN.md §19).

Step 0 walking skeleton: minimal `/v1/store` (episode + memory) and
`/v1/retrieve` (BM25 + token-budgeted assembly), wired over the ArangoDB
client lifecycle. Enrichment, lifecycle, and security land in later steps.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import Enum
from typing import Annotated, Any, Literal, cast

import anyio
from arango.database import StandardDatabase
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from .. import __version__
from ..client import ArangoMemoryClient
from ..config import scope_allows, settings
from ..embedding import Embedder, get_embedder
from ..entity_api import get_entity, list_entities, seed
from ..generation import Generator, get_generator
from ..graph_api import tenant_graph
from ..ingest.extract import Extractor, get_extractor, serialize_if_cpu_bound
from ..ingest.procedural import get_steps
from ..ingest.queue import ArangoQueue, InProcessQueue, StepIntent, WriteIntent, WriteQueue
from ..ingest.store import StoreItem, store_many
from ..ingest.worker import WriteWorker, commit_intent
from ..lifecycle.community import compute_communities
from ..lifecycle.conflict import CrossTenantSupersede, supersede
from ..lifecycle.decay import decay_sweep, reset_access
from ..lifecycle.dream import run_dream_state
from ..lifecycle.ontology import (
    approve_proposal,
    list_proposals,
    propose_relationship_types,
    reject_proposal,
)
from ..lifecycle.salience import compute_centrality
from ..lifecycle.short_forms import merge_report
from ..memory_api import list_memories
from ..models import is_iso_time
from ..retrieve.enrich import QueryCache
from ..retrieve.prime import Include, prime
from ..retrieve.search import AccessSink, force_view_sync, memory_time_key, retrieve
from ..schema.collections import (
    DEAD_LETTER_COLLECTION,
    WRITE_QUEUE_COLLECTION,
    ensure_schema,
    vector_index_state,
)
from ..security.auth import agent_allowed, require_principal
from ..security.forget import forget, purge
from ..security.redact import redact_regex
from ..stats import stats
from ..telemetry import StageTimer, latency, metrics
from ..telemetry.logging import RequestLogMiddleware, configure_logging, logger, tenant_var
from .limits import RequestSizeLimitMiddleware, rate_limit

# How long `/v1/forget` waits for writes a worker is already committing.
_FORGET_WAIT_SECONDS = 30.0


@asynccontextmanager
async def _leased(app: FastAPI) -> AsyncIterator[StandardDatabase]:
    """A pooled database handle. The wait for one happens on the event loop, so queued
    requests hold no thread (which also rules out threads and handles deadlocking)."""
    async with app.state.db_slots:
        with app.state.db_pool.lease() as db:
            yield db


async def get_db(request: Request) -> AsyncIterator[StandardDatabase]:
    """This request's own database handle."""
    async with _leased(request.app) as db:
        yield db


async def one_at_a_time(request: Request) -> AsyncIterator[None]:
    """Run maintenance and bulk-mutation routes one at a time per process: each rewrites
    much of a tenant's graph and isn't written to race another. Declare before `get_db`,
    so a waiting request holds no handle."""
    async with request.app.state.maintenance_lock:
        yield


def _record_access(db: StandardDatabase, keys: list[str]) -> None:
    """The spaced-repetition write, run after the response (a lost one only costs decay)."""
    timer = StageTimer("retrieve")
    try:
        with timer.stage("access"):
            reset_access(db, keys)
    except Exception as exc:  # noqa: BLE001 — §15: nothing is left to fail, so just report it
        metrics.emit("degraded", op="access", reason=type(exc).__name__)
        logger.warning("access write failed",
                       extra={"reason": type(exc).__name__, "detail": str(exc)})
    timer.record()


def _after_response(background: BackgroundTasks, db: StandardDatabase) -> AccessSink:
    """Write access once the response is sent, on the request's own handle: FastAPI keeps
    `get_db`'s lease until background tasks finish, so the request takes no second one."""
    return lambda keys: background.add_task(_record_access, db, keys)


def get_embedder_dep(request: Request) -> Embedder:
    """Resolve the shared embedder from app state."""
    return request.app.state.embedder  # type: ignore[no-any-return]


def get_generator_dep(request: Request) -> Generator:
    """Resolve the shared generator (full-mode enrichment) from app state."""
    return request.app.state.generator  # type: ignore[no-any-return]


def get_extractor_dep(request: Request) -> Extractor:
    """Resolve the shared extractor from app state (sync store commit path, MA-1)."""
    return request.app.state.extractor  # type: ignore[no-any-return]


def get_cache_dep(request: Request) -> QueryCache:
    """Resolve the shared query cache from app state."""
    return request.app.state.cache  # type: ignore[no-any-return]


def get_queue_dep(request: Request) -> WriteQueue:
    """Resolve the shared write queue from app state."""
    return request.app.state.queue  # type: ignore[no-any-return]


# ── Shared models ─────────────────────────────────────────
class AccessContext(BaseModel):
    tenant_id: str
    agent_id: str
    session_id: str | None = None
    access_level: Literal["read", "write"] = "read"
    # Read across multiple agents in one fused pass (MA-2) — e.g. own + shared crew
    # tiers. None → just agent_id. Reads only; writes always use agent_id. Every id is
    # still tenant-scoped by the AQL (a cross-tenant id simply returns nothing).
    read_agent_ids: list[str] | None = None


def _is_insight_tier(agent_id: str) -> bool:
    """The consolidated-insight tier (§14) — Dream-State-only; guarded by MA-7."""
    return agent_id.endswith("::insight")


def _authorize(
    request: Request,
    *,
    tenant_id: str,
    access_level: str = "read",
    write: bool = False,
    agent_id: str | None = None,
    read_agent_ids: list[str] | None = None,
    tenant_wide: bool = False,
) -> list[str] | None:
    """ABAC + authn (§17, MA-7). Returns the (possibly filtered) `read_agent_ids`.

    Enforced mode (an API key / JWT authenticated the caller): identity comes from the
    **credential** — the body's `tenant_id` must match, a write needs a write-scoped
    credential, and if the credential binds specific agents (MA-7) then writes must
    target an allowed `agent_id` (else 403) while cross-agent reads are silently filtered
    to the allowed set (§15 — degrade, never break). Writes to an `*::insight` tier
    additionally require `consolidate` scope, as does a `tenant_wide` call (one that
    reads or changes every agent's data) from an agent-bound credential. A filtered read
    list can come back empty: that must read nothing, never fall back to another id.
    Open mode (no credential): the body-asserted `access_level` governs writes, exactly as
    before — agent binding does not apply.
    """
    tenant_var.set(tenant_id)  # correlation: tag this request's logs with the tenant
    request.state.tenant = tenant_id  # …and the access line (see RequestLogMiddleware)
    principal = getattr(request.state, "principal", None)
    if principal is None:  # open mode — body-asserted ABAC (unchanged)
        if write and access_level != "write":
            raise HTTPException(status_code=403, detail="write access required")
        return read_agent_ids
    if tenant_id != principal.tenant_id:
        raise HTTPException(status_code=403, detail="tenant mismatch")
    if write and not scope_allows(principal.scope, "write"):
        raise HTTPException(status_code=403, detail="write access required")
    if (
        tenant_wide
        and principal.agent_ids is not None
        and not scope_allows(principal.scope, "consolidate")
    ):
        raise HTTPException(
            status_code=403,
            detail="an agent-bound credential needs consolidate scope for tenant-wide data",
        )
    if write and agent_id is not None:
        if _is_insight_tier(agent_id) and not scope_allows(principal.scope, "consolidate"):
            raise HTTPException(
                status_code=403, detail="consolidate scope required to write the ::insight tier"
            )
        if not agent_allowed(principal.agent_ids, agent_id):
            raise HTTPException(status_code=403, detail="agent not permitted for this credential")
    # Reads: drop agent ids outside the allow-list rather than failing the request.
    if read_agent_ids is not None and principal.agent_ids is not None:
        return [a for a in read_agent_ids if agent_allowed(principal.agent_ids, a)]
    return read_agent_ids


def _may_read_tenant(request: Request) -> bool:
    """Whether the credential may read data of every agent (the `tenant_wide` rule)."""
    principal = getattr(request.state, "principal", None)
    return (
        principal is None
        or principal.agent_ids is None
        or scope_allows(principal.scope, "consolidate")
    )


class RetrieveOptions(BaseModel):
    mode: Literal["lite", "full", "multihop"] = settings.memory_mode
    max_memory_tokens: int = settings.max_memory_tokens
    n_probe: int = settings.n_probe
    k: int = settings.k
    rerank: bool = settings.rerank_enabled  # cross-encoder rerank of the fused pool (RQ-2b)
    candidate_pool: int = settings.candidate_pool  # per-arm pool before fusion (RT-1)
    # append Dream State entity summaries to the context
    entity_summaries: bool = settings.retrieve_entity_summaries
    # GX-2: rank a stale statement's current successor above it (FACT_SUPERSESSION)
    supersession: bool = settings.fact_supersession
    # GX-2: point-in-time view — only memories that existed by this ISO date/date-time
    as_of: str | None = None
    # DATE_WINDOW: count spans like "four weeks ago" back from this ISO time (now if omitted)
    query_time: str | None = None
    # also inject the turns within this many positions of each hit, in its session
    neighbor_turns: int = Field(default=settings.retrieve_neighbor_turns, ge=0, le=5)

    @field_validator("as_of", "query_time")
    @classmethod
    def _is_iso_time(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is not None and memory_time_key(v, None) is None:
            raise ValueError(f"{info.field_name} must be an ISO date or date-time")
        return v


# ── /v1/store ─────────────────────────────────────────────
class StoreRequest(BaseModel):
    content: str
    ctx: AccessContext
    turn_index: int = 0
    source_reliability: float = 1.0
    memory_type: Literal["episodic", "working"] = "episodic"
    # When the content happened, if not now (ISO 8601). Shown with the memory in retrieved
    # context. Not part of the idempotency key: repeating a turn keeps the first value.
    event_time: str | None = None
    # Read-your-writes (MA-1): commit inline + force search-view visibility before
    # responding (status "committed"), instead of the default async queue ("queued").
    # For handoff boundaries — it forces a view commit, so don't set it every turn.
    sync: bool = False
    # Pin a note the agent wants kept: skips entity extraction, and the memory never decays
    # or gets swept. Pinning text that is already stored marks that memory pinned.
    pin: bool = False

    @field_validator("event_time")
    @classmethod
    def _event_time_is_iso(cls, v: str | None) -> str | None:
        if v is None or is_iso_time(v):
            return v
        raise ValueError("event_time must be an ISO 8601 date or date-time")

    @model_validator(mode="after")
    def _pin_is_episodic(self) -> StoreRequest:
        if self.pin and self.memory_type == "working":
            raise ValueError("working memory can't be pinned")
        return self


class StoreResponse(BaseModel):
    status: Literal["queued", "committed"] = "queued"
    episode_id: str | None = None
    memory_ids: list[str] = Field(default_factory=list)


# ── /v1/store_many ────────────────────────────────────────
_STORE_MANY_MAX_ITEMS = 256


class StoreManyItem(BaseModel):
    """One item in a `/v1/store_many` batch; mirrors `StoreRequest` per-turn fields."""

    content: str
    turn_index: int = 0
    source_reliability: float = 1.0
    memory_type: Literal["episodic", "working"] = "episodic"
    event_time: str | None = None
    pin: bool = False

    @field_validator("event_time")
    @classmethod
    def _event_time_is_iso(cls, v: str | None) -> str | None:
        if v is None or is_iso_time(v):
            return v
        raise ValueError("event_time must be an ISO 8601 date or date-time")

    @model_validator(mode="after")
    def _pin_is_episodic(self) -> StoreManyItem:
        if self.pin and self.memory_type == "working":
            raise ValueError("working memory can't be pinned")
        return self


class StoreManyRequest(BaseModel):
    items: list[StoreManyItem] = Field(..., min_length=1, max_length=_STORE_MANY_MAX_ITEMS)
    ctx: AccessContext
    sync: bool = False


class StoreManyResponse(BaseModel):
    status: Literal["queued", "committed"] = "queued"
    count: int
    episode_ids: list[str] = Field(default_factory=list)
    memory_ids: list[str] = Field(default_factory=list)


# ── /v1/flush (read-your-writes barrier, MA-1) ────────────
class FlushRequest(BaseModel):
    ctx: AccessContext
    timeout_ms: int = 5000


class FlushResponse(BaseModel):
    # "flushed": the queue drained for this tenant and the view is synced. "timeout":
    # `pending` intents remained at the deadline. Both are HTTP 200 — a timeout is a
    # caller-branchable state, not a server error. ("Drained" counts a dead-lettered
    # write as done; flush means the queue emptied, not that every write succeeded.)
    status: Literal["flushed", "timeout"]
    pending: int = 0


# ── /v1/retrieve ──────────────────────────────────────────
class RetrieveRequest(BaseModel):
    query: str
    ctx: AccessContext
    opts: RetrieveOptions = Field(default_factory=RetrieveOptions)


class MemoryHit(BaseModel):
    text: str
    score: float
    source: str
    agent_id: str = ""  # provenance: which agent wrote it (MA-2)


class RetrieveResponse(BaseModel):
    context: str = ""
    hits: list[MemoryHit] = Field(default_factory=list)
    tokens_injected: int = 0


# ── /v1/memories (direct tenant/agent memory listing) ─────
class MemoryRecord(BaseModel):
    id: str
    text: str
    agent_id: str
    type: str = "episodic"
    kind: str | None = None
    event_time: str | None = None
    created_at: str | None = None
    pinned: bool = False


class MemoriesResponse(BaseModel):
    memories: list[MemoryRecord] = Field(default_factory=list)


# ── /v1/prime (task briefing, MA-3) ───────────────────────
class PrimeInclude(BaseModel):
    episodic: bool = True    # retrieved history section
    semantic: bool = True    # key-entities section
    procedural: bool = True  # prior-tool-runs section


class PrimeOptions(BaseModel):
    mode: Literal["lite", "full", "multihop"] = "lite"
    k: int = settings.k
    max_memory_tokens: int = 1500
    include: PrimeInclude = Field(default_factory=PrimeInclude)


class PrimeRequest(BaseModel):
    task: str
    ctx: AccessContext
    opts: PrimeOptions = Field(default_factory=PrimeOptions)


class PrimeResponse(BaseModel):
    context: str = ""
    hits: list[MemoryHit] = Field(default_factory=list)
    entities: list[dict[str, Any]] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    tokens_injected: int = 0


# ── /v1/step (procedural memory) ──────────────────────────
class StepRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    outcome: Literal["success", "failure"]
    ctx: AccessContext
    pattern_summary: str = ""
    source_memory_key: str | None = None
    prev_step_key: str | None = None
    sync: bool = False  # commit inline before responding (MA-1); see StoreRequest.sync


class StepResponse(BaseModel):
    status: Literal["queued", "committed"] = "queued"
    step_id: str


class StepsResponse(BaseModel):
    steps: list[dict[str, Any]] = Field(default_factory=list)


# ── /v1/forget (right to be forgotten) ────────────────────
class ForgetRequest(BaseModel):
    tenant_id: str
    agent_id: str | None = None  # None → whole tenant
    access_level: Literal["read", "write"] = "read"
    # Soft-delete (set `invalid_at`, keep docs for audit) by default. `hard=True` physically
    # purges the subject — removing the idempotency keys too, so re-storing identical content
    # afterwards actually lands (a soft-delete leaves the keys, and the re-store is ignored).
    hard: bool = False


class ForgetResponse(BaseModel):
    status: Literal["forgotten", "purged"] = "forgotten"
    counts: dict[str, int] = Field(default_factory=dict)
    # Writes still committing when the wait ran out; call again to erase what they land.
    in_flight: int = 0


# ── /v1/stats (graph health) ──────────────────────────────
class StatsResponse(BaseModel):
    counts: dict[str, int] = Field(default_factory=dict)


# ── /v1/entity, /v1/entities, /v1/seed (semantic memory) ──
class EntityResponse(BaseModel):
    entity: dict[str, Any]
    related: list[dict[str, Any]] = Field(default_factory=list)


class EntitiesResponse(BaseModel):
    entities: list[dict[str, Any]] = Field(default_factory=list)


class EntityMerge(BaseModel):
    id: str
    name: str
    into_id: str
    into_name: str
    into_retired_at: str | None = None  # set if the longer entity has since been retired
    merged_at: str
    samples: list[str]  # memories that used the short name; may be none to find
    into_samples: list[str]  # memories that use the longer one


class MergesResponse(BaseModel):
    merges: list[EntityMerge] = Field(default_factory=list)


class SeedRequest(BaseModel):
    profile: dict[str, Any]
    ctx: AccessContext


class SeedResponse(BaseModel):
    status: Literal["seeded"] = "seeded"
    entity_ids: list[str] = Field(default_factory=list)


# ── /v1/supersede (bi-temporal conflict resolution, §12) ──
class SupersedeRequest(BaseModel):
    new_key: str
    old_key: str
    ctx: AccessContext


class SupersedeResponse(BaseModel):
    status: Literal["superseded"] = "superseded"


# ── /v1/graph (full semantic graph for visualization) ─────
class GraphResponse(BaseModel):
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


# ── /v1/dream (Dream State consolidation, §13) ────────────
class DreamRequest(BaseModel):
    ctx: AccessContext


class DreamResponse(BaseModel):
    reviewed: int = 0
    superseded: int = 0
    consolidated: int = 0
    cleared: int = 0
    breaker_tripped: bool = False
    memories_superseded: int = 0  # GX-2 links made (FACT_SUPERSESSION)
    merged: int = 0  # short entity names merged into longer ones (MERGE_SHORT_FORMS)


# ── /v1/decay (episodic decay sweep, §11) ─────────────────
class DecayRequest(BaseModel):
    ctx: AccessContext
    dry_run: bool = False  # count what a sweep would retire, change nothing


class DecayResponse(BaseModel):
    decayed: int = 0  # memories retired, or that would be on a dry run
    dry_run: bool = False


# ── /v1/salience (graph centrality, §9/§13) ───────────────
class SalienceRequest(BaseModel):
    ctx: AccessContext


class SalienceResponse(BaseModel):
    entities: int = 0


# ── /v1/community (graph community detection, §9/§13) ──────
class CommunityRequest(BaseModel):
    ctx: AccessContext


class CommunityResponse(BaseModel):
    entities: int = 0
    communities: int = 0


# ── /v1/ontology (ontology evolution, §13 — flag-gated v2) ─
class OntologyScanRequest(BaseModel):
    ctx: AccessContext


class OntologyScanResponse(BaseModel):
    clusters: int = 0
    proposed: int = 0


class OntologyDecisionRequest(BaseModel):
    ctx: AccessContext
    key: str


def _require_ontology() -> None:
    if not settings.ontology_evolution:
        raise HTTPException(status_code=404, detail="ontology evolution is disabled")


# ── Route handlers ────────────────────────────────────────
# A handler that touches the database, embedder, generator or extractor is a plain `def`,
# so FastAPI runs it in its threadpool and one slow call doesn't stall every other request.
# The few `async` ones push their blocking calls to a thread themselves.
_PROBE_WAIT_SECONDS = 1.5  # under the image HEALTHCHECK's 2 s


class DatabaseProbe:
    """How the database is, for /health and /ready.

    One question at a time, on a connection of its own. Callers share it and wait at most
    `_PROBE_WAIT_SECONDS`: a database that stops answering is reported as unreachable
    instead of holding the probes up behind it."""

    def __init__(self, client: ArangoMemoryClient) -> None:
        self.client = client
        self._asking: asyncio.Task[tuple[bool, str, int | None]] | None = None
        self._limiter = anyio.CapacityLimiter(1)  # the probe's own thread slot and handle

    async def check(self) -> tuple[bool, str, int | None]:
        """(reachable, vector index state, dead-lettered writes or None if unknown)."""
        if self._asking is None or self._asking.done():
            self._asking = asyncio.create_task(
                anyio.to_thread.run_sync(self._ask, limiter=self._limiter))
        asking = self._asking
        done, _ = await asyncio.wait({asking}, timeout=_PROBE_WAIT_SECONDS)
        return asking.result() if done else (False, "unknown", None)

    def _ask(self) -> tuple[bool, str, int | None]:
        if not self.client.ping():
            return False, "unknown", None
        # Vector arm state (MA-8): 'trained'/'deferred' when the DB is reachable.
        try:
            vector = vector_index_state(self.client.db)
        except Exception:  # noqa: BLE001 — health must never raise
            vector = "unknown"
        try:
            failed = cast(int, self.client.db.collection(DEAD_LETTER_COLLECTION).count())
        except Exception:  # noqa: BLE001 — health must never raise
            failed = None
        return True, vector, failed


async def health(request: Request) -> dict[str, object]:
    # **Liveness** — is the process up? Always 200 when serving; *not* gated on the DB
    # (so a DB blip can't trigger a liveness-probe restart loop — that's /ready's job).
    # `arango` is informational; `latency` is process-global p50/p95/p99 (§18/§23),
    # surfaced here (not /v1/stats, which is per-tenant). Wire k8s livenessProbe here.
    arango, vector, failed = await request.app.state.probe.check()
    # The write worker drains every async write. If its thread is gone, queued writes pile up
    # unseen, so say so here. Still 200: restarting on it is the platform's call, not liveness's.
    worker = getattr(request.app.state, "worker", None)
    return {
        "status": "ok",
        "arango": arango,
        "vector": vector,
        "mode": settings.memory_mode,
        "write_worker": "running" if worker is not None and worker.is_alive() else "stopped",
        # Writes that ran out of retries and wait for `ops replay` (§15). All tenants.
        "failed_writes": failed,
        "latency_ms": latency.snapshot(),
        # Operations that fell back since start, e.g. a model provider rejecting its key.
        "degraded": metrics.degraded_counts(),
    }


async def ready(request: Request) -> JSONResponse:
    # **Readiness** — can the service actually serve (DB reachable)? `503` when not,
    # so an orchestrator stops routing traffic without restarting the pod. Wire k8s
    # readinessProbe here.
    ok, _, _ = await request.app.state.probe.check()
    return JSONResponse(
        {"status": "ready" if ok else "unavailable", "arango": ok},
        status_code=200 if ok else 503,
    )


def _sync_commit(
    state: Any, db: StandardDatabase, intent: Any, *, tenant_id: str, sync_view: bool
) -> None:
    """Commit an intent inline on the request thread (MA-1 sync path), then force the
    search view to reflect it. Bypasses the queue — so no dead-letter; a commit failure
    surfaces to the caller as 503 (they asked to block on the result). Idempotency-keyed,
    so it can't duplicate a concurrent async commit of the same intent.
    """
    try:
        commit_intent(
            db, intent,
            embedder=state.embedder, extractor=state.extractor, generator=state.generator,
        )
    except Exception as exc:  # noqa: BLE001 — surface a blocked-write failure to the caller
        logger.error("sync commit failed", extra={"key": intent.key, "error": str(exc)})
        raise HTTPException(status_code=503, detail="sync write failed") from exc
    if sync_view:
        force_view_sync(db, tenant_id)


async def _commit_now(app: FastAPI, intent: Any, *, tenant_id: str, sync_view: bool) -> None:
    """`_sync_commit` in a thread. Inline commits go one at a time: two writing the same
    entity would conflict, and a retried half-commit skips entity extraction."""
    async with app.state.sync_write_lock, _leased(app) as db:
        await anyio.to_thread.run_sync(
            lambda: _sync_commit(app.state, db, intent, tenant_id=tenant_id, sync_view=sync_view)
        )


def _sync_commit_many(
    state: Any,
    db: StandardDatabase,
    intents: list[WriteIntent],
    *,
    tenant_id: str,
    agent_id: str,
    sync_view: bool,
) -> None:
    """Commit a batch of write intents inline (MA-1 sync path), then force one search-view
    sync for the whole batch. Uses `store_many` when every item is batchable (lite episodic,
    no session), and falls back to sequential `commit_intent` otherwise."""
    batchable = (
        settings.memory_mode == "lite"
        and all(i.session_id is None and i.memory_type == "episodic" for i in intents)
    )
    try:
        if batchable:
            items = [
                StoreItem(
                    content=i.content,
                    turn_index=i.turn_index,
                    source_reliability=i.source_reliability,
                    event_time=i.event_time,
                    pin=i.pin,
                )
                for i in intents
            ]
            store_many(
                db,
                items,
                tenant_id=tenant_id,
                agent_id=agent_id,
                embedder=state.embedder,
                extractor=state.extractor,
                mode=settings.memory_mode,
                extract=True,
            )
        else:
            for intent in intents:
                commit_intent(
                    db,
                    intent,
                    embedder=state.embedder,
                    extractor=state.extractor,
                    generator=state.generator,
                )
    except Exception as exc:  # noqa: BLE001 — surface a blocked-write failure to the caller
        logger.error("sync batch commit failed", extra={"count": len(intents), "error": str(exc)})
        raise HTTPException(status_code=503, detail="sync write failed") from exc
    if sync_view:
        force_view_sync(db, tenant_id)


async def _commit_many_now(
    app: FastAPI,
    intents: list[WriteIntent],
    *,
    tenant_id: str,
    agent_id: str,
    sync_view: bool,
) -> None:
    async with app.state.sync_write_lock, _leased(app) as db:
        await anyio.to_thread.run_sync(
            lambda: _sync_commit_many(
                app.state, db, intents, tenant_id=tenant_id, agent_id=agent_id, sync_view=sync_view
            )
        )


async def flush_endpoint(
    request: Request,
    req: FlushRequest,
    queue: WriteQueue = Depends(get_queue_dep),
) -> FlushResponse:
    """Block until this tenant's queued writes have committed and the search view
    reflects them (MA-1 handoff barrier). Returns "timeout" (still HTTP 200) if the
    queue hasn't drained by `timeout_ms`."""
    _authorize(request, tenant_id=req.ctx.tenant_id, access_level=req.ctx.access_level)
    deadline = time.monotonic() + req.timeout_ms / 1000.0
    pending = await anyio.to_thread.run_sync(queue.pending_count, req.ctx.tenant_id)
    while pending > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        pending = await anyio.to_thread.run_sync(queue.pending_count, req.ctx.tenant_id)
    if pending > 0:
        return FlushResponse(status="timeout", pending=pending)
    async with _leased(request.app) as db:
        await anyio.to_thread.run_sync(force_view_sync, db, req.ctx.tenant_id)
    return FlushResponse(status="flushed")


async def store_endpoint(
    request: Request,
    req: StoreRequest,
    queue: WriteQueue = Depends(get_queue_dep),
) -> StoreResponse:
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        agent_id=req.ctx.agent_id,
    )
    # Durable write path (§15): enqueue and return immediately; the worker
    # commits asynchronously. Keys are deterministic from the idempotency key,
    # so they're known without committing; entity_ids are resolved async.
    intent = WriteIntent(
        content=req.content,
        tenant_id=req.ctx.tenant_id,
        agent_id=req.ctx.agent_id,
        session_id=req.ctx.session_id,
        turn_index=req.turn_index,
        source_reliability=req.source_reliability,
        memory_type=req.memory_type,
        event_time=req.event_time,
        pin=req.pin,
    )
    if req.sync:
        await _commit_now(request.app, intent, tenant_id=req.ctx.tenant_id, sync_view=True)
        return StoreResponse(status="committed", episode_id=intent.key,
                             memory_ids=[f"{intent.key}-mem"])
    await anyio.to_thread.run_sync(queue.enqueue, intent)
    return StoreResponse(episode_id=intent.key, memory_ids=[f"{intent.key}-mem"])


async def store_many_endpoint(
    request: Request,
    req: StoreManyRequest,
    queue: WriteQueue = Depends(get_queue_dep),
) -> StoreManyResponse:
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        agent_id=req.ctx.agent_id,
    )
    intents = [
        WriteIntent(
            content=item.content,
            tenant_id=req.ctx.tenant_id,
            agent_id=req.ctx.agent_id,
            session_id=req.ctx.session_id,
            turn_index=item.turn_index,
            source_reliability=item.source_reliability,
            memory_type=item.memory_type,
            event_time=item.event_time,
            pin=item.pin,
        )
        for item in req.items
    ]
    episode_ids = [i.key for i in intents]
    memory_ids = [f"{k}-mem" for k in episode_ids]
    if req.sync:
        await _commit_many_now(
            request.app,
            intents,
            tenant_id=req.ctx.tenant_id,
            agent_id=req.ctx.agent_id,
            sync_view=True,
        )
        return StoreManyResponse(
            status="committed",
            count=len(intents),
            episode_ids=episode_ids,
            memory_ids=memory_ids,
        )
    await anyio.to_thread.run_sync(queue.enqueue_many, intents)
    return StoreManyResponse(
        status="queued",
        count=len(intents),
        episode_ids=episode_ids,
        memory_ids=memory_ids,
    )


async def step_endpoint(
    request: Request,
    req: StepRequest,
    queue: WriteQueue = Depends(get_queue_dep),
) -> StepResponse:
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        agent_id=req.ctx.agent_id,
    )
    intent = StepIntent(
        tool_name=req.tool_name,
        arguments=req.arguments,
        outcome=req.outcome,
        tenant_id=req.ctx.tenant_id,
        agent_id=req.ctx.agent_id,
        pattern_summary=req.pattern_summary,
        source_memory_key=req.source_memory_key,
        prev_step_key=req.prev_step_key,
    )
    if req.sync:
        # Steps land in the `steps` collection (immediately consistent), so no view sync.
        await _commit_now(request.app, intent, tenant_id=req.ctx.tenant_id, sync_view=False)
        return StepResponse(status="committed", step_id=intent.key)
    await anyio.to_thread.run_sync(queue.enqueue, intent)
    return StepResponse(step_id=intent.key)


def steps_endpoint(
    request: Request,
    tenant_id: str,
    agent_id: str,
    tool_name: str | None = None,
    limit: int = 20,
    db: StandardDatabase = Depends(get_db),
) -> StepsResponse:
    if not _authorize(request, tenant_id=tenant_id, read_agent_ids=[agent_id]):
        return StepsResponse(steps=[])  # not one of the credential's agents
    steps = get_steps(
        db, tenant_id=tenant_id, agent_id=agent_id, tool_name=tool_name, limit=limit
    )
    return StepsResponse(steps=steps)


async def _settle_writes(
    queue: WriteQueue, tenant_id: str, agent_id: str | None
) -> tuple[int, int]:
    """Drop a subject's queued writes and wait for the ones a worker holds, so none commits
    after the erasure. Returns (dropped, still held when the wait ran out)."""
    dropped, held = await anyio.to_thread.run_sync(queue.discard, tenant_id, agent_id)
    deadline = time.monotonic() + _FORGET_WAIT_SECONDS
    while held and time.monotonic() < deadline:
        await anyio.sleep(0.05)
        held = await anyio.to_thread.run_sync(queue.claimed, held)
    if held:
        logger.warning("forget ran while writes were still committing",
                       extra={"writes": len(held)})
    return dropped, len(held)


async def forget_endpoint(
    request: Request,
    req: ForgetRequest,
    _turn: None = Depends(one_at_a_time),
    queue: WriteQueue = Depends(get_queue_dep),
) -> ForgetResponse:
    # Right to be forgotten (§17) — destructive, so requires write access. `hard` hard-deletes
    # (purge) instead of soft-deleting, so a subsequent re-store of the same content isn't
    # skipped by idempotency (the keys are gone, not just flagged).
    _authorize(request, tenant_id=req.tenant_id, access_level=req.access_level, write=True,
               agent_id=req.agent_id)
    principal = getattr(request.state, "principal", None)
    if req.agent_id is None and principal is not None and principal.agent_ids is not None:
        raise HTTPException(
            status_code=403, detail="an agent-bound credential must name the agent_id to forget"
        )
    dropped, in_flight = await _settle_writes(queue, req.tenant_id, req.agent_id)
    erase = purge if req.hard else forget
    app = request.app
    # Inline commits queued ahead of this finish first; later ones are new writes.
    async with app.state.sync_write_lock, _leased(app) as db:
        counts = await anyio.to_thread.run_sync(
            lambda: erase(db, tenant_id=req.tenant_id, agent_id=req.agent_id)
        )
    counts[WRITE_QUEUE_COLLECTION] += dropped
    return ForgetResponse(
        status="purged" if req.hard else "forgotten", counts=counts, in_flight=in_flight
    )


def stats_endpoint(
    request: Request,
    tenant_id: str,
    db: StandardDatabase = Depends(get_db),
) -> StatsResponse:
    _authorize(request, tenant_id=tenant_id, tenant_wide=True)
    return StatsResponse(counts=stats(db, tenant_id=tenant_id))


def memories_endpoint(
    request: Request,
    tenant_id: str,
    agent_ids: Annotated[list[str] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    include_observations: bool = False,
    db: StandardDatabase = Depends(get_db),
) -> MemoriesResponse:
    allowed = _authorize(
        request,
        tenant_id=tenant_id,
        read_agent_ids=agent_ids,
        tenant_wide=agent_ids is None,
    )
    effective_agents: list[str] | None
    if agent_ids is None:
        effective_agents = None
    elif _may_read_tenant(request):
        effective_agents = agent_ids
    else:
        effective_agents = allowed or []
        if not effective_agents:
            return MemoriesResponse(memories=[])
    rows = list_memories(
        db,
        tenant_id=tenant_id,
        agent_ids=effective_agents,
        limit=limit,
        include_observations=include_observations,
    )
    return MemoriesResponse(memories=[MemoryRecord(**row) for row in rows])


def entity_endpoint(
    request: Request,
    entity_id: str,
    tenant_id: str,
    db: StandardDatabase = Depends(get_db),
) -> EntityResponse:
    _authorize(request, tenant_id=tenant_id, tenant_wide=True)
    found = get_entity(db, entity_id=entity_id, tenant_id=tenant_id)
    if found is None:
        raise HTTPException(status_code=404, detail="entity not found")
    return EntityResponse(entity=found["entity"], related=found["related"])


def entities_endpoint(
    request: Request,
    tenant_id: str,
    agent_id: str | None = None,
    label: str | None = None,
    limit: int = 50,
    db: StandardDatabase = Depends(get_db),
) -> EntitiesResponse:
    allowed = _authorize(
        request,
        tenant_id=tenant_id,
        read_agent_ids=None if agent_id is None else [agent_id],
        tenant_wide=agent_id is None,
    )
    if agent_id is not None and not allowed and not _may_read_tenant(request):
        return EntitiesResponse(entities=[])
    rows = list_entities(
        db, tenant_id=tenant_id, agent_id=agent_id, label=label, limit=limit
    )
    return EntitiesResponse(entities=rows)


def merges_endpoint(
    request: Request,
    tenant_id: str,
    limit: int = Query(50, ge=1, le=200),
    db: StandardDatabase = Depends(get_db),
) -> MergesResponse:
    """Short names merged into longer ones, with memories to judge each merge by (§12)."""
    _authorize(request, tenant_id=tenant_id)
    principal = getattr(request.state, "principal", None)
    # It returns memory text, so a credential bound to some agents reads only theirs.
    agent_ids = None if principal is None else principal.agent_ids
    rows = merge_report(db, tenant_id=tenant_id, agent_ids=agent_ids, limit=limit)
    return MergesResponse(merges=[EntityMerge(**row) for row in rows])


def seed_endpoint(
    request: Request,
    req: SeedRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
    embedder: Embedder = Depends(get_embedder_dep),
    generator: Generator = Depends(get_generator_dep),
) -> SeedResponse:
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        agent_id=req.ctx.agent_id,
    )
    try:
        ids = seed(
            db,
            profile=req.profile,
            tenant_id=req.ctx.tenant_id,
            agent_id=req.ctx.agent_id,
            embedder=embedder,
            generator=generator,
        )
    except RuntimeError as exc:  # the model pass refused or cut off: nothing was stored
        logger.error("seed failed", extra={"error": redact_regex(str(exc))})
        raise HTTPException(status_code=503, detail="seed failed") from exc
    return SeedResponse(entity_ids=ids)


def supersede_endpoint(
    request: Request,
    req: SupersedeRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> SupersedeResponse:
    """Record `new` superseding `old` (Supersedes edge + soft-deprecate old, §12)."""

    def allow(agent_id: str) -> None:
        _authorize(
            request,
            tenant_id=req.ctx.tenant_id,
            access_level=req.ctx.access_level,
            write=True,
            agent_id=agent_id,
        )

    allow(req.ctx.agent_id)
    # The credential must also be able to write the agents that own both entities. A missing
    # or foreign entity is left to `supersede`, which answers 404 for either.
    entities = db.collection("entities")
    for key in (req.new_key, req.old_key):
        doc = cast("dict[str, Any] | None", entities.get(key))
        if doc is not None and doc.get("tenant_id") == req.ctx.tenant_id:
            allow(doc.get("agent_id") or "")
    try:
        supersede(
            db, tenant_id=req.ctx.tenant_id, new_key=req.new_key, old_key=req.old_key
        )
    except CrossTenantSupersede as exc:
        raise HTTPException(status_code=404, detail="entity not found") from exc
    return SupersedeResponse()


def graph_endpoint(
    request: Request,
    tenant_id: str,
    db: StandardDatabase = Depends(get_db),
) -> GraphResponse:
    """The tenant's full semantic graph (entities + relates_to/Supersedes), §11."""
    _authorize(request, tenant_id=tenant_id, tenant_wide=True)
    g = tenant_graph(db, tenant_id=tenant_id)
    return GraphResponse(nodes=g["nodes"], edges=g["edges"])


def dream_endpoint(
    request: Request,
    req: DreamRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
    generator: Generator = Depends(get_generator_dep),
) -> DreamResponse:
    """Run Dream State consolidation for the tenant (§13) — mutating, write-only."""
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    r = run_dream_state(db, tenant_id=req.ctx.tenant_id, generator=generator)
    return DreamResponse(
        reviewed=r.reviewed,
        superseded=r.superseded,
        consolidated=r.consolidated,
        cleared=r.cleared,
        breaker_tripped=r.breaker_tripped,
        memories_superseded=r.memories_superseded,
        merged=r.merged,
    )


def decay_endpoint(
    request: Request,
    req: DecayRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> DecayResponse:
    """Retire the tenant's superseded memories that nobody has read since (§11) — write-only.

    The unread period is a server setting: a caller cannot choose it.
    """
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    decayed = decay_sweep(
        db,
        after_days=settings.sweep_superseded_after_days,
        tenant_id=req.ctx.tenant_id,
        dry_run=req.dry_run,
    )
    return DecayResponse(decayed=decayed, dry_run=req.dry_run)


def salience_endpoint(
    request: Request,
    req: SalienceRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> SalienceResponse:
    """Recompute PageRank centrality for the tenant's entities (§9/§13) — write-only."""
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    result = compute_centrality(db, tenant_id=req.ctx.tenant_id)
    return SalienceResponse(entities=result.get("entities", 0))


def community_endpoint(
    request: Request,
    req: CommunityRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> CommunityResponse:
    """Recompute LPA community labels for the tenant's entities (§9/§13) — write-only."""
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    result = compute_communities(db, tenant_id=req.ctx.tenant_id)
    return CommunityResponse(
        entities=result.get("entities", 0), communities=result.get("communities", 0)
    )


def ontology_scan_endpoint(
    request: Request,
    req: OntologyScanRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
    generator: Generator = Depends(get_generator_dep),
) -> OntologyScanResponse:
    """Propose typed relationships from co-occurrence clusters (§13) — write-only, flag-gated."""
    _require_ontology()
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    result = propose_relationship_types(
        db, tenant_id=req.ctx.tenant_id, generator=generator
    )
    return OntologyScanResponse(
        clusters=result.get("clusters", 0), proposed=result.get("proposed", 0)
    )


def ontology_proposals_endpoint(
    request: Request,
    tenant_id: str,
    status: str | None = None,
    access_level: Literal["read", "write"] = "read",
    db: StandardDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List relationship proposals for human review (§13) — flag-gated."""
    _require_ontology()
    _authorize(request, tenant_id=tenant_id, tenant_wide=True)
    return list_proposals(db, tenant_id=tenant_id, status=status)


def ontology_approve_endpoint(
    request: Request,
    req: OntologyDecisionRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Approve a proposal → relabel the tenant's matching co-occurrence edges — write-only."""
    _require_ontology()
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    return approve_proposal(db, tenant_id=req.ctx.tenant_id, key=req.key)


def ontology_reject_endpoint(
    request: Request,
    req: OntologyDecisionRequest,
    _turn: None = Depends(one_at_a_time),
    db: StandardDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Reject a proposal (no graph change) — write-only."""
    _require_ontology()
    _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        write=True,
        tenant_wide=True,
    )
    return reject_proposal(db, tenant_id=req.ctx.tenant_id, key=req.key)


def retrieve_endpoint(
    request: Request,
    req: RetrieveRequest,
    background: BackgroundTasks,
    db: StandardDatabase = Depends(get_db),
    embedder: Embedder = Depends(get_embedder_dep),
    generator: Generator = Depends(get_generator_dep),
    cache: QueryCache = Depends(get_cache_dep),
) -> RetrieveResponse:
    read_agent_ids = _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        # the ids this call reads, so `agent_id` is held to the credential too
        read_agent_ids=req.ctx.read_agent_ids or [req.ctx.agent_id],
    )
    result = retrieve(
        db,
        query=req.query,
        tenant_id=req.ctx.tenant_id,
        agent_id=req.ctx.agent_id,
        read_agent_ids=read_agent_ids,
        k=req.opts.k,
        max_memory_tokens=req.opts.max_memory_tokens,
        embedder=embedder,
        mode=req.opts.mode,
        generator=generator,
        cache=cache,
        rerank=req.opts.rerank,
        candidate_pool=req.opts.candidate_pool,
        entity_summaries=req.opts.entity_summaries,
        supersession=req.opts.supersession,
        as_of=req.opts.as_of,
        query_time=req.opts.query_time,
        neighbor_turns=req.opts.neighbor_turns,
        access_sink=_after_response(background, db),
        arm_runner=request.app.state.arms,
    )
    return RetrieveResponse(
        context=result.context,
        hits=[
            MemoryHit(text=h.text, score=h.score, source=h.source, agent_id=h.agent_id)
            for h in result.hits
        ],
        tokens_injected=result.tokens_injected,
    )


def prime_endpoint(
    request: Request,
    req: PrimeRequest,
    background: BackgroundTasks,
    db: StandardDatabase = Depends(get_db),
    embedder: Embedder = Depends(get_embedder_dep),
    generator: Generator = Depends(get_generator_dep),
    cache: QueryCache = Depends(get_cache_dep),
) -> PrimeResponse:
    """Task briefing for a handoff (MA-3): history + key entities + prior tool runs,
    assembled under one token budget, spanning ctx.read_agent_ids."""
    read_agent_ids = _authorize(
        request,
        tenant_id=req.ctx.tenant_id,
        access_level=req.ctx.access_level,
        # the ids this call reads, so `agent_id` is held to the credential too
        read_agent_ids=req.ctx.read_agent_ids or [req.ctx.agent_id],
    )
    result = prime(
        db,
        task=req.task,
        tenant_id=req.ctx.tenant_id,
        agent_id=req.ctx.agent_id,
        read_agent_ids=read_agent_ids,
        mode=req.opts.mode,
        k=req.opts.k,
        max_memory_tokens=req.opts.max_memory_tokens,
        include=Include(
            episodic=req.opts.include.episodic,
            semantic=req.opts.include.semantic,
            procedural=req.opts.include.procedural,
        ),
        embedder=embedder,
        generator=generator,
        cache=cache,
        access_sink=_after_response(background, db),
        arm_runner=request.app.state.arms,
    )
    return PrimeResponse(
        context=result.context,
        hits=[
            MemoryHit(text=h.text, score=h.score, source=h.source, agent_id=h.agent_id)
            for h in result.hits
        ],
        entities=result.entities,
        steps=result.steps,
        tokens_injected=result.tokens_injected,
    )


# ── OpenAPI metadata (served at /docs, /redoc, /openapi.json) ──
_API_DESCRIPTION = (
    "Agentic memory core for ArangoDB — durable ingestion, hybrid retrieval, "
    "lifecycle consolidation, and decay over the `/v1` boundary.\n\n"
    "**Auth:** open by default; set `API_KEYS` to require `Authorization: Bearer "
    "<key>` (tenant + scope derive from the key). `/health` and these docs are always "
    "public. **Embeddings are never returned over the API** (inversion defense, §17)."
)
_OPENAPI_TAGS = [
    {"name": "system", "description": "Liveness, readiness, and process-global latency."},
    {"name": "ingestion", "description": "Write conversation turns and tool/action traces."},
    {"name": "retrieval", "description": "Hybrid BM25 + vector + graph retrieval."},
    {"name": "entities & graph", "description": "Read/seed entities and the memory graph."},
    {"name": "lifecycle", "description": "Consolidation, salience, communities, ontology."},
    {"name": "memory ops", "description": "Per-tenant stats and right-to-be-forgotten."},
]


# ── App factory ───────────────────────────────────────────
def _warn_on_risky_config() -> None:
    """Log warnings for config that's valid but risky (caught at startup, §17)."""
    if settings.oidc_issuer and not settings.oidc_audience:
        logger.warning(
            "OIDC enabled without OIDC_AUDIENCE: the 'aud' claim is not verified, so any "
            "valid token from this issuer is accepted. Set OIDC_AUDIENCE to restrict."
        )


def create_app(client: ArangoMemoryClient | None = None) -> FastAPI:
    """Build the FastAPI app around a (possibly injected) Arango client.

    Tests pass a client configured for an ephemeral container; production and
    `make dev` call with no argument and get the env-driven default.
    """
    configure_logging()  # structured logs + correlation ids (§18)
    _warn_on_risky_config()
    mem_client = client or ArangoMemoryClient()
    worker_client = ArangoMemoryClient(mem_client.config)  # own connection for the worker thread
    embedder = get_embedder()
    generator = get_generator()
    # Sync commits (request threads) and the worker share one CPU-bound extractor.
    extractor = serialize_if_cpu_bound(get_extractor())
    cache = QueryCache()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ensure_schema(mem_client.connect())
        pool_size = mem_client.config.arango_pool_size
        app.state.db_pool = mem_client.pool(pool_size)
        app.state.db_slots = anyio.Semaphore(pool_size)
        app.state.arms = mem_client.parallel_arms(pool_size)
        app.state.probe = DatabaseProbe(mem_client.probe())
        app.state.sync_write_lock = anyio.Lock()
        app.state.maintenance_lock = anyio.Lock()
        # Build the queue after the schema exists (the durable backend needs its
        # collection). "arango" survives restarts; "memory" is the dev/CI default.
        queue: WriteQueue
        if settings.write_queue_backend == "arango":
            queue = ArangoQueue(
                mem_client.pool(mem_client.config.arango_pool_size),
                lease_seconds=settings.write_lease_seconds,
            )
        else:
            queue = InProcessQueue()
        app.state.queue = queue
        worker = WriteWorker(
            queue, worker_client.connect(),
            embedder=embedder, extractor=extractor, generator=generator,
            db_factory=lambda: ArangoMemoryClient(mem_client.config).connect(),
        )
        worker.start()
        app.state.worker = worker
        try:
            yield
        finally:
            worker.stop()
            app.state.arms.close()

    # Authn then rate limit (§17): require_principal runs first so rate_limit can key
    # off the authenticated tenant. Both no-op unless configured; /health stays open.
    app = FastAPI(
        title="arango-memory core",
        version=__version__,
        description=_API_DESCRIPTION,
        openapi_tags=_OPENAPI_TAGS,
        lifespan=lifespan,
        dependencies=[Depends(require_principal), Depends(rate_limit)],
    )
    # Request-size cap (§17): reject oversized bodies before they're buffered.
    app.add_middleware(RequestSizeLimitMiddleware)
    # Correlation id + access log, added last so it's the OUTERMOST layer (even a 413
    # gets a request id + access line). §18.
    app.add_middleware(RequestLogMiddleware)
    app.state.client = mem_client
    app.state.embedder = embedder
    app.state.generator = generator
    app.state.extractor = extractor
    app.state.cache = cache
    # app.state.queue is set in the lifespan (after the schema exists).

    # Typed as the route-decorator's `tags` param expects (list invariance).
    sys_t: list[str | Enum] = ["system"]
    ingest_t: list[str | Enum] = ["ingestion"]
    retr_t: list[str | Enum] = ["retrieval"]
    eg_t: list[str | Enum] = ["entities & graph"]
    life_t: list[str | Enum] = ["lifecycle"]
    ops_t: list[str | Enum] = ["memory ops"]

    app.add_api_route("/health", health, methods=["GET"], tags=sys_t)
    app.add_api_route("/ready", ready, methods=["GET"], tags=sys_t)
    app.add_api_route(
        "/v1/store", store_endpoint, methods=["POST"], response_model=StoreResponse, tags=ingest_t
    )
    app.add_api_route(
        "/v1/store_many", store_many_endpoint, methods=["POST"], response_model=StoreManyResponse,
        tags=ingest_t,
    )
    app.add_api_route(
        "/v1/flush", flush_endpoint, methods=["POST"], response_model=FlushResponse, tags=ingest_t
    )
    app.add_api_route(
        "/v1/retrieve", retrieve_endpoint, methods=["POST"], response_model=RetrieveResponse,
        tags=retr_t,
    )
    app.add_api_route(
        "/v1/memories", memories_endpoint, methods=["GET"], response_model=MemoriesResponse,
        tags=retr_t,
    )
    app.add_api_route(
        "/v1/prime", prime_endpoint, methods=["POST"], response_model=PrimeResponse, tags=retr_t,
    )
    app.add_api_route(
        "/v1/step", step_endpoint, methods=["POST"], response_model=StepResponse, tags=ingest_t
    )
    app.add_api_route(
        "/v1/steps", steps_endpoint, methods=["GET"], response_model=StepsResponse, tags=ingest_t
    )
    app.add_api_route(
        "/v1/forget", forget_endpoint, methods=["POST"], response_model=ForgetResponse, tags=ops_t
    )
    app.add_api_route(
        "/v1/stats", stats_endpoint, methods=["GET"], response_model=StatsResponse, tags=ops_t
    )
    app.add_api_route(
        "/v1/entity", entity_endpoint, methods=["GET"], response_model=EntityResponse, tags=eg_t
    )
    app.add_api_route(
        "/v1/entities", entities_endpoint, methods=["GET"], response_model=EntitiesResponse,
        tags=eg_t,
    )
    app.add_api_route(
        "/v1/entities/merges", merges_endpoint, methods=["GET"], response_model=MergesResponse,
        tags=eg_t,
    )
    app.add_api_route(
        "/v1/seed", seed_endpoint, methods=["POST"], response_model=SeedResponse, tags=eg_t
    )
    app.add_api_route(
        "/v1/supersede", supersede_endpoint, methods=["POST"], response_model=SupersedeResponse,
        tags=eg_t,
    )
    app.add_api_route(
        "/v1/graph", graph_endpoint, methods=["GET"], response_model=GraphResponse, tags=eg_t
    )
    app.add_api_route(
        "/v1/dream", dream_endpoint, methods=["POST"], response_model=DreamResponse, tags=life_t
    )
    app.add_api_route(
        "/v1/decay", decay_endpoint, methods=["POST"], response_model=DecayResponse, tags=life_t
    )
    app.add_api_route(
        "/v1/salience", salience_endpoint, methods=["POST"], response_model=SalienceResponse,
        tags=life_t,
    )
    app.add_api_route(
        "/v1/community", community_endpoint, methods=["POST"], response_model=CommunityResponse,
        tags=life_t,
    )
    app.add_api_route(
        "/v1/ontology/scan", ontology_scan_endpoint, methods=["POST"],
        response_model=OntologyScanResponse, tags=life_t,
    )
    app.add_api_route(
        "/v1/ontology/proposals", ontology_proposals_endpoint, methods=["GET"], tags=life_t
    )
    app.add_api_route(
        "/v1/ontology/approve", ontology_approve_endpoint, methods=["POST"], tags=life_t
    )
    app.add_api_route(
        "/v1/ontology/reject", ontology_reject_endpoint, methods=["POST"], tags=life_t
    )
    return app


# Default app for uvicorn (`make dev`) and production.
app = create_app()
