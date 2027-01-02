from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from arango.database import StandardDatabase
from arango_memory.client import ArangoMemoryClient
from arango_memory.config import Settings as CoreSettings
from pydantic import ValidationError

from arango_memory_hub.config import HubSettings
from arango_memory_hub.schema import (
    COLLECTIONS,
    GRAPH_NAME,
    META_COLLECTION,
    PREFIX,
    SCHEMA_VERSION,
    SchemaError,
    ensure_hub_schema,
    installed,
    is_current,
    migrate,
    recorded_version,
    uninstall,
)


def test_every_name_is_the_hubs_own() -> None:
    assert all(name.startswith(PREFIX) for name in (*COLLECTIONS, GRAPH_NAME))


def test_migrate_can_be_repeated_and_run_at_once(
    core_settings: CoreSettings, db: StandardDatabase
) -> None:
    def start(_: int) -> None:
        migrate(ArangoMemoryClient(core_settings).database(core_settings.arango_db))

    with ThreadPoolExecutor(4) as threads:
        list(threads.map(start, range(4)))
    migrate(db)

    assert is_current(db)
    assert set(installed(db)) == set(COLLECTIONS)
    assert db.has_graph(GRAPH_NAME)
    names = {index["name"] for index in db.collection("hub_links").indexes()}
    assert {"idx_hub_used_by", "idx_hub_uses"} <= names


def test_a_missing_collection_is_restored(db: StandardDatabase) -> None:
    migrate(db)
    db.delete_collection("hub_calls")
    ensure_hub_schema(db)
    assert db.has_collection("hub_calls")


def test_a_missing_database_says_what_to_do(core_settings: CoreSettings) -> None:
    missing = ArangoMemoryClient(core_settings).database("not_there")
    with pytest.raises(SchemaError, match="migrate"):
        ensure_hub_schema(missing)


def test_a_newer_schema_is_refused(db: StandardDatabase) -> None:
    migrate(db)
    db.collection(META_COLLECTION).update(
        {"_key": "schema_version", "version": SCHEMA_VERSION + 1}
    )
    with pytest.raises(SchemaError, match="upgrade"):
        ensure_hub_schema(db)


def test_uninstall_leaves_collections_it_did_not_create(db: StandardDatabase) -> None:
    db.create_collection("hub_of_someone_else")
    migrate(db)
    assert set(uninstall(db)) == set(COLLECTIONS)
    assert recorded_version(db) == 0
    assert db.has_collection("hub_of_someone_else")
    assert uninstall(db) == []


def test_a_limited_login_needs_an_administrator_to_migrate_first(
    core_settings: CoreSettings, db: StandardDatabase, system_db: StandardDatabase
) -> None:
    """The setup in docs/CODE_GRAPH.md section 2: read the database, write only `hub_*`."""
    user, password = f"hub_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    system_db.create_user(user, password)
    try:
        system_db.update_permission(user, "ro", core_settings.arango_db)
        hub = HubSettings(_env_file=None, db_user=user, db_password=password)
        limited = ArangoMemoryClient(hub.connection(core_settings)).database(
            core_settings.arango_db
        )

        with pytest.raises(SchemaError, match="administrator"):
            ensure_hub_schema(limited)
        migrate(db)
        ensure_hub_schema(limited)
    finally:
        system_db.delete_user(user, ignore_missing=True)


def test_the_hubs_own_login_replaces_the_cores() -> None:
    core = CoreSettings(_env_file=None, arango_db="memory", arango_bearer_token="core-token")
    own = HubSettings(_env_file=None, database="maps", db_user="hub", db_password="pw")

    assert HubSettings(_env_file=None).connection(core) == core
    used = own.connection(core)
    assert (used.arango_db, used.arango_username, used.arango_password) == ("maps", "hub", "pw")
    assert used.arango_bearer_token is None
    assert "pw" not in repr(own)


def test_half_a_login_is_refused() -> None:
    with pytest.raises(ValidationError, match="neither"):
        HubSettings(_env_file=None, db_user="hub")
