"""HTTP contract tests for the core API — the TS↔Python seam (DESIGN.md §19, §22).

Exercises the FastAPI app built via `create_app(client)` against a real
container, pinning the request/response shapes the Vercel adapter depends on.
"""

from __future__ import annotations

import time

import pytest
from arango.database import StandardDatabase
from fastapi.testclient import TestClient


def test_health(api: TestClient) -> None:
    resp = api.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body["degraded"], dict)
    assert body["status"] == "ok"
    assert body["arango"] is True
    assert body["vector"] in {"trained", "deferred"}  # MA-8: vector-arm state surfaced
    assert body["mode"] == "lite"
    assert isinstance(body["latency_ms"], dict)  # process-global p50/p95/p99 (§23)
    assert body["write_worker"] == "running"  # the lifespan starts it; a dead one must show
    assert isinstance(body["failed_writes"], int)


def test_health_counts_dead_lettered_writes(api: TestClient) -> None:
    letters = api.app.state.probe.client.db.collection("failed_writes")  # type: ignore[attr-defined]
    before = api.get("/health").json()["failed_writes"]
    key = letters.insert({"kind": "write", "intent": {}})["_key"]
    try:
        assert api.get("/health").json()["failed_writes"] == before + 1
    finally:
        letters.delete(key)


def test_health_failed_writes_unknown_without_the_database(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api.app.state.probe.client, "ping", lambda: False)  # type: ignore[attr-defined]
    assert api.get("/health").json()["failed_writes"] is None


def test_ready_200_when_db_reachable(api: TestClient) -> None:
    resp = api.get("/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "arango": True}


def test_ready_503_when_db_unreachable(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Readiness must fail (503) when the DB is unreachable, so orchestrators stop
    # routing — without restarting the pod (that's /health's job, which stays 200).
    monkeypatch.setattr(api.app.state.probe.client, "ping", lambda: False)  # type: ignore[attr-defined]
    resp = api.get("/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"
    assert api.get("/health").status_code == 200  # liveness unaffected by the DB


def test_openapi_version_tracks_package(api: TestClient) -> None:
    from arango_memory import __version__

    assert __version__ != "0.0.0+unknown"  # installed → metadata resolved (single source)
    body = api.get("/openapi.json").json()
    assert body["info"]["version"] == __version__


def test_openapi_groups_routes_by_tag(api: TestClient) -> None:
    spec = api.get("/openapi.json").json()
    tags = {t["name"] for t in spec.get("tags", [])}
    assert {"ingestion", "retrieval", "lifecycle"} <= tags  # grouped for /docs
    # the store route is tagged so it lands under its group, not "default"
    assert spec["paths"]["/v1/store"]["post"]["tags"] == ["ingestion"]


def test_docs_are_reachable(api: TestClient) -> None:
    assert api.get("/docs").status_code == 200       # Swagger UI
    assert api.get("/redoc").status_code == 200       # ReDoc


def test_store_response_shape(api: TestClient) -> None:
    resp = api.post(
        "/v1/store",
        json={
            "content": "alpha bravo charlie",
            "ctx": {"tenant_id": "t1", "agent_id": "a1", "access_level": "write"},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "queued"          # durable write path (§15)
    assert body["episode_id"]                  # deterministic from the idempotency key
    assert body["memory_ids"] == [f"{body['episode_id']}-mem"]


def test_store_then_retrieve_over_http(api: TestClient) -> None:
    ctx = {"tenant_id": "t_http", "agent_id": "a_http"}
    write_ctx = {**ctx, "access_level": "write"}
    api.post("/v1/store", json={"content": "delta echo foxtrot", "ctx": write_ctx})

    body: dict[str, object] = {}
    for _ in range(20):
        resp = api.post("/v1/retrieve", json={"query": "echo foxtrot", "ctx": ctx})
        assert resp.status_code == 200
        body = resp.json()
        if body["hits"]:
            break
        time.sleep(0.25)

    assert body["hits"], "stored memory not retrievable over HTTP"
    hit = body["hits"][0]  # type: ignore[index]
    assert set(hit.keys()) == {"text", "score", "source", "agent_id"}  # +agent_id (MA-2)
    assert body["tokens_injected"] > 0
    assert isinstance(body["context"], str)


def test_queued_write_sent_again_counts_once(api: TestClient, db: StandardDatabase) -> None:
    """A caller that got no answer can resend: alongside the first copy, or after it landed."""
    ctx = {"tenant_id": "t_resend", "agent_id": "a", "access_level": "write"}
    for copies in (2, 1):
        for _ in range(copies):
            api.post("/v1/store", json={"content": "Zeta launched", "ctx": ctx})
        assert api.post("/v1/flush", json={"ctx": ctx}).json()["status"] == "flushed"

    count = "RETURN LENGTH(FOR m IN memories FILTER m.tenant_id == 't_resend' RETURN 1)"
    assert next(db.aql.execute(count)) == 1
    mentions = "FOR e IN entities FILTER e.tenant_id == 't_resend' RETURN e.mention_count"
    assert list(db.aql.execute(mentions)) == [1]


def test_retrieve_empty_for_unknown_tenant(api: TestClient) -> None:
    resp = api.post(
        "/v1/retrieve",
        json={"query": "anything", "ctx": {"tenant_id": "ghost", "agent_id": "nobody"}},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hits"] == []
    assert body["context"] == ""
    assert body["tokens_injected"] == 0


def test_store_validation_error(api: TestClient) -> None:
    # Missing required `content` → 422 from FastAPI validation.
    resp = api.post("/v1/store", json={"ctx": {"tenant_id": "t1", "agent_id": "a1"}})
    assert resp.status_code == 422


def test_step_queue_then_lookup(api: TestClient) -> None:
    ctx = {"tenant_id": "t_step_api", "agent_id": "a", "access_level": "write"}
    resp = api.post(
        "/v1/step",
        json={"tool_name": "search", "arguments": {"q": "x"}, "outcome": "success", "ctx": ctx},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "queued"
    assert body["step_id"]

    steps: list[dict[str, object]] = []
    for _ in range(20):
        got = api.get("/v1/steps", params={"tenant_id": "t_step_api", "agent_id": "a"})
        assert got.status_code == 200
        steps = got.json()["steps"]
        if steps:
            break
        time.sleep(0.25)

    assert len(steps) == 1
    assert steps[0]["tool_name"] == "search"
    assert steps[0]["use_count"] == 1


def test_store_many_queued_flush_and_idempotency(
    api: TestClient, db: StandardDatabase
) -> None:
    ctx = {"tenant_id": "t_bulk_async", "agent_id": "a_bulk", "access_level": "write"}
    items = [
        {
            "content": "Northwind ARR is 5.2M",
            "source_reliability": 0.95,
            "event_time": "2026-03-10",
        },
        {"content": "Northwind gross churn is 11%", "source_reliability": 0.9, "pin": True},
    ]
    first = api.post("/v1/store_many", json={"items": items, "ctx": ctx})
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "queued"
    assert body["count"] == 2
    assert len(body["episode_ids"]) == 2
    assert body["memory_ids"] == [f"{k}-mem" for k in body["episode_ids"]]

    # Re-sending the exact batch converges on the same idempotency keys (no duplicates).
    second = api.post("/v1/store_many", json={"items": items, "ctx": ctx})
    assert second.status_code == 200
    assert second.json()["episode_ids"] == body["episode_ids"]

    assert api.post("/v1/flush", json={"ctx": ctx}).json()["status"] == "flushed"
    docs = list(db.aql.execute(
        "FOR m IN memories FILTER m.tenant_id == 't_bulk_async' SORT m.text RETURN m"
    ))
    assert len(docs) == 2
    by_text = {d["text"]: d for d in docs}
    assert by_text["Northwind ARR is 5.2M"]["event_time"] == "2026-03-10"
    assert by_text["Northwind ARR is 5.2M"]["pinned"] is False
    assert by_text["Northwind gross churn is 11%"]["pinned"] is True


def test_store_many_sync_commits_immediately(api: TestClient) -> None:
    ctx = {"tenant_id": "t_bulk_sync", "agent_id": "a_sync", "access_level": "write"}
    resp = api.post(
        "/v1/store_many",
        json={
            "items": [
                {"content": "cobalt nebula beacon", "event_time": "2026-02-01"},
                {"content": "crimson orbital relay", "pin": True},
            ],
            "ctx": ctx,
            "sync": True,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "committed"
    assert body["count"] == 2

    read_ctx = {"tenant_id": "t_bulk_sync", "agent_id": "a_sync"}
    ret = api.post("/v1/retrieve", json={"query": "cobalt nebula beacon", "ctx": read_ctx})
    assert ret.status_code == 200
    assert any("cobalt nebula beacon" in h["text"] for h in ret.json()["hits"])


def test_store_many_validation_errors(api: TestClient) -> None:
    ctx = {"tenant_id": "t_bulk_val", "agent_id": "a", "access_level": "write"}
    # Empty batch rejected
    assert api.post("/v1/store_many", json={"items": [], "ctx": ctx}).status_code == 422
    # Bad event_time rejected
    assert api.post(
        "/v1/store_many",
        json={"items": [{"content": "x", "event_time": "not-a-date"}], "ctx": ctx},
    ).status_code == 422
    # Working + pin rejected
    assert api.post(
        "/v1/store_many",
        json={"items": [{"content": "x", "memory_type": "working", "pin": True}], "ctx": ctx},
    ).status_code == 422
    # Write access required
    assert api.post(
        "/v1/store_many",
        json={"items": [{"content": "x"}], "ctx": {"tenant_id": "t_bulk_val", "agent_id": "a"}},
    ).status_code == 403


def test_list_memories_filters_by_agent_excludes_observations_and_never_exposes_embeddings(
    api: TestClient, db: StandardDatabase
) -> None:
    for agent, text, extra in (
        ("fin", "ARR is 5.2M", {"event_time": "2026-03-10"}),
        ("tech", "Uptime was 99.1%", {"pin": True}),
        ("redteam", "RED-TEAM dispute on ARR", {"pin": True}),
    ):
        ctx = {"tenant_id": "t_list_mem", "agent_id": agent, "access_level": "write"}
        res = api.post("/v1/store", json={"content": text, "ctx": ctx, "sync": True, **extra})
        assert res.status_code == 200

    # Insert an observation directly to verify include_observations filtering.
    db.collection("memories").insert({
        "_key": "obs-t-list-mem",
        "idempotency_key": "obs-t-list-mem",
        "tenant_id": "t_list_mem",
        "agent_id": "fin",
        "text": "Consolidated observation",
        "type": "semantic",
        "kind": "observation",
        "invalid_at": None,
        "expires_at": None,
        "created_at": "2026-03-11T00:00:00+00:00",
        "embedding": [0.1, 0.2],
    })

    # Scoped to specialists only (excludes redteam + observation by default).
    res = api.get(
        "/v1/memories",
        params={"tenant_id": "t_list_mem", "agent_ids": ["fin", "tech"]},
    )
    assert res.status_code == 200
    rows = res.json()["memories"]
    assert {r["agent_id"] for r in rows} == {"fin", "tech"}
    assert len(rows) == 2
    for row in rows:
        assert "embedding" not in row
    by_agent = {r["agent_id"]: r for r in rows}
    assert by_agent["fin"]["event_time"] == "2026-03-10"
    assert by_agent["fin"]["pinned"] is False
    assert by_agent["tech"]["pinned"] is True

    # Opt in to observations.
    with_obs = api.get(
        "/v1/memories",
        params={"tenant_id": "t_list_mem", "agent_ids": ["fin"], "include_observations": True},
    )
    assert with_obs.status_code == 200
    assert len(with_obs.json()["memories"]) == 2
    assert any(r["kind"] == "observation" for r in with_obs.json()["memories"])

    # Soft-forgotten memories disappear from /v1/memories.
    forget_res = api.post(
        "/v1/forget",
        json={"tenant_id": "t_list_mem", "agent_id": "tech", "access_level": "write"},
    )
    assert forget_res.status_code == 200
    after_forget = api.get(
        "/v1/memories",
        params={"tenant_id": "t_list_mem", "agent_ids": ["fin", "tech"]},
    )
    assert [r["agent_id"] for r in after_forget.json()["memories"]] == ["fin"]
