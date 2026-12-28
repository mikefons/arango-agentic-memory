"""LoCoMo-style runner: ingest multi-session conversations, query, score.

Deliberately small and dependency-free. Two metrics:
  - **Recall@k** — did retrieval surface the supporting fact (retrieval quality).
  - **token-F1** — overlap of the *answer* with the gold answer (end-to-end quality).
    When a real generator is configured, the answer is generated from the retrieved
    context (the metric this benchmark is about). With the fake generator there is no
    answer to score, so F1 falls back to the top retrieved turn — a weak proxy that
    can't approach the §23 target (a full turn vs a short gold answer), so read F1 only
    on a real-generator run.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from arango.database import StandardDatabase

from ..client import ArangoMemoryClient
from ..config import settings
from ..generation import Generator, get_generator
from ..ingest.store import StoreItem, store_many
from ..retrieve.search import force_view_sync, retrieve

AnswerStyle = Literal["reasoned", "short"]

# "short" was the only answerer before December 2026. It cut answers to a few words and
# refused inference, so judged answers came out partial ("a painting" for "a painting of a castle
# on a hill") or "unknown" on 28% of LoCoMo questions, 11–19% of them with the evidence retrieved.
_SHORT_SYSTEM = (
    "You answer a question using ONLY the provided conversation memory. Reply with the "
    "shortest phrase that answers it — a name, date, place, or a few words. If the memory "
    "does not contain the answer, reply 'unknown'. Do not explain."
)
_REASONED_SYSTEM = (
    "You answer a question about a long conversation between two people. The memory context holds "
    "excerpts from it, each prefixed with the date it was said.\n"
    "- First list the excerpts that bear on the question, then reason step by step.\n"
    "- A date said relative to a message (\"last Friday\", \"next month\", \"two weeks ago\") "
    "counts from that message's date: work out the date or span it means.\n"
    "- Give the complete answer: every item when the question asks for several, and the "
    "specifics the excerpts give (what kind, where, for whom), not just a category.\n"
    "- If the question asks what someone would likely do, think or prefer, infer it from what the "
    "excerpts show about them.\n"
    "- Say you don't know only when the excerpts hold nothing about what is asked.\n"
    "End with a final line starting `Answer:` that holds the whole answer, without the reasoning."
)
_REASONED_MAX_TOKENS = 1200  # room for the listed excerpts and the reasoning before `Answer:`
_FINAL_ANSWER = re.compile(r"^\s*\**Answer:\**\s*(.*)$", re.IGNORECASE | re.MULTILINE)


def _final_answer(reply: str) -> str:
    """The text of the last `Answer:` line, or the whole reply when there is none."""
    matches = _FINAL_ANSWER.findall(reply)
    return matches[-1].strip() if matches and matches[-1].strip() else reply.strip()


def _answer(
    question: str, context: str, generator: Generator, *, style: AnswerStyle = "reasoned",
) -> str:
    """Generate an answer from the retrieved context; the judge and token-F1 score it."""
    try:
        if style == "short":
            prompt = f"Memory:\n{context}\n\nQuestion: {question}\nAnswer:"
            return generator.complete(prompt, system=_SHORT_SYSTEM).strip()
        prompt = f"Memory context:\n{context or '(none)'}\n\nQuestion: {question}"
        reply = generator.complete(prompt, system=_REASONED_SYSTEM,
                                   max_tokens=_REASONED_MAX_TOKENS)
        return _final_answer(reply)
    except Exception:  # noqa: BLE001 — a generation hiccup scores 0, never breaks the run
        return ""


@dataclass(frozen=True)
class Turn:
    speaker: str
    text: str
    event_time: str | None = None  # IN-4/IN-5: provenance time carried as a field, not in text


@dataclass(frozen=True)
class QA:
    question: str
    answer: str
    # Evidence retrieval must surface. `gold_fact` is the single-evidence form (LoCoMo);
    # `gold_facts` is the multi-evidence support set (MuSiQue, BX-1). `support()` unifies
    # them — recall is scored over that set, so single-fact runs are unchanged.
    gold_fact: str = ""  # substring expected to appear in a retrieved memory
    gold_facts: list[str] = field(default_factory=list)  # multi-evidence support set
    category: str | None = None  # e.g. single-hop | multi-hop | temporal (LoCoMo)
    abstention: bool = False  # question unanswerable from memory — the model should decline
                              # (LongMemEval, LME-1). Default False leaves all other datasets
                              # unchanged; retrieval-recall scoring ignores it.
    # LongMemEval evidence turns (`longmemeval_convert --evidence`, RQ-3): each
    # {"text", "event_time", "session_id"} for a `has_answer` turn. Kept apart from `gold_facts`
    # so LongMemEval stays answer-scored unless a harness opts into evidence metrics.
    evidence: list[dict[str, str]] = field(default_factory=list)

    def support(self) -> list[str]:
        """The evidence set retrieval is scored against (multi-evidence or single-fact)."""
        return self.gold_facts or ([self.gold_fact] if self.gold_fact else [])


@dataclass(frozen=True)
class Sample:
    sample_id: str
    sessions: list[list[Turn]]
    qa: list[QA]


@dataclass(frozen=True)
class QuestionScore:
    question: str
    recall_hit: bool  # all-hops-present: the *entire* support set was retrieved
    f1: float
    category: str | None = None
    tokens_injected: int = 0
    recall_fraction: float = 0.0  # fraction of the support set retrieved (BX-1)
    correct: bool | None = None  # LLM-judged answer correctness; None when not judged
    answer: str = ""
    correct_lenient: bool | None = None  # the lenient comparison judge; None unless asked


@dataclass
class EvalResult:
    sample_id: str
    k: int
    questions: list[QuestionScore] = field(default_factory=list)

    @property
    def recall_at_k(self) -> float:
        if not self.questions:
            return 0.0
        return sum(q.recall_hit for q in self.questions) / len(self.questions)

    @property
    def mean_f1(self) -> float:
        if not self.questions:
            return 0.0
        return sum(q.f1 for q in self.questions) / len(self.questions)

    @property
    def mean_recall_fraction(self) -> float:
        """Graded recall: mean fraction of each question's support set retrieved (BX-1)."""
        if not self.questions:
            return 0.0
        return sum(q.recall_fraction for q in self.questions) / len(self.questions)


def load_dataset(path: str | Path) -> list[Sample]:
    """Load a LoCoMo-style dataset from JSON."""
    raw = json.loads(Path(path).read_text())
    samples: list[Sample] = []
    for s in raw["samples"]:
        sessions = [[Turn(**turn) for turn in session] for session in s["sessions"]]
        qa = [QA(**item) for item in s["qa"]]
        samples.append(Sample(sample_id=s["sample_id"], sessions=sessions, qa=qa))
    return samples


def _normalize(text: str) -> list[str]:
    return "".join(c.lower() if c.isalnum() else " " for c in text).split()


def _token_f1(predicted: str, gold: str) -> float:
    pred_tokens = _normalize(predicted)
    gold_tokens = _normalize(gold)
    if not pred_tokens or not gold_tokens:
        return 0.0
    common = 0
    remaining = list(gold_tokens)
    for tok in pred_tokens:
        if tok in remaining:
            common += 1
            remaining.remove(tok)
    if common == 0:
        return 0.0
    precision = common / len(pred_tokens)
    recall = common / len(gold_tokens)
    return 2 * precision * recall / (precision + recall)


def _recall_hit(hit_texts: Sequence[str], gold_fact: str) -> bool:
    needle = " ".join(_normalize(gold_fact))
    return any(needle in " ".join(_normalize(text)) for text in hit_texts)


def _recall_fraction(hit_texts: Sequence[str], support: Sequence[str]) -> float:
    """Fraction of the support set retrieved (BX-1). For a single-fact support this is
    0.0/1.0 — identical to `_recall_hit` — so LoCoMo scoring is unchanged; for MuSiQue's
    multi-evidence support it grades partial retrieval of the chain."""
    if not support:
        return 0.0
    return sum(_recall_hit(hit_texts, fact) for fact in support) / len(support)


def run_eval(
    db: StandardDatabase,
    sample: Sample,
    *,
    agent_id: str = "assistant",
    mode: str = "lite",
    k: int = 10,
    max_memory_tokens: int = 1500,
    rerank: bool = False,
    consistency_attempts: int = 30,
    consistency_delay: float = 0.25,
    judge: bool = False,
    event_times: bool = True,
    answer_style: AnswerStyle = "reasoned",
    lenient_judge: bool = False,
    extract: bool = True,
    skip_ingest: bool = False,
    concurrency: int = 1,
    db_factory: Callable[[], StandardDatabase] | None = None,
) -> EvalResult:
    """Ingest a sample's sessions (tenant = sample_id), then score its QA pairs.

    Uses `store_many` (single batch embed + bulk insert + batched graph pass) + `force_view_sync`
    instead of serial per-turn `store()` calls. Set `extract=False` to skip entity extraction,
    `skip_ingest=True` to re-score an already-ingested database when iterating on retrieval knobs,
    and `concurrency > 1` to score QA pairs in parallel (each worker uses its own DB handle from
    `db_factory` because a python-arango handle is not safe to share across threads).

    `judge=True` also grades each generated answer with the LongMemEval LLM judge (same
    generator), since token-F1 scores a right date written another way as wrong.
    `lenient_judge=True` also grades it with `judge_lenient`, for comparison with published
    LoCoMo scores; the strict judge stays the reported accuracy.
    `event_times=False` stores the turns without their session dates, the baseline arm."""
    if not skip_ingest:
        items: list[StoreItem] = []
        turn_index = 0
        for session_idx, session in enumerate(sample.sessions):
            sid = f"s{session_idx}"
            for turn in session:
                items.append(
                    StoreItem(
                        content=f"{turn.speaker}: {turn.text}",
                        turn_index=turn_index,
                        session_id=sid,
                        event_time=turn.event_time if event_times else None,
                    )
                )
                turn_index += 1
        if items:
            store_many(
                db,
                items,
                tenant_id=sample.sample_id,
                agent_id=agent_id,
                extract=extract,
            )
            force_view_sync(db, sample.sample_id)

    # Score F1 against a generated answer when a real generator is configured; otherwise
    # fall back to the top retrieved turn (a weak proxy — see the module docstring).
    generator = get_generator()
    answer_from_generation = settings.generation_provider != "fake"
    if judge and not answer_from_generation:
        raise ValueError("judging needs a real generator (GENERATION_PROVIDER=anthropic)")
    if judge:
        from .longmemeval import judge_correct, judge_lenient  # longmemeval imports this module

    def score_one(handle: StandardDatabase, qa: QA) -> QuestionScore:
        retrieved = retrieve(
            handle,
            query=qa.question,
            tenant_id=sample.sample_id,
            agent_id=agent_id,
            mode=mode,
            k=k,
            max_memory_tokens=max_memory_tokens,
            rerank=rerank,
            record_access=False,
        )
        hit_texts = [h.text for h in retrieved.hits]
        if answer_from_generation:
            predicted = _answer(qa.question, retrieved.context, generator, style=answer_style)
        else:
            predicted = hit_texts[0] if hit_texts else ""
        correct = (
            judge_correct(qa.question, qa.answer, predicted, judge=generator,
                          category=qa.category)
            if judge else None
        )
        support = qa.support()
        fraction = _recall_fraction(hit_texts, support)
        return QuestionScore(
            question=qa.question,
            # all-hops-present: for single-fact support this equals the old _recall_hit
            recall_hit=bool(support) and fraction == 1.0,
            f1=_token_f1(predicted, qa.answer),
            category=qa.category,
            tokens_injected=retrieved.tokens_injected,
            recall_fraction=fraction,
            correct=correct,
            answer=predicted,
            correct_lenient=(
                judge_lenient(qa.question, qa.answer, predicted, judge=generator)
                if judge and lenient_judge else None
            ),
        )

    result = EvalResult(sample_id=sample.sample_id, k=k)
    if concurrency <= 1 or len(sample.qa) <= 1:
        result.questions = [score_one(db, qa) for qa in sample.qa]
    else:
        factory = db_factory or (lambda: ArangoMemoryClient().connect())
        local = threading.local()

        def worker(qa: QA) -> QuestionScore:
            handle = getattr(local, "db", None)
            if handle is None:
                handle = local.db = factory()
            return score_one(handle, qa)

        with ThreadPoolExecutor(max_workers=min(concurrency, len(sample.qa))) as executor:
            result.questions = list(executor.map(worker, sample.qa))
    return result


def _await_consistency(
    db: StandardDatabase, sample: Sample, agent_id: str, *, attempts: int, delay: float
) -> None:
    """Wait for the ArangoSearch view to reflect the last ingested turn."""
    if not sample.qa:
        return
    probe = sample.qa[0].question
    for _ in range(attempts):
        if retrieve(db, query=probe, tenant_id=sample.sample_id, agent_id=agent_id).hits:
            return
        time.sleep(delay)
