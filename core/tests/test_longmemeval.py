"""LongMemEval accuracy harness (LME-1, DESIGN.md §23)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from arango.database import StandardDatabase

from arango_memory.config import settings
from arango_memory.eval.locomo import QA, Sample, Turn, load_dataset
from arango_memory.eval.longmemeval import (
    _build_parser,
    _eval_generators,
    _evidence_metrics,
    _mcnemar,
    _parse_variant,
    _Variant,
    dump_observations,
    judge_correct,
    run_longmemeval,
)
from arango_memory.eval.longmemeval_convert import _stratified_sample, convert
from arango_memory.generation import AnthropicGenerator, FakeGenerator
from arango_memory.retrieve.search import retrieve
from arango_memory.security.redact import redact

_SMOKE = Path(__file__).parent / "data" / "longmemeval_smoke.json"


def _judge(labels: str) -> FakeGenerator:
    return FakeGenerator(handler=lambda prompt, system: labels)


# ── judge parsing (no DB) ─────────────────────────────────
def test_judge_correct_parses_and_avoids_substring_trap() -> None:
    assert judge_correct("q", "gold", "a", judge=_judge("CORRECT")) is True
    # "INCORRECT" must NOT count as correct despite containing the substring "CORRECT".
    assert judge_correct("q", "gold", "a", judge=_judge("INCORRECT")) is False
    # Unparseable output scores as incorrect, never raises.
    assert judge_correct("q", "gold", "a", judge=_judge("maybe?")) is False


def test_judge_abstention_grades_a_decline() -> None:
    # For an abstention question, a correct *decline* is CORRECT.
    assert judge_correct(
        "What is X?", "", "I don't have that information.", judge=_judge("CORRECT"),
        abstention=True,
    ) is True
    assert judge_correct(
        "What is X?", "", "It is 42.", judge=_judge("INCORRECT"), abstention=True
    ) is False


def test_judge_applies_the_official_per_type_rules() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(prompt: str, system: str | None) -> str:
        seen.append((prompt, system))
        return "CORRECT"

    judge = FakeGenerator(handler=handler)
    judge_correct("q", "18 days", "19 days", judge=judge, category="temporal-reasoning")
    judge_correct("q", "Denver", "Boston, now Denver", judge=judge, category="knowledge-update")
    judge_correct("q", "prefers Sony gear", "a Sony lens", judge=judge,
                  category="single-session-preference")
    judge_correct("q", "never said", "I don't know", judge=judge, abstention=True,
                  category="temporal-reasoning")
    judge_correct("q", "Target", "Target", judge=judge, category="single-session-user")
    systems = [system or "" for _, system in seen]
    assert "off-by-one" in systems[0]
    assert "earlier information" in systems[1]
    assert "rubric" in systems[2] and "Rubric: prefers Sony gear" in seen[2][0]
    assert "unanswerable" in systems[3] and "off-by-one" not in systems[3]  # abstention wins
    assert "subset" in systems[4]  # the base rule for the other types
    assert all(system.endswith("CORRECT or INCORRECT.") for system in systems)


# ── converter (no DB) ─────────────────────────────────────
def test_convert_maps_sessions_and_flags_abstention() -> None:
    raw = [
        {
            "question_id": "q1_abs",
            "question_type": "single-session-user",
            "question": "What is my sister's name?",
            "answer": "",
            "haystack_sessions": [
                [
                    {"role": "user", "content": "I like hiking."},
                    {"role": "assistant", "content": ""},  # blank turn → dropped
                ]
            ],
        },
        {
            "question_id": "q2",
            "question_type": "knowledge-update",
            "question": "Where do I live?",
            "answer": "Munich",
            "haystack_sessions": [[{"role": "user", "content": "I moved to Munich."}]],
        },
    ]
    dataset, stats = convert(raw)
    assert stats == {"questions": 2, "abstention": 1}

    samples = load_dataset(_write_tmp(dataset))
    s1, s2 = samples
    assert s1.sample_id == "q1_abs"
    assert s1.qa[0].abstention is True and s1.qa[0].category == "single-session-user"
    assert len(s1.sessions[0]) == 1  # blank assistant turn dropped
    assert s1.sessions[0][0].speaker == "user"
    assert s2.qa[0].abstention is False and s2.qa[0].answer == "Munich"


def test_convert_evidence_carries_has_answer_turns_with_dates() -> None:
    raw = [
        {
            "question_id": "ku1",
            "question_type": "knowledge-update",
            "question": "Where do I live now?",
            "answer": "Denver",
            "haystack_session_ids": ["old", "noise", "new"],
            "haystack_dates": ["2023/01/10 (Tue) 09:00", "2023/03/01 (Wed) 12:00",
                               "2023/06/02 (Fri) 18:30"],
            "haystack_sessions": [
                [{"role": "user", "content": " I live in Boston. ", "has_answer": True}],
                [{"role": "user", "content": "I like tea."}],
                [{"role": "user", "content": "I just moved to Denver.", "has_answer": True},
                 {"role": "assistant", "content": "Congrats!", "has_answer": False}],
            ],
        }
    ]
    dataset, stats = convert(raw, evidence=True)
    assert stats["evidence_turns"] == 2
    qa = load_dataset(_write_tmp(dataset))[0].qa[0]  # QA(**item) accepts the new field
    assert qa.evidence == [
        {"text": "I live in Boston.", "event_time": "2023-01-10T09:00:00", "session_id": "old"},
        {"text": "I just moved to Denver.", "event_time": "2023-06-02T18:30:00",
         "session_id": "new"},
    ]
    # Off by default: LongMemEval stays answer-scored unless evidence is asked for.
    assert "evidence" not in convert(raw)[0]["samples"][0]["qa"][0]


def test_convert_cli_types_offset_limit_make_disjoint_splits(tmp_path: Path) -> None:
    import json

    from arango_memory.eval.longmemeval_convert import main as convert_main

    raw = [
        {"question_id": f"{t}-{i}", "question_type": t, "question": "q", "answer": "a",
         "haystack_sessions": [[{"role": "user", "content": "x"}]]}
        for t in ("knowledge-update", "temporal-reasoning") for i in range(4)
    ]
    src = tmp_path / "raw.json"
    src.write_text(json.dumps(raw))

    def ids(*args: str) -> list[str]:
        out = tmp_path / "out.json"
        assert convert_main([str(src), str(out), *args]) == 0
        return [s["sample_id"] for s in json.loads(out.read_text())["samples"]]

    dev = ids("--types", "knowledge-update", "--limit", "1")
    test = ids("--types", "knowledge-update", "--offset", "1")
    assert dev == ["knowledge-update-0"]
    assert test == ["knowledge-update-1", "knowledge-update-2", "knowledge-update-3"]
    assert ids("--types", "temporal-reasoning")[0] == "temporal-reasoning-0"


# ── RQ-3 evidence metrics + paired stats (no DB) ──────────
_KU_EVIDENCE = [
    {"text": "I live in Boston.", "event_time": "2023/01/10 (Tue) 09:00", "session_id": "old"},
    {"text": "I just moved to Denver.", "event_time": "2023/06/02 (Fri) 18:30",
     "session_id": "new"},
]


def test_evidence_metrics_newest_above_stale() -> None:
    hits = ["user: I just moved to Denver.", "user: I like tea.", "user: I live in Boston."]
    ev = _evidence_metrics(hits, _KU_EVIDENCE, ordering=True)
    assert ev.recall == 1.0 and ev.newest_in_topk is True and ev.newest_above_stale is True


def test_evidence_metrics_stale_above_newest() -> None:
    hits = ["user: I live in Boston.", "user: I just moved to Denver."]
    ev = _evidence_metrics(hits, _KU_EVIDENCE, ordering=True)
    assert ev.newest_in_topk is True and ev.newest_above_stale is False


def test_evidence_metrics_newest_missing_and_ordering_off() -> None:
    hits = ["user: I live in Boston.", "user: I like tea."]
    ev = _evidence_metrics(hits, _KU_EVIDENCE, ordering=True)
    assert ev.recall == 0.5 and ev.newest_in_topk is False and ev.newest_above_stale is False
    # ordering=False (non-KU question types): recall only.
    ev = _evidence_metrics(hits, _KU_EVIDENCE, ordering=False)
    assert ev.recall == 0.5 and ev.newest_above_stale is None


def test_evidence_metrics_matches_redacted_memories() -> None:
    # Stored memories are PII-redacted at ingest; evidence must match that stored form.
    text = "email me at sam.lee@example.com about the move"
    hits = [redact(f"user: {text}", mode="lite", generator=None)]
    ev = _evidence_metrics(hits, [{"text": text, "event_time": "", "session_id": "s"}],
                           ordering=False)
    assert ev.recall == 1.0


def test_mcnemar_exact_values() -> None:
    # 5 discordant pairs all favouring the variant: p = 2 × (1/2)^5 = 0.0625.
    r = _mcnemar([False] * 5 + [True] * 5, [True] * 5 + [True] * 5)
    assert (r["gain"], r["loss"], r["n"]) == (5, 0, 10) and r["p"] == pytest.approx(0.0625)
    assert _mcnemar([True, False], [False, True])["p"] == 1.0  # balanced → no evidence
    assert _mcnemar([True, True], [True, True])["p"] == 1.0  # no discordant pairs


def test_parse_variant() -> None:
    assert _parse_variant("") == _Variant()
    assert _parse_variant("rrf") == _Variant("rrf")
    assert _parse_variant("event_time:0.25") == _Variant("event_time", 0.25)
    assert _parse_variant("replace+entities") == _Variant("replace", entities=True)
    assert _parse_variant("+supersession") == _Variant(supersession=True)
    assert _parse_variant("rrf+entities+supersession") == _Variant("rrf", None, True, True)
    assert _parse_variant("replace+neighbors") == _Variant("replace", neighbors=True)
    with pytest.raises(ValueError, match="unknown rerank scoring"):
        _parse_variant("bogus")
    with pytest.raises(ValueError, match="unknown variant suffix"):
        _parse_variant("replace+bogus")


def test_convert_injects_session_and_question_dates() -> None:
    raw = [
        {
            "question_id": "q1",
            "question_type": "temporal-reasoning",
            "question": "When did I move?",
            "answer": "May",
            "question_date": "2023/05/30 (Tue) 23:40",
            "haystack_dates": ["2023/05/20 (Sat) 02:21"],
            "haystack_sessions": [[{"role": "user", "content": "I moved to Munich."}]],
        }
    ]
    dataset, _ = convert(raw)
    samples = load_dataset(_write_tmp(dataset))
    turn = samples[0].sessions[0][0]
    # IN-4b/IN-5: session date is a *field*, not a text prefix (so it can't dilute retrieval).
    assert turn.text == "I moved to Munich."
    assert turn.event_time == "2023-05-20T02:21:00"  # stored as ISO
    assert samples[0].qa[0].question.startswith("[Today's date is 2023/05/30 (Tue) 23:40.]")


def test_stratified_sample_spreads_across_types() -> None:
    # 10 of type A, 10 of B, 2 of C — grouped (as LongMemEval-S is).
    raw = (
        [{"question_type": "A", "i": i} for i in range(10)]
        + [{"question_type": "B", "i": i} for i in range(10)]
        + [{"question_type": "C", "i": i} for i in range(2)]
    )
    picked = _stratified_sample(raw, 9)
    types = [item["question_type"] for item in picked]
    assert len(picked) == 9
    # every available type is represented (a plain raw[:9] would be all "A")
    assert set(types) == {"A", "B", "C"}
    # round-robin: C exhausts (only 2), A/B keep filling — balanced, not one category
    assert types.count("A") >= 3 and types.count("B") >= 3 and types.count("C") == 2


def test_stratified_sample_gives_abstention_its_own_bucket() -> None:
    # Abstention questions end each type, so the first few per type never include one.
    raw = [{"question_type": t, "question_id": f"{t}{i}{'_abs' if i >= 8 else ''}"}
           for t in ("A", "B") for i in range(10)]
    picked = _stratified_sample(raw, 6)
    assert sum(item["question_id"].endswith("_abs") for item in picked) == 2


def test_convert_cli_carries_evidence_and_excludes_a_prior_sample(tmp_path: Path) -> None:
    import json

    from arango_memory.eval.longmemeval_convert import main as convert_main

    raw = [{"question_id": f"q{i}", "question_type": "A", "question": "?", "answer": "a",
            "haystack_dates": ["2023/01/01"], "haystack_session_ids": ["s"],
            "haystack_sessions": [[{"role": "user", "content": "hi", "has_answer": True}]]}
           for i in range(4)]
    src, first, fresh = tmp_path / "raw.json", tmp_path / "first.json", tmp_path / "fresh.json"
    src.write_text(json.dumps(raw))
    assert convert_main([str(src), str(first), "--limit", "2"]) == 0
    assert convert_main([str(src), str(fresh), "--exclude", str(first), "--no-evidence"]) == 0
    one = json.loads(first.read_text())["samples"]
    two = json.loads(fresh.read_text())["samples"]
    assert [s["sample_id"] for s in one] == ["q0", "q1"] and one[0]["qa"][0]["evidence"]
    assert [s["sample_id"] for s in two] == ["q2", "q3"] and "evidence" not in two[0]["qa"][0]


def _write_tmp(dataset: dict) -> Path:
    import json
    import tempfile

    p = Path(tempfile.mkdtemp()) / "lme.json"
    p.write_text(json.dumps(dataset))
    return p


# ── CLI ───────────────────────────────────────────────────
def test_cli_parser() -> None:
    args = _build_parser().parse_args(
        ["d.json", "--mode", "multihop", "--k", "5", "--rerank", "--min-accuracy", "0.5"]
    )
    assert args.dataset == "d.json" and args.mode == "multihop" and args.k == 5
    assert args.rerank is True and args.min_accuracy == 0.5
    defaults = _build_parser().parse_args(["d.json"])
    assert (defaults.k, defaults.max_memory_tokens) == (20, 8000)


def test_eval_generators_keep_the_judge_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "generation_provider", "anthropic")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-not-a-key")
    monkeypatch.setattr(settings, "background_thinking", True)
    args = _build_parser().parse_args(
        ["d.json", "--answer-model", "claude-sonnet-5-5", "--answer-thinking"])
    answerer, judge = _eval_generators(args)
    assert isinstance(answerer, AnthropicGenerator) and isinstance(judge, AnthropicGenerator)
    assert (answerer.model, answerer._thinking) == ("claude-sonnet-5-5", True)
    assert (judge.model, judge._thinking) == ("claude-haiku-5-5", False)  # thinking never on
    plain, judge = _eval_generators(_build_parser().parse_args(
        ["d.json", "--judge-model", "claude-sonnet-5-5"]))
    assert plain is None and isinstance(judge, AnthropicGenerator)
    assert (judge.model, judge._thinking) == ("claude-sonnet-5-5", False)


# ── end-to-end aggregation (DB) ───────────────────────────
def _mixed(judgements: dict[str, str]) -> FakeGenerator:
    """Answers every question; grades judge calls per a question→verdict map."""

    def handler(prompt: str, system: str | None) -> str:
        if "Model answer:" in prompt:  # a judge call (both judge prompts carry this)
            for needle, verdict in judgements.items():
                if needle in prompt:
                    return verdict
            return "CORRECT"
        return "some answer"  # an answer call

    return FakeGenerator(handler=handler)


def test_accuracy_aggregates_overall_and_per_type(db: StandardDatabase) -> None:
    samples = load_dataset(_SMOKE)
    gen = _mixed({"currently live": "CORRECT", "sister": "INCORRECT"})
    report = run_longmemeval(db, samples, generator=gen, judge=gen, k=10)

    assert report.n_questions == 2
    assert report.accuracy == 0.5  # one CORRECT, one INCORRECT
    assert report.abstention_accuracy == 0.0  # the abstention question was judged INCORRECT
    assert set(report.per_type) == {"knowledge-update", "single-session-user"}
    assert report.per_type["knowledge-update"]["accuracy"] == 1.0
    assert report.passed is True  # no gate set


def test_min_accuracy_gates(db: StandardDatabase) -> None:
    samples = load_dataset(_SMOKE)
    gen = _mixed({"currently live": "CORRECT", "sister": "INCORRECT"})
    report = run_longmemeval(db, samples, generator=gen, judge=gen, k=10, min_accuracy=0.9)
    assert report.passed is False and report.failures


def test_concurrency_matches_serial(db: StandardDatabase) -> None:
    # Cross-question parallelism: each question is an isolated tenant, so running them concurrently
    # must produce the same aggregate as the serial path. db_factory reuses the fixture connection
    # (the workers would otherwise open their own, off the test's settings).
    samples = load_dataset(_SMOKE)
    gen = _mixed({"currently live": "CORRECT", "sister": "INCORRECT"})
    serial = run_longmemeval(db, samples, generator=gen, judge=gen, k=10)
    parallel = run_longmemeval(
        db, samples, generator=gen, judge=gen, k=10,
        concurrency=2, db_factory=lambda: db,
    )
    assert parallel.n_questions == serial.n_questions
    assert parallel.accuracy == serial.accuracy
    assert parallel.per_type == serial.per_type


def test_extract_true_builds_graph_via_store_many(db: StandardDatabase) -> None:
    # IN-5: the harness ingests each history through store_many(extract=True), so the entity
    # graph is built (batched) — affordable now that the record + graph passes are bulk.
    samples = load_dataset(_SMOKE)
    gen = _mixed({"currently live": "CORRECT", "sister": "INCORRECT"})
    run_longmemeval(db, samples, generator=gen, judge=gen, k=10, extract=True)
    tenant = samples[0].sample_id
    cur = db.aql.execute(
        "FOR e IN entities FILTER e.tenant_id == @t COLLECT WITH COUNT INTO c RETURN c",
        bind_vars={"t": tenant},
    )
    assert int(next(iter(cur), 0)) > 0


def _sam_sample(sample_id: str) -> Sample:
    """A knowledge-update question whose stale statement out-scores the update on relevance
    (FakeReranker token coverage: stale 4/5, update 1/5), so only a content-time prior can put
    the update first."""
    old_t, new_t = "2023/01/10 (Tue) 09:00", "2023/06/02 (Fri) 18:30"
    evidence = [
        {"text": "Sam does live in Boston now.", "event_time": old_t, "session_id": "old"},
        {"text": "Sam moved to Denver.", "event_time": new_t, "session_id": "new"},
    ]
    return Sample(
        sample_id=sample_id,
        sessions=[
            [Turn("user", "Sam does live in Boston now.", old_t),
             Turn("assistant", "Got it, Boston.", old_t)],
            [Turn("user", "I had pasta for lunch.", "2023/03/01 (Wed) 12:00")],
            [Turn("user", "Sam moved to Denver.", new_t)],
        ],
        qa=[QA(question="Where does Sam live now?", answer="Denver",
               category="knowledge-update", evidence=evidence)],
    )


def test_rerank_scoring_variants_are_paired_on_one_ingest(db: StandardDatabase) -> None:
    sample = _sam_sample("lme-rq3-sam")
    report = run_longmemeval(
        db, [sample], generator=FakeGenerator(), k=10,
        rerank_scorings=["replace", "event_time:1.0"], judge_answers=False,
    )
    assert set(report.by_variant) == {"replace", "event_time:1.0"}
    assert report.judged is False and report.passed  # retrieval-only: no accuracy gate
    # Replace ranks the stale (more query-relevant) statement first; the time prior flips it
    # (β must beat the 0.8 − 0.2 relevance gap on the probability scale).
    assert report.by_variant["replace"].evidence["newest_above_stale"] == 0.0
    assert report.by_variant["event_time:1.0"].evidence["newest_above_stale"] == 1.0
    (row,) = [r for r in report.paired if r["metric"] == "newest_above_stale"]
    assert (row["variant"], row["gain"], row["loss"]) == ("event_time:1.0", 1, 0)
    # Variants are read-only probes: no spaced-repetition refresh, so every variant saw the
    # same state (store_many writes access_count=1; a recorded access would bump it).
    counts = list(db.aql.execute(
        "FOR m IN memories FILTER m.tenant_id == @t RETURN m.access_count",
        bind_vars={"t": sample.sample_id},
    ))
    assert counts and all(c == 1 for c in counts)


def test_dream_feeds_the_entities_variant(db: StandardDatabase,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    # One ingest + one Dream pass, then "" vs "+entities" paired on the same state.
    monkeypatch.setattr(settings, "consolidation_mention_threshold", 1)

    def handler(prompt: str, system: str | None) -> str:
        return "Sam is the user's friend." if system and "Summarize" in system else "x"

    report = run_longmemeval(
        db, [_sam_sample("lme-dream-sam")], generator=FakeGenerator(handler=handler), k=10,
        extract=True, dream=True, rerank_scorings=["", "+entities"], judge_answers=False,
    )
    assert set(report.by_variant) == {"", "+entities"}
    summaries = list(db.aql.execute(
        "FOR e IN entities FILTER e.tenant_id == @t AND e.summary != '' RETURN e.summary",
        bind_vars={"t": "lme-dream-sam"},
    ))
    assert "Sam is the user's friend." in summaries
    with pytest.raises(ValueError, match="needs extract"):
        run_longmemeval(db, [_sam_sample("lme-dream-x")], generator=FakeGenerator(), dream=True)


def test_observations_are_written_read_and_dumped(db: StandardDatabase, tmp_path: Path) -> None:
    contexts: list[str] = []

    def handler(prompt: str, system: str | None) -> str:
        if prompt.startswith("Subject: the user"):
            assert "Got it, Boston." not in prompt  # the assistant's turn isn't the user's
            [line] = [x for x in prompt.splitlines() if "I had pasta for lunch." in x]
            return json.dumps({"observations": [
                {"text": "the user ate pasta in March 2023",
                 "evidence": [int(line.split(".", 1)[0])]}]})
        if "pasta" in prompt:
            contexts.append(prompt)  # the answerer's prompt carries the retrieved context
        return "x"

    sample = _sam_sample("lme-obs-sam")
    sample.qa[0] = QA(question="What did the user eat for lunch?", answer="pasta",
                      category="multi-session")
    run_longmemeval(db, [sample], generator=FakeGenerator(handler=handler), k=10,
                    observations=True)
    assert any("the user ate pasta in March 2023" in c for c in contexts)

    out = tmp_path / "obs.jsonl"
    assert dump_observations(db, ["lme-obs-sam"], out) == 1
    row = json.loads(out.read_text())
    assert row["subject"] == "the user" and row["current"] and row["proof_count"] == 1
    assert row["evidence"][0]["text"] == "user: I had pasta for lunch."


def test_answer_only_adds_observations_to_an_earlier_ingest(db: StandardDatabase) -> None:
    # Load once: a baseline pass, then observations on the same ingest for the second arm.
    def observe(prompt: str, system: str | None) -> str:
        if prompt.startswith("Subject: the user"):
            [line] = [x for x in prompt.splitlines() if "I had pasta for lunch." in x]
            return json.dumps({"observations": [
                {"text": "the user ate pasta", "evidence": [int(line.split(".", 1)[0])]}]})
        return "x"

    sample = _sam_sample("lme-obs-once")
    run_longmemeval(db, [sample], generator=FakeGenerator(), judge_answers=False)
    count = "FOR m IN memories FILTER m.tenant_id == @t COLLECT k = m.kind WITH COUNT INTO n " \
            "RETURN [k, n]"
    before = dict(db.aql.execute(count, bind_vars={"t": "lme-obs-once"}))
    run_longmemeval(db, [sample], generator=FakeGenerator(handler=observe), answer_only=True,
                    observations=True, judge_answers=False)
    after = dict(db.aql.execute(count, bind_vars={"t": "lme-obs-once"}))
    assert after == {**before, "observation": 1}  # nothing re-ingested


def test_supersession_variant_fixes_update_ordering(db: StandardDatabase,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    # GX-2 end to end: Dream links "Sam moved to Denver" over the stale Boston statement, and
    # the +supersession variant ranks the current statement first on the same ingest.
    monkeypatch.setattr(settings, "fact_supersession", True)
    monkeypatch.setattr(settings, "supersession_min_similarity", -1.0)

    def handler(prompt: str, system: str | None) -> str:
        return "Older 1 is the stale city.\nANSWER: 1" if system and "SUPERSEDED" in system else ""

    report = run_longmemeval(
        db, [_sam_sample("lme-gx2-sam")], generator=FakeGenerator(handler=handler), k=10,
        extract=True, dream=True, rerank_scorings=["", "+supersession"], judge_answers=False,
    )
    assert report.by_variant[""].evidence["newest_above_stale"] == 0.0
    assert report.by_variant["+supersession"].evidence["newest_above_stale"] == 1.0


def test_neighbors_variant_pulls_the_reply_within_its_own_session(db: StandardDatabase) -> None:
    # Each chat is ingested as its own session, so the hit's neighbour is the reply that
    # followed it and never the first turn of the next chat.
    sample = _sam_sample("lme-nb-sam")
    report = run_longmemeval(
        db, [sample], generator=FakeGenerator(), k=1, judge_answers=False,
        rerank_scorings=["replace", "replace+neighbors"],
    )
    assert set(report.by_variant) == {"replace", "replace+neighbors"}
    hit = retrieve(db, query="Where does Sam live now?", tenant_id="lme-nb-sam",
                   agent_id="assistant", k=1, rerank=True, neighbor_turns=1, record_access=False)
    assert [h.text for h in hit.hits] == ["user: Sam does live in Boston now.",
                                          "assistant: Got it, Boston."]
    assert "pasta" not in hit.context


def test_single_configuration_report_is_unchanged(db: StandardDatabase) -> None:
    # No --rerank-scoring: the legacy single-variant report shape (no by_variant/paired).
    samples = load_dataset(_SMOKE)
    gen = _mixed({"currently live": "CORRECT", "sister": "INCORRECT"})
    report = run_longmemeval(db, samples, generator=gen, judge=gen, k=10)
    assert report.by_variant == {} and report.paired == [] and report.variant == ""
    assert report.judged is True and report.accuracy == 0.5


def test_answer_failure_is_counted_not_fatal(db: StandardDatabase) -> None:
    # A transient LLM fault in the answer step must not kill a long run (scores are only written
    # at the end). It's scored incorrect, counted, and dropped from the paired accuracy test.
    def handler(prompt: str, system: str | None) -> str:
        raise RuntimeError("simulated 500")

    failing = FakeGenerator(handler=handler)
    report = run_longmemeval(
        db, load_dataset(_SMOKE), generator=failing, judge=failing, k=10,
        rerank_scorings=["replace", "rrf"],
    )
    assert report.answer_errors == 2 and report.accuracy == 0.0
    assert all(s.answer_error for s in report.scores)
    assert not [r for r in report.paired if r["metric"] == "accuracy"]  # nothing left to pair


def _counting(judgements: dict[str, str]) -> tuple[FakeGenerator, list[int]]:
    """_mixed, plus a count of answer (non-judge) calls — how many questions were processed."""
    calls = [0]
    inner = _mixed(judgements)

    def handler(prompt: str, system: str | None) -> str:
        if "Model answer:" not in prompt:
            calls[0] += 1
        return inner.complete(prompt, system=system)

    return FakeGenerator(handler=handler), calls


def test_checkpoint_then_resume_skips_scored_questions(
    db: StandardDatabase, tmp_path: Path
) -> None:
    ckpt = tmp_path / "scores.jsonl"
    samples = load_dataset(_SMOKE)
    gen, calls = _counting({"currently live": "CORRECT", "sister": "INCORRECT"})
    first = run_longmemeval(db, samples, generator=gen, judge=gen, k=10, checkpoint=ckpt)
    assert calls[0] == 2 and len(ckpt.read_text().splitlines()) == 2  # one row per question

    calls[0] = 0
    again = run_longmemeval(
        db, samples, generator=gen, judge=gen, k=10, checkpoint=ckpt, resume=True
    )
    assert calls[0] == 0  # everything came from the checkpoint
    assert (again.n_questions, again.accuracy) == (first.n_questions, first.accuracy)


def test_resume_redoes_only_unfinished_questions(db: StandardDatabase, tmp_path: Path) -> None:
    ckpt = tmp_path / "scores.jsonl"
    samples = load_dataset(_SMOKE)
    gen, calls = _counting({"currently live": "CORRECT", "sister": "INCORRECT"})
    run_longmemeval(db, samples, generator=gen, judge=gen, k=10, checkpoint=ckpt)
    ckpt.write_text(ckpt.read_text().splitlines()[0] + "\n")  # as if killed after question 1

    calls[0] = 0
    report = run_longmemeval(
        db, samples, generator=gen, judge=gen, k=10, checkpoint=ckpt, resume=True
    )
    assert calls[0] == 1 and report.n_questions == 2
    assert len(ckpt.read_text().splitlines()) == 2


def test_checkpoint_refuses_to_clobber_without_resume(
    db: StandardDatabase, tmp_path: Path
) -> None:
    ckpt = tmp_path / "scores.jsonl"
    ckpt.write_text('{"question_id": "x"}\n')
    with pytest.raises(FileExistsError, match="resume"):
        run_longmemeval(db, load_dataset(_SMOKE), generator=FakeGenerator(), k=10,
                        checkpoint=ckpt)


def test_answer_only_reuses_the_ingest(db: StandardDatabase) -> None:
    samples = load_dataset(_SMOKE)
    gen, _ = _counting({"currently live": "CORRECT", "sister": "INCORRECT"})
    first = run_longmemeval(db, samples, generator=gen, judge=gen, k=10)
    count = "FOR m IN memories FILTER m.tenant_id IN @t COLLECT WITH COUNT INTO c RETURN c"
    ids = {"t": [s.sample_id for s in samples]}
    before = next(iter(db.aql.execute(count, bind_vars=ids)))

    again = run_longmemeval(db, samples, generator=gen, judge=gen, k=10, answer_only=True)
    assert next(iter(db.aql.execute(count, bind_vars=ids))) == before  # nothing re-ingested
    assert (again.n_questions, again.accuracy) == (first.n_questions, first.accuracy)


def test_answer_only_refuses_a_missing_ingest_and_reingesting_flags(
    db: StandardDatabase,
) -> None:
    missing = Sample(sample_id="lme-never-ingested", sessions=[], qa=[])
    with pytest.raises(ValueError, match="no ingested memories"):
        run_longmemeval(db, [missing], generator=FakeGenerator(), answer_only=True)
    for flag in ("dream", "extract", "resume"):
        with pytest.raises(ValueError, match="answer_only"):
            run_longmemeval(db, [missing], generator=FakeGenerator(), answer_only=True,
                            **{flag: True})
    assert _build_parser().parse_args(["d.json", "--answer-only"]).answer_only is True


def test_answerer_answers_and_judge_grades(db: StandardDatabase) -> None:
    samples = load_dataset(_SMOKE)
    budgets: list[int] = []

    class Answerer(FakeGenerator):
        def complete(self, prompt: str, *, system: str | None = None,
                     max_tokens: int = 512) -> str:
            budgets.append(max_tokens)
            return "answer from the answerer"

    def grade(prompt: str, system: str | None) -> str:
        assert "Model answer:" in prompt  # the judge is only ever asked to grade
        return "CORRECT" if "answer from the answerer" in prompt else "INCORRECT"

    report = run_longmemeval(
        db, samples, generator=FakeGenerator(), judge=FakeGenerator(handler=grade),
        answerer=Answerer(), answer_max_tokens=8000, k=10,
    )
    assert report.accuracy == 1.0 and budgets == [8000] * report.n_questions
