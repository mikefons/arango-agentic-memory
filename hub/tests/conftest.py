"""One ArangoDB container per session, one fresh database per test (as in core/tests)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

# A developer's own .env must not point the tests at a real database or real providers.
for _name in [n for n in os.environ if n.startswith(("ARANGO_", "HUB_"))]:
    del os.environ[_name]
for _provider in ("EMBEDDING", "EXTRACTION", "GENERATION", "RERANKER"):
    os.environ[f"{_provider}_PROVIDER"] = "fake"

import pytest
from arango.database import StandardDatabase
from arango_memory.client import ArangoMemoryClient
from arango_memory.config import Settings as CoreSettings
from arango_memory.schema.collections import ensure_schema
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

ARANGO_IMAGE = "arangodb/enterprise:3.12.9.1"
ROOT_PASSWORD = "testpassword"  # noqa: S105 — throwaway container credential


@pytest.fixture(scope="session")
def arango_url() -> Iterator[str]:
    container = (
        DockerContainer(ARANGO_IMAGE)
        .with_env("ARANGO_ROOT_PASSWORD", ROOT_PASSWORD)
        .with_command("arangod --vector-index=true")
        .with_exposed_ports(8529)
    )
    container.start()
    try:
        wait_for_logs(container, "is ready for business", timeout=180)
        yield f"http://{container.get_container_host_ip()}:{container.get_exposed_port(8529)}"
    finally:
        container.stop()


@pytest.fixture
def core_settings(arango_url: str) -> CoreSettings:
    return CoreSettings(
        _env_file=None,
        arango_url=arango_url,
        arango_db=f"test_{uuid.uuid4().hex[:8]}",
        arango_username="root",
        arango_password=ROOT_PASSWORD,
    )


@pytest.fixture
def system_db(core_settings: CoreSettings) -> StandardDatabase:
    return ArangoMemoryClient(core_settings).database("_system")


@pytest.fixture
def db(core_settings: CoreSettings, system_db: StandardDatabase) -> Iterator[StandardDatabase]:
    """A database that already holds the core's schema, as in a real installation."""
    database = ArangoMemoryClient(core_settings).connect()
    ensure_schema(database)
    yield database
    system_db.delete_database(core_settings.arango_db, ignore_missing=True)
