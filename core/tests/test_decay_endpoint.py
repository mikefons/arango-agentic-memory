"""Per-tenant decay sweep over HTTP (DESIGN.md §11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from arango.database import StandardDatabase
from fastapi.testclient import TestClient

from arango_memory.ingest.store import store


def _stale_memory(db: StandardDatabase, tenant: str) -> str:
    """A memory superseded long ago and unread since: what the sweep retires."""
    new = store(db, content="new news", tenant_id=tenant, agent_id="a", turn_index=0)
    key = store(db, content="old news", tenant_id=tenant, agent_id="a", turn_index=1).memory_ids[0]
    long_ago = (datetime.now(UTC) - timedelta(days=500)).isoformat()
    db.collection("memories").update({"_key": key, "accessed_at": long_ago,
                                      "superseded_by": new.memory_ids[0],
                                      "superseded_at": long_ago})
    return key


def _retired(db: StandardDatabase, key: str) -> bool:
    doc: Any = db.collection("memories").get(key)
    return doc["invalid_at"] is not None


def _decay(api: TestClient, tenant: str, **body: Any) -> Any:
    ctx = {"tenant_id": tenant, "agent_id": "a", "access_level": "write"}
    return api.post("/v1/decay", json={"ctx": ctx, **body})


def test_decay_retires_only_the_callers_tenant(api: TestClient, db: StandardDatabase) -> None:
    mine = _stale_memory(db, "dk1")
    theirs = _stale_memory(db, "dk2")

    res = _decay(api, "dk1")

    assert res.status_code == 200
    assert res.json() == {"decayed": 1, "dry_run": False}
    assert _retired(db, mine)
    assert not _retired(db, theirs)


def test_decay_dry_run_changes_nothing(api: TestClient, db: StandardDatabase) -> None:
    key = _stale_memory(db, "dk3")

    res = _decay(api, "dk3", dry_run=True)

    assert res.json() == {"decayed": 1, "dry_run": True}
    assert not _retired(db, key)


def test_decay_ignores_a_period_sent_by_the_caller(
    api: TestClient, db: StandardDatabase
) -> None:
    new = store(db, content="fresh", tenant_id="dk4", agent_id="a", turn_index=0).memory_ids[0]
    key = store(db, content="stale", tenant_id="dk4", agent_id="a", turn_index=1).memory_ids[0]
    db.collection("memories").update({"_key": key, "superseded_by": new})

    assert _decay(api, "dk4", after_days=0).json()["decayed"] == 0
    assert not _retired(db, key)


def test_decay_requires_write(api: TestClient) -> None:
    ctx = {"tenant_id": "dk5", "agent_id": "a", "access_level": "read"}
    assert api.post("/v1/decay", json={"ctx": ctx}).status_code == 403
