"""Episodic memory decay (DESIGN.md §11).

Time since last access is used two ways:
  - **At retrieval** — `recency_boost` is a bounded ranking multiplier (±weight/2), so
    freshness breaks ties between similarly relevant memories without outvoting relevance
    (see `retrieve.search`).
  - **A scheduled sweep** — `decay_sweep` soft-deprecates (sets `invalid_at`)
    memories whose effective strength has fallen below a floor. Never deletes.

Spaced repetition lives on the read path (retrieval resets `accessed_at`), so a
retrieved memory's Δt → 0 and its strength recovers.
"""

from __future__ import annotations

import math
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


def effective_strength(
    strength: float, accessed_at: str, now: str, lambda_per_day: float
) -> float:
    """Ebbinghaus-style decay: base strength × exp(-λ · days since last access)."""
    return strength * math.exp(-lambda_per_day * _age_days(accessed_at, now))


def recency_boost(accessed_at: str, now: str, weight: float, horizon_days: float) -> float:
    """Bounded recency: 1 + weight·(f − ½), f falling linearly from 1 (just read) to 0 at
    `horizon_days`. Keep in step with `retrieve.search._recency_aql`."""
    fresh = min(1.0, max(0.0, 1.0 - _age_days(accessed_at, now) / horizon_days))
    return 1.0 + weight * (fresh - 0.5)


_STALE = """
FOR m IN memories
  {tenant}FILTER m.type == "episodic" AND m.invalid_at == null AND m.pinned != true
  LET age_days = DATE_DIFF(m.accessed_at, @now, "s") / 86400.0
  LET eff = m.strength * EXP(@neg_lam * age_days)
  FILTER eff < @floor
  {action}
"""
_DEPRECATE = "UPDATE m WITH { invalid_at: @now } IN memories\n  RETURN 1"


def decay_sweep(
    db: StandardDatabase,
    *,
    lambda_per_day: float,
    floor: float,
    tenant_id: str | None = None,
    dry_run: bool = False,
) -> int:
    """Soft-deprecate episodic memories below the strength floor. Returns count.

    Pinned memories are never swept. `tenant_id=None` sweeps every tenant. `dry_run` counts
    without changing anything.
    """
    now = utcnow_iso()
    bind_vars: dict[str, Any] = {"now": now, "neg_lam": -lambda_per_day, "floor": floor}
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
