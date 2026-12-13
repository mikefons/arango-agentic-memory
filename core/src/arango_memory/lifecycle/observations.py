"""Observations: beliefs drawn from several memories (DESIGN.md §13).

A Dream State pass (`OBSERVATIONS=true`) reads an agent's new memories by subject — the user
(first-person turns) and each well-attested entity — and asks the LLM for observations: a
preference, a dated list ("4 concerts in 2023: …"), or a change ("moved from Boston to Denver in
May 2023"). Each observation is stored as a `semantic` memory with `kind: "observation"`, so the
retrieval arms and the semantic tier serve it without new read code, and is linked to its
evidence by `evidence` edges and the `evidence` field; `proof_count` is the number of evidence
memories.

Rules:
- An observation belongs to one agent and only cites that agent's memories, so a caller who can
  read the observation can read all of its evidence.
- An item that cites no valid evidence is dropped.
- A refinement replaces a current observation: the old one gets `invalid_at` and `superseded_by`
  (kept for history, hidden from reads), and the new one inherits its evidence.
- Observations are never evidence for other observations.
- Forgetting a memory invalidates every observation that cites it (`security/forget.py`).

Incremental: a memory is stamped `observed_at` once every subject it belongs to has been
processed, so a later pass reads only new memories, next to the subject's current observations.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..config import settings
from ..embedding import Embedder, get_embedder
from ..embedding_cache import embed_batch_cached
from ..generation import Generator, get_generator
from ..models import display_event_time, utcnow_iso
from ..security.redact import redact_regex
from ..telemetry import metrics

USER_SUBJECT = "user"

_SYSTEM = (
    "You maintain observations about a subject from an assistant's memory of its conversations "
    "with a user. Later, questions will ask about the user's life across many conversations: "
    "how many of something, what they still have to do, what changed, what they prefer. Record "
    "every fact the user states about their own life, including passing remarks: possessions, "
    "purchases, errands and pending tasks, events attended, people, plans, "
    "routines, preferences and changes. Group related facts into one observation per kind, "
    "each item with its date (\"things the user still has to collect: a repaired watch "
    "(dropped off 2023-03-02), a library hold (ready 2023-03-09)\"). When a current "
    "observation is about the same kind of thing, extend it: write the full new version and set "
    "`replaces` to its label. Use only what the memories state; give dates as YYYY-MM-DD. What "
    "the assistant said matters only where the user took it up. Reply with JSON only: "
    "{\"observations\": [{\"text\": \"…\", \"evidence\": [memory numbers], \"replaces\": "
    "\"O1\" or null}]}. Every observation must cite the numbered memories it rests on. Reply "
    "{\"observations\": []} if there is nothing to add or change."
)
_MAX_TOKENS = 2048
_MAX_CHARS = 1500  # per memory in the prompt; long turns would dominate a call

# The user subject reads the user's own turns. Where the chat role is recorded (the episode's
# `message_type`: "user"/"human" from the harness and the LangChain adapters), that decides;
# otherwise first-person wording is the best guess. Wording alone let assistant replies ("I'd
# recommend…") in: in a smoke run they were 75% of the prompt text and 7% of cited evidence.
_USER_ROLES = frozenset({"user", "human"})
_FIRST_PERSON = re.compile(r"\b(I|I'm|I've|I'd|I'll|me|my|mine|myself)\b")

_UNOBSERVED = """
FOR m IN memories
  FILTER m.tenant_id == @tenant_id AND m.invalid_at == null AND m.type != "working"
     AND m.kind != "observation" AND m.observed_at == null
  SORT NOT_NULL(m.event_time, m.created_at), m.turn_index
  LET episode = m.source_episode_id == null ? null : DOCUMENT(episodes, m.source_episode_id)
  RETURN { key: m._key, text: m.text, agent_id: m.agent_id, event_time: m.event_time,
           created_at: m.created_at, embedding: m.embedding, role: episode.message_type }
"""

_SUBJECT_ENTITIES = """
FOR k IN @keys
  FOR e IN 1..1 OUTBOUND CONCAT('memories/', k) mentions
    FILTER e.invalid_at == null AND e.mention_count >= @threshold
    RETURN { memory: k, entity: e._key, name: e.name }
"""

# All of a subject's current observations (bounded); `_relevant` picks the ones shown.
_CURRENT = """
FOR o IN memories
  FILTER o.tenant_id == @tenant_id AND o.agent_id == @agent_id AND o.kind == "observation"
     AND o.subject == @subject AND o.invalid_at == null
  SORT o.proof_count DESC, o.created_at DESC
  LIMIT @pool
  RETURN { key: o._key, text: o.text, evidence: o.evidence, embedding: o.embedding,
           evidence_from: o.evidence_from, evidence_to: o.evidence_to }
"""
_CURRENT_POOL = 1000

_MARK_OBSERVED = """
FOR k IN @keys
  UPDATE { _key: k } WITH { observed_at: @now } IN memories OPTIONS { ignoreErrors: true }
"""


@dataclass
class ObservationResult:
    subjects: int = 0
    calls: int = 0
    written: int = 0
    replaced: int = 0
    unparsed: int = 0
    capped: bool = False


@dataclass(frozen=True)
class _Item:
    text: str
    evidence: list[int]
    replaces: str | None


def _when(row: dict[str, Any]) -> str:
    return cast(str, row.get("event_time") or row.get("created_at") or "")


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_CHARS else text[:_MAX_CHARS] + " …"


def _prompt(subject_name: str, current: list[dict[str, Any]], batch: list[dict[str, Any]]) -> str:
    lines = [f"Subject: {subject_name}", "", "Current observations:"]
    lines += [f"O{i}. {o['text']}" for i, o in enumerate(current, 1)] or ["(none)"]
    lines += ["", "New memories:"]
    for i, m in enumerate(batch, 1):
        when = display_event_time(m["event_time"]) if m.get("event_time") else ""
        lines.append(f"{i}. [{when}] {_clip(m['text'])}" if when else f"{i}. {_clip(m['text'])}")
    return "\n".join(lines)


def _parse(reply: str, n_memories: int, n_current: int) -> list[_Item] | None:
    """The reply's items, keeping only valid evidence; None if it isn't the JSON asked for."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(reply[start:end + 1])
    except json.JSONDecodeError:
        return None
    raw = data.get("observations") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return None
    items: list[_Item] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        evidence = sorted({
            e for e in entry.get("evidence") or []
            if isinstance(e, int) and not isinstance(e, bool) and 1 <= e <= n_memories
        })
        if not evidence:
            continue  # no evidence, no observation
        label = entry.get("replaces")
        label = label.strip() if isinstance(label, str) else ""
        valid = re.fullmatch(r"O\d+", label) and 1 <= int(label[1:]) <= n_current
        replaces = label if valid else None
        items.append(_Item(text.strip(), evidence, replaces))
    return items


def _relevant(
    current: list[dict[str, Any]], batch: list[dict[str, Any]], limit: int,
) -> list[dict[str, Any]]:
    """The `limit` current observations nearest to any memory in the batch (cosine), so the
    model sees the ones it may need to refine. A subject collects many observations; showing
    the best-attested ones instead left the matching one out and produced near-duplicates."""
    if len(current) <= limit:
        return current
    import numpy as np

    obs = [o for o in current if o.get("embedding")]
    mems = [m["embedding"] for m in batch if m.get("embedding")]
    if not obs or not mems:
        return current[:limit]
    a = np.asarray([o["embedding"] for o in obs], dtype=np.float32)
    b = np.asarray(mems, dtype=np.float32)
    a /= np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-12)
    b /= np.maximum(np.linalg.norm(b, axis=1, keepdims=True), 1e-12)
    best = (a @ b.T).max(axis=1)
    order = np.argsort(-best, kind="stable")[:limit]
    return [obs[int(i)] for i in order]


def _from_user(memory: dict[str, Any]) -> bool:
    role = memory.get("role")
    if isinstance(role, str) and role:
        return role.lower() in _USER_ROLES
    return bool(_FIRST_PERSON.search(memory["text"]))


def _obs_key(tenant_id: str, agent_id: str, subject: str, text: str) -> str:
    raw = f"{tenant_id}\x1f{agent_id}\x1f{subject}\x1f{text}"
    return "obs-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def _write(
    db: StandardDatabase, *, tenant_id: str, agent_id: str, subject: str, subject_name: str,
    item: _Item, batch: list[dict[str, Any]], current: list[dict[str, Any]], emb: Embedder,
) -> tuple[str, str | None]:
    """Store one observation and its evidence edges. Returns (key, replaced key or None)."""
    text = redact_regex(item.text) if settings.redact_pii else item.text
    cited = [batch[i - 1] for i in item.evidence]
    evidence = [m["key"] for m in cited]
    times = [t for t in (_when(m) for m in cited) if t]
    old = current[int(item.replaces[1:]) - 1] if item.replaces else None
    if old is not None:
        evidence = list(dict.fromkeys([*(old.get("evidence") or []), *evidence]))
        times += [t for t in (old.get("evidence_from"), old.get("evidence_to")) if t]
    now = utcnow_iso()
    key = _obs_key(tenant_id, agent_id, subject, text)
    vec = embed_batch_cached(emb, [text], tenant_id=tenant_id)[text]
    doc = {
        "_key": key, "idempotency_key": key, "text": text,
        "type": "semantic", "kind": "observation", "subject": subject,
        "subject_name": subject_name, "evidence": evidence, "proof_count": len(evidence),
        "evidence_from": min(times) if times else None,
        "evidence_to": max(times) if times else None,
        "event_time": max(times) if times else None,
        "strength": 1.0, "access_count": 1, "created_at": now, "accessed_at": now,
        "invalid_at": None, "expires_at": None, "session_id": None, "source_episode_id": None,
        "turn_index": None, "agent_id": agent_id, "tenant_id": tenant_id,
        "schema_version": "0.1.0", "embedding": vec, "embedding_model": emb.model,
        "embedding_version": emb.version, "prospective_queries": [],
        "pinned": False, "pinned_at": None,
        # Never fed back into this pass, and not a statement for fact supersession to compare.
        "observed_at": now, "supersession_checked_at": now,
    }
    db.collection("memories").insert(doc, overwrite_mode="ignore", silent=True)
    edges = db.collection("evidence")
    for target in evidence:
        edge_key = hashlib.sha256(f"{key}\x1f{target}".encode()).hexdigest()[:32]
        edges.insert(
            {"_key": edge_key, "_from": f"memories/{key}", "_to": f"memories/{target}",
             "tenant_id": tenant_id, "created_at": now},
            overwrite_mode="ignore", silent=True,
        )
    replaced = None
    if old is not None and old["key"] != key:
        db.collection("memories").update(
            {"_key": old["key"], "invalid_at": now, "superseded_by": key}, silent=True)
        replaced = old["key"]
    return key, replaced


def run_observations(
    db: StandardDatabase,
    *,
    tenant_id: str,
    generator: Generator | None = None,
    embedder: Embedder | None = None,
    mention_threshold: int | None = None,
) -> ObservationResult:
    """Write or refine observations from the tenant's new memories, agent by agent."""
    gen = generator or get_generator()
    emb = embedder or get_embedder()
    threshold = (
        mention_threshold if mention_threshold is not None
        else settings.consolidation_mention_threshold
    )
    result = ObservationResult()
    rows = list(cast(Cursor, db.aql.execute(_UNOBSERVED, bind_vars={"tenant_id": tenant_id})))
    if not rows:
        return result
    by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_agent[row["agent_id"]].append(row)

    for agent_id, memories in by_agent.items():
        # subject → (display name, memories in time order)
        groups: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        user = [m for m in memories if _from_user(m)]
        if user:
            groups[USER_SUBJECT] = ("the user", user)
        by_key = {m["key"]: m for m in memories}
        pos = {m["key"]: i for i, m in enumerate(memories)}
        link_bind: dict[str, Any] = {"keys": list(by_key), "threshold": threshold}
        links = cast(Cursor, db.aql.execute(_SUBJECT_ENTITIES, bind_vars=link_bind))
        for link in links:
            subject = f"entity:{link['entity']}"
            groups.setdefault(subject, (link["name"], []))[1].append(by_key[link["memory"]])
        for _, (_, members) in groups.items():
            members.sort(key=lambda m: (_when(m), pos[m["key"]]))

        pending: dict[str, int] = defaultdict(int)  # memory → subjects not yet processed
        for _, (_, members) in groups.items():
            for m in members:
                pending[m["key"]] += 1
        result.subjects += len(groups)

        for subject, (name, members) in groups.items():
            ok = True
            size = settings.observations_batch
            for start in range(0, len(members), size):
                if result.written >= settings.observations_max_per_run:
                    result.capped = True
                    ok = False
                    break
                batch = members[start:start + size]
                current_bind: dict[str, Any] = {
                    "tenant_id": tenant_id, "agent_id": agent_id, "subject": subject,
                    "pool": _CURRENT_POOL,
                }
                current = _relevant(
                    list(cast(Cursor, db.aql.execute(_CURRENT, bind_vars=current_bind))),
                    batch, settings.observations_max_current)
                result.calls += 1
                reply = gen.complete(
                    _prompt(name, current, batch), system=_SYSTEM, max_tokens=_MAX_TOKENS)
                items = _parse(reply, len(batch), len(current))
                if items is None:
                    result.unparsed += 1
                    ok = False
                    break
                replaced_now: set[str] = set()
                for item in items:
                    if result.written >= settings.observations_max_per_run:
                        result.capped = True
                        ok = False
                        break
                    if item.replaces and current[int(item.replaces[1:]) - 1]["key"] in replaced_now:
                        item = _Item(item.text, item.evidence, None)  # already replaced once
                    _, replaced = _write(
                        db, tenant_id=tenant_id, agent_id=agent_id, subject=subject,
                        subject_name=name, item=item, batch=batch, current=current, emb=emb)
                    result.written += 1
                    if replaced:
                        replaced_now.add(replaced)
                        result.replaced += 1
                if not ok:
                    break
            if ok:
                for m in members:
                    pending[m["key"]] -= 1

        done = [m["key"] for m in memories if pending[m["key"]] == 0]
        if done:
            db.aql.execute(_MARK_OBSERVED, bind_vars={"keys": done, "now": utcnow_iso()})

    metrics.emit(
        "observations", written=result.written, replaced=result.replaced,
        unparsed=result.unparsed, capped=result.capped,
    )
    return result
