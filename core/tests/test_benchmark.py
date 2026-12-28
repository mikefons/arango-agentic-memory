"""Full benchmark runner: aggregation, per-category, target gating (§23, Step 7c)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from arango.database import StandardDatabase

from arango_memory.eval.benchmark import (
    _build_parser,
    _evaluate_targets,
    _format,
    run_benchmark,
)
from arango_memory.eval.locomo import QA, Sample, Turn, load_dataset

SMOKE = Path(__file__).parent / "data" / "locomo_smoke.json"


def test_evaluate_targets_pass_and_fail() -> None:
    passed, failures = _evaluate_targets(recall_at_k=0.9, mean_f1=0.7, mean_tokens=900)
    assert passed is True
    assert failures == []

    failed, reasons = _evaluate_targets(recall_at_k=0.4, mean_f1=0.3, mean_tokens=2000)
    assert failed is False
    assert len(reasons) == 3  # recall, f1, and tokens all miss


def test_run_benchmark_on_smoke_slice(db: StandardDatabase) -> None:
    report = run_benchmark(db, load_dataset(SMOKE), k=10)
    assert report.n_questions == 3
    assert report.recall_at_k >= 0.66          # smoke slice is highly retrievable
    assert report.mean_tokens <= 1500
    assert report.per_category == {}           # smoke QA is uncategorized
    # Real-data targets (F1 ≥ 0.65) aren't expected on a BM25/fake-embedder slice;
    # we only assert the gate ran and produced a verdict.
    assert isinstance(report.passed, bool)
    # Latency is captured from the run (lite mode → retrieval.lite key) for §23.
    assert "retrieval.lite" in report.latency_ms
    assert report.latency_ms["retrieval.lite"]["p99"] >= 0


def test_run_benchmark_breaks_down_by_category(db: StandardDatabase) -> None:
    sample = Sample(
        sample_id="bench_cat",
        sessions=[[Turn(speaker="User", text="Alice adopted a dog named Rex last spring.")]],
        qa=[
            QA(question="What is the dog's name?", answer="Rex",
               gold_fact="dog named Rex", category="single-hop"),
            QA(question="When did Alice adopt the dog?", answer="last spring",
               gold_fact="named Rex last spring", category="temporal"),
        ],
    )
    report = run_benchmark(db, [sample], k=10)
    assert set(report.per_category) == {"single-hop", "temporal"}
    assert report.per_category["single-hop"]["n"] == 1.0


def test_progress_prints_per_sample_to_stderr(
    db: StandardDatabase, capsys: pytest.CaptureFixture[str]
) -> None:
    run_benchmark(db, load_dataset(SMOKE), k=10, progress=True)
    err = capsys.readouterr().err
    assert "[1/1]" in err and "ingesting" in err and "done" in err


def test_cli_parser() -> None:
    args = _build_parser().parse_args(["data.json", "--mode", "full", "--k", "5"])
    assert args.dataset == "data.json"
    assert args.mode == "full"
    assert args.k == 5


def test_cli_parser_accepts_multihop_mode() -> None:
    args = _build_parser().parse_args(["data.json", "--mode", "multihop"])
    assert args.mode == "multihop"


def _dated_sample() -> Sample:
    return Sample(
        sample_id="bench_judge",
        sessions=[[Turn(speaker="User", text="Alice adopted a dog named Rex.",
                        event_time="2023-05-07T13:00:00")]],
        qa=[QA(question="When did Alice adopt Rex?", answer="7 May 2023",
               gold_fact="adopted a dog named Rex", category="temporal")],
    )


def test_judge_scores_a_right_date_that_f1_misses(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import arango_memory.eval.locomo as locomo
    from arango_memory.generation import FakeGenerator

    prompts: list[str] = []

    def handler(prompt: str, system: str | None) -> str:
        prompts.append(prompt)
        if system and "grade" in system:
            assert "2023-05-07 equals 7 May 2023" in system  # LoCoMo's temporal rule
            return "CORRECT"
        return "2023-05-07"

    monkeypatch.setattr(locomo.settings, "generation_provider", "anthropic")
    monkeypatch.setattr(locomo, "get_generator", lambda: FakeGenerator(handler=handler))
    out = tmp_path / "scores.jsonl"
    report = run_benchmark(db, [_dated_sample()], k=10, judge=True, scores_out=out)

    assert report.mean_f1 < 0.5           # ISO vs "7 May 2023" share only "2023"
    assert report.accuracy == 1.0         # …but the judge sees the same day
    assert report.per_category["temporal"]["accuracy"] == 1.0
    assert "[2023-05-07 (Sun) 13:00]" in prompts[0]  # the answerer saw the date
    row = json.loads(out.read_text())
    assert row["sample_id"] == "bench_judge" and row["correct"] is True
    assert row["answer"] == "2023-05-07"


def test_no_event_times_stores_turns_undated(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import arango_memory.eval.locomo as locomo
    from arango_memory.generation import FakeGenerator

    prompts: list[str] = []
    monkeypatch.setattr(locomo.settings, "generation_provider", "anthropic")
    monkeypatch.setattr(locomo, "get_generator", lambda: FakeGenerator(
        handler=lambda prompt, system: prompts.append(prompt) or "unknown"))
    report = run_benchmark(db, [_dated_sample()], k=10, event_times=False)
    assert report.accuracy is None        # not judged
    assert "2023" not in prompts[0]


def test_judge_needs_a_real_generator(db: StandardDatabase) -> None:
    with pytest.raises(ValueError, match="real generator"):
        run_benchmark(db, [_dated_sample()], k=10, judge=True)


def test_cli_parser_run_flags() -> None:
    args = _build_parser().parse_args(
        ["data.json", "--judge", "--no-event-times", "--scores-out", "s.jsonl"])
    assert args.judge and args.no_event_times and args.scores_out == Path("s.jsonl")


def test_lenient_judge_is_reported_apart_from_the_strict_one(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import arango_memory.eval.locomo as locomo
    from arango_memory.generation import FakeGenerator

    def handler(prompt: str, system: str | None) -> str:
        if system and "generous" in system:
            return "CORRECT"  # the lenient judge accepts the partial answer
        if system and "grade" in system:
            return "INCORRECT"  # the strict judge does not
        return "Reasoning.\nAnswer: May 2023"

    monkeypatch.setattr(locomo.settings, "generation_provider", "anthropic")
    monkeypatch.setattr(locomo, "get_generator", lambda: FakeGenerator(handler=handler))
    out = tmp_path / "scores.jsonl"
    report = run_benchmark(db, [_dated_sample()], k=20, max_memory_tokens=8000, judge=True,
                           lenient_judge=True, scores_out=out)

    assert report.accuracy == 0.0
    assert report.accuracy_lenient == 1.0
    assert "lenient:       1.000" in _format(report)
    row = json.loads(out.read_text())
    assert row["answer"] == "May 2023" and row["correct_lenient"] is True


def test_cli_threads_read_size_answer_style_and_lenient_judge() -> None:
    args = _build_parser().parse_args(
        ["d.json", "--max-memory-tokens", "8000", "--answer-style", "short", "--lenient-judge"]
    )
    assert args.max_memory_tokens == 8000
    assert args.answer_style == "short" and args.lenient_judge is True
    defaults = _build_parser().parse_args(["d.json"])
    assert defaults.answer_style == "reasoned" and defaults.lenient_judge is False
    assert defaults.max_memory_tokens == 1500


def test_benchmark_bulk_ingests_supports_no_extract_skip_ingest_and_concurrency(
    db: StandardDatabase, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import arango_memory.eval.locomo as locomo
    from arango_memory.client import ArangoMemoryClient

    assert isinstance(client, ArangoMemoryClient)
    sample = Sample(
        sample_id="bench_fast",
        sessions=[
            [
                Turn(speaker="User", text="Alice adopted a golden retriever named Rex."),
                Turn(speaker="Assistant", text="Rex sounds wonderful!"),
            ],
            [
                Turn(speaker="User", text="Bob moved to Zurich for work."),
            ],
        ],
        qa=[
            QA(question="What is the dog's name?", answer="Rex", gold_fact="named Rex"),
            QA(question="Where did Bob move?", answer="Zurich", gold_fact="moved to Zurich"),
        ],
    )

    # extract=False skips entity extraction while still indexing memories for retrieval.
    r1 = run_benchmark(db, [sample], k=10, extract=False)
    assert r1.recall_at_k == 1.0
    ents = list(db.aql.execute("FOR e IN entities FILTER e.tenant_id == 'bench_fast' RETURN 1"))
    assert ents == []

    # skip_ingest=True re-scores the existing tenant without calling store_many again.
    monkeypatch.setattr(
        locomo, "store_many", lambda *a, **k: pytest.fail("store_many called on skip_ingest")
    )
    r2 = run_benchmark(
        db,
        [sample],
        k=10,
        skip_ingest=True,
        concurrency=2,
        db_factory=lambda: ArangoMemoryClient(client.config).connect(),
    )
    assert r2.n_questions == 2
    assert r2.recall_at_k == 1.0


def test_cli_accepts_perf_and_ablation_flags() -> None:
    args = _build_parser().parse_args(
        ["d.json", "--no-extract", "--skip-ingest", "--concurrency", "4", "--max-samples", "2"]
    )
    assert args.no_extract is True
    assert args.skip_ingest is True
    assert args.concurrency == 4
    assert args.max_samples == 2
