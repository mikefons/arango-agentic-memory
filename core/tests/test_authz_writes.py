"""Agent binding on every route that changes a tenant (DESIGN.md §17, MA-7)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from arango.database import StandardDatabase
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from arango_memory.config import ApiKeyEntry, settings

_TENANT_WIDE: dict[str, dict[str, Any]] = {
    "/v1/dream": {},
    "/v1/decay": {},
    "/v1/salience": {},
    "/v1/community": {},
    "/v1/ontology/scan": {},
    "/v1/ontology/approve": {"key": "missing"},
    "/v1/ontology/reject": {"key": "missing"},
}


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "ontology_evolution", True)
    original = settings.api_keys
    settings.api_keys = {
        "bound_write": ApiKeyEntry(tenant_id="t", scope="write", agent_ids=["crew::*", "mine"]),
        "bound_cons": ApiKeyEntry(tenant_id="t", scope="consolidate", agent_ids=["crew::*"]),
        "free_write": ApiKeyEntry(tenant_id="t", scope="write"),
    }
    yield
    settings.api_keys = original


def _post(api: TestClient, path: str, bearer: str, agent: str = "mine", **body: Any) -> int:
    ctx = {"tenant_id": "t", "agent_id": agent, "access_level": "write"}
    return api.post(
        path, json={"ctx": ctx, **body}, headers={"authorization": f"Bearer {bearer}"}
    ).status_code


@pytest.mark.parametrize("path", sorted(_TENANT_WIDE))
@pytest.mark.parametrize(
    ("key", "allowed"), [("bound_write", False), ("bound_cons", True), ("free_write", True)]
)
def test_tenant_wide_routes_need_consolidate_from_a_bound_key(
    api: TestClient, keys: None, path: str, key: str, allowed: bool
) -> None:
    status = _post(api, path, key, **_TENANT_WIDE[path])
    assert status == (200 if allowed else 403)


def test_every_write_route_is_accounted_for(api: TestClient) -> None:
    """A new mutating route must be added here, with its agent rule."""
    posts = {
        r.path for r in api.app.routes  # type: ignore[attr-defined]
        if isinstance(r, APIRoute) and "POST" in r.methods
    }
    reads = {"/v1/retrieve", "/v1/prime", "/v1/flush"}
    per_agent = {
        "/v1/store", "/v1/store_many", "/v1/step", "/v1/forget", "/v1/seed", "/v1/supersede",
    }
    assert posts == reads | per_agent | set(_TENANT_WIDE)


# ── store_many ────────────────────────────────────────────
@pytest.mark.parametrize(("key", "agent", "status"), [
    ("bound_write", "mine", 200),
    ("bound_write", "other", 403),
    ("bound_write", "crew::insight", 403),
    ("bound_cons", "crew::insight", 200),
    ("free_write", "other", 200),
    ("free_write", "crew::insight", 403),
])
def test_store_many_follows_the_agent_rules(
    api: TestClient, keys: None, key: str, agent: str, status: int
) -> None:
    assert _post(api, "/v1/store_many", key, agent, items=[{"content": "hi"}]) == status


# ── seed ──────────────────────────────────────────────────
@pytest.mark.parametrize(("key", "agent", "status"), [
    ("bound_write", "mine", 200),
    ("bound_write", "other", 403),
    ("bound_write", "crew::insight", 403),
    ("bound_cons", "crew::insight", 200),
    ("free_write", "other", 200),
    ("free_write", "crew::insight", 403),
])
def test_seed_follows_the_agent_rules(
    api: TestClient, keys: None, key: str, agent: str, status: int
) -> None:
    assert _post(api, "/v1/seed", key, agent, profile={"role": "analyst"}) == status


# ── supersede ─────────────────────────────────────────────
def _entity(db: StandardDatabase, key: str, agent: str, tenant: str = "t") -> None:
    db.collection("entities").insert({
        "_key": key, "tenant_id": tenant, "agent_id": agent, "name": key, "label": "Concept",
        "invalid_at": None,
    })


@pytest.mark.parametrize(("key", "new_agent", "old_agent", "status"), [
    ("bound_write", "mine", "mine", 200),
    ("bound_write", "mine", "other", 403),
    ("bound_write", "other", "mine", 403),
    ("bound_write", "mine", "crew::insight", 403),
    ("bound_cons", "crew::a", "crew::insight", 200),
    ("free_write", "mine", "other", 200),
])
def test_supersede_checks_both_entities_agents(
    api: TestClient, db: StandardDatabase, keys: None,
    key: str, new_agent: str, old_agent: str, status: int,
) -> None:
    _entity(db, "new", new_agent)
    _entity(db, "old", old_agent)
    caller = "crew::a" if key == "bound_cons" else "mine"
    assert _post(api, "/v1/supersede", key, caller, new_key="new", old_key="old") == status
    retired = db.collection("entities").get("old")["invalid_at"] is not None  # type: ignore[index]
    assert retired is (status == 200)


def test_supersede_checks_the_callers_agent_too(
    api: TestClient, db: StandardDatabase, keys: None
) -> None:
    _entity(db, "new", "mine")
    _entity(db, "old", "mine")
    assert _post(api, "/v1/supersede", "bound_write", "other",
                 new_key="new", old_key="old") == 403


@pytest.mark.parametrize("old_key", ["missing", "theirs"])
def test_supersede_hides_missing_and_foreign_entities(
    api: TestClient, db: StandardDatabase, keys: None, old_key: str
) -> None:
    _entity(db, "new", "mine")
    _entity(db, "theirs", "mine", tenant="u")
    assert _post(api, "/v1/supersede", "bound_write", new_key="new", old_key=old_key) == 404


def test_open_mode_is_unchanged(api: TestClient, db: StandardDatabase) -> None:
    _entity(db, "new", "a")
    _entity(db, "old", "b::insight")
    ctx = {"tenant_id": "t", "agent_id": "z", "access_level": "write"}
    assert api.post("/v1/dream", json={"ctx": ctx}).status_code == 200
    body = {"ctx": ctx, "new_key": "new", "old_key": "old"}
    assert api.post("/v1/supersede", json=body).status_code == 200
