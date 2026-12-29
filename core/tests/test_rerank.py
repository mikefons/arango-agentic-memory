"""Reranker protocol + FakeReranker + get_reranker dispatch (RQ-2b). No DB, no model."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from collections.abc import Sequence

import httpx
import pytest

from arango_memory.config import Settings
from arango_memory.retrieve.rerank import (
    FakeReranker,
    HttpReranker,
    LocalCrossEncoderReranker,
    Reranker,
    get_reranker,
)
from arango_memory.retrieve.search import (
    _Candidate,
    _event_sort_key,
    _head_scores,
    _newness,
    _rerank,
)


class _LogitReranker:
    """Scores by a fixed per-text table — lets a test return cross-encoder-style negative
    logits, which are below any RRF score."""

    model = "logit-test"

    def __init__(self, table: dict[str, float]) -> None:
        self._table = table

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        return [self._table[t] for t in texts]


def _fused(*texts: str) -> list[_Candidate]:
    """Candidates in descending fused (RRF-scale) order, as `_gather_fused` returns them."""
    return [
        _Candidate(key=t, text=t, embedding=[], type="episodic", fused_score=0.05 - i * 0.01)
        for i, t in enumerate(texts)
    ]


def test_fake_reranker_scores_by_query_coverage() -> None:
    r = FakeReranker()
    scores = r.score(
        "Portland reunion keynote coral",  # 4 distinct query tokens
        [
            "the keynote covered coral at the Portland reunion",  # all 4 → 1.0
            "Portland is a nice city",                             # 1 of 4 → 0.25
            "the weather was pleasant",                            # 0 → 0.0
        ],
    )
    assert scores == [1.0, 0.25, 0.0]


def test_fake_reranker_reorders_a_candidate_to_the_top() -> None:
    r = FakeReranker()
    texts = ["unrelated filler text", "the answer mentions Portland reunion"]
    scores = r.score("Portland reunion", texts)
    ranked = [t for _, t in sorted(zip(scores, texts, strict=True), reverse=True)]
    assert ranked[0] == "the answer mentions Portland reunion"


def test_fake_reranker_handles_empty() -> None:
    assert FakeReranker().score("q", []) == []
    assert FakeReranker().score("", ["anything"]) == [0.0]


def test_rerank_keeps_the_tail_below_the_reranked_head() -> None:
    # top_n=2 re-scores only a,b; c,d,e must follow in their fused order — not be dropped
    # (dropping silently truncated results whenever k > rerank_top_n).
    reranker = _LogitReranker({"a": 0.1, "b": 0.9})
    out = _rerank(_fused("a", "b", "c", "d", "e"), "q", reranker=reranker, top_n=2)
    assert [c.text for c in out] == ["b", "a", "c", "d", "e"]


def test_rerank_tail_stays_below_negative_logits() -> None:
    # Cross-encoder logits are often negative; the tail's raw RRF scores (~0.03) would then
    # outrank the reranked head if appended as-is. Every tail score must sit under the head.
    reranker = _LogitReranker({"a": -4.0, "b": -2.5})
    out = _rerank(_fused("a", "b", "c", "d"), "q", reranker=reranker, top_n=2)
    head, tail = out[:2], out[2:]
    assert [c.text for c in head] == ["b", "a"]
    assert max(c.fused_score for c in tail) < min(c.fused_score for c in head)
    assert [c.text for c in sorted(out, key=lambda c: -c.fused_score)] == ["b", "a", "c", "d"]


# ── RQ-3 scoring modes ────────────────────────────────────────────────────────────────────
def _timed(*pairs: tuple[str, str | None]) -> list[_Candidate]:
    """Fused-order candidates carrying an event_time each."""
    return [
        _Candidate(key=t, text=t, embedding=[], type="episodic", fused_score=0.05 - i * 0.01,
                   event_time=et)
        for i, (t, et) in enumerate(pairs)
    ]


def test_event_sort_key_parses_longmemeval_iso_and_rejects_garbage() -> None:
    lme = _event_sort_key("2023/05/20 (Sat) 02:21")
    assert lme is not None and (lme.year, lme.month, lme.day, lme.hour, lme.minute) == (
        2023, 5, 20, 2, 21)
    assert _event_sort_key("2023-05-20T14:05:00") == _event_sort_key("2023/05/20 (Sat) 14:05")
    assert _event_sort_key("2023-05-20") is not None  # date only → midnight
    assert _event_sort_key("sometime last spring") is None
    assert _event_sort_key("2023/13/40") is None  # not a real date
    assert _event_sort_key(None) is None


def test_newness_is_rank_scaled_with_a_neutral_default() -> None:
    assert _newness(["2023/01/01", "2023/06/01", "2023/03/01"]) == [0.0, 1.0, 0.5]
    assert _newness(["2023/01/01", None, "2023/06/01"]) == [0.0, 0.5, 1.0]  # missing → neutral
    assert _newness(["2023/01/01", "2023/01/01"]) == [0.5, 0.5]  # < 2 distinct → no push


def test_replace_scoring_is_the_cross_encoder_score() -> None:
    head = _timed(("a", None), ("b", None))
    assert _head_scores(head, [0.2, -1.5], scoring="replace", time_weight=0.1) == [0.2, -1.5]


def test_rrf_scoring_blends_cross_encoder_rank_with_fused_rank() -> None:
    # Fused order a,b,c; CE ranks b>c>a. RRF: b=1/61+1/62, a=1/63+1/61, c=1/62+1/63 → b, a, c —
    # a keeps some credit for its fused rank 1 instead of falling to last as it would on CE alone.
    reranker = _LogitReranker({"a": 0.1, "b": 0.9, "c": 0.5})
    out = _rerank(_fused("a", "b", "c"), "q", reranker=reranker, top_n=3, scoring="rrf")
    assert [c.text for c in out] == ["b", "a", "c"]
    replaced = _rerank(_fused("a", "b", "c"), "q", reranker=reranker, top_n=3)
    assert [c.text for c in replaced] == ["b", "c", "a"]


def test_event_time_scoring_prefers_the_newer_of_equally_relevant_statements() -> None:
    # The knowledge-update case: stale and updated statements score (almost) the same on
    # relevance, so the content-time prior decides — the update wins.
    head = [("stale", "2023/01/10 (Tue) 09:00"), ("update", "2023/06/02 (Fri) 18:30")]
    reranker = _LogitReranker({"stale": 0.905, "update": 0.88})
    out = _rerank(_timed(*head), "q", reranker=reranker, top_n=2, scoring="event_time",
                  time_weight=0.1)
    assert [c.text for c in out] == ["update", "stale"]
    # …but with no time weight it's the cross-encoder's call again.
    out = _rerank(_timed(*head), "q", reranker=reranker, top_n=2, scoring="event_time",
                  time_weight=0.0)
    assert [c.text for c in out] == ["stale", "update"]


def test_event_time_adds_the_prior_on_the_probability_scale() -> None:
    # Reranker scores are already probabilities; β must add on that scale, not after a second
    # sigmoid (which squashed [0, 1] into ~[0.5, 0.73] and made β act ~4× stronger).
    head = _timed(("old", "2023/01/10"), ("mid", None), ("new", "2023/06/02"))
    scores = _head_scores(head, [0.9, 0.5, 0.1], scoring="event_time", time_weight=0.2)
    assert scores == pytest.approx([0.9, 0.6, 0.3])


def test_event_time_scoring_never_lets_newness_beat_clear_relevance() -> None:
    # A prior, not an override: a newer but irrelevant memory stays below a relevant old one.
    head = [("relevant-old", "2023/01/10"), ("irrelevant-new", "2023/06/02")]
    reranker = _LogitReranker({"relevant-old": 0.98, "irrelevant-new": 0.02})
    out = _rerank(_timed(*head), "q", reranker=reranker, top_n=2, scoring="event_time",
                  time_weight=0.1)
    assert [c.text for c in out] == ["relevant-old", "irrelevant-new"]


def test_unknown_scoring_degrades_to_fused_order() -> None:
    # §15: a bad scoring name is a rerank fault → fused order, never an empty retrieval.
    reranker = _LogitReranker({"a": 0.1, "b": 0.9})
    out = _rerank(_fused("a", "b"), "q", reranker=reranker, top_n=2, scoring="bogus")
    assert [c.text for c in out] == ["a", "b"]


def test_get_reranker_defaults_to_fake() -> None:
    r = get_reranker(Settings(reranker_provider="fake"))
    assert isinstance(r, FakeReranker)
    assert isinstance(r, Reranker)  # satisfies the runtime-checkable protocol


def test_get_reranker_caches_by_provider_and_model() -> None:
    # Built once and reused — the benchmark reranks 200 questions without reloading the model.
    a = get_reranker(Settings(reranker_provider="fake"))
    b = get_reranker(Settings(reranker_provider="fake"))
    assert a is b


def test_get_reranker_local_without_extra_is_a_clear_error() -> None:
    # sentence-transformers isn't a hard dep; selecting 'local' without it must fail loudly
    # with actionable guidance, not silently fall back to fake.
    try:
        import sentence_transformers  # noqa: F401
    except ImportError:
        with pytest.raises(RuntimeError, match="rerank"):
            get_reranker(Settings(reranker_provider="local"))
    else:
        pytest.skip("sentence-transformers is installed; the error path is not exercised")


def test_local_reranker_serializes_concurrent_predict(monkeypatch: pytest.MonkeyPatch) -> None:
    # Concurrent predict() on one model aborts the process on Apple MPS (Metal command-buffer
    # assertion), so the shared instance must never run two predicts at once.
    class _OverlapDetectingEncoder:
        active = 0
        overlapped = False

        def __init__(self, model: str) -> None: ...

        def predict(self, pairs: list[tuple[str, str]]) -> list[float]:
            cls = _OverlapDetectingEncoder
            cls.active += 1
            cls.overlapped |= cls.active > 1
            time.sleep(0.02)
            cls.active -= 1
            return [0.5] * len(pairs)

    stub = types.ModuleType("sentence_transformers")
    stub.CrossEncoder = _OverlapDetectingEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub)

    reranker = LocalCrossEncoderReranker(model="stub")
    threads = [
        threading.Thread(target=reranker.score, args=("q", ["a", "b"])) for _ in range(8)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not _OverlapDetectingEncoder.overlapped
    assert reranker.score("q", ["a"]) == [0.5]


def test_concurrent_first_get_reranker_builds_one_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    # Racing first calls must share one model, not each load their own copy.
    builds: list[str] = []

    class _SlowEncoder:
        def __init__(self, model: str) -> None:
            builds.append(model)
            time.sleep(0.05)

        def predict(self, pairs: list[tuple[str, str]]) -> list[float]:
            return [0.5] * len(pairs)

    stub = types.ModuleType("sentence_transformers")
    stub.CrossEncoder = _SlowEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub)

    cfg = Settings(reranker_provider="local", reranker_model="stub-concurrent-build")
    got: list[Reranker] = []
    threads = [threading.Thread(target=lambda: got.append(get_reranker(cfg))) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(builds) == 1
    assert len({id(r) for r in got}) == 1


# ── GW-3 graph rerank slots + bridge context ─────────────────────────────────────────────
def _graph_only(c: _Candidate, bridge: str | None = None) -> _Candidate:
    c.signals = {"graph"}
    c.bridge = bridge
    return c


def test_graph_slots_lift_graph_only_candidates_into_the_head() -> None:
    # top_n=2 would re-score only a,b; the best graph-only candidate below (d, not e) joins
    # the head and can outrank them. c (also found by BM25) is not slotted.
    cands = _fused("a", "b", "c", "d", "e")
    cands[2].signals = {"bm25", "graph"}
    _graph_only(cands[3])
    _graph_only(cands[4])
    reranker = _LogitReranker({"a": 0.1, "b": 0.2, "d": 0.9})
    out = _rerank(cands, "q", reranker=reranker, top_n=2, graph_slots=1)
    assert [c.text for c in out] == ["d", "b", "a", "c", "e"]


def test_no_graph_slots_keeps_the_window() -> None:
    cands = _fused("a", "b", "c")
    _graph_only(cands[2])
    out = _rerank(cands, "q", reranker=_LogitReranker({"a": 0.1, "b": 0.2}), top_n=2)
    assert [c.text for c in out] == ["b", "a", "c"]


def test_bridge_context_scores_graph_only_candidates_by_the_mean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from arango_memory.config import settings
    cands = _fused("a", "d")
    _graph_only(cands[1], "[via X: seed]")
    reranker = _LogitReranker({"a": 0.5, "d": 0.0, "[via X: seed] d": 0.8})
    out = _rerank(cands, "q", reranker=reranker, top_n=2)
    assert [(c.text, round(c.fused_score, 3)) for c in out] == [("a", 0.5), ("d", 0.4)]

    monkeypatch.setattr(settings, "graph_rerank_bridge", False)
    out = _rerank(_fused("a", "d"), "q", reranker=reranker, top_n=2)
    assert [c.text for c in out] == ["a", "d"]


def test_bridge_context_skips_candidates_other_arms_found() -> None:
    cands = _fused("a", "d")
    cands[1].signals = {"bm25", "graph"}
    cands[1].bridge = "[via X: seed]"
    out = _rerank(cands, "q", reranker=_LogitReranker({"a": 0.5, "d": 0.1}), top_n=2)
    assert [c.text for c in out] == ["a", "d"]


@pytest.mark.parametrize(("mentions", "cap", "rare"), [(5, 5, True), (6, 5, False), (500, 0, True),
                                                      (None, 5, True)])
def test_a_common_bridge_entity_gives_no_bridge_reading(
    monkeypatch: pytest.MonkeyPatch, mentions: int | None, cap: int, rare: bool,
) -> None:
    # GW-5: an entity in more than GRAPH_BRIDGE_MAX_MENTIONS memories (a speaker's name) links
    # look-alikes; 0 means no limit.
    from arango_memory.config import settings
    from arango_memory.retrieve.search import _candidate
    monkeypatch.setattr(settings, "graph_bridge_max_mentions", cap)
    c = _candidate({"key": "k", "text": "t", "bridge": "Orion", "bridge_mentions": mentions,
                    "seed_text": "s"})
    assert (c.bridge == "[via Orion: s]") is rare
    assert c.common_bridge is not rare


def test_graph_slots_skip_memories_reached_through_a_common_entity() -> None:
    cands = _fused("a", "b", "c", "d")
    _graph_only(cands[2]).common_bridge = True
    _graph_only(cands[3])
    out = _rerank(cands, "q", reranker=_LogitReranker({"a": 0.1, "b": 0.2, "d": 0.9}), top_n=2,
                  graph_slots=1)
    assert [c.text for c in out] == ["d", "b", "a", "c"]


# ── HttpReranker (hosted / self-hosted `/rerank`, PR D) ──────────────────────────────────
def test_http_reranker_aligns_results_and_sends_auth_header() -> None:
    seen: list[tuple[str, dict[str, str], dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
        # Returned in ranked order (index 2 first, index 0 second, index 1 omitted → 0.0).
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 2, "relevance_score": 0.92},
                    {"index": 0, "relevance_score": 0.35},
                ]
            },
        )

    reranker = HttpReranker(
        url="https://api.cohere.com/v2/rerank",
        model="rerank-v3.5",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    scores = reranker.score("northwind arr", ["doc0", "doc1", "doc2"])
    assert scores == [0.35, 0.0, 0.92]
    assert reranker.score("northwind arr", []) == []  # empty short-circuits without HTTP
    assert len(seen) == 1
    url, headers, payload = seen[0]
    assert url == "https://api.cohere.com/v2/rerank"
    assert headers["authorization"] == "Bearer test-key"
    assert payload == {
        "model": "rerank-v3.5",
        "query": "northwind arr",
        "documents": ["doc0", "doc1", "doc2"],
        "top_n": 3,
    }


def test_http_reranker_supports_voyage_data_envelope_and_top_k() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "relevance_score": 0.88},
                    {"index": 0, "relevance_score": 0.12},
                ]
            },
        )

    reranker = HttpReranker(
        url="https://api.voyageai.com/v1/rerank",
        model="rerank-2",
        api_key="v-key",
        response_key="data",
        top_param="top_k",
        transport=httpx.MockTransport(handler),
    )
    assert reranker.score("q", ["a", "b"]) == [0.12, 0.88]
    assert seen[0]["top_k"] == 2


def test_http_reranker_error_degrades_gracefully_in_rerank() -> None:
    reranker = HttpReranker(
        url="https://reranker.local/rerank",
        model="m",
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="overloaded")),
    )
    out = _rerank(_fused("a", "b"), "q", reranker=reranker, top_n=2)
    assert [c.text for c in out] == ["a", "b"]  # degraded to fused order (§15)


@pytest.mark.parametrize(
    ("provider", "expected_url", "expected_model"),
    [
        ("cohere", "https://api.cohere.com/v2/rerank", "rerank-v3.5"),
        ("jina", "https://api.jina.ai/v1/rerank", "jina-reranker-v2-base-multilingual"),
        ("voyage", "https://api.voyageai.com/v1/rerank", "rerank-2"),
    ],
)
def test_get_reranker_builds_hosted_providers_with_sensible_defaults(
    provider: str, expected_url: str, expected_model: str
) -> None:
    r = get_reranker(Settings(reranker_provider=provider, reranker_api_key="k"))  # type: ignore[arg-type]
    assert isinstance(r, HttpReranker)
    assert r.url == expected_url
    assert r.model == expected_model

    # Missing key fails loudly (no silent fallback to fake).
    with pytest.raises(RuntimeError, match="RERANKER_API_KEY"):
        get_reranker(Settings(reranker_provider=provider, reranker_api_key=None))  # type: ignore[arg-type]


def test_get_reranker_http_requires_base_url_and_allows_keyless_self_hosted() -> None:
    with pytest.raises(RuntimeError, match="RERANKER_BASE_URL"):
        get_reranker(Settings(reranker_provider="http", reranker_base_url=None))

    r = get_reranker(
        Settings(
            reranker_provider="http",
            reranker_base_url="http://tei:8080/rerank",
            reranker_model="BAAI/bge-reranker-v2-m3",
        )
    )
    assert isinstance(r, HttpReranker)
    assert r.url == "http://tei:8080/rerank"
    assert r.model == "BAAI/bge-reranker-v2-m3"
