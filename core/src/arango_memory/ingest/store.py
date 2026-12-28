"""Minimal ingestion for the Step 0 walking skeleton (DESIGN.md §8).

Writes a WORM episode and an episodic memory, both keyed by an idempotency
hash so retries cannot duplicate. PII redaction, multi-stage extraction,
prospective indexing, and the durable write queue are added in later steps.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..config import settings
from ..embedding import Embedder, get_embedder
from ..embedding_cache import embed_batch_cached
from ..generation import Generator, get_generator
from ..models import idempotency_key, normalize_event_time, utcnow_iso
from ..repeats import new_op
from ..security.redact import redact, redact_regex
from ..telemetry import StageTimer, metrics, span
from .conflicts import retry_on_conflict
from .entities import GraphMemory, extract_entities, write_entities, write_entities_many
from .extract import ExtractedEntity, Extractor, get_extractor
from .prospective import generate_prospective


@dataclass(frozen=True)
class StoreResult:
    episode_id: str
    memory_ids: list[str]
    entity_ids: list[str]


@dataclass(frozen=True)
class StoreItem:
    """One turn for bulk ingestion via `store_many` (IN-1)."""

    content: str
    turn_index: int = 0
    session_id: str | None = None
    message_type: str | None = None
    source_reliability: float = 1.0
    memory_type: str = "episodic"
    event_time: str | None = None  # IN-4: when the memory's content happened (a timestamp/date)
    pin: bool = False


def _episode_doc(
    key: str, *, content: str, agent_id: str, tenant_id: str, session_id: str | None,
    message_type: str | None, source_reliability: float, now: str,
) -> dict[str, Any]:
    return {
        "_key": key, "idempotency_key": key, "content": content,
        "source_type": "interaction", "agent_id": agent_id, "tenant_id": tenant_id,
        "session_id": session_id, "message_type": message_type,
        "source_reliability": source_reliability, "ingested_at": now,
    }


def _memory_doc(
    mem_key: str, *, episode_key: str, content: str, turn_vec: list[float], is_working: bool,
    expires_at: str | None, session_id: str | None, agent_id: str, tenant_id: str,
    emb: Embedder, prospective: list[str], now: str, event_time: str | None = None,
    turn_index: int = 0, pinned: bool = False,
) -> dict[str, Any]:
    return {
        "_key": mem_key, "idempotency_key": mem_key, "text": content,
        "type": "working" if is_working else "episodic", "strength": 1.0, "access_count": 1,
        "created_at": now, "accessed_at": now, "invalid_at": None, "expires_at": expires_at,
        "session_id": session_id, "source_episode_id": episode_key, "agent_id": agent_id,
        # The turn's position in its session: retrieval can pull the turns next to a hit.
        "turn_index": turn_index,
        "tenant_id": tenant_id, "schema_version": "0.1.0", "embedding": turn_vec,
        "embedding_model": emb.model, "embedding_version": emb.version,
        "prospective_queries": prospective,
        # IN-4: provenance time carried as a *field* (not folded into `text`), so it never
        # dilutes BM25/vector matching but is surfaced in the assembled context (retrieve).
        "event_time": event_time,
        # Pinned: ranked as just read at retrieval, never swept (§11).
        "pinned": pinned, "pinned_at": now if pinned else None,
    }


def _working_expires(now: str) -> str:
    delta = timedelta(seconds=settings.working_session_ttl_seconds)
    return (datetime.fromisoformat(now) + delta).isoformat()


# A batch's record in one round trip: both collections, all or nothing. It returns the keys of
# the episodes that are new (an ignored duplicate has no NEW), which alone feed the graph.
# A query the driver sent twice (`repeats`) finds its first run's episodes by @op and counts
# them as new, or their entity links would never be written.
_INSERT_BATCH = """
LET resent = (
  FOR doc IN @episodes
    LET stored = DOCUMENT(episodes, doc._key)
    FILTER stored != null AND stored.op == @op
    RETURN stored._key
)
LET fresh = (
  FOR doc IN @episodes
    INSERT MERGE(doc, { op: @op }) INTO episodes OPTIONS { overwriteMode: "ignore" }
    RETURN NEW._key
)
LET recorded = (
  FOR doc IN @memories
    INSERT doc INTO memories OPTIONS { overwriteMode: "ignore" }
)
RETURN APPEND(resent, fresh)
"""

# Pins text that was already stored unpinned: the batch insert left that memory as it was.
_PIN_STORED = """
FOR key IN @keys
  UPDATE key WITH { pinned: true, pinned_at: @now } IN memories
"""


def store_many(
    db: StandardDatabase,
    items: Sequence[StoreItem],
    *,
    tenant_id: str,
    agent_id: str,
    embedder: Embedder | None = None,
    extractor: Extractor | None = None,
    mode: str = "lite",
    extract: bool = False,
) -> list[StoreResult]:
    """Bulk ingest (IN-1 record + IN-2 graph): redact → **batch-embed** → **bulk-insert** episodes
    + memories (~2 round trips), then — when `extract=True` — reflect the whole batch into the
    entity graph in a handful more round trips (`write_entities_many`), instead of ~3+4E+pairs
    per turn. Idempotent and read-your-writes consistent (same keys as `store()`), so BM25 +
    vector retrieval work immediately. Like `store()`, only NEW episodes feed the graph pass
    (one existence lookup per batch), so a replay never double-counts mention_count / belief /
    corroboration (§8); replayed items return empty `entity_ids`.

    Full-mode prospective indexing, working-capacity eviction, and topic-shift tracking stay
    per-item concerns in `store()`; `store_many` records working memories with their TTL but
    skips the capacity sweep. A pinned item is treated as in `store()`: kept out of the graph.
    """
    if not items:
        return []
    if any(i.pin and i.memory_type == "working" for i in items):
        raise ValueError("working memory can't be pinned")
    items = [replace(i, event_time=normalize_event_time(i.event_time))
             for i in items]
    emb = embedder or get_embedder()
    timer = StageTimer("write_many")  # /health write_many.<stage>: where a batch's time goes
    now = utcnow_iso()

    # 1. redact + idempotency key per item — deterministic, identical to store().
    prepared: list[tuple[StoreItem, str, str]] = []  # (item, redacted_content, ep_key)
    for item in items:
        content = (
            redact(item.content, mode=mode, generator=None)
            if settings.redact_pii
            else item.content
        )
        ep_key = idempotency_key(
            tenant_id=tenant_id, agent_id=agent_id, session_id=item.session_id,
            content=content, turn_index=item.turn_index,
        )
        prepared.append((item, content, ep_key))

    # 2. one embed batch for all distinct contents (cache-aware, §16).
    with timer.stage("embed"):
        vec_by_text = embed_batch_cached(emb, [c for _, c, _ in prepared], tenant_id=tenant_id)

    # 3. build docs, 4. bulk-insert the record, then 5. (optional) batched graph pass.
    episodes: list[dict[str, Any]] = []
    memories: list[dict[str, Any]] = []
    order: list[tuple[str, str]] = []  # (episode_key, memory_key), for building results
    graph_candidates: list[GraphMemory] = []
    pins: set[str] = set()  # memory keys
    for item, content, ep_key in prepared:
        is_working = item.memory_type == "working"
        mem_key = f"{ep_key}-mem"
        episodes.append(_episode_doc(
            ep_key, content=content, agent_id=agent_id, tenant_id=tenant_id,
            session_id=item.session_id, message_type=item.message_type,
            source_reliability=item.source_reliability, now=now,
        ))
        memories.append(_memory_doc(
            mem_key, episode_key=ep_key, content=content, turn_vec=vec_by_text[content],
            is_working=is_working, expires_at=_working_expires(now) if is_working else None,
            session_id=item.session_id, agent_id=agent_id, tenant_id=tenant_id,
            emb=emb, prospective=[], now=now, event_time=item.event_time,
            turn_index=item.turn_index, pinned=item.pin,
        ))
        order.append((ep_key, mem_key))
        if item.pin:
            pins.add(mem_key)
        # Working memory never mints durable entities, and neither does a pin (nor a repeat of
        # one: its text is already stored by then).
        if extract and not is_working and mem_key not in pins:
            graph_candidates.append(GraphMemory(
                memory_key=mem_key, episode_key=ep_key, content=content,
                source_reliability=item.source_reliability,
            ))

    started = time.perf_counter()
    ent_by_mem: dict[str, list[str]] = {}
    with span("memory.write_many", tenant_id=tenant_id):
        with timer.stage("insert"):
            cursor = cast(Cursor, retry_on_conflict(partial(
                db.aql.execute, _INSERT_BATCH,
                bind_vars={"episodes": episodes, "memories": memories, "op": new_op()},
            )))
            fresh = {key for key in next(iter(cursor)) if key}
        if pins:
            with timer.stage("pin"):
                bind: dict[str, Any] = {"keys": sorted(pins), "now": now}
                retry_on_conflict(partial(db.aql.execute, _PIN_STORED, bind_vars=bind))
                _enforce_pin_capacity(db, tenant_id=tenant_id, agent_id=agent_id, now=now)
        # Only new episodes feed the graph (a replay must not count twice), once each even if
        # repeated within the batch (mirrors _store_impl's `is_new` gate).
        graph_inputs = list(
            {m.episode_key: m for m in graph_candidates if m.episode_key in fresh}.values()
        )
        if graph_inputs:  # IN-2: reflect the whole batch into the graph in a few round trips
            with timer.stage("entities"):
                ent_by_mem = write_entities_many(
                    db, graph_inputs, tenant_id=tenant_id, agent_id=agent_id,
                    extractor=extractor or get_extractor(), embedder=emb,
                )
    timer.record()
    metrics.emit("write", duration_ms=(time.perf_counter() - started) * 1000.0, count=len(items))
    return [
        StoreResult(episode_id=ep, memory_ids=[mem], entity_ids=ent_by_mem.get(mem, []))
        for ep, mem in order
    ]


def store(
    db: StandardDatabase,
    *,
    content: str,
    tenant_id: str,
    agent_id: str,
    session_id: str | None = None,
    turn_index: int = 0,
    embedder: Embedder | None = None,
    extractor: Extractor | None = None,
    generator: Generator | None = None,
    mode: str = "lite",
    message_type: str | None = None,
    source_reliability: float = 1.0,
    memory_type: str = "episodic",
    event_time: str | None = None,
    extract: bool = True,
    pin: bool = False,
) -> StoreResult:
    """Instrumented write (DESIGN.md §18): `memory.write` span + `write` metric.

    `message_type` (optional) tags the episode with the originating chat role
    (e.g. "human"/"ai") for adapters that reconstruct a transcript; it never
    affects redaction, hashing, or the embedded text.

    `extract=False` skips entity/edge extraction (`write_entities`) — the memory is still
    stored with its embedding and BM25 text, so lexical + vector retrieval work, but no
    entities/relations (and thus no graph arm) are built. Used for bulk/large-corpus ingest
    where entity resolution's per-write cost (which grows with tenant size) is the bottleneck
    (BX-3, DESIGN §23).

    `pin=True` stores a note the agent wants kept: no entity extraction (like `extract=False`),
    and the memory never decays or gets swept. PII redaction runs as usual. Pinning text that
    is already stored marks the existing memory pinned. Past `pin_capacity` pins per agent, the
    oldest is unpinned.

    Exceptions propagate to the durable worker (retry/dead-letter, §15).
    """
    started = time.perf_counter()
    with span("memory.write", tenant_id=tenant_id):
        result = _store_impl(
            db,
            content=content,
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id=session_id,
            turn_index=turn_index,
            embedder=embedder,
            extractor=extractor,
            generator=generator,
            mode=mode,
            message_type=message_type,
            source_reliability=source_reliability,
            memory_type=memory_type,
            event_time=event_time,
            extract=extract,
            pin=pin,
        )
    metrics.emit("write", duration_ms=(time.perf_counter() - started) * 1000.0)
    return result


# SCM cap (§14): keep at most `working_capacity` active working memories per
# (tenant, agent, session); promote the oldest overflow to episodic (clearing the
# TTL) — "overflow compresses oldest to episodic".
_ENFORCE_CAPACITY = """
FOR m IN memories
  FILTER m.type == "working" AND m.invalid_at == null
     AND m.tenant_id == @tenant_id AND m.agent_id == @agent_id
     AND m.session_id == @session_id
  SORT m.created_at DESC
  LIMIT @capacity, 2147483647
  UPDATE m WITH { type: "episodic", expires_at: null } IN memories
  RETURN 1
"""


def _enforce_working_capacity(
    db: StandardDatabase, *, tenant_id: str, agent_id: str, session_id: str | None
) -> int:
    bind: dict[str, Any] = {
        "tenant_id": tenant_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "capacity": settings.working_capacity,
    }
    cursor = cast(Cursor, db.aql.execute(_ENFORCE_CAPACITY, bind_vars=bind))
    return len(list(cursor))


# Pin cap: keep at most `pin_capacity` pinned memories per (tenant, agent); unpin the oldest
# overflow. Its decay clock restarts now, so an old pin isn't swept the moment it's released.
_ENFORCE_PIN_CAP = """
FOR m IN memories
  FILTER m.tenant_id == @tenant_id AND m.agent_id == @agent_id AND m.invalid_at == null
     AND m.pinned == true
  SORT NOT_NULL(m.pinned_at, m.created_at) DESC, m._key DESC
  LIMIT @capacity, 2147483647
  UPDATE m WITH { pinned: false, pinned_at: null, accessed_at: @now } IN memories
  RETURN 1
"""


def _enforce_pin_capacity(
    db: StandardDatabase, *, tenant_id: str, agent_id: str, now: str
) -> int:
    bind: dict[str, Any] = {
        "tenant_id": tenant_id, "agent_id": agent_id, "now": now,
        "capacity": settings.pin_capacity,
    }
    cursor = cast(Cursor, db.aql.execute(_ENFORCE_PIN_CAP, bind_vars=bind))
    return len(list(cursor))


# Promote the whole working buffer for a session to episodic (topic-shift flush, §13).
_FLUSH_WORKING = """
FOR m IN memories
  FILTER m.type == "working" AND m.invalid_at == null
     AND m.tenant_id == @tenant_id AND m.agent_id == @agent_id
     AND m.session_id == @session_id
  UPDATE m WITH { type: "episodic", expires_at: null } IN memories
  RETURN 1
"""


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _session_key(tenant_id: str, agent_id: str, session_id: str) -> str:
    raw = f"{tenant_id}\x1f{agent_id}\x1f{session_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _track_session_topic(
    db: StandardDatabase,
    *,
    tenant_id: str,
    agent_id: str,
    session_id: str,
    turn_vec: list[float],
    now: str,
) -> bool:
    """Update the session's running topic; on a topic shift, flush working → episodic.

    Returns True iff a topic shift was detected. The "consolidation check" is
    signal-only (a `topic_shift` metric + `consolidation_due` flag); Dream State
    stays a separate scheduled pass so the write path never blocks on an LLM.
    """
    sessions = db.collection("sessions")
    key = _session_key(tenant_id, agent_id, session_id)
    prior = cast("dict[str, Any] | None", sessions.get(key))

    if prior is None:  # first turn → seed the topic, no shift
        sessions.insert(
            {
                "_key": key, "tenant_id": tenant_id, "agent_id": agent_id,
                "session_id": session_id, "topic_embedding": turn_vec,
                "started_at": now, "updated_at": now, "consolidation_due": False,
            },
            overwrite_mode="ignore", silent=True,
        )
        return False

    shifted = _cosine(turn_vec, prior["topic_embedding"]) < settings.topic_shift_threshold
    if shifted:
        flushed = len(list(cast(Cursor, db.aql.execute(
            _FLUSH_WORKING,
            bind_vars={"tenant_id": tenant_id, "agent_id": agent_id, "session_id": session_id},
        ))))
        sessions.update(
            {"_key": key, "topic_embedding": turn_vec, "updated_at": now, "consolidation_due": True}
        )
        metrics.emit("topic_shift", tenant_id=tenant_id, flushed=flushed)
    else:
        alpha = settings.topic_ewa_alpha
        blended = [
            alpha * t + (1.0 - alpha) * p
            for t, p in zip(turn_vec, prior["topic_embedding"], strict=False)
        ]
        sessions.update({"_key": key, "topic_embedding": blended, "updated_at": now})
    return shifted


def _store_impl(
    db: StandardDatabase,
    *,
    content: str,
    tenant_id: str,
    agent_id: str,
    session_id: str | None = None,
    turn_index: int = 0,
    embedder: Embedder | None = None,
    extractor: Extractor | None = None,
    generator: Generator | None = None,
    mode: str = "lite",
    message_type: str | None = None,
    source_reliability: float = 1.0,
    memory_type: str = "episodic",
    event_time: str | None = None,
    extract: bool = True,
    pin: bool = False,
) -> StoreResult:
    """Persist one turn as an episode + episodic memory, with extracted entities.

    The memory carries an embedding for vector retrieval (DESIGN.md §5, §9).
    Entity/edge extraction and prospective indexing (full mode) run only on the
    first store of a turn so idempotent replays don't double-count (DESIGN.md §8).
    """
    if pin and memory_type == "working":
        raise ValueError("working memory can't be pinned")
    event_time = normalize_event_time(event_time)
    emb = embedder or get_embedder()
    timer = StageTimer("write")  # where a store's time goes → /health write.<stage>
    # Redact PII before anything is persisted or hashed (§17). Everything below operates
    # on the redacted content, except the idempotency key: it hashes the regex pass alone,
    # so it matches the id returned at enqueue and doesn't vary with the model's rewrite.
    keyed = redact_regex(content) if settings.redact_pii else content
    if settings.redact_pii:
        with timer.stage("redact"):
            content = redact(
                content,
                mode=mode,
                generator=(generator or get_generator()) if mode == "full" else None,
            )
    now = utcnow_iso()
    key = idempotency_key(
        tenant_id=tenant_id,
        agent_id=agent_id,
        session_id=session_id,
        content=keyed,
        turn_index=turn_index,
    )
    with timer.stage("episode"):
        is_new = not db.collection("episodes").has(key)

    prospective: list[str] = []
    if is_new and mode == "full":
        prospective = generate_prospective(content, generator or get_generator())

    episode = _episode_doc(
        key, content=content, agent_id=agent_id, tenant_id=tenant_id, session_id=session_id,
        message_type=message_type, source_reliability=source_reliability, now=now,
    )
    with timer.stage("episode"):
        db.collection("episodes").insert(episode, overwrite_mode="ignore", silent=True)

    # Working memory (§5/§14): a session-scoped scratch tier that auto-expires via a
    # TTL index. Episodic memories carry expires_at=null (the TTL index ignores them).
    is_working = memory_type == "working"
    expires_at = (
        (datetime.fromisoformat(now) + timedelta(seconds=settings.working_session_ttl_seconds))
        .isoformat()
        if is_working
        else None
    )

    # Working memory is ephemeral scratch — it never mints durable semantic entities;
    # `extract=False` (BX-3) skips extraction for bulk ingest where per-write entity
    # resolution is the bottleneck. Extraction runs before embedding so the turn and its
    # entity names share one provider call; if it fails, the memory is still stored and the
    # error is raised afterwards.
    wants_graph = is_new and not is_working and extract and not pin
    extracted: list[ExtractedEntity] = []
    extract_error: Exception | None = None
    if wants_graph:
        extractor = extractor or get_extractor()
        graph_timer = StageTimer("write.entities")
        try:
            extracted = extract_entities(extractor, content, graph_timer)
        except Exception as exc:  # noqa: BLE001 — re-raised once the memory is written
            extract_error = exc
        graph_timer.record()

    with timer.stage("embed"):
        vectors = embed_batch_cached(
            emb, [content, *(ent.name for ent in extracted)], tenant_id=tenant_id
        )
    turn_vec = vectors[content]
    # GAM semantic boundary (§13): track the session's running topic before writing
    # this turn's memory, so a detected shift flushes the *prior* working buffer.
    if is_new and session_id is not None:
        with timer.stage("session"):
            _track_session_topic(
                db, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id,
                turn_vec=turn_vec, now=now,
            )

    mem_key = f"{key}-mem"
    memory = _memory_doc(
        mem_key, episode_key=key, content=content, turn_vec=turn_vec, is_working=is_working,
        expires_at=expires_at, session_id=session_id, agent_id=agent_id, tenant_id=tenant_id,
        emb=emb, prospective=prospective, now=now, event_time=event_time, turn_index=turn_index,
        pinned=pin,
    )
    with timer.stage("memory"):
        db.collection("memories").insert(memory, overwrite_mode="ignore", silent=True)
        if pin and not is_new:
            db.collection("memories").update(
                {"_key": mem_key, "pinned": True, "pinned_at": now}, silent=True)
    if pin:
        with timer.stage("pin"):
            _enforce_pin_capacity(db, tenant_id=tenant_id, agent_id=agent_id, now=now)

    if is_new and is_working:
        _enforce_working_capacity(db, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id)

    if extract_error is not None:
        raise extract_error
    entity_ids: list[str] = []
    if extractor is not None and extracted:
        with timer.stage("entities"):
            entity_ids = write_entities(
                db,
                memory_key=mem_key,
                episode_key=key,
                content=content,
                tenant_id=tenant_id,
                agent_id=agent_id,
                extractor=extractor,
                embedder=emb,
                source_reliability=source_reliability,
                extracted=extracted,
                vectors=vectors,
            )

    timer.record()
    return StoreResult(episode_id=key, memory_ids=[mem_key], entity_ids=entity_ids)
