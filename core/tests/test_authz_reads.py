"""Agent binding on every route that returns a tenant's data (DESIGN.md §17, MA-7)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from arango.database import StandardDatabase
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from arango_memory.config import ApiKeyEntry, settings
from arango_memory.ingest.procedural import record_step
from arango_memory.ingest.store import store
from arango_memory.retrieve.search import force_view_sync, retrieve

_TENANT_WIDE: dict[str, dict[str, str]] = {
    "/v1/graph": {},
    "/v1/stats": {},
    "/v1/entity": {"entity_id": "missing"},
    "/v1/entities": {},
    "/v1/memories": {},
    "/v1/ontology/proposals": {},
}


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "ontology_evolution", True)
    original = settings.api_keys
    settings.api_keys = {
        "bound_read": ApiKeyEntry(tenant_id="t", scope="read", agent_ids=["mine", "crew::*"]),
        "bound_write": ApiKeyEntry(tenant_id="t", scope="write", agent_ids=["mine"]),
        "bound_cons": ApiKeyEntry(tenant_id="t", scope="consolidate", agent_ids=["mine"]),
        "free_read": ApiKeyEntry(tenant_id="t", scope="read"),
    }
    yield
    settings.api_keys = original


@pytest.fixture
def data(api: TestClient, db: StandardDatabase) -> None:
    # each names someone of its own, so each agent has an entity it created
    for agent, name in (("mine", "Alice"), ("crew::q", "Boris"), ("other", "Carol")):
        store(db, content=f"Roster note by {name}", tenant_id="t", agent_id=agent)
        record_step(db, tool_name="lookup", arguments={"by": agent}, outcome="success",
                    tenant_id="t", agent_id=agent)
    force_view_sync(db, "t")


def _auth(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


# ── retrieve / prime ──────────────────────────────────────
@pytest.mark.parametrize("path", ["/v1/retrieve", "/v1/prime"])
@pytest.mark.parametrize(("agent", "read", "expected"), [
    ("mine", None, {"mine"}),
    ("other", None, set()),
    ("other", [], set()),
    ("other", ["other"], set()),
    ("mine", ["other"], set()),
    ("other", ["mine", "other"], {"mine"}),
    ("other", ["crew::q"], {"crew::q"}),
    ("mine", [], {"mine"}),
])
def test_a_bound_key_retrieves_only_its_agents(
    api: TestClient, keys: None, data: None,
    path: str, agent: str, read: list[str] | None, expected: set[str],
) -> None:
    ctx = {"tenant_id": "t", "agent_id": agent, "read_agent_ids": read}
    text = "task" if path == "/v1/prime" else "query"
    res = api.post(path, json={text: "roster note lookup", "ctx": ctx},
                   headers=_auth("bound_read"))
    assert res.status_code == 200
    body: dict[str, Any] = res.json()
    assert {h["agent_id"] for h in body["hits"]} == expected
    if path == "/v1/prime":
        assert {s["agent_id"] for s in body["steps"]} == expected
        if not expected:
            assert body["context"] == "" and body["entities"] == []


def test_an_unbound_key_reads_any_agent(api: TestClient, keys: None, data: None) -> None:
    for read in (None, []):
        ctx = {"tenant_id": "t", "agent_id": "other", "read_agent_ids": read}
        res = api.post("/v1/retrieve", json={"query": "roster note", "ctx": ctx},
                       headers=_auth("free_read"))
        assert {h["agent_id"] for h in res.json()["hits"]} == {"other"}


def test_an_empty_read_list_in_process_reads_nothing(
    db: StandardDatabase, api: TestClient, data: None
) -> None:
    found = retrieve(db, query="roster note", tenant_id="t", agent_id="other",
                     read_agent_ids=[])
    assert found.hits == []


# ── per-agent GETs ────────────────────────────────────────
@pytest.mark.parametrize(("key", "agent", "rows"), [
    ("bound_read", "mine", 1), ("bound_read", "crew::q", 1), ("bound_read", "other", 0),
    ("bound_cons", "other", 0), ("free_read", "other", 1),
])
def test_steps_are_limited_to_the_keys_agents(
    api: TestClient, keys: None, data: None, key: str, agent: str, rows: int
) -> None:
    res = api.get("/v1/steps", params={"tenant_id": "t", "agent_id": agent}, headers=_auth(key))
    assert res.status_code == 200 and len(res.json()["steps"]) == rows


@pytest.mark.parametrize(("key", "agent", "found"), [
    ("bound_read", "mine", True), ("bound_read", "other", False),
    ("bound_cons", "other", True), ("free_read", "other", True),
])
def test_entities_of_an_agent_are_limited_to_the_keys_agents(
    api: TestClient, keys: None, data: None, key: str, agent: str, found: bool
) -> None:
    res = api.get("/v1/entities", params={"tenant_id": "t", "agent_id": agent},
                  headers=_auth(key))
    assert res.status_code == 200 and bool(res.json()["entities"]) is found


@pytest.mark.parametrize(("key", "agents", "expected"), [
    ("bound_read", ["mine"], {"mine"}),
    ("bound_read", ["mine", "crew::q", "other"], {"mine", "crew::q"}),
    ("bound_read", ["other"], set()),
    ("bound_cons", ["other"], {"other"}),
    ("free_read", ["mine", "other"], {"mine", "other"}),
])
def test_memories_by_agent_ids_are_limited_to_the_keys_agents(
    api: TestClient, keys: None, data: None, key: str, agents: list[str], expected: set[str]
) -> None:
    res = api.get(
        "/v1/memories",
        params={"tenant_id": "t", "agent_ids": agents},
        headers=_auth(key),
    )
    assert res.status_code == 200
    assert {m["agent_id"] for m in res.json()["memories"]} == expected


# ── tenant-wide GETs ──────────────────────────────────────
@pytest.mark.parametrize("path", sorted(_TENANT_WIDE))
@pytest.mark.parametrize(("key", "allowed"), [
    ("bound_read", False), ("bound_write", False), ("bound_cons", True), ("free_read", True),
])
def test_tenant_wide_reads_need_consolidate_from_a_bound_key(
    api: TestClient, keys: None, data: None, path: str, key: str, allowed: bool
) -> None:
    res = api.get(path, params={"tenant_id": "t", **_TENANT_WIDE[path]}, headers=_auth(key))
    if not allowed:
        assert res.status_code == 403
    else:
        assert res.status_code == (404 if path == "/v1/entity" else 200)


def test_every_read_route_is_accounted_for(api: TestClient) -> None:
    """A new GET route must be added here, with its agent rule."""
    gets = {
        r.path for r in api.app.routes  # type: ignore[attr-defined]
        if isinstance(r, APIRoute) and "GET" in r.methods and r.path.startswith("/v1/")
    }
    own_rule = {"/v1/steps", "/v1/entities/merges"}  # filtered to the key's agents
    assert gets == own_rule | set(_TENANT_WIDE)
