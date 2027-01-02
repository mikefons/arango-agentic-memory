"""`arango-memory-hub`: run the hub and manage its collections."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from arango.exceptions import ArangoError
from arango_memory.client import ArangoMemoryClient

from . import __version__
from .config import HubSettings
from .errors import HubError, ScanError
from .schema import SCHEMA_VERSION, SchemaError, installed, migrate, uninstall

if TYPE_CHECKING:
    from .facts import RepositoryFacts
    from .link import Link, LinkedMap, Ref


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


def _read_one(place: str) -> RepositoryFacts:
    try:
        from .read.repository import read_repository
    except ImportError as exc:
        raise ScanError('this needs: pip install "arango-memory-hub[reader]"') from exc

    name, equals, path = place.rpartition("=")
    return read_repository(Path(path), name=name if equals else None)


def _read(places: list[str]) -> tuple[list[RepositoryFacts], LinkedMap]:
    """Needs no database and stores nothing."""
    from .link import link

    repositories = [_read_one(place) for place in places]
    return repositories, link(repositories)


def _index(place: str, *, dry_run: bool, as_json: bool, anyway: bool) -> int:
    """Send one checkout's facts to the hub at HUB_URL."""
    facts = _read_one(place)
    from . import client

    root = Path(place.rpartition("=")[2])
    wrong = client.off_default_branch(root)
    if client.has_changes(root):
        wrong = "the checkout has changes that are not committed"
        facts = facts.model_copy(update={"commit": None})  # these are not the commit's facts
    if dry_run:
        manifest, texts = client.payload(facts)
        if as_json:
            files = [f.model_dump(mode="json", exclude_defaults=True) for f in facts.files]
            body = {"address": facts.repository, "manifest": manifest, "files": files}
            print(json.dumps(body, indent=2))
            return 0
        print(f"{facts.repository} at {facts.commit or 'no commit'}")
        print(f"  {len(facts.components)} components, {len(facts.files)} files")
        print(f"  at most {sum(map(len, texts.values())) / 1e6:.1f} MB of facts, no source code")
        if wrong:
            print(f"  would be refused without --anyway: {wrong}")
        print("nothing was sent; add --json to see all of it")
        return 0
    if wrong and not anyway:
        raise ScanError(f"{wrong}; --anyway sends it all the same")
    with client.connect(os.environ) as http:
        result = client.index(http, facts)
    if result is None:
        print(f"{facts.repository}: a later run took over, so this one was not published")
        return 0
    print(
        f"{facts.repository}: {result['components']} components, {result['files_changed']} files"
        f" changed, {result['map_changes']} changes to the map, {result['problems']} problems"
    )
    return 0


def _status() -> int:
    """List the repositories of the hub at HUB_URL."""
    try:
        from . import client
    except ImportError as exc:
        raise ScanError('this needs: pip install "arango-memory-hub[reader]"') from exc

    with client.connect(os.environ) as http:
        found = client.repositories(http)
    for repo in found:
        at = repo["indexed_at"]
        when = f"{datetime.fromtimestamp(at, UTC):%Y-%m-%d %H:%M} UTC" if at else "never"
        commit = (repo["commit"] or "no commit")[:12]
        print(f"{repo['address']}  {commit}  indexed {when}  {repo['components']} components")
        for problem in repo["problems"]:
            written = json.dumps(problem["written"])
            print(f"  .arango-hub.yml: {problem['key']} {written}: {problem['reason']}")
    if not found:
        print("no repositories yet; `index PATH` adds one")
    return 0


def _scan(places: list[str], *, as_json: bool) -> int:
    """Show the map of some checkouts."""
    repositories, found = _read(places)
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

    def name(ref: Ref) -> str:
        return names[ref.repository, ref.component]

    def show(title: str, links: list[Link]) -> None:
        print(f"\n{title}: {len(links)}")
        for item in links:
            print(
                f"  {name(item.source)} -> {name(item.target)}  {item.through}"
                f"  [{item.certainty}: {item.reason}]"
            )
            more = f" and {item.count - 1} more" if item.count > 1 else ""
            print(f"    {item.places[0].path}:{item.places[0].line or 1}{more}")

    show("package links", [i for i in found.links if i.kind == "depends_on"])
    print(f"\nservice links stated in .arango-hub.yml: {len(found.stated)}")
    for stated in found.stated:
        seen = [
            i for i in found.links
            if (i.kind, i.source, i.target) == ("calls", stated.source, stated.target)
        ]  # fmt: skip
        only = f", only {len(stated.routes)} routes" if stated.routes else ""
        calls = f"{sum(i.count for i in seen)} calls seen" if seen else "no call seen"
        print(f"  {name(stated.source)} -> {name(stated.target)}{only}  [{calls}]")
    if found.problems:
        print(f"\nentries in .arango-hub.yml that do not hold: {len(found.problems)}")
        for problem in found.problems:
            print(f"  {problem.repository}: {problem.key} {json.dumps(problem.written)}: "
                  f"{problem.reason}")  # fmt: skip
            for choice in problem.choices:
                print(f"    {json.dumps(choice)}")
    show("calls that nobody stated (suggestions, never used for warnings)",
         [i for i in found.links if i.suggestion])  # fmt: skip
    if found.suggested:
        print(f"{len(found.suggested)} service links to state; `suggest` prints them")
    if found.silent:
        print(f"\nstated nothing, so what they call is not known: {len(found.silent)}")
        print("  " + ", ".join(map(name, found.silent)))
    counts = Counter(item.reason for item in found.unmatched)
    left = ", ".join(f"{n} {reason}" for reason, n in sorted(counts.items()))
    print(f"\ncalls without a link: {left or 0}")
    if found.unowned:
        print(f"calls left out, because their file belongs to no component: {found.unowned}")
    return 0


def _suggest(places: list[str]) -> int:
    """Print the lines that a team could add. Names come from the checkouts, which are not
    trusted, so they are printed as JSON strings. Those are valid YAML and hold no escapes."""
    _, found = _read(places)
    for repository in dict.fromkeys(s.source.repository for s in found.suggested):
        print(f"# For .arango-hub.yml in {json.dumps(repository)}. Check each line first.")
        print("calls:")
        for item in found.suggested:
            if item.source.repository != repository:
                continue
            place = json.dumps(f"{item.first.path}:{item.first.line or 1}")
            print(f"  - from: {json.dumps(item.write_from)}")
            print(f"    to: {json.dumps(item.write_to)}  # {item.calls} calls, first at {place}")
    if not found.suggested:
        print("# nothing to suggest; the scanner can miss calls, so this proves nothing")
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
    suggest = commands.add_parser(
        "suggest", help="print service links to add to .arango-hub.yml, without changing it"
    )
    suggest.add_argument("checkout", nargs="+", help="PATH, or NAME=PATH without a remote")
    index = commands.add_parser("index", help="send a checkout's facts to the hub at HUB_URL")
    index.add_argument("checkout", help="PATH, or NAME=PATH without a remote")
    index.add_argument("--dry-run", action="store_true", help="show what would be sent")
    index.add_argument("--json", action="store_true", help="with --dry-run: print all of it")
    index.add_argument(
        "--anyway", action="store_true",
        help="also with uncommitted changes, or off the default branch",
    )  # fmt: skip
    commands.add_parser("status", help="list the repositories of the hub at HUB_URL")
    remove = commands.add_parser("uninstall", help="delete the hub's collections and graph")
    remove.add_argument("--yes", action="store_true", help="delete without asking again")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "index" and args.json and not args.dry_run:
        parser.error("--json goes with --dry-run")
    try:
        if args.command == "scan":
            return _scan(args.checkout, as_json=args.json)
        if args.command == "suggest":
            return _suggest(args.checkout)
        if args.command == "index":
            return _index(
                args.checkout, dry_run=args.dry_run, as_json=args.json, anyway=args.anyway
            )
        if args.command == "status":
            return _status()
        settings = HubSettings()
        if args.command == "serve":
            return _serve(settings)
        if args.command == "migrate":
            return _migrate(settings)
        return _uninstall(settings, confirmed=args.yes)
    except (ArangoError, SchemaError, ScanError, HubError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
