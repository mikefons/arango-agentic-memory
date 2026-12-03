"""Forget and purge reach every place a subject's data lives, and nothing comes back (§17)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
from arango.database import StandardDatabase
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from arango_memory import redis_client
from arango_memory.config import ApiKeyEntry, settings
from arango_memory.embedding import FakeEmbedder
from arango_memory.embedding_cache import embed_cached, embedding_cache
from arango_memory.ingest.procedural import get_steps, record_step
from arango_memory.ingest.queue import ArangoQueue, InProcessQueue, WriteIntent, WriteQueue
from arango_memory.ingest.store import store
from arango_memory.langchain.history import ArangoChatMessageHistory
from arango_memory.retrieve.prime import prime
from arango_memory.security.forget import forget, purge

_SIDE = ("sessions", "write_intents", "failed_writes", "ontology_proposals")


def _rows(db: StandardDatabase, collection: str, tenant: str, agent: str | None = None) -> int:
    query = """
    FOR d IN @@c
      FILTER (d.tenant_id || d.intent.tenant_id) == @t
        AND (@a == null OR (d.agent_id || d.intent.agent_id) == @a)
      COLLECT WITH COUNT INTO n RETURN n
    """
    return next(db.aql.execute(query, bind_vars={"@c": collection, "t": tenant, "a": agent}))


def _seed_side_rows(db: StandardDatabase, tenant: str, agent: str) -> None:
    store(db, content="Alice works at Acme", tenant_id=tenant, agent_id=agent, session_id="s")
    ArangoQueue(db, lease_seconds=30).enqueue(
        WriteIntent(content="pending", tenant_id=tenant, agent_id=agent))
    db.collection("failed_writes").insert(
        {"kind": "write", "intent": {"content": "dead", "tenant_id": tenant, "agent_id": agent}})
    name = next(db.aql.execute(
        "FOR e IN entities FILTER e.tenant_id == @t AND e.agent_id == @a RETURN e.name",
        bind_vars={"t": tenant, "a": agent}))
    db.collection("ontology_proposals").insert(
        {"tenant_id": tenant, "status": "pending", "examples": [{"a": name, "b": "x"}]})


@pytest.mark.parametrize("erase", [forget, purge])
def test_erasing_a_tenant_removes_queued_failed_and_proposed_rows(
    db: StandardDatabase, erase: Any
) -> None:
    _seed_side_rows(db, "gone", "a")
    _seed_side_rows(db, "kept", "a")
    erase(db, tenant_id="gone")
    for name in ("write_intents", "failed_writes", "ontology_proposals"):
        assert _rows(db, name, "gone") == 0, name
        assert _rows(db, name, "kept") == 1, name
    assert _rows(db, "sessions", "gone") == (0 if erase is purge else 1)
    assert _rows(db, "sessions", "kept") == 1


def test_agent_purge_spares_the_other_agent(db: StandardDatabase) -> None:
    _seed_side_rows(db, "t", "a1")
    store(db, content="Zed runs Initech", tenant_id="t", agent_id="a2", session_id="s")
    ArangoQueue(db, lease_seconds=30).enqueue(
        WriteIntent(content="other", tenant_id="t", agent_id="a2"))
    db.collection("ontology_proposals").insert(
        {"tenant_id": "t", "status": "pending", "examples": [{"a": "Zed", "b": "Initech"}]})
    purge(db, tenant_id="t", agent_id="a1")
    for name in ("sessions", "write_intents", "failed_writes"):
        assert _rows(db, name, "t", "a1") == 0, name
    assert _rows(db, "sessions", "t", "a2") == 1
    assert _rows(db, "write_intents", "t", "a2") == 1
    assert [p["examples"][0]["a"] for p in db.collection("ontology_proposals").all()] == ["Zed"]


# ── tool steps ────────────────────────────────────────────
def _step(db: StandardDatabase, **extra: Any) -> str:
    return record_step(db, tool_name="lookup", outcome="success", tenant_id="t", agent_id="a",
                       **{"arguments": {"q": "private"}, **extra})


def test_soft_forget_hides_tool_steps(db: StandardDatabase) -> None:
    _step(db, pattern_summary="old summary")
    assert forget(db, tenant_id="t")["steps"] == 1
    assert get_steps(db, tenant_id="t", agent_id="a") == []
    assert prime(db, task="lookup", tenant_id="t", agent_id="a").steps == []


def test_a_forgotten_step_recorded_again_starts_over(db: StandardDatabase) -> None:
    _step(db, pattern_summary="old summary")
    _step(db)
    forget(db, tenant_id="t")
    _step(db, arguments={"other": "new"})
    (step,) = get_steps(db, tenant_id="t", agent_id="a")
    assert step["arguments"] == {"other": "new"}  # no key of the forgotten call returns
    assert step["use_count"] == 1 and step["pattern_summary"] == ""


def test_a_reused_step_holds_only_the_latest_arguments(db: StandardDatabase) -> None:
    _step(db, arguments={"q": "first"}, pattern_summary="kept")
    _step(db, arguments={"other": "second"})
    (step,) = get_steps(db, tenant_id="t", agent_id="a")
    assert step["arguments"] == {"other": "second"}
    assert step["use_count"] == 2 and step["pattern_summary"] == "kept"


# ── chat transcript ───────────────────────────────────────
def test_soft_forget_hides_the_chat_transcript(db: StandardDatabase) -> None:
    history = ArangoChatMessageHistory(db, tenant_id="t", agent_id="a", session_id="s")
    history.add_message(HumanMessage(content="my private note"))
    forget(db, tenant_id="t")
    assert history.messages == []
    history.add_message(HumanMessage(content="a later note"))
    assert [m.content for m in history.messages] == ["a later note"]


def test_transcript_keeps_turns_whose_memory_only_decayed(db: StandardDatabase) -> None:
    history = ArangoChatMessageHistory(db, tenant_id="t", agent_id="a", session_id="s")
    history.add_message(HumanMessage(content="an old note"))
    db.aql.execute("FOR m IN memories UPDATE m WITH { invalid_at: '2026-01-01' } IN memories")
    assert [m.content for m in history.messages] == ["an old note"]
    forget(db, tenant_id="t")  # forgetting reaches already-decayed turns too
    assert history.messages == []


def test_soft_forget_hides_a_turn_whose_memory_expired(db: StandardDatabase) -> None:
    history = ArangoChatMessageHistory(db, tenant_id="t", agent_id="a", session_id="s")
    history.add_message(HumanMessage(content="a scratch note"))
    db.aql.execute("FOR m IN memories REMOVE m IN memories")  # a working memory's TTL
    forget(db, tenant_id="t")
    assert history.messages == []


# ── embedding cache ───────────────────────────────────────
def test_purge_clears_the_tenants_cached_embeddings(db: StandardDatabase) -> None:
    embedding_cache.clear()
    for tenant in ("gone", "kept"):
        embed_cached(FakeEmbedder(), "a name", tenant_id=tenant)
    purge(db, tenant_id="gone")
    assert embedding_cache.size("gone") == 0 and embedding_cache.size("kept") == 1


def test_purge_clears_the_tenants_shared_cache_entries(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fakeredis.FakeRedis()
    monkeypatch.setattr(redis_client, "get_redis", lambda: fake)
    monkeypatch.setattr(settings, "redis_url", "redis://fake")
    for tenant in ("gone", "gone*", "kept"):
        embed_cached(FakeEmbedder(), "a name", tenant_id=tenant)
    purge(db, tenant_id="gone")
    assert len(fake.keys("emb:*")) == 2


# ── queue ─────────────────────────────────────────────────
@pytest.fixture(params=["memory", "arango"])
def queue(request: pytest.FixtureRequest, db: StandardDatabase) -> WriteQueue:
    return InProcessQueue() if request.param == "memory" else ArangoQueue(db, lease_seconds=30)


def test_discard_drops_unclaimed_and_reports_claimed(queue: WriteQueue) -> None:
    for agent, text in (("a", "one"), ("a", "two"), ("b", "three")):
        queue.enqueue(WriteIntent(content=text, tenant_id="t", agent_id=agent))
    queue.enqueue(WriteIntent(content="other", tenant_id="u", agent_id="a"))
    held = queue.claim()
    assert held is not None

    dropped, claimed = queue.discard("t", "a")
    assert dropped == 1 and claimed == [held.handle]
    assert queue.claimed(claimed) == claimed
    queue.ack(held)
    assert queue.claimed(claimed) == []
    assert queue.pending_count("t") == 1 and queue.pending_count("u") == 1


def test_a_released_claim_is_dropped_too(queue: WriteQueue) -> None:
    queue.enqueue(WriteIntent(content="one", tenant_id="t", agent_id="a"))
    held = queue.claim()
    assert held is not None
    _, claimed = queue.discard("t", None)
    queue.nack(held)
    assert queue.claimed(claimed) == []
    assert queue.claim() is None


# ── endpoint ──────────────────────────────────────────────
_CTX = {"tenant_id": "t_race", "agent_id": "a", "access_level": "write"}


@pytest.mark.parametrize("hard", [False, True])
def test_forget_waits_for_a_commit_in_progress(
    api: TestClient, db: StandardDatabase, monkeypatch: pytest.MonkeyPatch, hard: bool
) -> None:
    """A write the worker is committing when forget arrives must not survive it."""
    from arango_memory.ingest import worker as worker_module

    started, release = threading.Event(), threading.Event()
    real = worker_module.commit_intent

    def slow(*args: Any, **kwargs: Any) -> None:
        started.set()
        assert release.wait(10)
        real(*args, **kwargs)

    monkeypatch.setattr(worker_module, "commit_intent", slow)
    api.post("/v1/store", json={"content": "slow write", "ctx": _CTX})
    assert started.wait(10)
    threading.Timer(0.5, release.set).start()
    began = time.perf_counter()
    resp = api.post("/v1/forget", json={"tenant_id": "t_race", "access_level": "write",
                                        "hard": hard})
    assert time.perf_counter() - began >= 0.4
    assert resp.status_code == 200 and resp.json()["in_flight"] == 0
    assert api.app.state.queue.discard("t_race", None) == (0, [])  # type: ignore[attr-defined]
    left = list(db.aql.execute(
        "FOR m IN memories FILTER m.tenant_id == 't_race' AND m.invalid_at == null RETURN 1"))
    assert left == []
    total = db.collection("memories").count()
    assert total == (0 if hard else 1)  # it landed, then was erased


def test_forget_reports_a_commit_that_outlasts_the_wait(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arango_memory.api import app as app_module
    from arango_memory.ingest import worker as worker_module

    started, release = threading.Event(), threading.Event()

    def stuck(*args: Any, **kwargs: Any) -> None:
        started.set()
        release.wait(10)

    monkeypatch.setattr(worker_module, "commit_intent", stuck)
    monkeypatch.setattr(app_module, "_FORGET_WAIT_SECONDS", 0.2)
    api.post("/v1/store", json={"content": "stuck write", "ctx": _CTX})
    assert started.wait(10)
    try:
        resp = api.post("/v1/forget", json={"tenant_id": "t_race", "access_level": "write"})
        assert resp.status_code == 200 and resp.json()["in_flight"] == 1
    finally:
        release.set()


@pytest.fixture
def bound_key() -> Iterator[dict[str, str]]:
    original = settings.api_keys
    settings.api_keys = {
        "k_bound": ApiKeyEntry(tenant_id="t_auth", scope="write", agent_ids=["mine", "crew::*"]),
        "k_tenant": ApiKeyEntry(tenant_id="t_auth", scope="write"),
    }
    yield {"authorization": "Bearer k_bound"}
    settings.api_keys = original


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.parametrize(("agent", "status"), [
    (None, 403), ("other", 403), ("crew::insight", 403), ("mine", 200), ("crew::query", 200),
])
def test_an_agent_bound_key_erases_only_its_own_agents(
    api: TestClient, bound_key: dict[str, str], hard: bool, agent: str | None, status: int
) -> None:
    body = {"tenant_id": "t_auth", "agent_id": agent, "access_level": "write", "hard": hard}
    assert api.post("/v1/forget", json=body, headers=bound_key).status_code == status


def test_an_unbound_key_erases_the_whole_tenant(
    api: TestClient, bound_key: dict[str, str]
) -> None:
    body = {"tenant_id": "t_auth", "access_level": "write"}
    headers = {"authorization": "Bearer k_tenant"}
    assert api.post("/v1/forget", json=body, headers=headers).status_code == 200
