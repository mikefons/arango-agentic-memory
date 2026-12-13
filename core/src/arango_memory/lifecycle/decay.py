"""Episodic memory decay (DESIGN.md §11).

Time since last access is used two ways:
  - **At retrieval** — `recency_boost` is a bounded ranking multiplier (±weight/2), so
    freshness breaks ties between similarly relevant memories without outvoting relevance
    (see `retrieve.search`).
  - **A scheduled sweep** — `decay_sweep` soft-deprecates (sets `invalid_at`) memories
    that a newer statement superseded (§12, GX-2) and that nobody has read since. Age alone
    never retires a memory: an old fact can still be the current one. Never deletes.

Spaced repetition lives on the read path (retrieval resets `accessed_at`), so reading a
memory restarts its clock for both.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..models import utcnow_iso
from ..telemetry import metrics


def _age_days(accessed_at: str, now: str) -> float:
    start = datetime.fromisoformat(accessed_at)
    end = datetime.fromisoformat(now)
    return max((end - start).total_seconds() / 86400.0, 0.0)


def recency_boost(accessed_at: str, now: str, weight: float, horizon_days: float) -> float:
    """Bounded recency: 1 + weight·(f − ½), f falling linearly from 1 (just read) to 0 at
    `horizon_days`. Keep in step with `retrieve.search._recency_aql`."""
    fresh = min(1.0, max(0.0, 1.0 - _age_days(accessed_at, now) / horizon_days))
    return 1.0 + weight * (fresh - 0.5)


# Superseded, then unread for `@days`: both the last read and the supersession are older
# than the cutoff, so a statement superseded yesterday isn't retired for old unread time. The
# successor must still be live — if it was forgotten, the old statement is current again.
_STALE = """
FOR m IN memories
  {tenant}FILTER m.type == "episodic" AND m.invalid_at == null AND m.pinned != true
     AND m.superseded_by != null
     AND DATE_DIFF(NOT_NULL(m.accessed_at, @now), @now, "s") / 86400.0 >= @days
     AND DATE_DIFF(NOT_NULL(m.superseded_at, @now), @now, "s") / 86400.0 >= @days
  LET successor = DOCUMENT("memories", m.superseded_by)
  FILTER successor != null AND successor.invalid_at == null
  {action}
"""
_DEPRECATE = "UPDATE m WITH { invalid_at: @now } IN memories\n  RETURN 1"


def decay_sweep(
    db: StandardDatabase,
    *,
    after_days: float,
    tenant_id: str | None = None,
    dry_run: bool = False,
) -> int:
    """Soft-deprecate superseded episodic memories unread for `after_days`. Returns count.

    Only memories with a live successor qualify (supersession, §12, is opt-in, so with it
    off nothing is retired). Pinned memories are never swept. `tenant_id=None` sweeps every
    tenant. `dry_run` counts without changing anything.
    """
    now = utcnow_iso()
    bind_vars: dict[str, Any] = {"now": now, "days": after_days}
    tenant = ""
    if tenant_id is not None:
        tenant = "FILTER m.tenant_id == @tenant\n  "
        bind_vars["tenant"] = tenant_id
    query = _STALE.format(tenant=tenant, action="RETURN 1" if dry_run else _DEPRECATE)
    cursor = cast(Cursor, db.aql.execute(query, bind_vars=bind_vars))
    matched = len(list(cursor))
    if not dry_run:
        metrics.emit("decay", pruned=matched)
    return matched


def reset_access(db: StandardDatabase, memory_keys: list[str]) -> None:
    """Spaced repetition: mark retrieved memories accessed now (Δt → 0)."""
    if not memory_keys:
        return
    now = utcnow_iso()
    bind_vars: dict[str, Any] = {"keys": memory_keys, "now": now}
    db.aql.execute(
        """
        FOR k IN @keys
          LET doc = DOCUMENT(memories, k)
          FILTER doc != null
          UPDATE doc WITH { accessed_at: @now, access_count: (doc.access_count || 1) + 1 }
            IN memories
          // Concurrent reads of one memory race here; losing an access bump is fine.
          OPTIONS { ignoreErrors: true }
        """,
        bind_vars=bind_vars,
    )
