"""Durable write queue (DESIGN.md §15).

The adapter enqueues an idempotency-keyed write intent and returns immediately;
a worker **claims** an intent, commits it to ArangoDB, then **acks** it (see
`worker.py`). The claim→ack contract (not a destructive `pop`) is what makes
durability possible: a crash between claim and ack leaves the intent leased, so a
durable backend can redeliver it — commits are idempotency-keyed, so at-least-once
delivery never duplicates. The `WriteQueue` Protocol is the seam a durable backend
(ArangoDB, then Redis/SQS) slots into without touching callers; `InProcessQueue`
is the in-memory default (fast, zero-config; loses unacked work on process death).
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import threading
import uuid
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..client import DatabasePool
from ..config import settings
from ..models import idempotency_key, utcnow_iso
from ..repeats import new_op
from ..schema.collections import WRITE_QUEUE_COLLECTION
from ..security.redact import redact_regex, redact_value


@dataclass(frozen=True)
class WriteIntent:
    """One queued store request. Carries everything `store()` needs to commit."""

    content: str
    tenant_id: str
    agent_id: str
    session_id: str | None = None
    turn_index: int = 0
    source_reliability: float = 1.0
    memory_type: str = "episodic"
    event_time: str | None = None
    pin: bool = False
    attempts: int = 0

    def __post_init__(self) -> None:
        # Redacted before it can reach the queue or a dead letter (§17); the key below and
        # the one `store()` derives therefore agree.
        if settings.redact_pii:
            object.__setattr__(self, "content", redact_regex(self.content))

    @property
    def key(self) -> str:
        return idempotency_key(
            tenant_id=self.tenant_id,
            agent_id=self.agent_id,
            session_id=self.session_id,
            content=self.content,
            turn_index=self.turn_index,
        )

    def retried(self) -> WriteIntent:
        """A copy with the attempt counter bumped."""
        return WriteIntent(
            content=self.content,
            tenant_id=self.tenant_id,
            agent_id=self.agent_id,
            session_id=self.session_id,
            turn_index=self.turn_index,
            source_reliability=self.source_reliability,
            memory_type=self.memory_type,
            event_time=self.event_time,
            pin=self.pin,
            attempts=self.attempts + 1,
        )


@dataclass(frozen=True)
class StepIntent:
    """A queued procedural-memory (tool-trace) write (DESIGN.md §5, §11)."""

    tool_name: str
    arguments: dict[str, Any]
    outcome: str
    tenant_id: str
    agent_id: str
    pattern_summary: str = ""
    source_memory_key: str | None = None
    prev_step_key: str | None = None

    def __post_init__(self) -> None:
        if settings.redact_pii:
            object.__setattr__(self, "arguments", redact_value(self.arguments))
            object.__setattr__(self, "pattern_summary", redact_regex(self.pattern_summary))

    @property
    def key(self) -> str:
        raw = f"{self.tenant_id}\x1f{self.agent_id}\x1f{self.tool_name}\x1f{self.outcome}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


Intent = WriteIntent | StepIntent


@dataclass(frozen=True)
class Claim:
    """A leased intent: the work plus an opaque `handle` the backend acks/nacks by."""

    intent: Intent
    handle: str


class WriteQueue(Protocol):
    def enqueue(self, intent: Intent) -> None: ...
    def enqueue_many(self, intents: Sequence[Intent]) -> None: ...
    def claim(self) -> Claim | None: ...
    def claim_many(self, limit: int) -> list[Claim]: ...  # up to `limit`, oldest first
    def ack(self, claim: Claim) -> None: ...
    def ack_many(self, claims: Sequence[Claim]) -> None: ...
    def nack(self, claim: Claim) -> None: ...
    # Forget/purge (§17). `discard` drops a subject's unclaimed intents and returns how many,
    # plus the handles a worker still holds; `claimed` returns those of `handles` still held,
    # dropping any released since, so nothing of the subject commits once it returns [].
    def discard(self, tenant_id: str, agent_id: str | None) -> tuple[int, list[str]]: ...
    def claimed(self, handles: Sequence[str]) -> list[str]: ...
    def __len__(self) -> int: ...  # pending (unclaimed) intents
    def pending_count(self, tenant_id: str) -> int: ...  # not-yet-acked for a tenant


class InProcessQueue:
    """Thread-safe FIFO queue with in-memory leasing (claim → ack/nack)."""

    def __init__(self) -> None:
        self._pending: deque[Intent] = deque()
        self._inflight: dict[str, Intent] = {}
        self._released: dict[str, Intent] = {}  # nacked, by their old handle
        self._handles = itertools.count()
        self._lock = threading.Lock()

    def enqueue(self, intent: Intent) -> None:
        with self._lock:
            self._pending.append(intent)

    def enqueue_many(self, intents: Sequence[Intent]) -> None:
        if not intents:
            return
        with self._lock:
            self._pending.extend(intents)

    def claim(self) -> Claim | None:
        with self._lock:
            if not self._pending:
                return None
            intent = self._pending.popleft()
            handle = str(next(self._handles))
            self._inflight[handle] = intent
            return Claim(intent=intent, handle=handle)

    def claim_many(self, limit: int) -> list[Claim]:
        with self._lock:
            claims: list[Claim] = []
            while self._pending and len(claims) < limit:
                intent = self._pending.popleft()
                handle = str(next(self._handles))
                self._inflight[handle] = intent
                claims.append(Claim(intent=intent, handle=handle))
            return claims

    def ack(self, claim: Claim) -> None:
        with self._lock:
            self._inflight.pop(claim.handle, None)

    def ack_many(self, claims: Sequence[Claim]) -> None:
        with self._lock:
            for claim in claims:
                self._inflight.pop(claim.handle, None)

    def nack(self, claim: Claim) -> None:
        """Release a leased intent back to the front of the queue (e.g. on shutdown)."""
        with self._lock:
            if self._inflight.pop(claim.handle, None) is not None:
                self._pending.appendleft(claim.intent)
                self._released[claim.handle] = claim.intent

    def discard(self, tenant_id: str, agent_id: str | None) -> tuple[int, list[str]]:
        with self._lock:
            kept = deque(i for i in self._pending if not _is_subject(i, tenant_id, agent_id))
            dropped = len(self._pending) - len(kept)
            self._pending = kept
            held = [h for h, i in self._inflight.items() if _is_subject(i, tenant_id, agent_id)]
            return dropped, held

    def claimed(self, handles: Sequence[str]) -> list[str]:
        with self._lock:
            # `nack` puts a released intent back under no handle; remember it to drop it
            for handle in handles:
                released = self._released.pop(handle, None)
                if released is not None and released in self._pending:
                    self._pending.remove(released)
            return [h for h in handles if h in self._inflight]

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)

    def pending_count(self, tenant_id: str) -> int:
        """Not-yet-acked intents for a tenant: unclaimed + in-flight (the flush barrier
        must not return while an intent is still mid-commit)."""
        with self._lock:
            pending = sum(1 for i in self._pending if i.tenant_id == tenant_id)
            inflight = sum(1 for i in self._inflight.values() if i.tenant_id == tenant_id)
            return pending + inflight


def _is_subject(intent: Intent, tenant_id: str, agent_id: str | None) -> bool:
    return intent.tenant_id == tenant_id and agent_id in (None, intent.agent_id)


def _to_intent(kind: str, data: dict[str, Any]) -> Intent:
    return StepIntent(**data) if kind == "step" else WriteIntent(**data)


# Claim the oldest free (unleased or lease-expired) intent and lease it, atomically.
# OPTIONS{exclusive} serialises claims so two workers can't grab the same intent. A claim the
# driver sent twice (`repeats`) takes the same intents again, found by @op, instead of leasing
# more and leaving the first ones to wait out their lease.
_CLAIM = """
FOR d IN @@coll
  FILTER d.leased_until == null OR d.leased_until < @now OR d.claim_op == @op
  SORT d.enqueued_at
  LIMIT 1
  UPDATE d WITH { leased_until: @lease_until, claim_op: @op } IN @@coll OPTIONS { exclusive: true }
  RETURN NEW
"""

# Same lease, for a batch: the `limit` oldest free intents in one round trip.
_CLAIM_MANY = """
FOR d IN @@coll
  FILTER d.leased_until == null OR d.leased_until < @now OR d.claim_op == @op
  SORT d.enqueued_at
  LIMIT @limit
  UPDATE d WITH { leased_until: @lease_until, claim_op: @op } IN @@coll OPTIONS { exclusive: true }
  RETURN NEW
"""

# Ack a batch in one round trip; an already-removed key is not an error (acks are idempotent).
_ACK_MANY = """
FOR k IN @keys
  REMOVE k IN @@coll OPTIONS { ignoreErrors: true }
"""

# Persist a batch of write intents in one round trip; transport resends hit the same `_key`.
_ENQUEUE_MANY = """
FOR doc IN @docs
  INSERT doc INTO @@coll OPTIONS { overwriteMode: "ignore" }
"""

_PENDING = """
RETURN LENGTH(
  FOR d IN @@coll FILTER d.leased_until == null OR d.leased_until < @now RETURN 1
)
"""

# Not-yet-acked intents for one tenant. A doc existing at all means unacked (ack
# deletes it), regardless of lease state — so pending + in-flight both count.
_PENDING_TENANT = """
RETURN LENGTH(
  FOR d IN @@coll FILTER d.intent.tenant_id == @tenant RETURN 1
)
"""

# A subject's intents no worker holds. `exclusive` serialises this with `_CLAIM`.
_DISCARD = """
FOR d IN @@coll
  FILTER d.intent.tenant_id == @tenant
     AND (@agent == null OR d.intent.agent_id == @agent)
  FILTER d.leased_until == null OR d.leased_until < @now
  REMOVE d IN @@coll OPTIONS { exclusive: true, ignoreErrors: true }
  RETURN 1
"""

_HELD = """
FOR d IN @@coll
  FILTER d.intent.tenant_id == @tenant
     AND (@agent == null OR d.intent.agent_id == @agent)
  FILTER d.leased_until != null AND d.leased_until >= @now
  RETURN d._key
"""

_DROP_RELEASED = """
FOR d IN @@coll
  FILTER d._key IN @keys AND (d.leased_until == null OR d.leased_until < @now)
  REMOVE d IN @@coll OPTIONS { exclusive: true, ignoreErrors: true }
"""

_STILL_HELD = """
FOR d IN @@coll
  FILTER d._key IN @keys AND d.leased_until != null AND d.leased_until >= @now
  RETURN d._key
"""


class ArangoQueue:
    """Durable write queue backed by a `write_intents` collection (DESIGN.md §15).

    Survives restarts: `enqueue` persists, `claim` leases (so a crash between claim
    and ack lets the lease expire and the intent redeliver), `ack` deletes, `nack`
    releases. Every call leases a handle, so request threads (enqueue) and the worker
    thread (claim/ack) never drive one connection at once. Given a `DatabasePool` they
    run in parallel; given a single handle they take turns. Claims are atomic in the
    database either way.
    """

    def __init__(self, db: StandardDatabase | DatabasePool, *, lease_seconds: int) -> None:
        self._pool = db if isinstance(db, DatabasePool) else DatabasePool(lambda: db, 1)
        self._lease_seconds = lease_seconds

    def enqueue(self, intent: Intent) -> None:
        doc = {
            "_key": uuid.uuid4().hex,
            "kind": "step" if isinstance(intent, StepIntent) else "write",
            "intent": dataclasses.asdict(intent),
            "enqueued_at": utcnow_iso(),
            "leased_until": None,
        }
        with self._pool.lease() as db:
            # a resent insert (`transport`) finds its own document: not an error
            db.collection(WRITE_QUEUE_COLLECTION).insert(
                doc, overwrite_mode="ignore", silent=True)

    def enqueue_many(self, intents: Sequence[Intent]) -> None:
        if not intents:
            return
        base = datetime.fromisoformat(utcnow_iso())
        docs = [
            {
                "_key": uuid.uuid4().hex,
                "kind": "step" if isinstance(intent, StepIntent) else "write",
                "intent": dataclasses.asdict(intent),
                # Preserve caller order when `_CLAIM_MANY` sorts by `enqueued_at`.
                "enqueued_at": (base + timedelta(microseconds=i)).isoformat(),
                "leased_until": None,
            }
            for i, intent in enumerate(intents)
        ]
        bind: dict[str, Any] = {"@coll": WRITE_QUEUE_COLLECTION, "docs": docs}
        with self._pool.lease() as db:
            db.aql.execute(_ENQUEUE_MANY, bind_vars=bind)

    def claim(self) -> Claim | None:
        now = utcnow_iso()
        lease_until = (
            datetime.fromisoformat(now) + timedelta(seconds=self._lease_seconds)
        ).isoformat()
        bind: dict[str, Any] = {
            "@coll": WRITE_QUEUE_COLLECTION, "now": now, "lease_until": lease_until,
            "op": new_op(),
        }
        with self._pool.lease() as db:
            rows = list(cast(Cursor, db.aql.execute(_CLAIM, bind_vars=bind)))
        if not rows:
            return None
        doc = rows[0]
        return Claim(intent=_to_intent(doc["kind"], doc["intent"]), handle=doc["_key"])

    def claim_many(self, limit: int) -> list[Claim]:
        now = utcnow_iso()
        lease_until = (
            datetime.fromisoformat(now) + timedelta(seconds=self._lease_seconds)
        ).isoformat()
        bind: dict[str, Any] = {
            "@coll": WRITE_QUEUE_COLLECTION, "now": now, "lease_until": lease_until,
            "limit": limit, "op": new_op(),
        }
        with self._pool.lease() as db:
            rows = list(cast(Cursor, db.aql.execute(_CLAIM_MANY, bind_vars=bind)))
        return [Claim(intent=_to_intent(d["kind"], d["intent"]), handle=d["_key"]) for d in rows]

    def ack(self, claim: Claim) -> None:
        with self._pool.lease() as db:
            db.collection(WRITE_QUEUE_COLLECTION).delete(claim.handle, ignore_missing=True)

    def ack_many(self, claims: Sequence[Claim]) -> None:
        if not claims:
            return
        bind: dict[str, Any] = {
            "@coll": WRITE_QUEUE_COLLECTION, "keys": [c.handle for c in claims],
        }
        with self._pool.lease() as db:
            db.aql.execute(_ACK_MANY, bind_vars=bind)

    def nack(self, claim: Claim) -> None:
        with self._pool.lease() as db:
            db.collection(WRITE_QUEUE_COLLECTION).update(
                {"_key": claim.handle, "leased_until": None}, silent=True
            )

    def discard(self, tenant_id: str, agent_id: str | None) -> tuple[int, list[str]]:
        bind: dict[str, Any] = {
            "@coll": WRITE_QUEUE_COLLECTION, "tenant": tenant_id, "agent": agent_id,
            "now": utcnow_iso(),
        }
        with self._pool.lease() as db:
            dropped = len(list(cast(Cursor, db.aql.execute(_DISCARD, bind_vars=bind))))
            held = list(cast(Cursor, db.aql.execute(_HELD, bind_vars=bind)))
        return dropped, held

    def claimed(self, handles: Sequence[str]) -> list[str]:
        if not handles:
            return []
        bind: dict[str, Any] = {
            "@coll": WRITE_QUEUE_COLLECTION, "keys": list(handles), "now": utcnow_iso(),
        }
        with self._pool.lease() as db:
            db.aql.execute(_DROP_RELEASED, bind_vars=bind)
            return list(cast(Cursor, db.aql.execute(_STILL_HELD, bind_vars=bind)))

    def __len__(self) -> int:
        bind: dict[str, Any] = {"@coll": WRITE_QUEUE_COLLECTION, "now": utcnow_iso()}
        with self._pool.lease() as db:
            rows = cast(Cursor, db.aql.execute(_PENDING, bind_vars=bind))
            return int(next(iter(rows)))

    def pending_count(self, tenant_id: str) -> int:
        bind: dict[str, Any] = {"@coll": WRITE_QUEUE_COLLECTION, "tenant": tenant_id}
        with self._pool.lease() as db:
            rows = cast(Cursor, db.aql.execute(_PENDING_TENANT, bind_vars=bind))
            return int(next(iter(rows)))
