"""`arango-memory-hub`: run the hub and manage its collections."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from arango.exceptions import ArangoError
from arango_memory.client import ArangoMemoryClient

from . import __version__
from .config import HubSettings
from .errors import ScanError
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


def _scan(places: list[str], *, as_json: bool) -> int:
    """Show the map of some checkouts. Needs no database and stores nothing."""
    try:
        from .link import link
        from .read.repository import read_repository
    except ImportError as exc:
        raise ScanError('scanning needs: pip install "arango-memory-hub[reader]"') from exc

    repositories = []
    for place in places:
        name, equals, path = place.rpartition("=")
        repositories.append(read_repository(Path(path), name=name if equals else None))
    found = link(repositories)
    if as_json:
        facts = [r.model_dump(mode="json", exclude_defaults=True) for r in repositories]
        print(json.dumps({"repositories": facts, "map": found.model_dump(mode="json")}, indent=2))
        return 0
    names = {}
    for repository in repositories:
        print(repository.repository)
        for component in repository.components:
            names[repository.repository, component.id] = component.name
            print(f"  {component.name} ({component.kind}, {component.path})")
    for certainty in ("confirmed", "likely", "candidate"):
        links = [item for item in found.links if item.certainty == certainty]
        print(f"\n{certainty}: {len(links)}")
        for item in links:
            source = names[item.source.repository, item.source.component]
            target = names[item.target.repository, item.target.component]
            first = item.places[0]
            print(f"  {source} -> {target}  {item.through}  [{item.reason}]")
            more = f" and {item.count - 1} more" if item.count > 1 else ""
            print(f"    {first.path}:{first.line or 1}{more}")
    counts = Counter(item.reason for item in found.unmatched)
    left = ", ".join(f"{n} {reason}" for reason, n in sorted(counts.items()))
    print(f"\ncalls without a link: {left or 0}")
    if found.unowned:
        print(f"calls left out, because their file belongs to no component: {found.unowned}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arango-memory-hub", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the hub's API")
    commands.add_parser("migrate", help="create or upgrade the hub's collections")
    scan = commands.add_parser("scan", help="show the map of some checkouts, without storing it")
    scan.add_argument("checkout", nargs="+", help="PATH, or NAME=PATH without a remote")
    scan.add_argument("--json", action="store_true", help="print all facts and links")
    remove = commands.add_parser("uninstall", help="delete the hub's collections and graph")
    remove.add_argument("--yes", action="store_true", help="delete without asking again")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "scan":
            return _scan(args.checkout, as_json=args.json)
        settings = HubSettings()
        if args.command == "serve":
            return _serve(settings)
        if args.command == "migrate":
            return _migrate(settings)
        return _uninstall(settings, confirmed=args.yes)
    except (ArangoError, SchemaError, ScanError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
