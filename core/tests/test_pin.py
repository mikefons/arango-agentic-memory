"""Pinned memories: no entity extraction, no decay, never swept (`pin=True`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from arango.database import StandardDatabase
from fastapi.testclient import TestClient

from arango_memory.config import settings
from arango_memory.ingest.queue import WriteIntent
from arango_memory.ingest.store import store
from arango_memory.ingest.worker import WriteWorker
from arango_memory.lifecycle.decay import decay_sweep
from arango_memory.mcp import tools
from arango_memory.models import utcnow_iso
from arango_memory.retrieve.search import _BM25_QUERY, RetrieveResult, _run, retrieve


def _age(db: StandardDatabase, key: str, days: float) -> None:
    then = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    db.collection("memories").update({"_key": key, "accessed_at": then})


def _mentions(db: StandardDatabase, key: str) -> int:
    cursor = db.aql.execute(
        "RETURN COUNT(FOR m IN mentions FILTER m._from == @id RETURN 1)",
        bind_vars={"id": f"memories/{key}"},
    )
    return next(iter(cursor))


def test_pinned_store_skips_extraction_and_marks_the_memory(db: StandardDatabase) -> None:
    ctx = {"tenant_id": "t_pin", "agent_id": "a"}
    plain = store(db, content="Alice moved to Paris", turn_index=0, **ctx)
    pinned = store(db, content="Alice prefers Berlin", turn_index=1, pin=True, **ctx)

    assert plain.entity_ids and _mentions(db, plain.memory_ids[0]) > 0
    assert pinned.entity_ids == [] and _mentions(db, pinned.memory_ids[0]) == 0
    assert db.collection("memories").get(pinned.memory_ids[0])["pinned"] is True
    assert db.collection("memories").get(plain.memory_ids[0])["pinned"] is False


def test_pinning_stored_text_marks_the_existing_memory(db: StandardDatabase) -> None:
    ctx = {"tenant_id": "t_repin", "agent_id": "a"}
    first = store(db, content="ship on fridays", **ctx).memory_ids[0]
    again = store(db, content="ship on fridays", pin=True, **ctx).memory_ids[0]

    assert again == first
    assert db.collection("memories").get(first)["pinned"] is True


def test_working_memory_cannot_be_pinned(db: StandardDatabase) -> None:
    with pytest.raises(ValueError, match="pinned"):
        store(db, content="scratch", tenant_id="t", agent_id="a", memory_type="working",
              pin=True)


def test_decay_sweep_never_retires_a_pinned_memory(
    db: StandardDatabase, mark_superseded: Callable[..., None]
) -> None:
    ctx = {"tenant_id": "t_pin_sweep", "agent_id": "a"}
    successor = store(db, content="golf current", turn_index=0, **ctx).memory_ids[0]
    kept = store(db, content="golf kept", turn_index=1, pin=True, **ctx).memory_ids[0]
    dropped = store(db, content="golf dropped", turn_index=2, **ctx).memory_ids[0]
    mark_superseded(db, kept, successor, days_ago=500)
    mark_superseded(db, dropped, successor, days_ago=500)

    assert decay_sweep(db, after_days=180, tenant_id="t_pin_sweep") == 1
    assert db.collection("memories").get(kept)["invalid_at"] is None
    assert db.collection("memories").get(dropped)["invalid_at"] is not None


def test_pinned_memory_keeps_full_strength_in_ranking(
    db: StandardDatabase,
    wait_for_searchable: Callable[..., RetrieveResult],
) -> None:
    ctx = {"tenant_id": "t_pin_rank", "agent_id": "a"}
    old_pin = store(db, content="hotel signal pinned", turn_index=0, pin=True, **ctx)
    old = store(db, content="hotel signal plain", turn_index=1, **ctx)
    _age(db, old_pin.memory_ids[0], 300)
    _age(db, old.memory_ids[0], 300)
    wait_for_searchable(db, query="hotel signal", **ctx)

    rows = _run(db, _BM25_QUERY, {
        "query": "hotel signal", "tenant_id": "t_pin_rank", "agent_ids": ["a"], "pool": 10,
        "now": utcnow_iso(), "rec_w": settings.recency_weight,
        "rec_h": settings.recency_horizon_days,
    })
    assert [r["text"] for r in rows][0] == "hotel signal pinned"

    hits = retrieve(db, query="hotel signal", k=10, **ctx).hits
    assert hits[0].text == "hotel signal pinned"


def test_pin_travels_through_the_queue_and_skips_batching() -> None:
    intent = WriteIntent(content="x", tenant_id="t", agent_id="a", pin=True)
    assert intent.retried().pin is True
    assert not WriteWorker._batchable(intent)
    assert WriteWorker._batchable(WriteIntent(content="x", tenant_id="t", agent_id="a")) \
        == (settings.memory_mode == "lite")


def test_api_store_pins_and_rejects_pinned_working_memory(
    api: TestClient, db: StandardDatabase
) -> None:
    ctx = {"tenant_id": "t_pin_api", "agent_id": "a", "access_level": "write"}
    resp = api.post("/v1/store", json={
        "content": "India decided on Postgres", "ctx": ctx, "pin": True, "sync": True,
    })
    assert resp.status_code == 200
    key = resp.json()["memory_ids"][0]
    assert db.collection("memories").get(key)["pinned"] is True
    assert _mentions(db, key) == 0

    bad = api.post("/v1/store", json={
        "content": "scratch", "ctx": ctx, "pin": True, "memory_type": "working",
    })
    assert bad.status_code == 422


def test_mcp_store_tool_passes_pin(api: TestClient, db: StandardDatabase) -> None:
    got = tools.store_memory(api, content="Juliet note", tenant_id="t_pin_mcp", agent_id="a",
                             pin=True)
    tools.flush_memory(api, tenant_id="t_pin_mcp", agent_id="a")
    assert db.collection("memories").get(got["memory_ids"][0])["pinned"] is True


def test_pinning_past_the_cap_unpins_the_oldest(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "pin_capacity", 2)
    ctx = {"tenant_id": "t_pin_cap", "agent_id": "a"}
    keys = [store(db, content=f"kilo note {i}", turn_index=i, pin=True, **ctx).memory_ids[0]
            for i in range(3)]
    _age(db, keys[0], 500)
    mems = db.collection("memories")

    # Three pins over a cap of 2 released keys[0]; re-pinning it makes it the newest pin, so
    # now keys[1] is the oldest and is released.
    store(db, content="kilo note 0", turn_index=0, pin=True, **ctx)
    assert [mems.get(k)["pinned"] for k in keys] == [True, False, True]

    released = mems.get(keys[1])
    assert released["pinned_at"] is None

    # The cap is per agent: another agent's pins don't count.
    other = store(db, content="kilo other", tenant_id="t_pin_cap", agent_id="b", pin=True)
    assert mems.get(other.memory_ids[0])["pinned"] is True
    assert sum(mems.get(k)["pinned"] for k in keys) == 2
