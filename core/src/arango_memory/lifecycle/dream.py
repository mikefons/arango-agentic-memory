"""Consolidation / Dream State (DESIGN.md §13).

A threshold-driven pass (the GAM session-topic trigger is deferred). It reviews
entities that are flagged (`needs_review`) or well-attested (`mention_count ≥
threshold`):
  - **Conflict confirmation** — a flagged entity is reviewed against its
    `conflict_with` target; a confirmed contradiction is superseded (§12),
    a false alarm just clears the flag. Names that state different amounts
    ("$2M annually", "$1.4M") are always a false alarm, without asking the model.
  - **Distillation** — a well-attested entity gets a one-sentence summary from
    the memories that mention it, and is marked consolidated.

Two phases: decide everything first, then a **circuit breaker** halts the whole
run (applies nothing) if too large a fraction would be deprecated — a poisoning
safeguard. It's a callable pass (tested directly); scheduling is an ops concern.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..config import settings
from ..generation import Generator, get_generator
from ..models import utcnow_iso
from ..telemetry import metrics
from ..telemetry.logging import logger
from .conflict import supersede
from .observations import run_observations
from .short_forms import merge_short_forms
from .supersession import run_supersession

_CONFLICT_SYSTEM = (
    "Two entities were flagged as similar. Decide if they are the SAME real-world "
    "entity (a duplicate/contradiction) or genuinely DISTINCT. "
    "Reply with exactly CONTRADICTS or DISTINCT."
)
_DISTILL_SYSTEM = (
    "Summarize what is known about this entity in one concise sentence, based only "
    "on the provided memories. No preamble."
)

# "$1.4M", "$400,000", "€2 billion"; "84%", "22 percent"
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_MONEY = re.compile(
    rf"([$€£¥])\s*({_NUMBER})(?:\s*(k|thousand|mm|mn|m|million|bn|b|billion|tn|t|trillion)\b)?",
    re.IGNORECASE,
)
_PERCENT = re.compile(rf"({_NUMBER})\s*(?:%|percent\b)", re.IGNORECASE)
_SCALE = {"k": 10**3, "t": 10**12, "m": 10**6, "b": 10**9, "thousand": 10**3}

_CANDIDATES = """
FOR e IN entities
  FILTER e.tenant_id == @tenant_id AND e.invalid_at == null
  FILTER e.needs_review == true OR e.mention_count >= @threshold
  RETURN e
"""

# Most recent first (event time, else write time), capped — an entity mentioned by
# thousands of memories must not become one unbounded distillation prompt.
_MENTIONING = """
FOR m IN 1..1 INBOUND @entity_id mentions
  FILTER m.invalid_at == null
  SORT NOT_NULL(m.event_time, m.created_at) DESC
  LIMIT @limit
  RETURN m.text
"""


@dataclass
class DreamResult:
    reviewed: int = 0
    superseded: int = 0
    consolidated: int = 0
    cleared: int = 0
    breaker_tripped: bool = False
    memories_superseded: int = 0  # GX-2 memory-level links (FACT_SUPERSESSION)
    merged: int = 0  # short names merged into longer ones (MERGE_SHORT_FORMS)
    observations: int = 0  # observations written (OBSERVATIONS)


def _different_community(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True only when both entities carry a community label and they differ."""
    ca, cb = a.get("community"), b.get("community")
    return ca is not None and cb is not None and ca != cb


def _amounts(name: str) -> set[tuple[str, Decimal]]:
    """The sums of money and percentages in a name, as (unit, value)."""
    found = {("%", _decimal(number)) for number in _PERCENT.findall(name)}
    for symbol, number, scale in _MONEY.findall(name):
        word = scale.lower()
        factor = _SCALE.get(word) or _SCALE.get(word[:1]) or 1
        found.add((symbol, _decimal(number) * factor))
    return found


def _decimal(number: str) -> Decimal:
    return Decimal(number.replace(",", ""))


def _different_amounts(a: str, b: str) -> bool:
    """True when both names state an amount and have none in common. The conflict check sees
    only the names, and took "$2M annually" and "$1.4M" for one entity."""
    in_a, in_b = _amounts(a), _amounts(b)
    return bool(in_a and in_b) and in_a.isdisjoint(in_b)


def _complete_all(gen: Generator, calls: list[tuple[str, str]]) -> list[str]:
    """Replies to (system, prompt) calls, in order. The first call that fails raises."""
    if not calls:
        return []
    with ThreadPoolExecutor(max_workers=min(settings.dream_concurrency, len(calls))) as executor:
        return list(executor.map(lambda call: gen.complete(call[1], system=call[0]), calls))


def run_dream_state(
    db: StandardDatabase,
    *,
    tenant_id: str,
    generator: Generator | None = None,
    mention_threshold: int | None = None,
    breaker_threshold: float | None = None,
) -> DreamResult:
    """Review flagged / well-attested entities for one tenant. Returns a summary."""
    gen = generator or get_generator()
    threshold = (
        mention_threshold
        if mention_threshold is not None
        else settings.consolidation_mention_threshold
    )
    breaker = (
        breaker_threshold
        if breaker_threshold is not None
        else settings.dream_breaker_threshold
    )

    # GX-2: independent of the entity review below (and of its breaker — it hides nothing).
    linked = (
        run_supersession(db, tenant_id=tenant_id, generator=gen).superseded
        if settings.fact_supersession else 0
    )

    # Before the review, so it sees (and summarises) the merged entities. No model call.
    merged = 0
    if settings.merge_short_forms:
        merged = merge_short_forms(db, tenant_id=tenant_id)
        # Logged here, so a later failing model call doesn't lose the count.
        logger.info("short names merged", extra={"merged": merged})

    # After the merge, so subjects use the merged entities. Independent of the breaker below.
    observed = (
        run_observations(
            db, tenant_id=tenant_id, generator=gen, mention_threshold=threshold).written
        if settings.observations else 0
    )

    bind: dict[str, Any] = {"tenant_id": tenant_id, "threshold": threshold}
    candidates = list(cast(Cursor, db.aql.execute(_CANDIDATES, bind_vars=bind)))
    if not candidates:
        return DreamResult(memories_superseded=linked, merged=merged, observations=observed)

    supersessions: list[tuple[str, str]] = []  # (new_key, old_key)
    clears: list[str] = []
    summaries: list[tuple[str, str]] = []

    # Read everything first, on this thread: the database handle isn't shared with the pool.
    conflicts: list[tuple[dict[str, Any], dict[str, Any]]] = []  # (entity, target)
    to_distill: list[tuple[str, str]] = []  # (key, prompt)
    for entity in candidates:
        key = entity["_key"]
        if entity.get("needs_review") and entity.get("conflict_with"):
            target = cast(
                "dict[str, Any] | None", db.collection("entities").get(entity["conflict_with"])
            )
            if target is None or target.get("invalid_at") is not None:
                clears.append(key)  # nothing left to resolve against
            elif _different_amounts(entity["name"], target["name"]):
                clears.append(key)
            elif _different_community(entity, target):
                # Community detection (§9/§13): two entities in structurally
                # distinct clusters are unlikely to be the same real-world thing,
                # so skip the LLM confirm + supersede. No-op when either is
                # unlabeled (no community pass run yet) → preserves prior behavior.
                pass
            else:
                conflicts.append((entity, target))

        if entity.get("mention_count", 0) >= threshold:
            mention_bind: dict[str, Any] = {
                "entity_id": entity["_id"], "limit": settings.dream_distill_max_mentions,
            }
            texts = list(
                cast(Cursor, db.aql.execute(_MENTIONING, bind_vars=mention_bind))
            )
            to_distill.append((key, "\n".join(f"- {t}" for t in texts)))

    replies = _complete_all(gen, [
        *((_CONFLICT_SYSTEM, f"A: {e['name']}\nB: {t['name']}") for e, t in conflicts),
        *((_DISTILL_SYSTEM, prompt) for _, prompt in to_distill),
    ])

    for (entity, target), reply in zip(conflicts, replies[:len(conflicts)], strict=True):
        if reply.strip().upper().startswith("CONTRADICTS"):
            # Tiebreaker (§12): the better-attested entity survives; the
            # weaker one is superseded. Belief, then mention_count.
            e_score = (entity.get("belief", 0.0), entity.get("mention_count", 0))
            t_score = (target.get("belief", 0.0), target.get("mention_count", 0))
            if t_score > e_score:
                supersessions.append((target["_key"], entity["_key"]))  # target wins
            else:
                supersessions.append((entity["_key"], target["_key"]))  # entity wins
        else:
            clears.append(entity["_key"])
    for (key, _), reply in zip(to_distill, replies[len(conflicts):], strict=True):
        if summary := reply.strip():
            summaries.append((key, summary))

    reviewed = len(candidates)
    if reviewed and len(supersessions) / reviewed > breaker:
        metrics.emit("consolidation", promoted=0, superseded=0, cleared=0, breaker_tripped=True)
        return DreamResult(
            reviewed=reviewed, breaker_tripped=True, memories_superseded=linked, merged=merged,
            observations=observed)

    now = utcnow_iso()
    entities = db.collection("entities")
    for new_key, old_key in supersessions:
        supersede(db, tenant_id=tenant_id, new_key=new_key, old_key=old_key)
        entities.update({"_key": new_key, "needs_review": False})
    for key in clears:
        entities.update({"_key": key, "needs_review": False})
    for key, summary in summaries:
        entities.update({"_key": key, "summary": summary, "consolidated_at": now})

    metrics.emit(
        "consolidation",
        promoted=len(summaries),
        superseded=len(supersessions),
        cleared=len(clears),
        breaker_tripped=False,
    )
    return DreamResult(
        reviewed=reviewed,
        superseded=len(supersessions),
        consolidated=len(summaries),
        cleared=len(clears),
        memories_superseded=linked,
        merged=merged,
        observations=observed,
    )
