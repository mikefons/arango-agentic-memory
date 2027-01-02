"""Scores the scanner against the hand-made maps (Gate 0, docs/CODE_GRAPH.md).

    python eval/score.py SYSTEM CHECKOUTS [--json FILE]

CHECKOUTS holds one folder for each repository in systems.json, at the pinned commit.

Links found: every package link of the map, and every mapped call that has a route.
Links correct: package links are compared with the map. Route links are too many to map, so a
fixed random sample is judged by hand, in verdicts/.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from arango_memory_hub.facts import RepositoryFacts
from arango_memory_hub.link import Link, link
from arango_memory_hub.read.repository import read_repository

HERE = Path(__file__).parent
SEED = 20270101
JUDGED = 40  # route links of each certainty
NEAR = 3  # lines between a call and the line its text was found on


def rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="") as file:
        return list(csv.DictReader(file, delimiter="\t"))


def read(system: str, checkouts: Path) -> list[RepositoryFacts]:
    pinned = json.loads((HERE / "systems.json").read_text())[system]
    found = []
    for name, (_, commit) in pinned.items():
        root = checkouts / name
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip
        if head != commit:
            raise SystemExit(f"{name} is at {head}, and the map was made at {commit}")
        found.append(read_repository(root))
    return found


def share(good: int, every: int) -> str:
    return f"{good}/{every} = {good / every:.1%}" if every else "0/0"


def score(system: str, checkouts: Path) -> dict[str, Any]:
    repositories = read(system, checkouts)
    found = link(repositories)
    pinned = json.loads((HERE / "systems.json").read_text())[system]
    short = {r.repository: name for r, name in zip(repositories, pinned, strict=True)}
    folder = {(r.repository, c.id): c.path for r in repositories for c in r.components}
    calls = {
        (short[r.repository], f.path, c.line, c.method, c.path)
        for r in repositories for f in r.files for c in f.calls
    }  # fmt: skip

    def ends(item: Link) -> tuple[str, str]:
        source, target = (
            f"{short[ref.repository]}:{folder[ref.repository, ref.component]}"
            for ref in (item.source, item.target)
        )
        return source, target

    packages = {(*ends(i), i.through): i.certainty for i in found.links if i.kind == "depends_on"}
    routes = {(*ends(i), i.through): i for i in found.links if i.kind == "calls"}
    sure = ("confirmed", "likely")
    result: dict[str, Any] = {"system": system, "unowned": found.unowned}

    mapped, uncounted = (
        {(r["from"], r["to"], r["package"]) for r in rows(HERE / f"maps/{name}.tsv")}
        for name in (f"{system}.packages", "uncounted")
    )
    result["packages found"] = share(sum(packages.get(k) in sure for k in mapped), len(mapped))
    result["packages missed"] = sorted(k for k in mapped if packages.get(k) not in sure)
    for certainty in (*sure, "candidate"):
        mine = {k for k, c in packages.items() if c == certainty} - uncounted
        result[f"packages {certainty} correct"] = share(len(mine & mapped), len(mine))
        result[f"packages {certainty} wrong"] = sorted(mine - mapped)

    outcome: Counter[str] = Counter()
    missed, invented = [], []
    groups: dict[str, Counter[str]] = {}
    for row in rows(HERE / f"maps/{system}.calls.tsv"):
        repository, path, line = row["place"].rsplit(":", 2)
        here = [
            (method, called) for name, file, number, method, called in calls
            if (name, file) == (repository, path) and abs(number - int(line)) <= NEAR
        ]  # fmt: skip
        near = [
            i for (source, _, _), i in routes.items()
            if source == row["from"]
            and any(p.path == path and abs((p.line or 0) - int(line)) <= NEAR for p in i.places)
        ]  # fmt: skip
        if row["to"] == "-":
            if row["route"] != "not a call":
                invented += [(row["place"], row["route"], i.through, i.certainty) for i in near
                             if i.certainty in sure]  # fmt: skip
            continue
        wanted = [routes.get((row["from"], row["to"], r)) for r in row["route"].split("|")]
        seen = [i.certainty for i in wanted if i and here]
        state = (
            "found" if any(c in sure for c in seen)
            else "candidate only" if seen else "call seen, no link" if here else "call not seen"
        )  # fmt: skip
        outcome[state] += 1
        groups.setdefault(row["group"], Counter())[state] += 1
        if state != "found":
            missed.append((row["place"], row["route"], state, sorted(map(str, here))))
    result["routes found"] = share(outcome["found"], outcome.total())
    result["routes found by group"] = {g: dict(c) for g, c in groups.items()}
    result["routes missed"] = missed
    result["linked, but the map has no link"] = invented

    verdicts = {
        (r["from"], r["to"], r["route"]): r for r in rows(HERE / f"verdicts/{system}.tsv")
    }
    for certainty in sure:
        every = sorted(k for k, i in routes.items() if i.certainty == certainty)
        drawn = random.Random(SEED).sample(every, min(JUDGED, len(every)))
        open_ones = [k for k in drawn if k not in verdicts]
        good = sum(verdicts[k]["correct"] == "yes" for k in drawn if k in verdicts)
        result[f"routes {certainty}"] = len(every)
        result[f"routes {certainty} correct"] = share(good, len(drawn) - len(open_ones))
        result[f"routes {certainty} to judge"] = [
            (*k, f"{routes[k].places[0].path}:{routes[k].places[0].line}", routes[k].reason)
            for k in open_ones
        ]  # fmt: skip
    result["routes candidate"] = sum(i.certainty == "candidate" for i in routes.values())
    result["calls without a link"] = dict(Counter(i.reason for i in found.unmatched))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("system")
    parser.add_argument("checkouts", type=Path)
    parser.add_argument("--json", type=Path, help="also write everything to this file")
    args = parser.parse_args()
    result = score(args.system, args.checkouts)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n")
    for name, value in result.items():
        print(f"{name}: {len(value) if isinstance(value, list) else value}")


if __name__ == "__main__":
    main()
