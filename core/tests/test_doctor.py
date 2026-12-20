"""`ops doctor`: each check reports ok on a healthy database and warns or fails on the
problem it looks for, without changing anything."""

from __future__ import annotations

from typing import Any

import pytest
from arango.database import StandardDatabase

from arango_memory import doctor
from arango_memory.config import Settings
from arango_memory.doctor import Check, check_vector_index, find_stale_vector_entry, run_checks
from arango_memory.embedding import FakeEmbedder
from arango_memory.ingest.store import store
from arango_memory.models import utcnow_iso
from arango_memory.ops import _build_parser
from arango_memory.schema.collections import ensure_vector_index
from arango_memory.schema.migrations import META_COLLECTION


def _by_name(checks: list[Check]) -> dict[str, Check]:
    return {c.name: c for c in checks}


def _embedder(settings: Settings, version: str = "1") -> FakeEmbedder:
    emb = FakeEmbedder(dimensions=settings.embedding_dimensions)
    emb.version = version
    return emb


def test_healthy_database_reports_all_ok(db: StandardDatabase, settings: Settings) -> None:
    store(db, content="Alice met Bob in Paris", tenant_id="doc_ok", agent_id="a")
    checks = run_checks(db, embedder=_embedder(settings), cfg=settings)
    assert [c.name for c in checks] == [
        "schema", "vector index", "embeddings", "write queue", "dead letters", "decay", "graph"]
    assert {c.name: c.status for c in checks if c.status != "ok"} == {}


def test_doctor_changes_nothing(db: StandardDatabase, settings: Settings) -> None:
    store(db, content="Alice met Bob in Paris", tenant_id="doc_ro", agent_id="a")
    before = {c["name"]: db.collection(c["name"]).count()
              for c in db.collections() if not c["name"].startswith("_")}
    run_checks(db, embedder=_embedder(settings, "2"), cfg=settings)
    after = {c["name"]: db.collection(c["name"]).count()
             for c in db.collections() if not c["name"].startswith("_")}
    assert after == before


def test_missing_schema_fails_and_skips_the_rest(
    client: Any, settings: Settings
) -> None:
    checks = run_checks(client.db, embedder=_embedder(settings), cfg=settings)
    assert len(checks) == 1
    assert checks[0].name == "schema" and checks[0].status == "fail"
    assert "memories" in checks[0].detail


def test_pending_migration_fails(db: StandardDatabase, settings: Settings) -> None:
    db.collection(META_COLLECTION).insert(
        {"_key": "schema_version", "value": 0}, overwrite_mode="replace")
    schema = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))["schema"]
    assert schema.status == "fail" and "v0" in schema.detail


def test_stale_embeddings_warn(db: StandardDatabase, settings: Settings) -> None:
    store(db, content="Alice met Bob in Paris", tenant_id="doc_emb", agent_id="a")
    emb = _by_name(run_checks(db, embedder=_embedder(settings, "2"), cfg=settings))["embeddings"]
    assert emb.status == "warn"
    assert "embeddings-migrate" in emb.hint


def test_dead_letters_warn_with_error_summary(db: StandardDatabase, settings: Settings) -> None:
    for i in range(2):
        db.collection("failed_writes").insert({
            "_key": f"dl{i}", "kind": "write", "intent": {}, "error": "Timeout: no reply",
            "attempts": 3, "failed_at": utcnow_iso()})
    dl = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))["dead letters"]
    assert dl.status == "warn"
    assert "2 failed writes" in dl.detail and "Timeout ×2" in dl.detail


def test_old_queued_write_warns(db: StandardDatabase, settings: Settings) -> None:
    db.collection("write_intents").insert(
        {"_key": "w1", "enqueued_at": "2020-01-01T00:00:00+00:00", "leased_until": None})
    cfg = settings.model_copy(update={"write_queue_backend": "arango"})
    wq = _by_name(run_checks(db, embedder=_embedder(settings), cfg=cfg))["write queue"]
    assert wq.status == "warn" and "1 queued" in wq.detail


def test_decay_backlog_warns(db: StandardDatabase, settings: Settings) -> None:
    new = store(db, content="The current fact", tenant_id="doc_decay", agent_id="a",
                turn_index=0).memory_ids[0]
    store(db, content="An old fact nobody read again", tenant_id="doc_decay", agent_id="a",
          turn_index=1)
    db.aql.execute("FOR m IN memories FILTER m.tenant_id == 'doc_decay' AND m._key != @new "
                   "UPDATE m WITH { accessed_at: '2000-01-01T00:00:00+00:00', superseded_by: @new,"
                   " superseded_at: '2000-01-01T00:00:00+00:00' } IN memories",
                   bind_vars={"new": new})
    decay = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))["decay"]
    assert decay.status == "warn" and "superseded and due to retire" in decay.detail
    live = db.aql.execute("RETURN COUNT(FOR m IN memories FILTER m.tenant_id == 'doc_decay' "
                          "AND m.invalid_at == null RETURN 1)")
    assert next(live) >= 1  # a dry run: nothing retired


def test_orphan_entities_and_dangling_edges_warn(
    db: StandardDatabase, settings: Settings
) -> None:
    store(db, content="Alice met Bob in Paris", tenant_id="doc_graph", agent_id="a")
    db.collection("entities").insert({"tenant_id": "doc_graph", "name": "Nobody",
                                      "label": "PERSON", "invalid_at": None})
    graph = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))["graph"]
    assert graph.status == "warn" and "1 with no mentions" in graph.detail

    db.collection("mentions").insert({"_from": "memories/gone", "_to": "entities/gone"})
    graph = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))["graph"]
    assert graph.status == "warn" and "1 dangling" in graph.detail


def _trained_index(db: StandardDatabase, settings: Settings) -> None:
    for i in range(40):
        store(db, content=f"memory {i} about subject {i}", tenant_id="doc_vec", agent_id="a",
              turn_index=i)
    assert ensure_vector_index(db, dimensions=settings.embedding_dimensions, n_lists=4)


def test_trained_index_with_every_entry_readable_is_ok(
    db: StandardDatabase, settings: Settings
) -> None:
    _trained_index(db, settings)
    assert find_stale_vector_entry(db) is None
    assert check_vector_index(db, settings).status == "ok"


def test_stale_vector_entry_fails(
    db: StandardDatabase, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trained_index(db, settings)
    message = "AQL: failed to materialize document _mm8fqfK--A for collection memories"
    monkeypatch.setattr(doctor, "find_stale_vector_entry", lambda _db: message)
    check = check_vector_index(db, settings)
    assert check.status == "fail"
    assert "_mm8fqfK--A" in check.detail and "vector-rebuild" in check.hint


def test_a_failing_check_does_not_hide_the_others(
    db: StandardDatabase, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: Any) -> Check:
        raise RuntimeError("kaput")

    monkeypatch.setattr(doctor, "check_decay", boom)
    checks = _by_name(run_checks(db, embedder=_embedder(settings), cfg=settings))
    assert checks["decay"].status == "fail" and "kaput" in checks["decay"].detail
    assert checks["graph"].status == "ok"


def test_cli_parser_recognizes_doctor() -> None:
    args = _build_parser().parse_args(["doctor", "--json"])
    assert (args.command, args.json) == ("doctor", True)
