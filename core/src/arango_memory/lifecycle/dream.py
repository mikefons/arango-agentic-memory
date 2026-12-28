"""Consolidation / Dream State (DESIGN.md §13).

A threshold-driven pass (the GAM session-topic trigger is deferred). It reviews
entities that are flagged (`needs_review`) or well-attested (`mention_count ≥
threshold`):
  - **Conflict confirmation** — a flagged entity is reviewed against its
    `conflict_with` target, with the latest memories that mention each. If they are
    one thing the weaker is merged into the other (§12), its links included; a false
    alarm just clears the flag. Names that state different amounts
    ("$2M annually", "$1.4M") are always a false alarm, without asking the model.
  - **Distillation** — a well-attested entity gets a one-sentence summary from
    the memories that mention it, and is marked consolidated. An entity whose memories
    haven't changed since its last summary is skipped.

Two phases: decide everything first, then a **circuit breaker** halts the whole
run (applies nothing) if too large a fraction would be deprecated — a poisoning
safeguard. A model call that fails costs only its own entity: the rest is applied, then the
error is raised, and the next run does what is left. It's a callable pass (tested directly);
scheduling is an ops concern.
"""

from __future__ import annotations

import hashlib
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
from .observations import run_observations
from .short_forms import merge_entities, merge_short_forms, settle
from .supersession import run_supersession

_CONFLICT_SYSTEM = (
    "Two names from one memory store look alike. Decide from the statements that use each one "
    "whether they are two names for one and the same thing, so that everything said about one is "
    "true of the other. They are DIFFERENT when one is a part, product, department, document, "
    "event or owner of the other, when both are of one kind but not the same one, or when they "
    "are two values of one measure. Merging two different things cannot be undone, so when the "
    "statements do not settle it, answer DIFFERENT. Reply with exactly SAME or DIFFERENT."
)
# The statements shown for each name in a conflict check: how many, and how much of each.
_CONFLICT_MENTIONS = 5
_CONFLICT_CHARS = 300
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

# Batched conflict-target resolution (follows one `merged_into` hop, drops retired targets).
_FETCH_TARGETS = """
FOR key IN @keys
  LET raw = DOCUMENT("entities", key)
  LET target = (raw != null AND raw.merged_into != null)
    ? DOCUMENT("entities", raw.merged_into)
    : raw
  FILTER target != null AND target.invalid_at == null
  RETURN { conflict_key: key, target: target }
"""

# Batched recent mentioning memories for a set of entity ids, most recent first.
_MENTIONING_MANY = """
FOR eid IN @entity_ids
  LET texts = (
    FOR m IN 1..1 INBOUND eid mentions
      FILTER m.invalid_at == null
      SORT NOT_NULL(m.event_time, m.created_at) DESC, m._key
      LIMIT @limit
      RETURN m.text
  )
  RETURN { id: eid, texts: texts }
"""

_CLEAR_FLAGS = """
FOR key IN @keys
  UPDATE key WITH { needs_review: false } IN entities
"""

_WRITE_SUMMARIES = """
FOR item IN @items
  UPDATE item.key WITH {
    summary: item.summary,
    summary_source: item.source,
    consolidated_at: @now
  } IN entities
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


def _fetch_targets(db: StandardDatabase, keys: list[str]) -> dict[str, dict[str, Any]]:
    """Resolve `conflict_with` keys in one round trip, following `merged_into`."""
    if not keys:
        return {}
    rows = cast(Cursor, db.aql.execute(_FETCH_TARGETS, bind_vars={"keys": keys}))
    return {row["conflict_key"]: row["target"] for row in rows}


def _mentioning_many(
    db: StandardDatabase, entity_ids: list[str], limit: int
) -> dict[str, list[str]]:
    """Fetch up to `limit` latest mentioning memories per entity id in one round trip."""
    if not entity_ids:
        return {}
    bind: dict[str, Any] = {"entity_ids": entity_ids, "limit": limit}
    rows = cast(Cursor, db.aql.execute(_MENTIONING_MANY, bind_vars=bind))
    return {row["id"]: row["texts"] for row in rows}


def _conflict_prompt(
    a: dict[str, Any], b: dict[str, Any], mentions_by_id: dict[str, list[str]]
) -> str:
    parts = []
    for letter, entity in (("A", a), ("B", b)):
        texts = mentions_by_id.get(entity["_id"], [])[:_CONFLICT_MENTIONS]
        lines = [f"- {t[:_CONFLICT_CHARS]}" for t in texts] or ["- (no statements)"]
        parts.append("\n".join([f"{letter}: {entity['name']} ({entity['label']})", *lines]))
    return "\n\n".join(parts)


def _source(gen: Generator, prompt: str) -> str:
    """Identifies everything a summary is made from: same source, no need to write it again."""
    raw = "\x1f".join((gen.model, _DISTILL_SYSTEM, prompt))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _complete_all(gen: Generator, calls: list[tuple[str, str]]) -> list[str | Exception]:
    """Replies to (system, prompt) calls, in order; the error in place of a call that failed."""
    if not calls:
        return []

    def complete(call: tuple[str, str]) -> str | Exception:
        try:
            return gen.complete(call[1], system=call[0])
        except Exception as exc:
            return exc

    with ThreadPoolExecutor(max_workers=min(settings.dream_concurrency, len(calls))) as executor:
        return list(executor.map(complete, calls))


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
    else:
        settle(db, tenant_id=tenant_id)  # finish merges an earlier run or a late write left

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

    merges: list[tuple[str, str]] = []  # (key, key it is merged into)
    clears: list[str] = []
    summaries: list[tuple[str, str, str]] = []  # (key, summary, source)

    # Read everything first, in batched queries (no N+1 round trips on remote DBs).
    conflict_keys = list({
        entity["conflict_with"]
        for entity in candidates
        if entity.get("needs_review") and entity.get("conflict_with")
    })
    targets_by_key = _fetch_targets(db, conflict_keys)

    conflict_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    distill_candidates: list[dict[str, Any]] = []
    needed_entity_ids: set[str] = set()
    for entity in candidates:
        key = entity["_key"]
        if entity.get("needs_review") and entity.get("conflict_with"):
            target = targets_by_key.get(entity["conflict_with"])
            if target is not None and target["_key"] == key:
                target = None
            if target is None:
                clears.append(key)  # nothing left to resolve against
            elif _different_amounts(entity["name"], target["name"]):
                clears.append(key)
            elif _different_community(entity, target):
                # Community detection (§9/§13): two entities in structurally
                # distinct clusters are unlikely to be the same real-world thing,
                # so skip the LLM confirm + merge. No-op when either is
                # unlabeled (no community pass run yet) → preserves prior behavior.
                pass
            else:
                conflict_pairs.append((entity, target))
                needed_entity_ids.add(entity["_id"])
                needed_entity_ids.add(target["_id"])

        if entity.get("mention_count", 0) >= threshold:
            distill_candidates.append(entity)
            needed_entity_ids.add(entity["_id"])

    mentions_limit = max(_CONFLICT_MENTIONS, settings.dream_distill_max_mentions)
    mentions_by_id = _mentioning_many(db, sorted(needed_entity_ids), mentions_limit)

    conflicts: list[tuple[dict[str, Any], dict[str, Any], str]] = [
        (entity, target, _conflict_prompt(entity, target, mentions_by_id))
        for entity, target in conflict_pairs
    ]
    to_distill: list[tuple[str, str, str]] = []  # (key, prompt, source)
    for entity in distill_candidates:
        texts = mentions_by_id.get(entity["_id"], [])[:settings.dream_distill_max_mentions]
        prompt = "\n".join(f"- {t}" for t in texts)
        source = _source(gen, prompt)
        unchanged = entity.get("summary") and entity.get("summary_source") == source
        if texts and not unchanged:
            to_distill.append((entity["_key"], prompt, source))

    replies = _complete_all(gen, [
        *((_CONFLICT_SYSTEM, prompt) for _, _, prompt in conflicts),
        *((_DISTILL_SYSTEM, prompt) for _, prompt, _ in to_distill),
    ])
    errors = [r for r in replies if isinstance(r, Exception)]
    if errors:
        logger.warning("dream model calls failed; applying the rest",
                       extra={"failed": len(errors), "calls": len(replies)})

    for (entity, target, _), reply in zip(conflicts, replies[:len(conflicts)], strict=True):
        if isinstance(reply, Exception):
            continue  # still flagged, so the next run asks again
        if reply.strip().upper().startswith("SAME"):
            # Tiebreaker (§12): the better-attested entity survives; the
            # weaker one is merged into it. Belief, then mention_count.
            e_score = (entity.get("belief", 0.0), entity.get("mention_count", 0))
            t_score = (target.get("belief", 0.0), target.get("mention_count", 0))
            if t_score > e_score:
                merges.append((entity["_key"], target["_key"]))
            else:
                merges.append((target["_key"], entity["_key"]))
        else:
            clears.append(entity["_key"])
    for (key, _, source), reply in zip(to_distill, replies[len(conflicts):], strict=True):
        if isinstance(reply, Exception):
            continue
        if getattr(reply, "truncated", False):  # half a sentence: keep the summary it has
            metrics.emit("degraded", op="distill", reason="truncated")
        elif summary := reply.strip():
            summaries.append((key, summary, source))

    reviewed = len(candidates)
    if reviewed and len(merges) / reviewed > breaker:
        metrics.emit("consolidation", promoted=0, superseded=0, cleared=0, breaker_tripped=True)
        if errors:
            raise errors[0]
        return DreamResult(
            reviewed=reviewed, breaker_tripped=True, memories_superseded=linked, merged=merged,
            observations=observed)

    now = utcnow_iso()
    # A pair left out here keeps its flag: the next run compares it with whichever entity
    # took the other side in.
    merges = merge_entities(db, tenant_id=tenant_id, pairs=merges) if merges else []
    asked = {(t["_key"], e["_key"]) for e, t, _ in conflicts}
    clear_keys = list(dict.fromkeys([
        *(into for key, into in merges if (key, into) in asked),
        *clears,
    ]))
    if clear_keys:
        db.aql.execute(_CLEAR_FLAGS, bind_vars={"keys": clear_keys})
    if summaries:
        db.aql.execute(
            _WRITE_SUMMARIES,
            bind_vars={
                "items": [
                    {"key": key, "summary": summary, "source": source}
                    for key, summary, source in summaries
                ],
                "now": now,
            },
        )

    metrics.emit(
        "consolidation",
        promoted=len(summaries),
        superseded=len(merges),
        cleared=len(clears),
        breaker_tripped=False,
    )
    if errors:
        raise errors[0]
    return DreamResult(
        reviewed=reviewed,
        superseded=len(merges),
        consolidated=len(summaries),
        cleared=len(clears),
        memories_superseded=linked,
        merged=merged,
        observations=observed,
    )
