"""Schema migration runner (DESIGN.md §6)."""

from __future__ import annotations

from arango.database import StandardDatabase

from arango_memory.schema.migrations import (
    META_COLLECTION,
    MIGRATIONS,
    Migration,
    _applied_version,
    run_migrations,
)

# `ensure_schema` (the db fixture) already applied the real migrations; synthetic ones sit above.
_BASE = max((m.version for m in MIGRATIONS), default=0)


def test_applies_in_version_order_and_records_version(db: StandardDatabase) -> None:
    calls: list[int] = []
    migrations = [
        Migration(_BASE + 2, "second", lambda d: calls.append(2)),
        Migration(_BASE + 1, "first", lambda d: calls.append(1)),
    ]
    applied = run_migrations(db, migrations=migrations)

    assert calls == [1, 2]  # sorted by version, not list order
    assert applied == _BASE + 2
    assert _applied_version(db) == _BASE + 2


def test_is_idempotent(db: StandardDatabase) -> None:
    calls: list[int] = []
    migrations = [Migration(_BASE + 1, "first", lambda d: calls.append(1))]
    run_migrations(db, migrations=migrations)
    run_migrations(db, migrations=migrations)

    assert calls == [1]  # applied exactly once
    assert _applied_version(db) == _BASE + 1


def test_applies_only_pending(db: StandardDatabase) -> None:
    calls: list[int] = []
    first = Migration(_BASE + 1, "first", lambda d: calls.append(1))
    second = Migration(_BASE + 2, "second", lambda d: calls.append(2))
    run_migrations(db, migrations=[first])          # → version 1
    run_migrations(db, migrations=[first, second])  # only 2 is pending

    assert calls == [1, 2]
    assert _applied_version(db) == _BASE + 2


def test_ensure_schema_creates_meta_at_baseline(db: StandardDatabase) -> None:
    # The `db` fixture already ran ensure_schema, which runs migrations.
    assert db.has_collection(META_COLLECTION)
    assert _applied_version(db) == max((m.version for m in MIGRATIONS), default=0)


def test_event_time_migration_rewrites_old_formats_as_iso(db: StandardDatabase) -> None:
    from arango_memory.schema.migrations import _normalize_event_times

    mems = db.collection("memories")
    rows = {"mig_lme": "2023/05/20 (Sat) 02:21", "mig_iso": "2024-01-31",
            "mig_junk": "someday", "mig_none": None}
    for key, when in rows.items():
        mems.insert({"_key": key, "tenant_id": "t_mig", "event_time": when,
                     "idempotency_key": key}, overwrite=True)

    _normalize_event_times(db)

    assert mems.get("mig_lme")["event_time"] == "2023-05-20T02:21:00"
    assert mems.get("mig_iso")["event_time"] == "2024-01-31"
    assert mems.get("mig_junk")["event_time"] == "someday"  # unreadable: left as is
    assert mems.get("mig_none")["event_time"] is None


def test_entity_vector_index_is_rebuilt_with_the_tenant(db: StandardDatabase) -> None:
    from arango_memory.schema.collections import ensure_vector_index
    from arango_memory.schema.migrations import _drop_plain_entity_vector_index

    def stored(collection: str) -> list[object]:
        return [i.get("storedValues") for i in db.collection(collection).indexes()  # type: ignore[union-attr]
                if i["type"] == "vector"]

    plain = {"type": "vector", "name": "idx_vector", "fields": ["embedding"],
             "params": {"metric": "cosine", "dimension": 4, "nLists": 2}}
    for collection in ("entities", "memories"):
        db.collection(collection).insert_many(
            [{"tenant_id": "t", "idempotency_key": str(i), "name": str(i), "label": "X",
              "embedding": [1.0, float(i), 0.0, 1.0]} for i in range(4)], silent=True)
        db.collection(collection).add_index(plain)

    _drop_plain_entity_vector_index(db)
    assert stored("entities") == []
    assert len(stored("memories")) == 1  # only the entity index changes

    assert ensure_vector_index(db, dimensions=4, n_lists=2, collection="entities")
    assert stored("entities") == [["tenant_id"]]
    _drop_plain_entity_vector_index(db)  # nothing left to do
    assert stored("entities") == [["tenant_id"]]
