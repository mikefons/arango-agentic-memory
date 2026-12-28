"""Full LoCoMo benchmark runner (DESIGN.md §23, Step 7c).

Aggregates the per-sample eval into overall + per-category metrics and compares
them to the §23 targets. The real LoCoMo dataset is a manual/nightly BYO run
(large, externally licensed); the runner is tested on the smoke slice.

Covers Recall@k (deterministic), token-F1 (of the generated answer vs gold when a
real generator is configured; a retrieved-turn proxy otherwise — see `locomo`),
Deducible/per-category, tokens-injected, and with `--judge` LLM-judged answer accuracy
(token-F1 marks a right date in another format wrong). Hallucination Rate and Noise
Reduction Rate need an LLM judge (the full agent loop) — a separate harness, out
of scope here.

CLI: `python -m arango_memory.eval.benchmark <dataset.json> [--mode] [--k]`
(exits nonzero if below targets, so it can gate a nightly run).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from arango.database import StandardDatabase

from ..client import ArangoMemoryClient
from ..schema.collections import ensure_schema
from ..telemetry import latency
from ..telemetry.logging import configure_logging
from .locomo import AnswerStyle, QuestionScore, Sample, load_dataset, run_eval

# §23 targets.
F1_MIN = 0.65
TOKENS_MAX = 1500
RECALL_MIN = 0.6
# §23 retrieval p99 latency targets (ms), by recorder key. Informational on a manual
# run (wall-clock is environment-dependent) — quality metrics remain the pass/fail gate.
LATENCY_P99_TARGETS_MS = {"retrieval.lite": 250.0, "retrieval.full": 1500.0}


@dataclass
class BenchmarkReport:
    n_questions: int
    recall_at_k: float  # all-hops-present@k (single-fact: identical to the classic recall)
    mean_f1: float
    mean_tokens: float
    mean_recall_fraction: float = 0.0  # graded multi-evidence recall (BX-1)
    accuracy: float | None = None  # LLM-judged; None unless the run was judged
    accuracy_lenient: float | None = None  # the lenient comparison judge; None unless asked
    per_category: dict[str, dict[str, float]] = field(default_factory=dict)
    latency_ms: dict[str, dict[str, float]] = field(default_factory=dict)
    passed: bool = False
    failures: list[str] = field(default_factory=list)


def _evaluate_targets(
    recall_at_k: float, mean_f1: float, mean_tokens: float
) -> tuple[bool, list[str]]:
    """Compare aggregates to the §23 targets. Returns (passed, failures)."""
    failures: list[str] = []
    if mean_f1 < F1_MIN:
        failures.append(f"token-F1 {mean_f1:.3f} < {F1_MIN}")
    if mean_tokens > TOKENS_MAX:
        failures.append(f"tokens/turn {mean_tokens:.0f} > {TOKENS_MAX}")
    if recall_at_k < RECALL_MIN:
        failures.append(f"Recall@k {recall_at_k:.3f} < {RECALL_MIN}")
    return not failures, failures


def _aggregate(scores: Sequence[QuestionScore], field_name: str) -> float:
    if not scores:
        return 0.0
    return sum(float(getattr(s, field_name)) for s in scores) / len(scores)


def run_benchmark(
    db: StandardDatabase,
    samples: Sequence[Sample],
    *,
    mode: str = "lite",
    k: int = 10,
    max_memory_tokens: int = 1500,
    rerank: bool = False,
    progress: bool = False,
    judge: bool = False,
    event_times: bool = True,
    scores_out: Path | None = None,
    answer_style: AnswerStyle = "reasoned",
    lenient_judge: bool = False,
    extract: bool = True,
    skip_ingest: bool = False,
    concurrency: int = 1,
    db_factory: Callable[[], StandardDatabase] | None = None,
) -> BenchmarkReport:
    """Run every sample, aggregate to overall + per-category metrics vs §23 targets.

    `progress=True` prints a per-sample line to stderr (the run is otherwise silent
    for minutes on real data) — stdout stays clean for the final report. `scores_out` writes
    one JSON line per question, so two runs can be paired question by question.
    """
    latency.clear()  # capture only this run's retrieval latency (§23)
    scores: list[QuestionScore] = []
    total = len(samples)
    for i, sample in enumerate(samples, 1):
        turns = sum(len(session) for session in sample.sessions)
        if progress:
            verb = "re-scoring" if skip_ingest else f"ingesting {turns} turns, scoring"
            print(
                f"[{i}/{total}] {sample.sample_id}: {verb} {len(sample.qa)} questions…",
                file=sys.stderr, flush=True,
            )
        result = run_eval(
            db, sample, mode=mode, k=k, max_memory_tokens=max_memory_tokens,
            rerank=rerank, judge=judge, event_times=event_times,
            answer_style=answer_style, lenient_judge=lenient_judge,
            extract=extract, skip_ingest=skip_ingest,
            concurrency=concurrency, db_factory=db_factory,
        )
        scores.extend(result.questions)
        if scores_out is not None:
            with scores_out.open("a") as out:
                for q in result.questions:
                    out.write(json.dumps({"sample_id": sample.sample_id, **asdict(q)}) + "\n")
        if progress:
            print(
                f"[{i}/{total}] {sample.sample_id}: done — "
                f"recall@k={result.recall_at_k:.2f} ({len(scores)} questions scored so far)",
                file=sys.stderr, flush=True,
            )

    recall = _aggregate(scores, "recall_hit")
    recall_fraction = _aggregate(scores, "recall_fraction")
    mean_f1 = _aggregate(scores, "f1")
    mean_tokens = _aggregate(scores, "tokens_injected")
    judged = [s for s in scores if s.correct is not None]
    accuracy = _aggregate(judged, "correct") if judged else None
    lenient = [s for s in scores if s.correct_lenient is not None]
    accuracy_lenient = _aggregate(lenient, "correct_lenient") if lenient else None

    per_category: dict[str, dict[str, float]] = {}
    for category in sorted({s.category for s in scores if s.category}):
        bucket = [s for s in scores if s.category == category]
        per_category[category] = {
            "recall_at_k": _aggregate(bucket, "recall_hit"),
            "recall_fraction": _aggregate(bucket, "recall_fraction"),
            "mean_f1": _aggregate(bucket, "f1"),
            "n": float(len(bucket)),
        }
        if accuracy is not None:
            per_category[category]["accuracy"] = _aggregate(
                [s for s in bucket if s.correct is not None], "correct"
            )

    passed, failures = _evaluate_targets(recall, mean_f1, mean_tokens)
    return BenchmarkReport(
        n_questions=len(scores),
        recall_at_k=recall,
        mean_f1=mean_f1,
        mean_tokens=mean_tokens,
        mean_recall_fraction=recall_fraction,
        accuracy=accuracy,
        accuracy_lenient=accuracy_lenient,
        per_category=per_category,
        latency_ms=latency.snapshot(),
        passed=passed,
        failures=failures,
    )


def _format(report: BenchmarkReport) -> str:
    lines = [
        f"questions:     {report.n_questions}",
        f"Recall@k:      {report.recall_at_k:.3f}  (target ≥ {RECALL_MIN}, all-hops-present)",
        f"recall-frac:   {report.mean_recall_fraction:.3f}  (graded: mean fraction of support)",
        f"token-F1:      {report.mean_f1:.3f}  (target ≥ {F1_MIN})",
        f"tokens/turn:   {report.mean_tokens:.0f}  (target ≤ {TOKENS_MAX})",
    ]
    if report.accuracy is not None:
        lines.append(f"accuracy:      {report.accuracy:.3f}  (LLM-judged)")
    if report.accuracy_lenient is not None:
        lines.append(
            f"lenient:       {report.accuracy_lenient:.3f}  (lenient judge, for comparison)"
        )
    for category, m in report.per_category.items():
        acc = f" acc={m['accuracy']:.3f}" if "accuracy" in m else ""
        lines.append(
            f"  [{category}] recall={m['recall_at_k']:.3f} frac={m['recall_fraction']:.3f} "
            f"f1={m['mean_f1']:.3f}{acc} n={m['n']:.0f}"
        )
    if report.latency_ms:
        lines.append("latency (ms, informational):")
        for op, pcts in sorted(report.latency_ms.items()):
            target = LATENCY_P99_TARGETS_MS.get(op)
            note = (
                f"  (target p99 ≤ {target:.0f})" if target else ""
            )
            lines.append(
                f"  {op}: p50={pcts['p50']:.0f} p95={pcts['p95']:.0f} "
                f"p99={pcts['p99']:.0f} n={pcts['count']:.0f}{note}"
            )
    lines.append("PASS" if report.passed else "FAIL: " + "; ".join(report.failures))
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arango_memory.eval.benchmark")
    parser.add_argument("dataset", help="path to a LoCoMo-style dataset JSON")
    parser.add_argument("--mode", choices=["lite", "full", "multihop"], default="lite")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--max-memory-tokens", type=int, default=1500,
                        help="token budget of the memory context each answer reads")
    parser.add_argument("--answer-style", choices=["reasoned", "short"], default="reasoned",
                        help="reasoned: list excerpts, reason, then `Answer:`; short: the "
                             "few-word answerer of runs before December 2026")
    parser.add_argument("--lenient-judge", action="store_true",
                        help="also grade with a generous judge like most published LoCoMo "
                             "scores use (with --judge; reported apart, for comparison)")
    parser.add_argument("--rerank", action="store_true",
                        help="cross-encoder rerank the fused pool (RQ-2b; needs a reranker "
                             "provider — set RERANKER_PROVIDER=local + the 'rerank' extra)")
    parser.add_argument("--judge", action="store_true",
                        help="LLM-judge each generated answer (needs a real generator)")
    parser.add_argument("--no-event-times", action="store_true",
                        help="store turns without their session dates (the baseline arm)")
    parser.add_argument("--no-extract", action="store_true",
                        help="skip entity extraction during ingestion (fast retrieval-only run)")
    parser.add_argument("--skip-ingest", action="store_true",
                        help="re-score an already-ingested DB without re-storing turns")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="score up to N QA questions per sample concurrently")
    parser.add_argument("--max-samples", type=int, default=None,
                        help="evaluate only the first N samples (fast ablation slice)")
    parser.add_argument("--scores-out", type=Path,
                        help="append one JSON line per question here, for pairing runs")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Install the logging formatter (MA-8) so a `retrieve degraded` prints the real AQL
    # reason instead of vanishing behind Python's bare fallback handler.
    configure_logging()
    args = _build_parser().parse_args(argv)
    db = ArangoMemoryClient().connect()
    ensure_schema(db)
    samples = load_dataset(args.dataset)
    if args.max_samples is not None:
        samples = samples[: args.max_samples]
    report = run_benchmark(
        db, samples, mode=args.mode, k=args.k,
        max_memory_tokens=args.max_memory_tokens, rerank=args.rerank, progress=True,
        judge=args.judge, event_times=not args.no_event_times, scores_out=args.scores_out,
        answer_style=args.answer_style, lenient_judge=args.lenient_judge,
        extract=not args.no_extract, skip_ingest=args.skip_ingest,
        concurrency=args.concurrency,
    )
    print(_format(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
