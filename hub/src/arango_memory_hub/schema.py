"""The hub's collections, indexes and graph (docs/CODE_GRAPH.md section 8).

Everything here is named `hub_*`. The coordination collections arrive with the packages that
use them.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from arango.database import StandardDatabase
from arango.exceptions import ArangoServerError

PREFIX = "hub_"
SCHEMA_VERSION = 2

META_COLLECTION = "hub_meta"
DOCUMENT_COLLECTIONS: tuple[str, ...] = (
    META_COLLECTION,
    "hub_repos",
    "hub_components",
    "hub_packages",
    "hub_contracts",
    "hub_files",
    "hub_calls",
    "hub_map_links",
    "hub_link_choices",
    "hub_changes",
    "hub_runs",
    "hub_staging",
)
EDGE_COLLECTIONS: tuple[str, ...] = ("hub_links",)
COLLECTIONS = DOCUMENT_COLLECTIONS + EDGE_COLLECTIONS

GRAPH_NAME = "hub_graph"
_EDGE_DEFINITIONS = [
    {
        "edge_collection": "hub_links",
        "from_vertex_collections": ["hub_components"],
        "to_vertex_collections": ["hub_contracts", "hub_packages"],
    }
]

_BY_REPO = {"name": "idx_hub_repo", "fields": ["tenant_id", "repo"]}
# Clean-up only. ArangoDB removes expired documents some time later, so queries check the time.
_EXPIRES = {"name": "idx_hub_expires", "type": "ttl", "fields": ["expires_at"], "expireAfter": 0}

_INDEXES: dict[str, list[dict[str, Any]]] = {
    "hub_repos": [{"name": "idx_hub_tenant", "fields": ["tenant_id"]}],
    "hub_components": [_BY_REPO],
    "hub_packages": [{"name": "idx_hub_tenant", "fields": ["tenant_id"]}],
    "hub_contracts": [_BY_REPO],
    "hub_files": [_BY_REPO],
    "hub_map_links": [
        {"name": "idx_hub_to", "fields": ["tenant_id", "to"]},
        {"name": "idx_hub_from", "fields": ["tenant_id", "from"]},
    ],
    "hub_changes": [{"name": "idx_hub_time", "fields": ["tenant_id", "at"]}, _EXPIRES],
    "hub_runs": [_BY_REPO, _EXPIRES],
    "hub_staging": [_BY_REPO, _EXPIRES],
    "hub_links": [
        {"name": "idx_hub_tenant", "fields": ["tenant_id"]},
        {
            "name": "idx_hub_used_by",
            "fields": ["_to", "kind"],
            "storedValues": ["_from", "certainty", "repo"],
        },
        {
            "name": "idx_hub_uses",
            "fields": ["_from", "kind"],
            "storedValues": ["_to", "certainty"],
        },
    ],
    "hub_calls": [{"name": "idx_hub_call", "fields": ["tenant_id", "method", "path"]}],
}

_VERSION_KEY = "schema_version"
_CONFLICT = 409
_DATABASE_NOT_FOUND = 1228


class SchemaError(RuntimeError):
    """The database does not hold a schema this version of the hub can use."""


def recorded_version(db: StandardDatabase) -> int:
    """The schema version in the database, or 0 if the hub has never run here."""
    if not db.has_collection(META_COLLECTION):
        return 0
    doc = cast("dict[str, Any] | None", db.collection(META_COLLECTION).get(_VERSION_KEY))
    return int(doc["version"]) if doc else 0


def _existing(db: StandardDatabase) -> set[str]:
    return {c["name"] for c in cast("list[dict[str, Any]]", db.collections())}


def is_current(db: StandardDatabase) -> bool:
    return recorded_version(db) == SCHEMA_VERSION and set(COLLECTIONS) <= _existing(db)


@contextmanager
def _unless_another_hub_did_it() -> Iterator[None]:
    """Two hubs that start together do the same work, and the later one gets a conflict."""
    try:
        yield
    except ArangoServerError as exc:
        if exc.http_code != _CONFLICT:
            raise


def migrate(db: StandardDatabase) -> None:
    """Create or upgrade the `hub_*` collections. Safe to repeat, and to run twice at once."""
    found = recorded_version(db)
    if found > SCHEMA_VERSION:
        raise SchemaError(
            f"the hub schema here is version {found}, newer than this hub knows "
            f"({SCHEMA_VERSION}); upgrade arango-memory-hub"
        )
    existing = _existing(db)
    for name in COLLECTIONS:
        if name in existing:
            continue
        with _unless_another_hub_did_it():
            db.create_collection(name, edge=name in EDGE_COLLECTIONS)
    for name, indexes in _INDEXES.items():
        for index in indexes:
            db.collection(name).add_index({"type": "persistent", **index})
    if not db.has_graph(GRAPH_NAME):
        with _unless_another_hub_did_it():
            db.create_graph(GRAPH_NAME, edge_definitions=_EDGE_DEFINITIONS)
    with _unless_another_hub_did_it():
        db.collection(META_COLLECTION).insert(
            {"_key": _VERSION_KEY, "version": SCHEMA_VERSION}, overwrite_mode="replace"
        )


def ensure_hub_schema(db: StandardDatabase) -> None:
    """What the hub does when it starts. A login that may not create collections is fine as long
    as an administrator has run `arango-memory-hub migrate`."""
    try:
        if not is_current(db):
            migrate(db)
    except ArangoServerError as exc:
        if exc.error_code == _DATABASE_NOT_FOUND:
            raise SchemaError(
                f"database {db.name} does not exist; start the memory core first, "
                "or run `arango-memory-hub migrate`"
            ) from exc
        if exc.http_code in (401, 403):
            raise SchemaError(
                "the hub's database login may not create its collections; "
                "an administrator must run `arango-memory-hub migrate` first"
            ) from exc
        raise


def installed(db: StandardDatabase) -> dict[str, int]:
    """The hub's collections in this database, with their document counts."""
    existing = _existing(db)
    return {
        name: cast(int, db.collection(name).count()) for name in COLLECTIONS if name in existing
    }


def uninstall(db: StandardDatabase) -> list[str]:
    """Drop the hub's graph and collections, and nothing else. Returns what was dropped."""
    if db.has_graph(GRAPH_NAME):
        db.delete_graph(GRAPH_NAME, drop_collections=False)
    dropped = list(installed(db))
    for name in dropped:
        db.delete_collection(name, ignore_missing=True)
    return dropped
