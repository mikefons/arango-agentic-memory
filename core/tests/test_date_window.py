"""A question that names a span ("four weeks ago") also searches the memories dated in it."""

from __future__ import annotations

from datetime import datetime

import pytest
from arango.database import StandardDatabase
from fastapi.testclient import TestClient

from arango_memory.config import settings
from arango_memory.eval.longmemeval import _question_date
from arango_memory.ingest.store import store
from arango_memory.retrieve.dates import date_window
from arango_memory.retrieve.search import force_view_sync, retrieve

SAT = datetime(2023, 4, 22, 8, 1)  # a Saturday


@pytest.mark.parametrize(("text", "covers", "misses"), [
    ("What did I buy four weeks ago?", "2023-03-25", "2023-04-10"),
    ("Who did I go with to the music event last Saturday?", "2023-04-15", "2023-04-21"),
    ("What did I fix a couple of days ago?", "2023-04-20", "2023-04-10"),
    ("I mentioned a museum two months ago. Was a friend there?", "2023-02-21", "2023-04-01"),
    ("Where did I eat yesterday?", "2023-04-21", "2023-04-15"),
])
def test_named_spans_become_windows(text: str, covers: str, misses: str) -> None:
    start, end = date_window(text, SAT) or ("", "")
    assert start <= covers < end
    assert not start <= misses < end


@pytest.mark.parametrize("text", [
    "How many weeks ago did I start the course?",  # asks for the span, names none
    "What is my favourite museum?",
])
def test_no_window_without_a_named_span(text: str) -> None:
    assert date_window(text, SAT) is None


def test_question_date_is_read_from_the_converted_question() -> None:
    assert _question_date("[Today's date is 2023/04/22 (Sat) 08:01.] Who?") == "2023-04-22T08:01:00"
    assert _question_date("Who?") is None


def test_window_brings_in_a_memory_that_shares_no_words(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = "t_dw1"
    for day in range(1, 21):
        store(db, content=f"I want to buy more house plants, idea number {day}",
              tenant_id=t, agent_id="a", event_time=f"2023-04-{day:02d}T09:00:00")
    store(db, content="Picked up a carbon road bike from the shop downtown",
          tenant_id=t, agent_id="a", event_time="2023-03-25T09:00:00")
    force_view_sync(db, t)

    def texts() -> list[str]:
        result = retrieve(db, query="What did I buy four weeks ago?", tenant_id=t,
                          agent_id="a", k=5, rerank=False, query_time="2023-04-22T08:01:00")
        return [h.text for h in result.hits]

    monkeypatch.setattr(settings, "date_window", False)
    assert not any("road bike" in x for x in texts())
    monkeypatch.setattr(settings, "date_window", True)
    assert any("road bike" in x for x in texts())


def test_bad_query_time_is_a_caller_error(db: StandardDatabase) -> None:
    with pytest.raises(ValueError, match="query_time"):
        retrieve(db, query="x", tenant_id="t_dw2", agent_id="a", query_time="last tuesday")


def test_api_counts_back_from_query_time(
    db: StandardDatabase, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = "t_dw4"
    for day in range(1, 21):
        store(db, content=f"I want to buy more house plants, idea number {day}",
              tenant_id=t, agent_id="a", event_time=f"2023-04-{day:02d}T09:00:00")
    store(db, content="Picked up a carbon road bike from the shop downtown",
          tenant_id=t, agent_id="a", event_time="2023-03-25T09:00:00")
    force_view_sync(db, t)
    monkeypatch.setattr(settings, "date_window", True)

    def texts(**opts: object) -> list[str]:
        r = api.post("/v1/retrieve", json={
            "query": "What did I buy four weeks ago?", "ctx": {"tenant_id": t, "agent_id": "a"},
            "opts": {"k": 5, "rerank": False, **opts},
        })
        assert r.status_code == 200, r.text
        return [h["text"] for h in r.json()["hits"]]

    assert not any("road bike" in x for x in texts())  # counted from now: a 2023 date is out
    assert any("road bike" in x for x in texts(query_time="2023-04-22T08:01:00"))


def test_bad_query_time_is_a_422(api: TestClient) -> None:
    r = api.post("/v1/retrieve", json={
        "query": "x", "ctx": {"tenant_id": "t_dw5", "agent_id": "a"},
        "opts": {"query_time": "last tuesday"},
    })
    assert r.status_code == 422
    assert "query_time" in r.text


def test_date_slots_add_window_memories_that_lost_on_rank(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = "t_dw3"
    for day in range(1, 11):
        store(db, content=f"I want to buy more house plants, idea number {day}",
              tenant_id=t, agent_id="a", event_time=f"2023-04-{day:02d}T09:00:00")
    store(db, content="Picked up a carbon road bike from the shop downtown",
          tenant_id=t, agent_id="a", event_time="2023-03-25T09:00:00")
    force_view_sync(db, t)
    monkeypatch.setattr(settings, "date_window", True)
    monkeypatch.setattr(settings, "rrf_date_weight", 0.1)  # the window alone loses on rank

    def texts() -> list[str]:
        result = retrieve(db, query="What did I buy four weeks ago?", tenant_id=t,
                          agent_id="a", k=2, rerank=False, query_time="2023-04-22T08:01:00")
        return [h.text for h in result.hits]

    monkeypatch.setattr(settings, "date_window_slots", 0)
    assert not any("road bike" in x for x in texts())
    monkeypatch.setattr(settings, "date_window_slots", 1)
    hits = texts()
    assert len(hits) == 3 and "road bike" in hits[-1]
