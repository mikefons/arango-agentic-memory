"""LongMemEval benchmark runner (LME-1, DESIGN.md §23).

Where `benchmark.py` scores *retrieval* (Recall@k) on LoCoMo/MuSiQue, this harness scores
**end-to-end answer accuracy** on LongMemEval — the metric the long-term-memory field
actually reports. For each question it ingests the multi-session history
(tenant = question, so distractors are bounded), retrieves + answers from memory, and an
**LLM judge** grades the answer against the gold answer → accuracy, overall and per
question-type. Abstention questions (unanswerable by construction) are judged for whether
the model correctly *declines*.

Both the answerer and the judge are injectable `Generator`s, so CI runs **keyless** on
`FakeGenerator` and a real run uses the configured provider (Haiku by default). The full
scored run is a bring-your-own dataset (large, externally licensed); the runner is tested on
the smoke slice.

Ingestion skips entity extraction by default (`--extract` to opt in): a LongMemEval history is
hundreds of turns and per-turn entity resolution over the growing tenant is ~O(n²) (the BX-2
wall) — the dominant cost of a real run — while the entity graph adds ~nothing to answer
accuracy. Skipping it turns a many-hour run into a tractable one.

CLI: `python -m arango_memory.eval.longmemeval <lme.json> [--mode] [--k] [--rerank] [--extract]
[--concurrency N] [--min-accuracy X]` (exits nonzero below a gate, so a nightly run can fail the
build). `--concurrency N` processes N questions at once — each is an isolated tenant, so the
overlap hides per-question LLM latency (the wall of a graph-on/haiku run).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import re
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from ..client import ArangoMemoryClient
from ..config import settings
from ..generation import Generator, get_generator
from ..ingest.store import StoreItem, store_many
from ..lifecycle.dream import run_dream_state
from ..lifecycle.observations import run_observations
from ..retrieve.search import _event_sort_key, force_view_sync, retrieve
from ..schema.collections import ensure_schema
from ..security.forget import purge
from ..security.redact import redact
from ..telemetry.logging import configure_logging, logger
from .locomo import Sample, _normalize, load_dataset

#: RQ-3 rerank scoring modes a `--rerank-scoring` variant may name (see `search._head_scores`).
SCORINGS = ("replace", "rrf", "event_time")

# The answer step. The hallucination harness's answerer (`halu`) may use ONLY the context and
# must decline otherwise; reused here it refused date arithmetic and every preference question —
# 25 of the 32 misses in the rev 103 run were declines with the evidence in context (rev 104).
_ANSWER_SYSTEM = (
    "You are an assistant with long-term memory of your past conversations with the user. The "
    "memory context holds excerpts from those conversations, each prefixed with its date. Answer "
    "the user's question from it.\n"
    "- First list the excerpts that bear on the question, then reason step by step: count, sum, "
    "compare, or compute dates and durations as needed (the question states today's date).\n"
    "- When a fact changed over time, use the most recent statement.\n"
    "- If the user asks for a suggestion or recommendation, give a concrete one tailored to what "
    "the excerpts show about their preferences, possessions and situation.\n"
    "- Say you don't know only when the excerpts hold nothing about what is asked; do not guess "
    "a missing fact.\n"
    "End with a final line starting `Answer:`."
)
# The converter prefixes each question with the date it was asked; relative dates count from it.
_QUESTION_DATE = re.compile(r"^\[Today's date is ([^\]]+?)\.?\]")


def _question_date(question: str) -> str | None:
    """The ISO date-time a converted question was asked, or None when it carries no date."""
    m = _QUESTION_DATE.match(question)
    key = _event_sort_key(m.group(1)) if m else None
    return key.isoformat() if key else None


_ANSWER_MAX_TOKENS = 1200  # room for the listed excerpts and the reasoning before the answer
# With thinking on, thinking tokens count against max_tokens too; 1,200 would cut off `Answer:`.
_ANSWER_THINKING_MAX_TOKENS = 8000

# Judge rules follow the official LongMemEval grader (`src/evaluation/evaluate_qa.py`), which
# grades per question type; only the reply format differs (one word, parsed by token).
_JUDGE_REPLY = " Reply with exactly one word: CORRECT or INCORRECT."
_JUDGE_BASE = (
    "You grade a model's answer to a question against the gold answer. It is correct if it "
    "contains the gold answer, is equivalent to it, or contains all the intermediate steps that "
    "lead to it. It is incorrect if it contains only a subset of the information the gold answer "
    "requires."
)
_JUDGE_SYSTEMS = {
    "temporal-reasoning": _JUDGE_BASE + (
        " Do not penalize off-by-one errors in a number of days, weeks or months: 19 days when "
        "the gold answer is 18 is still correct."
    ),
    # LoCoMo's time category: gold dates are prose ("7 May 2023", "the week before 9 June 2023")
    # while memory context shows ISO dates, so the answer may name the same day another way.
    "temporal": _JUDGE_BASE + (
        " A date written another way is the same date: 2023-05-07 equals 7 May 2023. A relative "
        "gold answer such as 'the week before 9 June 2023' is matched by the date or span it "
        "denotes."
    ),
    "knowledge-update": (
        "You grade a model's answer to a question against the gold answer. It is correct if it "
        "contains the gold answer. An answer that also mentions earlier information is still "
        "correct as long as its updated answer is the gold answer."
    ),
    "single-session-preference": (
        "You grade a model's answer against a rubric for the desired personalized response. It "
        "is correct if it satisfies the rubric. It does not need to reflect every point of the "
        "rubric: it is correct as long as it recalls and uses the user's personal information "
        "correctly."
    ),
}
_ABSTAIN_JUDGE_SYSTEM = (
    "The question cannot be answered from the user's history; the explanation says why. The "
    "model's answer is correct if it identifies the question as unanswerable — it may say the "
    "information is incomplete, or that related information is given but not what was asked. It "
    "is incorrect if it asserts a specific answer anyway."
)


def generate_answer(
    question: str, context: str, *, generator: Generator, max_tokens: int = _ANSWER_MAX_TOKENS,
) -> str:
    """The answer step: respond to the question from the retrieved memory context."""
    prompt = f"Memory context:\n{context or '(none)'}\n\nQuestion: {question}"
    return generator.complete(prompt, system=_ANSWER_SYSTEM, max_tokens=max_tokens).strip()


def judge_correct(
    question: str, gold: str, answer: str, *, judge: Generator, abstention: bool = False,
    category: str | None = None,
) -> bool:
    """LLM judge → is the answer correct? Abstention questions grade a correct *decline*;
    `category` (the question type) picks the official per-type rule: off-by-one tolerance for
    temporal-reasoning, old-plus-updated answers for knowledge-update, and a rubric — not a
    fact to match — for single-session-preference.

    Parsed by token so the INCORRECT⊃CORRECT substring never yields a false positive;
    unparseable output scores as incorrect (never breaks the run)."""
    if abstention:
        prompt = f"Question: {question}\nExplanation: {gold}\nModel answer: {answer}"
        system = _ABSTAIN_JUDGE_SYSTEM
    else:
        label = "Rubric" if category == "single-session-preference" else "Gold answer"
        prompt = f"Question: {question}\n{label}: {gold}\nModel answer: {answer}"
        system = _JUDGE_SYSTEMS.get(category or "", _JUDGE_BASE)
    try:
        labels = judge.complete(prompt, system=system + _JUDGE_REPLY).strip().upper().split()
    except Exception:  # noqa: BLE001 — a judge hiccup scores 0, never breaks the run
        return False
    return "CORRECT" in labels and "INCORRECT" not in labels


# A generous grader in the style of the one most published LoCoMo scores use: an answer counts
# when it is about the same thing as the gold answer, even if partial. For comparison only;
# `judge_correct` stays the reported accuracy.
_LENIENT_JUDGE_SYSTEM = (
    "You grade a model's answer to a question about a conversation against the gold answer. Be "
    "generous: the answer is correct if it touches on the same topic as the gold answer, even when "
    "it is longer, worded differently or names only part of it. For a time question it is correct "
    "if it refers to the same date or period, in any format. It is incorrect if it is about "
    "something else, contradicts the gold answer, or says it doesn't know."
)


def judge_lenient(question: str, gold: str, answer: str, *, judge: Generator) -> bool:
    """The lenient comparison judge (see `_LENIENT_JUDGE_SYSTEM`); parsed like `judge_correct`."""
    prompt = f"Question: {question}\nGold answer: {gold}\nModel answer: {answer}"
    try:
        labels = judge.complete(
            prompt, system=_LENIENT_JUDGE_SYSTEM + _JUDGE_REPLY
        ).strip().upper().split()
    except Exception:  # noqa: BLE001 — a judge hiccup scores 0, never breaks the run
        return False
    return "CORRECT" in labels and "INCORRECT" not in labels


@dataclass(frozen=True)
class LongMemScore:
    question_id: str
    question_type: str
    correct: bool
    abstention: bool
    answer: str
    variant: str = ""  # RQ-3 rerank-scoring variant ("" = the single legacy configuration)
    # Evidence metrics (RQ-3; None when the dataset carries no `qa.evidence`):
    evidence_recall: float | None = None  # fraction of evidence sessions with a turn in top-k
    newest_in_topk: bool | None = None  # KU: the newest evidence session reached top-k
    newest_above_stale: bool | None = None  # KU: …and ranks above every stale evidence session
    answer_error: bool = False  # the answer LLM call failed (scored incorrect, unpaired)


@dataclass
class LongMemReport:
    n_questions: int
    accuracy: float
    per_type: dict[str, dict[str, float]] = field(default_factory=dict)
    abstention_accuracy: float | None = None  # over abstention questions only, if any
    scores: list[LongMemScore] = field(default_factory=list)
    passed: bool = True
    failures: list[str] = field(default_factory=list)
    variant: str = ""
    judged: bool = True  # False for a --retrieval-only run: accuracy is not measured
    evidence: dict[str, float] = field(default_factory=dict)  # summary of the evidence metrics
    answer_errors: int = 0  # answer calls that failed (transient LLM faults) — see LongMemScore
    by_variant: dict[str, LongMemReport] = field(default_factory=dict)  # RQ-3 multi-variant run
    paired: list[dict[str, Any]] = field(default_factory=list)  # each variant vs the first


@dataclass(frozen=True)
class _Evidence:
    recall: float | None = None
    newest_in_topk: bool | None = None
    newest_above_stale: bool | None = None


#: Retrieval features a variant may switch on with a `+name` suffix.
VARIANT_FLAGS = ("entities", "supersession", "neighbors")


@dataclass(frozen=True)
class _Variant:
    scoring: str | None = None
    weight: float | None = None
    entities: bool = False      # GX-1 entity summaries
    supersession: bool = False  # GX-2 memory-level supersession
    neighbors: bool = False     # the turn before and after each hit


def _parse_variant(spec: str) -> _Variant:
    """`"event_time:0.2"` → scoring event_time, weight 0.2; `"rrf"`; `""` → the defaults.
    `+entities` / `+supersession` suffixes switch those features on, e.g.
    `"replace+entities+supersession"` or `"+supersession"` (no rerank scoring override).
    `+neighbors` injects the turn before and after each hit."""
    head, *flags = spec.split("+")
    for flag in flags:
        if flag not in VARIANT_FLAGS:
            raise ValueError(
                f"unknown variant suffix +{flag!r} (choose from {', '.join(VARIANT_FLAGS)})"
            )
    scoring, weight = None, None
    if head:
        name, _, w = head.partition(":")
        if name not in SCORINGS:
            raise ValueError(
                f"unknown rerank scoring {name!r} (choose from {', '.join(SCORINGS)})"
            )
        scoring, weight = name, float(w) if w else None
    return _Variant(scoring, weight, "entities" in flags, "supersession" in flags,
                    "neighbors" in flags)


def _evidence_metrics(
    hit_texts: Sequence[str], evidence: Sequence[dict[str, str]], *, ordering: bool
) -> _Evidence:
    """Score which labelled evidence retrieval surfaced (RQ-3). A turn is retrieved at rank r if
    its (redacted, normalized) text is contained in hit r — the same substring rule as
    `locomo._recall_hit`. Sessions take their best turn rank.

    `ordering` (knowledge-update only — there the newest evidence session holds the current
    fact): is the newest session in top-k, and ranked above every stale evidence session? Left
    None when fewer than two evidence sessions carry distinct parseable times."""
    hits = [" ".join(_normalize(t)) for t in hit_texts]
    ranks: dict[str, list[int]] = {}
    times: dict[str, str] = {}
    for ev in evidence:
        text = ev.get("text", "")
        if settings.redact_pii:  # stored memories are redacted; match against the same form
            text = redact(text, mode="lite", generator=None)
        needle = " ".join(_normalize(text))
        sid = ev.get("session_id", "")
        times[sid] = ev.get("event_time", "")
        found = ranks.setdefault(sid, [])
        rank = next((i for i, h in enumerate(hits) if needle and needle in h), None)
        if rank is not None:
            found.append(rank)
    if not ranks:
        return _Evidence()
    best = {sid: min(r) if r else None for sid, r in ranks.items()}
    recall = sum(r is not None for r in best.values()) / len(best)
    if not ordering:
        return _Evidence(recall=recall)

    keyed = [(k, sid) for sid in best if (k := _event_sort_key(times[sid])) is not None]
    if len({k for k, _ in keyed}) < 2:
        return _Evidence(recall=recall)
    newest_key = max(k for k, _ in keyed)
    newest = [r for k, sid in keyed if k == newest_key and (r := best[sid]) is not None]
    stale = [r for k, sid in keyed if k != newest_key and (r := best[sid]) is not None]
    if not newest:
        return _Evidence(recall=recall, newest_in_topk=False, newest_above_stale=False)
    above = not stale or min(newest) < min(stale)
    return _Evidence(recall=recall, newest_in_topk=True, newest_above_stale=above)


def _mcnemar(base: Sequence[bool], other: Sequence[bool]) -> dict[str, float]:
    """Exact (binomial) McNemar test on paired outcomes. `gain` = base wrong / other right,
    `loss` = base right / other wrong; only discordant pairs carry information."""
    gain = sum(1 for b, o in zip(base, other, strict=True) if not b and o)
    loss = sum(1 for b, o in zip(base, other, strict=True) if b and not o)
    n = gain + loss
    tail = sum(math.comb(n, i) for i in range(min(gain, loss) + 1)) / 2**n if n else 1.0
    return {"gain": gain, "loss": loss, "n": len(base), "p": min(1.0, 2 * tail) if n else 1.0}


def _ingest_sample(
    db: StandardDatabase, sample: Sample, agent_id: str, *, extract: bool,
) -> None:
    """Ingest a question's whole history in one batched `store_many` call (IN-5), then force the
    search view consistent so retrieval sees the writes.

    One bulk call replaces the per-turn `store()` loop + the old embedding pre-warm: `store_many`
    batch-embeds and bulk-inserts the record (IN-1), and — when `extract=True` — runs the batched
    graph pass (IN-2), which makes the entity graph affordable at LongMemEval's 500-turn histories
    (per-turn `extract=True` was the ~O(n²) BX-2 wall). Each turn's session date rides as
    `event_time` (IN-4), surfaced in the retrieved context without diluting the matched text.

    `store_many` writes synchronously; the only gap to retrieval is the ArangoSearch view's
    eventual consistency, so one `force_view_sync` makes the batch visible deterministically —
    versus the old sleep-poll that cost up to attempts×delay per question of pure waiting."""
    # Each chat is its own session, with turns numbered across the whole history, so a
    # `+neighbors` variant can pull the turns next to a hit without crossing into another chat.
    turns = [(s, t) for s, session in enumerate(sample.sessions) for t in session]
    items = [
        StoreItem(content=f"{turn.speaker}: {turn.text}", turn_index=i, session_id=f"s{s}",
                  event_time=turn.event_time, message_type=turn.speaker)
        for i, (s, turn) in enumerate(turns)
    ]
    if items:
        store_many(db, items, tenant_id=sample.sample_id, agent_id=agent_id, extract=extract)
        force_view_sync(db, sample.sample_id)


def _process_sample(
    db: StandardDatabase,
    sample: Sample,
    *,
    gen: Generator,
    jdg: Generator,
    ans: Generator | None = None,
    answer_max_tokens: int = _ANSWER_MAX_TOKENS,
    agent_id: str,
    mode: str,
    k: int,
    rerank: bool,
    extract: bool,
    max_memory_tokens: int = 8000,
    variants: Sequence[str] = ("",),
    judge_answers: bool = True,
    dream: bool = False,
    answer_only: bool = False,
    observations: bool = False,
) -> list[LongMemScore]:
    """Ingest one question's history ONCE, then retrieve (+ answer + judge) each QA under every
    rerank-scoring variant. Self-contained on the given `db` and the question's own tenant
    (`sample.sample_id`), so distinct samples never touch shared state — the unit of
    cross-question parallelism (`concurrency`).

    Variants are evaluated against the same ingest — the paired design RQ-3 needs, and required
    anyway: re-ingesting into the same DB would double-count graph beliefs (`store_many` has no
    replay guard). The default `("",)` is the single legacy configuration.

    `dream=True` runs one Dream State pass after ingest (with `gen`), so entities carry the
    summaries a `+entities` variant appends. `observations=True` then writes observations (with
    `gen`; user subject only unless `extract` built entities). `answer_only=True` skips ingest
    and Dream and reads the question's tenant as an earlier run left it; with `observations` it
    first adds observations to that tenant, so a baseline and an observations arm share one
    ingest."""
    if not answer_only:
        _ingest_sample(db, sample, agent_id, extract=extract)
        if dream:
            run_dream_state(db, tenant_id=sample.sample_id, generator=gen)
    if observations:  # incremental: a no-op for anything already observed
        run_observations(db, tenant_id=sample.sample_id, generator=gen)
        force_view_sync(db, sample.sample_id)
    out: list[LongMemScore] = []
    for qa in sample.qa:
        for variant in variants:
            v = _parse_variant(variant)
            retrieved = retrieve(
                db, query=qa.question, tenant_id=sample.sample_id,
                agent_id=agent_id, mode=mode, k=k, max_memory_tokens=max_memory_tokens,
                rerank=rerank or v.scoring is not None,
                rerank_scoring=v.scoring, rerank_time_weight=v.weight,
                entity_summaries=v.entities, supersession=v.supersession,
                neighbor_turns=1 if v.neighbors else 0,
                # Variants compare scorings on identical state: a read-only probe, so one
                # variant's spaced-repetition refresh can't shift the decay the next one sees.
                record_access=not variant,
                query_time=_question_date(qa.question),
            )
            ev = (
                _evidence_metrics(
                    [h.text for h in retrieved.hits], qa.evidence,
                    ordering=qa.category == "knowledge-update",
                )
                if qa.evidence else _Evidence()
            )
            answer, correct, answer_error = "", False, False
            if judge_answers:
                try:
                    answer = generate_answer(qa.question, retrieved.context,
                                             generator=ans or gen, max_tokens=answer_max_tokens)
                except Exception as exc:  # noqa: BLE001 — one transient LLM fault (a 5xx that
                    # outlived the SDK's retries) must not kill an hour-long run whose scores are
                    # only written at the end. Scored incorrect, counted, and dropped from the
                    # paired tests so it can't read as a variant effect.
                    answer_error = True
                    logger.warning("answer generation failed; scoring this answer as an error",
                                   extra={"reason": type(exc).__name__, "detail": str(exc)})
                else:
                    correct = judge_correct(
                        qa.question, qa.answer, answer, judge=jdg, abstention=qa.abstention,
                        category=qa.category,
                    )
            out.append(
                LongMemScore(
                    question_id=sample.sample_id,
                    question_type=qa.category or "unknown",
                    correct=correct,
                    abstention=qa.abstention,
                    answer=answer,
                    variant=variant,
                    evidence_recall=ev.recall,
                    newest_in_topk=ev.newest_in_topk,
                    newest_above_stale=ev.newest_above_stale,
                    answer_error=answer_error,
                )
            )
    return out


def run_longmemeval(
    db: StandardDatabase,
    samples: Sequence[Sample],
    *,
    generator: Generator | None = None,
    judge: Generator | None = None,
    answerer: Generator | None = None,
    answer_max_tokens: int = _ANSWER_MAX_TOKENS,
    agent_id: str = "assistant",
    mode: str = "lite",
    k: int = 20,
    max_memory_tokens: int = 8000,
    rerank: bool = False,
    extract: bool = False,
    min_accuracy: float | None = None,
    concurrency: int = 1,
    db_factory: Callable[[], StandardDatabase] | None = None,
    rerank_scorings: Sequence[str] | None = None,
    judge_answers: bool = True,
    checkpoint: str | Path | None = None,
    resume: bool = False,
    progress: bool = False,
    dream: bool = False,
    answer_only: bool = False,
    observations: bool = False,
) -> LongMemReport:
    """Ingest each question's history, answer from memory, judge accuracy; aggregate.

    `k` / `max_memory_tokens` default to 20 memories in an 8,000-token context: the product's
    1,500-token default fits only ~8 of 10 LongMemEval turns, and top 20 puts all the evidence
    in context for 80 of 90 questions against 73 at top 10 (DESIGN §23 rev 104).

    `extract=False` (default) skips the ~O(n²) entity resolution over each question's long
    history — the dominant cost of a real run (see `_ingest_sample`).

    `concurrency` > 1 runs that many questions at once. Each question is a fully isolated tenant,
    so they're embarrassingly parallel and the overlap hides the per-question LLM latency (the
    real wall of a graph-on / haiku run). Each worker thread gets its OWN DB connection from
    `db_factory` (default: a fresh `ArangoMemoryClient`), because a python-arango handle is not
    safe to share across threads. `concurrency=1` (default) keeps the exact serial path on the
    passed `db` — byte-identical results, and what CI/tests use.

    `rerank_scorings` (RQ-3), e.g. `["replace", "rrf", "event_time:0.2"]`, evaluates every
    rerank-scoring variant against ONE ingest per question and reports each, plus paired tests
    of each variant against the first. `judge_answers=False` (`--retrieval-only`) skips the
    answer + judge LLM calls, reporting only the deterministic evidence metrics. `dream=True`
    runs a Dream State pass per question after ingest (needs `extract`), so a `+entities`
    variant has summaries to append.

    `checkpoint` (JSONL) appends each question's scores the moment it finishes, so a crash
    (e.g. the DB going away an hour in) costs one question, not the run. `resume=True` loads
    it, skips questions already scored under every variant, and hard-purges each remaining
    question's tenant before re-ingesting — a question interrupted mid-ingest left a partial
    tenant, and re-ingesting over it would double-count graph beliefs.

    `answer_only=True` reuses each question's tenant as an earlier run in the same DB left it
    (ingest + Dream State) and only retrieves, answers and judges. Ingest and Dream are ~95% of a
    run's cost, so repeated answer passes over one ingest measure the answerer/judge noise floor
    for a few cents. Every question's tenant must already exist; this is checked before any LLM
    call.

    `generator` runs ingest-side LLM work (Dream State, observations) and, unless `answerer` is
    given, the answers; `judge` (default: `generator`) grades them. `answer_max_tokens` bounds
    each answer (raise it when the answerer thinks: thinking tokens count against it)."""
    gen = generator or get_generator()
    jdg = judge or gen
    if answer_only and (dream or extract or resume):
        raise ValueError("answer_only reuses an earlier ingest + Dream pass — it can't be "
                         "combined with dream, extract or resume (which would re-ingest)")
    if dream and not extract:
        raise ValueError("dream=True needs extract=True — Dream State summarizes graph entities")
    if answer_only:
        ids = [sample.sample_id for sample in samples]
        ingested = set(cast(Cursor, db.aql.execute(
            "FOR m IN memories FILTER m.tenant_id IN @ids COLLECT t = m.tenant_id RETURN t",
            bind_vars={"ids": ids})))
        missing = [i for i in ids if i not in ingested]
        if missing:
            raise ValueError(f"answer_only: {len(missing)} questions have no ingested memories "
                             f"in this DB (e.g. {missing[0]}) — point ARANGO_DB at the run "
                             "that ingested them")
    variants: tuple[str, ...] = tuple(rerank_scorings) if rerank_scorings else ("",)
    for spec in variants:
        _parse_variant(spec)  # validate up front — never fail minutes into a paid run

    scores: list[LongMemScore] = []
    ckpt = Path(checkpoint) if checkpoint else None
    if ckpt is not None and ckpt.exists() and ckpt.stat().st_size and not resume:
        raise FileExistsError(f"checkpoint {ckpt} already has scores — pass resume=True "
                              "(--resume) to continue it, or remove it to start over")
    if ckpt is not None and resume and ckpt.exists():
        prior = [LongMemScore(**json.loads(line)) for line in ckpt.read_text().splitlines()
                 if line.strip()]
        have: dict[str, set[str]] = {}
        for sc in prior:
            have.setdefault(sc.question_id, set()).add(sc.variant)
        complete = {q for q, vs in have.items() if set(variants) <= vs}
        scores = [sc for sc in prior if sc.question_id in complete and sc.variant in variants]
        samples = [sample for sample in samples if sample.sample_id not in complete]
        if progress:
            print(f"resume: {len(complete)} questions already scored, {len(samples)} to go",
                  file=sys.stderr, flush=True)
    total = len(samples)

    def _record(rows: list[LongMemScore]) -> None:
        """Append one finished question's scores (main thread only — no concurrent writes)."""
        if ckpt is not None:
            with ckpt.open("a") as f:
                f.writelines(json.dumps(dataclasses.asdict(r)) + "\n" for r in rows)

    def _turns(sample: Sample) -> int:
        return sum(len(session) for session in sample.sessions)

    def _process(conn: StandardDatabase, sample: Sample) -> list[LongMemScore]:
        if resume:  # clear any partial ingest left by an interrupted run (see docstring)
            purge(conn, tenant_id=sample.sample_id)
        return _process_sample(
            conn, sample, gen=gen, jdg=jdg, ans=answerer, answer_max_tokens=answer_max_tokens,
            agent_id=agent_id, mode=mode, k=k,
            rerank=rerank, extract=extract, max_memory_tokens=max_memory_tokens,
            variants=variants, judge_answers=judge_answers,
            dream=dream, answer_only=answer_only, observations=observations,
        )

    def _done(done: int, sample: Sample, scores: list[LongMemScore]) -> None:
        if not progress:
            return
        base = [s for s in scores if s.variant == variants[0]]
        tail = (
            f"accuracy={sum(s.correct for s in base) / len(base):.2f} ({len(base)} scored so far)"
            if judge_answers and base else f"{len(base)} scored so far"
        )
        print(f"[{done}/{total}] {sample.sample_id}: done — {tail}", file=sys.stderr, flush=True)

    if concurrency <= 1:
        for i, sample in enumerate(samples, 1):
            if progress:
                print(
                    f"[{i}/{total}] {sample.sample_id}: "
                    f"{'answering' if answer_only else 'ingesting'} {_turns(sample)} turns "
                    f"({len(sample.sessions)} sessions)…",
                    file=sys.stderr, flush=True,
                )
            rows = _process(db, sample)
            _record(rows)
            scores.extend(rows)
            _done(i, sample, scores)
        return _aggregate_all(scores, variants, min_accuracy=min_accuracy, judged=judge_answers)

    # Parallel: one DB connection per worker thread (a python-arango handle isn't thread-safe).
    factory = db_factory or (lambda: ArangoMemoryClient().connect())
    local = threading.local()

    def _task(sample: Sample) -> list[LongMemScore]:
        conn = getattr(local, "db", None)
        if conn is None:
            conn = local.db = factory()
        return _process(conn, sample)

    done = 0
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {executor.submit(_task, sample): sample for sample in samples}
        for future in as_completed(futures):
            rows = future.result()
            _record(rows)
            scores.extend(rows)
            done += 1
            _done(done, futures[future], scores)
    return _aggregate_all(scores, variants, min_accuracy=min_accuracy, judged=judge_answers)


def _aggregate_all(
    scores: list[LongMemScore], variants: Sequence[str], *, min_accuracy: float | None,
    judged: bool,
) -> LongMemReport:
    """One report per variant; the top level mirrors the first (baseline) variant, so a
    single-variant run looks exactly as before, and `min_accuracy` gates on the baseline."""
    reports = {
        v: _aggregate([s for s in scores if s.variant == v], min_accuracy=min_accuracy,
                      judged=judged, variant=v)
        for v in variants
    }
    base = reports[variants[0]]
    if len(variants) == 1:
        return base
    return dataclasses.replace(
        base, by_variant=reports, paired=_paired(scores, variants, judged=judged)
    )


def _paired(
    scores: list[LongMemScore], variants: Sequence[str], *, judged: bool
) -> list[dict[str, Any]]:
    """Each variant vs the first on the same questions: judged accuracy (when judged) and the
    knowledge-update ordering metric, with an exact McNemar p-value."""
    by_key = {(s.question_id, s.variant): s for s in scores}
    qids = sorted({s.question_id for s in scores})
    base_v = variants[0]
    rows: list[dict[str, Any]] = []
    metrics: list[tuple[str, Callable[[LongMemScore], bool | None]]] = [
        ("newest_above_stale", lambda s: s.newest_above_stale),
    ]
    if judged:
        metrics.insert(0, ("accuracy", lambda s: None if s.answer_error else s.correct))
    for v in variants[1:]:
        for name, get in metrics:
            pairs = [
                (b, o)
                for q in qids
                if (b := get(by_key[(q, base_v)])) is not None
                and (o := get(by_key[(q, v)])) is not None
            ]
            if not pairs:
                continue
            base_vals = [b for b, _ in pairs]
            other_vals = [o for _, o in pairs]
            rows.append({
                "variant": v, "metric": name,
                "base": sum(base_vals) / len(base_vals),
                "value": sum(other_vals) / len(other_vals),
                **_mcnemar(base_vals, other_vals),
            })
    return rows


def _evidence_summary(scores: list[LongMemScore]) -> dict[str, float]:
    """Mean evidence recall (all questions carrying evidence) + the knowledge-update ordering
    rates over questions where ordering is defined. Empty when no evidence was scored."""
    out: dict[str, float] = {}
    recalls = [s.evidence_recall for s in scores if s.evidence_recall is not None]
    if recalls:
        out["evidence_recall"] = sum(recalls) / len(recalls)
        out["n_evidence"] = float(len(recalls))
    ordered = [s for s in scores if s.newest_above_stale is not None]
    if ordered:
        out["newest_in_topk"] = sum(bool(s.newest_in_topk) for s in ordered) / len(ordered)
        out["newest_above_stale"] = sum(bool(s.newest_above_stale) for s in ordered) / len(ordered)
        out["n_ordering"] = float(len(ordered))
    return out


def _aggregate(
    scores: list[LongMemScore], *, min_accuracy: float | None, judged: bool = True,
    variant: str = "",
) -> LongMemReport:
    n = len(scores)
    accuracy = sum(s.correct for s in scores) / n if n else 0.0

    per_type: dict[str, dict[str, float]] = {}
    for qtype in sorted({s.question_type for s in scores}):
        bucket = [s for s in scores if s.question_type == qtype]
        per_type[qtype] = {
            "accuracy": sum(s.correct for s in bucket) / len(bucket),
            "n": float(len(bucket)),
        }

    abstention = [s for s in scores if s.abstention]
    abstention_accuracy = (
        sum(s.correct for s in abstention) / len(abstention) if abstention else None
    )

    failures: list[str] = []
    if judged and min_accuracy is not None and accuracy < min_accuracy:
        failures.append(f"accuracy {accuracy:.3f} < {min_accuracy}")

    return LongMemReport(
        n_questions=n,
        accuracy=accuracy,
        per_type=per_type,
        abstention_accuracy=abstention_accuracy,
        scores=scores,
        passed=not failures,
        failures=failures,
        variant=variant,
        judged=judged,
        evidence=_evidence_summary(scores),
        answer_errors=sum(s.answer_error for s in scores),
    )


def _format_one(report: LongMemReport) -> list[str]:
    lines = [f"questions:   {report.n_questions}"]
    if report.judged:
        lines.append(f"Accuracy:    {report.accuracy:.3f}")
        if report.abstention_accuracy is not None:
            lines.append(f"abstention:  {report.abstention_accuracy:.3f}  (correct-decline rate)")
        for qtype, m in report.per_type.items():
            lines.append(f"  [{qtype}] accuracy={m['accuracy']:.3f} n={m['n']:.0f}")
        if report.answer_errors:
            lines.append(f"answer errors: {report.answer_errors}  (scored incorrect; unpaired)")
    ev = report.evidence
    if "evidence_recall" in ev:
        lines.append(
            f"evidence recall@k: {ev['evidence_recall']:.3f}  (n={ev['n_evidence']:.0f})"
        )
    if "newest_above_stale" in ev:
        lines.append(
            f"KU newest-in-top-k: {ev['newest_in_topk']:.3f}   newest-above-stale: "
            f"{ev['newest_above_stale']:.3f}  (n={ev['n_ordering']:.0f})"
        )
    return lines


def _format(report: LongMemReport, *, gated: bool) -> str:
    if report.by_variant:
        lines: list[str] = []
        for name, sub in report.by_variant.items():
            lines += [f"== rerank scoring: {name} ==", *_format_one(sub), ""]
        lines.append(f"paired vs {report.variant!r} (exact McNemar):")
        for row in report.paired:
            lines.append(
                f"  {row['variant']:<16} {row['metric']:<19} {row['base']:.3f} → "
                f"{row['value']:.3f}  (+{row['gain']:.0f}/−{row['loss']:.0f} of "
                f"{row['n']:.0f}, p={row['p']:.3f})"
            )
    else:
        lines = _format_one(report)
    if gated:
        lines.append("PASS" if report.passed else "FAIL: " + "; ".join(report.failures))
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arango_memory.eval.longmemeval")
    parser.add_argument("dataset", help="path to a converted LongMemEval dataset JSON")
    parser.add_argument("--mode", choices=["lite", "full", "multihop"], default="lite")
    parser.add_argument("--k", type=int, default=20,
                        help="memories retrieved per question (default 20)")
    parser.add_argument("--max-memory-tokens", type=int, default=8000,
                        help="token budget of the context the answerer reads (default 8000; the "
                             "product default of 1500 truncates LongMemEval's long turns)")
    parser.add_argument("--rerank", action="store_true",
                        help="cross-encoder rerank the fused pool (RQ-2b; needs a reranker "
                             "provider — set RERANKER_PROVIDER=local + the 'rerank' extra)")
    parser.add_argument("--min-accuracy", type=float, default=None,
                        help="fail (nonzero exit) if overall accuracy is below this")
    parser.add_argument("--extract", action="store_true",
                        help="build the entity graph while ingesting (default off). LongMemEval "
                             "scores answers, so the graph adds little here and per-turn "
                             "resolution over a long history is ~O(n²) — leave off unless testing")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="questions to process at once (default 1). Each is an isolated "
                             "tenant, so >1 overlaps per-question LLM latency — the wall of a "
                             "graph-on/haiku run. Each worker opens its own DB connection; raise "
                             "with the API rate limit in mind")
    parser.add_argument("--rerank-scoring", default=None,
                        help="RQ-3: comma-separated rerank-scoring variants to compare on ONE "
                             "ingest, e.g. replace,rrf,event_time or event_time:0.2 (weight). "
                             "The first is the baseline for the paired tests. Implies --rerank. "
                             "+entities / +supersession suffixes switch on entity summaries / "
                             "GX-2 supersession (e.g. replace,replace+supersession; needs "
                             "--dream, and FACT_SUPERSESSION=true for the supersession links). "
                             "+neighbors also injects the turn before and after each hit")
    parser.add_argument("--dream", action="store_true",
                        help="run one Dream State pass per question after ingest (LLM: one "
                             "summary call per entity with >= CONSOLIDATION_MENTION_THRESHOLD "
                             "mentions). Needs --extract")
    parser.add_argument("--retrieval-only", action="store_true",
                        help="skip answer + judge (no LLM calls): report only the deterministic "
                             "evidence metrics (needs a dataset converted with --evidence)")
    parser.add_argument("--checkpoint", default=None,
                        help="JSONL file: each question's scores are appended as it finishes — "
                             "crash-safe, and the per-question data for re-analysis or merging "
                             "runs split across processes")
    parser.add_argument("--resume", action="store_true",
                        help="continue a --checkpoint: skip questions already scored, purge "
                             "and redo the rest (use the same ARANGO_DB)")
    parser.add_argument("--answer-only", action="store_true",
                        help="reuse the ingest + Dream pass an earlier run left in ARANGO_DB: "
                             "only retrieve, answer and judge (repeat passes measure answerer "
                             "noise). Not with --extract, --dream or --resume. With "
                             "--observations it first adds observations to that ingest")
    parser.add_argument("--answer-model", default=None,
                        help="model that answers (default BACKGROUND_MODEL); the judge is set "
                             "apart by --judge-model, so changing the answerer never changes it")
    parser.add_argument("--answer-thinking", action="store_true",
                        help="let the answerer think, with an 8,000-token answer budget so the "
                             "thinking can't cut off `Answer:`")
    parser.add_argument("--judge-model", default=None,
                        help="model that grades answers (default BACKGROUND_MODEL), always with "
                             "thinking off")
    parser.add_argument("--observations", action="store_true",
                        help="write observations per question after ingest (and Dream): one "
                             "LLM call per subject and batch of new memories. Without --extract "
                             "only the user subject has memories")
    parser.add_argument("--observations-out", default=None,
                        help="JSONL file: every observation in the run's questions, with the "
                             "text of its evidence, for spot checks")
    return parser


_OBSERVATION_DUMP = """
FOR o IN memories
  FILTER o.tenant_id IN @ids AND o.kind == "observation"
  SORT o.tenant_id, o.subject, o.created_at
  RETURN { question_id: o.tenant_id, subject: o.subject_name, text: o.text,
           current: o.invalid_at == null, proof_count: o.proof_count,
           evidence_from: o.evidence_from, evidence_to: o.evidence_to,
           evidence: (FOR k IN o.evidence LET m = DOCUMENT(memories, k)
                      RETURN { event_time: m.event_time, text: m.text }) }
"""


def dump_observations(db: StandardDatabase, question_ids: Sequence[str], path: str | Path) -> int:
    """Write the observations of these questions (current and replaced) to JSONL; the count."""
    rows = list(cast(Cursor, db.aql.execute(
        _OBSERVATION_DUMP, bind_vars={"ids": list(question_ids)})))
    with Path(path).open("w") as f:
        f.writelines(json.dumps(row) + "\n" for row in rows)
    return len(rows)


def _eval_generators(args: argparse.Namespace) -> tuple[Generator | None, Generator]:
    """The answerer (None: the background generator answers) and the judge. The judge never
    thinks and ignores the answer flags, so an answerer experiment can't move the grading."""
    answerer = (
        get_generator(model=args.answer_model, thinking=args.answer_thinking)
        if args.answer_model or args.answer_thinking else None
    )
    return answerer, get_generator(model=args.judge_model, thinking=False)


def main(argv: list[str] | None = None) -> int:
    # Surface real degradation reasons during the run (MA-8).
    configure_logging()
    args = _build_parser().parse_args(argv)
    db = ArangoMemoryClient().connect()
    ensure_schema(db)
    scorings = (
        [v.strip() for v in args.rerank_scoring.split(",") if v.strip()]
        if args.rerank_scoring else None
    )
    samples = load_dataset(args.dataset)
    answerer, judge = _eval_generators(args)
    report = run_longmemeval(
        db, samples, mode=args.mode, k=args.k,
        max_memory_tokens=args.max_memory_tokens,
        rerank=args.rerank, extract=args.extract, min_accuracy=args.min_accuracy,
        concurrency=args.concurrency, rerank_scorings=scorings,
        judge_answers=not args.retrieval_only, checkpoint=args.checkpoint, resume=args.resume,
        progress=True, dream=args.dream, answer_only=args.answer_only,
        observations=args.observations, answerer=answerer, judge=judge,
        answer_max_tokens=(_ANSWER_THINKING_MAX_TOKENS if args.answer_thinking
                           else _ANSWER_MAX_TOKENS),
    )
    if args.observations_out:
        n = dump_observations(db, [s.sample_id for s in samples], args.observations_out)
        print(f"observations: {n} written to {args.observations_out}", file=sys.stderr)
    print(_format(report, gated=args.min_accuracy is not None))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
