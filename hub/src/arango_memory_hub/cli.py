"""`arango-memory-hub`: run the hub and manage its collections."""

from __future__ import annotations

import argparse
import sys

from arango.exceptions import ArangoError
from arango_memory.client import ArangoMemoryClient

from . import __version__
from .config import HubSettings
from .schema import SCHEMA_VERSION, SchemaError, installed, migrate, uninstall


def _serve(settings: HubSettings) -> int:
    import uvicorn

    from .api.app import create_app

    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
    return 0


def _migrate(settings: HubSettings) -> int:
    connection = settings.connection()
    migrate(ArangoMemoryClient(connection).connect())
    print(f"hub schema is at version {SCHEMA_VERSION} in database {connection.arango_db}")
    return 0


def _uninstall(settings: HubSettings, *, confirmed: bool) -> int:
    connection = settings.connection()
    db = ArangoMemoryClient(connection).database(connection.arango_db)
    found = installed(db)
    if not found:
        print(f"nothing to remove: no hub collections in database {connection.arango_db}")
        return 0
    if not confirmed:
        print(f"this would permanently delete from database {connection.arango_db}:")
        for name, count in found.items():
            print(f"  {name}: {count} documents")
        print("nothing was deleted; run again with --yes to delete them")
        return 1
    print("removed " + ", ".join(uninstall(db)))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arango-memory-hub", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the hub's API")
    commands.add_parser("migrate", help="create or upgrade the hub's collections")
    remove = commands.add_parser("uninstall", help="delete the hub's collections and graph")
    remove.add_argument("--yes", action="store_true", help="delete without asking again")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = HubSettings()
    try:
        if args.command == "serve":
            return _serve(settings)
        if args.command == "migrate":
            return _migrate(settings)
        return _uninstall(settings, confirmed=args.yes)
    except (ArangoError, SchemaError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
