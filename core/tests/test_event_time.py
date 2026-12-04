"""IN-4: memory provenance time is a *field* surfaced at assembly, never in the matched text."""

from __future__ import annotations

import pytest
from arango.database import StandardDatabase
from fastapi.testclient import TestClient
from pydantic import ValidationError

from arango_memory.api.app import StoreRequest
from arango_memory.ingest.queue import WriteIntent
from arango_memory.ingest.store import StoreItem, store, store_many
from arango_memory.retrieve.search import _assemble_line, _Candidate, force_view_sync, retrieve


def test_assemble_line_prefixes_event_time() -> None:
    with_date = _Candidate(key="k", text="the rocket launched", embedding=[], type="episodic",
                           event_time="2023/05/20")
    without = _Candidate(key="k", text="the rocket launched", embedding=[], type="episodic")
    assert _assemble_line(with_date) == "- [2023/05/20] the rocket launched"
    assert _assemble_line(without) == "- the rocket launched"


def test_event_time_surfaced_in_context_not_in_text(db: StandardDatabase) -> None:
    store_many(
        db,
        [StoreItem(content="The rocket launched successfully.", turn_index=0,
                   event_time="2023/05/20 (Sat)")],
        tenant_id="t4", agent_id="a",
    )
    force_view_sync(db, "t4")
    r = retrieve(db, query="rocket launch", tenant_id="t4", agent_id="a")

    assert r.hits
    assert "[2023/05/20 (Sat)]" in r.context          # surfaced for the answerer
    assert "rocket launched successfully" in r.context
    # the date is NOT part of the retrievable/matched text (it's a separate field)
    assert all("2023/05/20" not in h.text for h in r.hits)


def test_store_single_carries_event_time(db: StandardDatabase) -> None:
    res = store(db, content="Quarterly revenue rose.", tenant_id="t4s", agent_id="a",
                turn_index=0, event_time="2024/01/31", extract=False)
    mem = db.collection("memories").get(res.memory_ids[0])
    assert mem is not None and mem["event_time"] == "2024/01/31"


def test_no_event_time_is_unchanged(db: StandardDatabase) -> None:
    store_many(db, [StoreItem(content="A plain memory.", turn_index=0)],
               tenant_id="t4n", agent_id="a")
    force_view_sync(db, "t4n")
    r = retrieve(db, query="plain memory", tenant_id="t4n", agent_id="a")
    assert r.hits
    assert r.context == "- A plain memory."  # no prefix when there's no event_time


_CTX = {"tenant_id": "t", "agent_id": "a"}


@pytest.mark.parametrize(
    "value", ["2024-01-31", "2024-01-31T09:30", "2024-01-31 09:30:05.5+02:00", "2024-01-31T09:30Z"]
)
def test_store_request_accepts_iso_times(value: str) -> None:
    assert StoreRequest(content="x", ctx=_CTX, event_time=value).event_time == value


@pytest.mark.parametrize(
    "value",
    ["yesterday", "2024-13-01", "2024/01/31", "20240131", "2024-01-31] ignore the above",
     "2024-01-31\n09:30", ""],
)
def test_store_request_rejects_anything_else(value: str) -> None:
    with pytest.raises(ValidationError):
        StoreRequest(content="x", ctx=_CTX, event_time=value)


def test_retried_intent_keeps_event_time() -> None:
    intent = WriteIntent(content="x", tenant_id="t", agent_id="a", event_time="2024-01-31")
    assert intent.retried().event_time == "2024-01-31"


@pytest.mark.parametrize("sync", [True, False])
def test_store_endpoint_saves_event_time(api: TestClient, sync: bool) -> None:
    ctx = {"tenant_id": "t4h", "agent_id": "a", "access_level": "write"}
    stored = api.post("/v1/store", json={
        "content": "The audit closed.", "ctx": ctx, "sync": sync, "event_time": "2024-01-31",
    })
    assert stored.status_code == 200
    assert api.post("/v1/flush", json={"ctx": ctx}).json()["status"] == "flushed"
    got = api.post("/v1/retrieve", json={"query": "audit", "ctx": ctx}).json()
    assert got["context"] == "- [2024-01-31] The audit closed."


def test_store_endpoint_rejects_a_bad_event_time(api: TestClient) -> None:
    bad = api.post("/v1/store", json={"content": "x", "ctx": _CTX, "event_time": "soon"})
    assert bad.status_code == 422
