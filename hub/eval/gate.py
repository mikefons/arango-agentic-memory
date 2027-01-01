"""Measures Gate 0 with stated service links (docs/CODE_GRAPH.md).

    python eval/gate.py SYSTEM CHECKOUTS [--json FILE]

stated/ holds the `calls` a team would write, taken from the hand-made maps. Every check but the
first works on the same facts, so a system is read once.

A suggested link is a pair of components that `suggest` prints when nobody has stated anything.
It is correct if the hand-made map has that pair, or if reading the code shows it
(verdicts/pairs.tsv).
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from score import HERE, read, rows, score, share

from arango_memory_hub.facts import RepositoryFacts, StatedCall, StatedRoute
from arango_memory_hub.hub_file import parse_hub_file
from arango_memory_hub.link import LinkedMap, Ref, link
from arango_memory_hub.notices import notices

Entry = tuple[str, StatedCall]  # the repository that states it


def stating(facts: Iterable[RepositoryFacts], entries: Iterable[Entry]) -> list[RepositoryFacts]:
    mine: dict[str, list[StatedCall]] = defaultdict(list)
    for address, entry in entries:
        mine[address].append(entry)
    return [r.model_copy(update={"stated_calls": mine[r.repository]}) for r in facts]


def mistakes(facts: list[RepositoryFacts], good: list[Entry]) -> list[tuple[str, Entry]]:
    """Every stated link, spoiled in each way a person could get it wrong."""
    planted = []
    for address, entry in good:
        other = next((r for r in facts if r.repository != address), None)
        changes: dict[str, dict[str, Any]] = {
            "misspelled target": {"target": f"{entry.target}x"},
            "misspelled source": {"source": f"{entry.source}x"},
            "target not scanned": {"target": "github.com/acme/not-here"},
            "calls itself": {"target": entry.source},
        }
        if other:
            outside = f"{other.repository}/{other.components[0].path}"
            changes["speaks for another repository"] = {"source": outside}
        planted += [(k, (address, entry.model_copy(update=c))) for k, c in changes.items()]
    # A name that two components share, whether or not the linker knows that they do.
    for repository in facts:
        places = defaultdict(set)
        for component in repository.components:
            for name in {component.name, component.path}:
                places[name].add(component.path)
        for name in sorted(n for n, p in places.items() if len(p) > 1):
            source = next(c.path for c in repository.components if c.path not in places[name])
            entry = StatedCall(source=source, target=name)
            planted.append(("name of several", (repository.repository, entry)))
    return planted


def told(found: LinkedMap, facts: Iterable[RepositoryFacts]) -> set[tuple[Ref, Ref]]:
    """Who would be warned about whom, if every route of the system changed."""
    pairs = set()
    for repository in facts:
        by_path = {c.path: c.id for c in repository.components}
        for file in repository.files:
            if file.component not in by_path:
                continue
            target = Ref(repository=repository.repository, component=by_path[file.component])
            for serve in file.serves:
                pairs |= {
                    (n.source, n.target) for n in notices(found, target, serve.method, serve.path)
                }
    return pairs


def gate(system: str, checkouts: Path) -> dict[str, Any]:
    facts = read(system, checkouts)
    pinned = json.loads((HERE / "systems.json").read_text())[system]
    short = {r.repository: name for r, name in zip(facts, pinned, strict=True)}
    folder = {(r.repository, c.id): c.path for r in facts for c in r.components}

    def pair(source: Ref, target: Ref) -> tuple[str, str]:
        ends = (source, target)
        first, last = (f"{short[r.repository]}:{folder[r.repository, r.component]}" for r in ends)
        return first, last

    result: dict[str, Any] = {"system": system}
    packages = score(system, facts)
    result |= {k: v for k, v in packages.items() if k.startswith("packages")}

    mapped = {(r["from"], r["to"]) for r in rows(HERE / f"maps/{system}.calls.tsv")
              if r["to"] != "-"}  # fmt: skip
    good: list[Entry] = []
    for address, name in short.items():
        file = HERE / f"stated/{system}/{name}.yml"
        if file.exists():
            good += [(address, e) for e in parse_hub_file(file.read_bytes()).stated_calls()]
    found = link(stating(facts, good))
    stated = {pair(s.source, s.target) for s in found.stated}
    result["stated links on the map"] = share(len(stated & mapped), len(mapped))
    result["stated links that are wrong"] = sorted(stated - mapped)
    result["stated links reported as problems"] = [p.model_dump() for p in found.problems]

    # Names do not depend on calls and packages, and leaving those out saves most of the time.
    bare = [
        r.model_copy(update={"files": [
            f.model_copy(update={"calls": [], "depends": []}) for f in r.files if f.serves
        ]}) for r in facts
    ]  # fmt: skip
    planted = mistakes(facts, good)
    caught = 0
    passed = []
    for kind, entry in planted:
        alone = link(stating(bare, [entry]))
        if alone.problems and not alone.stated:
            caught += 1
        else:
            passed.append((kind, entry[1].model_dump()))
    # No pinned system has two components with one name, so give another one the target's name.
    shared = 0
    for address, entry in good:
        alike = []
        for r in bare:
            there = [c for c in r.components if entry.target in (
                c.path, f"{short[r.repository]}/{c.path}"
            ) and (r.repository == address or "/" in str(entry.target))]  # fmt: skip
            extra = [c.model_copy(update={"id": "copy", "path": "a/copy", "stated_id": c.path})
                     for c in there]  # fmt: skip
            alike.append(r.model_copy(update={"components": [*r.components, *extra]}))
        alone = link(stating(alike, [(address, entry)]))
        several = [p for p in alone.problems if p.reason.startswith("several")]
        shared += bool(several) and not alone.stated
    result["targets with a shared name reported"] = share(shared, len(good))

    address, first = good[0]
    wrong_route = first.model_copy(update={"routes": [StatedRoute(path="/no/such/route")]})
    planted_route = link(stating(bare, [(address, wrong_route)]))
    caught += any(p.key == "routes" for p in planted_route.problems)
    result["planted mistakes reported"] = share(caught, len(planted) + 1)
    result["planted mistakes missed"] = passed

    warned = {pair(*ends) for ends in told(found, facts)}
    silent = link(stating(facts, []))
    result["components warned"] = len(warned)
    result["warnings without a stated link"] = sorted(warned - stated)
    result["warnings when nothing is stated"] = len(told(silent, facts))

    suggested = {pair(s.source, s.target): s for s in silent.suggested}
    judged = {(r["from"], r["to"]): r["correct"] for r in rows(HERE / "verdicts/pairs.tsv")}
    right = {p for p in suggested if p in mapped or judged.get(p) == "yes"}
    result["suggested links correct"] = share(len(right), len(suggested))
    result["suggested links to judge"] = [
        (*p, s.calls, f"{s.first.path}:{s.first.line}") for p, s in sorted(suggested.items())
        if p not in mapped and p not in judged
    ]  # fmt: skip
    result["suggested links wrong"] = sorted(p for p in suggested if judged.get(p) == "no")
    result["mapped links suggested"] = share(len(mapped & suggested.keys()), len(mapped))
    result["same map in another order"] = (
        link(stating(reversed(facts), good)).model_dump_json() == found.model_dump_json()
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("system")
    parser.add_argument("checkouts", type=Path)
    parser.add_argument("--json", type=Path, help="also write everything to this file")
    args = parser.parse_args()
    result = gate(args.system, args.checkouts)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n")
    for name, value in result.items():
        print(f"{name}: {len(value) if isinstance(value, list) else value}")


if __name__ == "__main__":
    main()
