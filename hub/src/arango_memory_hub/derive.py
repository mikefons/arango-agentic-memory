"""Turns facts and links into the documents of the map (docs/CODE_GRAPH.md section 8).

Everything here follows from the facts alone. So the same facts always give the same documents,
however they arrived, and only documents that differ need to be written.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import quote

from .facts import Dependency, RepositoryFacts
from .link import MAX_PLACES, Link, LinkedMap, Ref, served

Doc = dict[str, Any]
# Collection → key → document.
Documents = dict[str, dict[str, Doc]]
DERIVED = (
    "hub_components", "hub_packages", "hub_contracts", "hub_calls", "hub_links", "hub_map_links",
)  # fmt: skip
_BEST = ("confirmed", "likely", "candidate")
_PURL_TYPE = {"go": "golang", "npm": "npm", "pypi": "pypi"}


def key(*parts: str | None) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:40]


def repo_key(tenant: str, address: str) -> str:
    return key(tenant, "repo", address)


def documents(
    tenant: str, repositories: Sequence[RepositoryFacts], found: LinkedMap
) -> Documents:
    return _Builder(tenant, repositories, found).build()


class _Builder:
    def __init__(
        self, tenant: str, repositories: Sequence[RepositoryFacts], found: LinkedMap
    ) -> None:
        self._tenant = tenant
        self._repositories = repositories
        self._found = found
        self._out: Documents = {name: {} for name in DERIVED}
        self._names = {
            Ref(repository=r.repository, component=c.id): c.name
            for r in repositories for c in r.components
        }  # fmt: skip

    def build(self) -> Documents:
        silent = set(self._found.silent)
        for repository in self._repositories:
            depends = self._depends(repository)
            for component in repository.components:
                ref = Ref(repository=repository.repository, component=component.id)
                me = self._component(ref)
                self._add(
                    "hub_components", me, ref.repository,
                    {"name": component.name, "folder": component.path, "kind": component.kind},
                    id=component.id, found_by=component.found_by, states_calls=ref not in silent,
                    facts=component.model_dump_json(exclude_defaults=True),
                )  # fmt: skip
                for package in component.packages:
                    self._edge(
                        "publishes", me, self._package(package.ecosystem, package.name),
                        ref.repository, version=package.version, private=package.private,
                    )  # fmt: skip
                for (ecosystem, name), uses in depends[component.path].items():
                    self._depend(me, ref.repository, self._package(ecosystem, name), uses)
                self._routes(repository, ref, me, component.path)
        for link in self._found.links:
            if link.kind == "calls":
                self._call(link)
        self._unmatched()
        self._summaries()
        return self._out

    # --- one kind of document at a time ---------------------------------------------------------

    def _add(
        self, collection: str, identity: str, address: str | None, summary: Doc | None,
        **fields: Any,
    ) -> None:  # fmt: skip
        """`summary` is what a person would call a change. Line numbers are not in it."""
        doc: Doc = {"_key": identity, "tenant_id": self._tenant, **(summary or {}), **fields}
        if address:
            doc["repo"] = repo_key(self._tenant, address)
        if summary is not None:
            doc["summary"] = {**summary, "repository": address} if address else summary
        text = json.dumps(doc, sort_keys=True)
        doc["digest"] = hashlib.sha256(text.encode()).hexdigest()
        self._out[collection][identity] = doc

    def _component(self, ref: Ref) -> str:
        return key(self._tenant, "component", ref.repository, ref.component)

    def _contract(self, component: str, method: str | None, path: str) -> str:
        return key(self._tenant, "route", component, method, path)

    def _package(self, ecosystem: str, name: str) -> str:
        identity = key(self._tenant, "package", ecosystem, name)
        purl = f"pkg:{_PURL_TYPE[ecosystem]}/{quote(name, safe='/')}"
        self._add("hub_packages", identity, None, None, ecosystem=ecosystem, name=name, purl=purl)
        return f"hub_packages/{identity}"

    def _edge(self, kind: str, component: str, target: str, address: str, **fields: Any) -> None:
        source = f"hub_components/{component}"
        self._add(
            "hub_links", key(kind, source, target), address, None,
            _from=source, _to=target, kind=kind, **{"certainty": "confirmed", **fields},
        )  # fmt: skip

    def _depends(
        self, repository: RepositoryFacts
    ) -> dict[str | None, dict[tuple[str, str], list[tuple[str, Dependency]]]]:
        found: dict[str | None, dict[tuple[str, str], list[tuple[str, Dependency]]]]
        found = defaultdict(lambda: defaultdict(list))
        for file in repository.files:
            for wanted in file.depends:
                found[file.component][wanted.ecosystem, wanted.name].append((file.path, wanted))
        return found

    def _depend(
        self, me: str, address: str, package: str, uses: Sequence[tuple[str, Dependency]]
    ) -> None:
        uses = sorted(uses, key=lambda u: (u[0], u[1].line or 0, u[1].model_dump_json()))
        self._edge(
            "depends_on", me, package, address,
            spec=uses[0][1].spec, version=uses[0][1].version,
            groups=sorted({u.group for _, u in uses}),
            places=[{"path": p, "line": u.line} for p, u in uses[:MAX_PLACES]], count=len(uses),
        )  # fmt: skip

    def _routes(self, repository: RepositoryFacts, ref: Ref, me: str, folder: str) -> None:
        component = next(c for c in repository.components if c.path == folder)
        for serve in sorted(
            served(repository, component),
            key=lambda s: (s.path, s.method or "", s.registration.path, s.registration.start),
            reverse=True,  # the first registration is written last, so it stays
        ):
            identity = self._contract(me, serve.method, serve.path)
            self._add(
                "hub_contracts", identity, ref.repository,
                {"method": serve.method, "path": serve.path, "component_name": component.name},
                type="route", component=me, source=serve.source, framework=serve.framework,
                registration=serve.registration.model_dump(),
                handler=serve.handler.model_dump() if serve.handler else None,
                models=[m.model_dump() for m in serve.models],
            )  # fmt: skip
            self._edge("serves", me, f"hub_contracts/{identity}", ref.repository)

    def _call(self, link: Link) -> None:
        target = self._component(link.target)
        method, _, path = link.through.partition(" ")
        # The route may answer any method, while `through` names the one that was called.
        for served_method in (method, None):
            identity = self._contract(target, served_method, path)
            if identity in self._out["hub_contracts"]:
                self._edge(
                    "calls", self._component(link.source), f"hub_contracts/{identity}",
                    link.source.repository, certainty=link.certainty, suggestion=link.suggestion,
                    reason=link.reason, places=[p.model_dump() for p in link.places],
                    count=link.count,
                )  # fmt: skip
                return

    def _unmatched(self) -> None:
        for call in self._found.unmatched:
            source = self._component(call.source)
            place = call.place.model_dump()
            identity = key(source, call.place.path, str(call.place.line), call.method, call.path)
            self._add(
                "hub_calls", identity, call.source.repository, None,
                component=source, method=call.method, path=call.path, base=call.base,
                outcome=call.reason, place=place,
            )  # fmt: skip

    def _summaries(self) -> None:
        """One document for each pair of components and kind of link between them."""
        groups: dict[tuple[Ref, Ref, str], list[Link]] = defaultdict(list)
        for link in self._found.links:
            groups[link.source, link.target, link.kind].append(link)
        routes = {(s.source, s.target): s.routes for s in self._found.stated}
        for source, target in routes:
            groups.setdefault((source, target, "calls"), [])
        for (source, target, kind), links in groups.items():
            stated = (source, target) in routes and kind == "calls"
            certainty = min((i.certainty for i in links), key=_BEST.index, default="confirmed")
            versions = {
                i.through: {"wanted": i.wanted, "offered": i.offered}
                for i in links if i.kind == "depends_on"
            }  # fmt: skip
            summary = {
                "source": self._names[source], "target": self._names[target], "kind": kind,
                "basis": "stated" if stated else "suggestion" if kind == "calls" else "package",
                "certainty": "confirmed" if stated else certainty,
                "target_repository": target.repository, "versions": versions,
            }  # fmt: skip
            ends = self._component(source), self._component(target)
            self._add(
                "hub_map_links", key(kind, *ends), source.repository, summary,
                **{"from": ends[0], "to": ends[1]},
                to_repo=repo_key(self._tenant, target.repository),
                routes=[r.model_dump() for r in routes.get((source, target), []) if stated],
                through=_first(i.through for i in links), count=sum(i.count for i in links),
            )  # fmt: skip


def _first(names: Iterable[str]) -> list[str]:
    return sorted(set(names))[:MAX_PLACES]
