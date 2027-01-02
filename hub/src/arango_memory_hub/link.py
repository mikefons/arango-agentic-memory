"""Links the components of several repositories through packages and HTTP routes.

Certainty (docs/CODE_GRAPH.md section 9):
  confirmed  it is stated: a manifest names a known package, or the service is identified and
             serves the route
  likely     one good match, but nothing says which service is meant
  candidate  several matches, or a part is not known

A team states which services a component calls (`calls` in `.arango-hub.yml`). Only those service
links count. A call that the scanner found is evidence for a stated link, or else a suggestion.

The result depends only on the set of repositories, never on their order.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

from .facts import (
    Component,
    Dependency,
    Fact,
    FileFacts,
    Package,
    RepositoryFacts,
    Rewrite,
    RouteCall,
    Serve,
    StatedCall,
    StatedRoute,
)

Certainty = Literal["confirmed", "likely", "candidate"]
_RANK: dict[Certainty, int] = {"confirmed": 0, "likely": 1, "candidate": 2}
MAX_PLACES = 20
_MAX_HOPS = 4  # rewrites that lead to other rewrites
_MAX_PREFIX = 3  # segments of a route that a base address may hold

# Every service has these, so the path says nothing about which one is meant.
_COMMON = {
    "", "health", "healthz", "healthcheck", "ready", "readyz", "readiness", "live", "livez",
    "liveness", "ping", "status", "metrics", "version", "info", "docs", "openapi.json",
    "favicon.ico", "robots.txt", "graphql", "login", "logout",
}  # fmt: skip
_PREFIX_WORDS = re.compile(r"^(api|v\d+|rest)$")


class Ref(Fact):
    """A component. The id is only unique inside its repository."""

    repository: str
    component: str


class Evidence(Fact):
    path: str
    line: int | None = None


class Link(Fact):
    source: Ref
    target: Ref
    kind: Literal["depends_on", "calls"]
    through: str  # `npm:@acme/ui` or `POST /invoices`
    certainty: Certainty
    reason: str
    wanted: str | None = None  # the version in use, for a package
    offered: str | None = None  # the version its component has now
    places: list[Evidence]
    count: int
    # A call between components whose link nobody stated. It must never warn anyone.
    suggestion: bool = False


class ServiceLink(Fact):
    """A team stated that `source` calls `target`."""

    source: Ref
    target: Ref
    routes: list[StatedRoute]  # empty: any route


class Problem(Fact):
    """An entry in `calls` that does not hold. It is reported, and nothing is guessed."""

    repository: str
    key: Literal["from", "to", "routes"]
    written: str
    reason: Literal[
        "no such component",
        "several components have this name",
        "a component cannot call itself",
        "it is also stated that this calls no other service",
        "no such route was found there",
    ]
    choices: tuple[str, ...] = ()


class Suggestion(Fact):
    """A service link that the scanner sees and nobody stated, as a team could write it."""

    source: Ref
    target: Ref
    write_from: str
    write_to: str
    calls: int
    first: Evidence


class Unmatched(Fact):
    """A call without a link. Kept, because the other side may be added later."""

    source: Ref
    method: str | None
    path: str | None
    base: list[str]
    reason: Literal["external", "no such route", "not found", "run time", "no code"]
    place: Evidence


class LinkedMap(Fact):
    links: list[Link]
    stated: list[ServiceLink]
    problems: list[Problem]
    suggested: list[Suggestion]
    silent: list[Ref]  # components that stated nothing, so what they call is not known
    unmatched: list[Unmatched]
    internal: int  # calls that a component makes to its own routes
    unowned: int  # calls in files that belong to no component


@dataclass(frozen=True, slots=True)
class _Part:
    repository: RepositoryFacts
    component: Component

    @property
    def ref(self) -> Ref:
        return Ref(repository=self.repository.repository, component=self.component.id)


@dataclass(frozen=True, slots=True)
class _Found:
    part: _Part
    serve: Serve
    exact: bool  # False: the route has a prefix that the call does not show
    vague: bool  # the call leaves open a part that is fixed in the route


@dataclass(frozen=True, slots=True)
class _Target:
    """Where a base address leads."""

    part: _Part | None
    reason: str
    sure: bool = True  # False: the setting belongs to another component


_NO_CODE = _Target(None, "no code")
_Entry = tuple[_Part, Serve, list[str]]


class _Routes:
    """Finds the routes that a path may reach, without comparing it with all of them: a tenant
    can have thousands of calls and of routes. They are grouped by length and last segment."""

    def __init__(self, serves: Iterable[tuple[_Part, Serve]]) -> None:
        # Length → last segment, or "" when that is not fixed → routes.
        self._groups: dict[int, dict[str, list[_Entry]]] = defaultdict(lambda: defaultdict(list))
        self._open: list[_Entry] = []  # they end in `{*}`, so any length
        for part, serve in serves:
            segments = serve.path.strip("/").split("/")
            if "{*}" in segments:
                self._open.append((part, serve, segments))
            else:
                last = "" if "{" in segments[-1] else segments[-1]
                self._groups[len(segments)][last].append((part, serve, segments))

    def near(self, asked: Sequence[str]) -> Iterator[_Entry]:
        for length in range(len(asked), len(asked) + _MAX_PREFIX + 1):
            groups = self._groups.get(length)
            if groups is None:
                continue
            if asked[-1] == "{}":  # not known, so it may be any of them
                for group in groups.values():
                    yield from group
            else:
                yield from groups.get("", ())
                if asked[-1]:
                    yield from groups.get(asked[-1], ())
        yield from self._open


def link(repositories: Sequence[RepositoryFacts]) -> LinkedMap:
    names = [r.repository for r in repositories]
    if len(set(names)) < len(names):
        raise ValueError("a repository was given twice")
    return _Linker(sorted(repositories, key=lambda r: r.repository)).run()


def served(repository: RepositoryFacts, component: Component) -> list[Serve]:
    """An OpenAPI file counts only for a service whose routes the code does not show. In a
    client library, it describes the server that the library calls."""
    mine = [s for f in repository.files if f.component == component.path for s in f.serves]
    code = [s for s in mine if s.source == "code"]
    return code or (mine if component.kind == "service" else [])


class _Linker:
    def __init__(self, repositories: Sequence[RepositoryFacts]) -> None:
        self._repositories = repositories
        self._parts = [_Part(r, c) for r in repositories for c in r.components]
        self._at = {(p.repository.repository, p.component.path): p for p in self._parts}
        self._routes = {p.ref: served(p.repository, p.component) for p in self._parts}
        self._near = {ref: _Routes((p, s) for s in self._routes[ref])
                      for p in self._parts for ref in [p.ref]}  # fmt: skip
        self._near_all = _Routes((p, s) for p in self._parts for s in self._routes[p.ref])
        self._anywhere: dict[tuple[str | None, str], list[_Found]] = {}
        self._hosts: dict[str, set[Ref]] = defaultdict(set)
        for repository in repositories:
            for file in repository.files:
                owner = self._owner(repository, file)
                # A description of someone else's API can lie in any repository.
                if owner and any(s.source == "openapi" for s in self._routes[owner.ref]):
                    for host in file.hosts:
                        self._hosts[host].add(owner.ref)
        self._by_ref = {p.ref: p for p in self._parts}
        self._all_names = {p.ref: _names(p) for p in self._parts}
        self._publishers: dict[tuple[str, str], list[tuple[_Part, Package]]] = defaultdict(list)
        for part in self._parts:
            for package in part.component.packages:
                self._publishers[package.ecosystem, package.name].append((part, package))
        self._links: list[Link] = []
        self._unmatched: list[Unmatched] = []
        self._internal = self._unowned = 0

    def run(self) -> LinkedMap:
        for repository in self._repositories:
            for file in repository.files:
                part = self._owner(repository, file)
                if part is None:
                    self._unowned += len(file.calls)
                    continue
                for dependency in file.depends:
                    self._package(part, file, dependency)
                for call in file.calls:
                    self._call(part, file, call)
        stated, problems, silent = self._stated()
        pairs = {(s.source, s.target) for s in stated}
        links = [
            i.model_copy(update={"suggestion": True})
            if i.kind == "calls" and (i.source, i.target) not in pairs else i
            for i in _joined(self._links)
        ]  # fmt: skip
        return LinkedMap(
            links=links,
            stated=stated,
            problems=problems,
            suggested=self._suggested(links),
            silent=silent,
            unmatched=sorted(self._unmatched, key=lambda u: u.model_dump_json()),
            internal=self._internal,
            unowned=self._unowned,
        )

    def _owner(self, repository: RepositoryFacts, file: FileFacts) -> _Part | None:
        return self._at.get((repository.repository, file.component or ""))

    # --- what teams state ---------------------------------------------------------------------

    def _stated(self) -> tuple[list[ServiceLink], list[Problem], list[Ref]]:
        routes: dict[tuple[Ref, Ref], list[StatedRoute]] = {}
        problems: list[Problem] = []
        nothing: dict[Ref, tuple[str, str]] = {}
        spoke: set[Ref] = set()
        for repository in self._repositories:
            for entry in repository.stated_calls:
                source = self._one(repository, "from", entry.source, problems)
                target = (
                    self._one(repository, "to", entry.target, problems) if entry.target else None
                )
                if source is None:
                    continue
                spoke.add(source.ref)
                if entry.target is None:
                    nothing[source.ref] = (repository.repository, entry.source)
                elif target and target.ref == source.ref:
                    problems.append(Problem(
                        repository=repository.repository, key="to", written=entry.target,
                        reason="a component cannot call itself",
                    ))  # fmt: skip
                elif target:
                    problems += self._missing_routes(repository, target, entry)
                    pair = source.ref, target.ref
                    known = routes.get(pair)
                    # An entry without routes covers them all, whatever another one lists.
                    both = known + entry.routes if known and entry.routes else []
                    routes[pair] = entry.routes if known is None else both
        for ref in {source for source, _ in routes} & nothing.keys():
            address, written = nothing[ref]
            problems.append(Problem(
                repository=address, key="from", written=written,
                reason="it is also stated that this calls no other service",
            ))  # fmt: skip
        links = [
            ServiceLink(source=source, target=target, routes=sorted(
                set(some), key=lambda r: (r.path, r.method or "")
            ))
            for (source, target), some in routes.items()
        ]  # fmt: skip
        return (
            sorted(links, key=lambda s: (_key(s.source), _key(s.target))),
            sorted(dict.fromkeys(problems), key=lambda p: p.model_dump_json()),
            sorted((p.ref for p in self._parts if p.ref not in spoke), key=_key),
        )

    def _one(
        self, repository: RepositoryFacts, key: Literal["from", "to"], name: str,
        problems: list[Problem],
    ) -> _Part | None:  # fmt: skip
        found = self._having(repository, name, own=key == "from")
        if len(found) == 1:
            return found[0]
        places = sorted(f"{p.repository.repository}/{p.component.path}" for p in found)
        problems.append(Problem(
            repository=repository.repository, key=key, written=name,
            reason="several components have this name" if found else "no such component",
            choices=tuple(places[:MAX_PLACES]),
        ))  # fmt: skip
        return None

    def _missing_routes(
        self, repository: RepositoryFacts, target: _Part, entry: StatedCall
    ) -> Iterator[Problem]:
        for route in entry.routes:
            if not any(covers(route, s.method, s.path) for s in self._routes[target.ref]):
                yield Problem(
                    repository=repository.repository, key="routes",
                    written=f"{route.method or 'ANY'} {route.path}",
                    reason="no such route was found there",
                )  # fmt: skip

    def _suggested(self, links: Iterable[Link]) -> list[Suggestion]:
        """Only from calls with one good match. A candidate is too weak to propose."""
        groups: dict[tuple[Ref, Ref], list[Link]] = defaultdict(list)
        for item in links:
            if item.suggestion and item.certainty != "candidate":
                groups[item.source, item.target].append(item)
        return [
            Suggestion(
                source=source, target=target,
                write_from=self._written(self._by_ref[source], self._by_ref[source], own=True),
                write_to=self._written(self._by_ref[source], self._by_ref[target], own=False),
                calls=sum(i.count for i in group), first=group[0].places[0],
            )
            for (source, target), group in groups.items()
        ]  # fmt: skip

    def _written(self, reader: _Part, meant: _Part, *, own: bool) -> str:
        """The shortest name that leads to `meant` when `reader`'s repository states it."""
        address, component = meant.repository.repository, meant.component
        short = address.rsplit("/", 1)[-1]
        names = [f"{address}/{component.path}", f"{address}/{component.id}"]
        if meant.repository is reader.repository:
            names = [component.path, component.id, *names]
        else:
            last_two = "/".join(address.split("/")[-2:])
            names = [last_two, f"{short}/{component.path}", *names]
        for name in names:
            if self._having(reader.repository, name, own=own) == [meant]:
                return name
        return names[-1]  # reported as ambiguous if it is used; an `id` in the file solves it

    # --- packages -----------------------------------------------------------------------------

    def _package(self, part: _Part, file: FileFacts, wanted: Dependency) -> None:
        found, certainty, reason = self._publisher(part, wanted)
        for target, package in found:
            if target.ref == part.ref:
                continue
            self._links.append(
                Link(
                    source=part.ref, target=target.ref, kind="depends_on",
                    through=f"{wanted.ecosystem}:{wanted.name}", certainty=certainty,
                    reason=reason, wanted=wanted.version or wanted.spec,
                    offered=package.version if package else None,
                    places=[Evidence(path=file.path, line=wanted.line)], count=1,
                )
            )  # fmt: skip

    def _publisher(
        self, part: _Part, wanted: Dependency
    ) -> tuple[Sequence[tuple[_Part, Package | None]], Certainty, str]:
        known = self._publishers.get((wanted.ecosystem, wanted.name), [])
        here = part.repository.repository
        if wanted.local is not None:
            target = self._at.get((here, wanted.local))
            package = next((p for t, p in known if target and t.ref == target.ref), None)
            return [(target, package)] if target else [], "confirmed", "local path in the manifest"
        if wanted.repository is not None:
            inside = [(t, p) for t, p in known if t.repository.repository == wanted.repository]
            sure: Certainty = "confirmed" if len(inside) == 1 else "candidate"
            return inside, sure, "installed from this repository's address"
        # A private package cannot be installed by name from another repository.
        found = [(t, p) for t, p in known if not p.private or t.repository.repository == here]
        if len(found) > 1:
            return found, "candidate", f"{len(found)} components publish this name"
        if found and found[0][1].private:
            if wanted.version:  # the lockfile took it from a registry, so it is another package
                return found, "candidate", "a private package has the same name"
            return found, "likely", "a private package in this repository has this name"
        return found, "confirmed", "the manifest names a package that this component publishes"

    # --- routes -------------------------------------------------------------------------------

    def _call(self, part: _Part, file: FileFacts, call: RouteCall) -> None:
        if call.path is None:
            self._leave(part, file, call, "run time")
            return
        base, path, ruled = list(call.base), call.path, False
        for _ in range(_MAX_HOPS):
            # A server answers its own routes before it applies rewrites.
            if base or self._matches(part, call.method, path, exactly=True):
                break
            rule = self._rewrite(part, path)
            if rule is None:
                break
            base, path, ruled = rule[0], rule[1], True

        target = self._identify(part, base)
        if target and target.part is None:
            self._leave(part, file, call, "no code" if target is _NO_CODE else "external")
            return
        if target and target.part:
            found = self._matches(target.part, call.method, path)
            if target.part.ref == part.ref:
                self._internal += 1
            elif not found:
                self._leave(part, file, call, "no such route")
            for match in _best(found):
                reason = target.reason + (", through a rewrite rule" if ruled else "")
                certainty = self._sure(match, call)
                if not target.sure and certainty != "candidate":
                    certainty = "candidate" if _is_common(path) else "likely"
                self._route(part, file, call, match, certainty, reason)
            return

        own = self._matches(part, call.method, path, exactly=True)
        if own and not any(hint.startswith(("env:", "host:")) for hint in base):
            self._internal += 1
            return
        found = _best(
            m for m in self._matches_anywhere(call.method, path) if m.part is not part
        )  # fmt: skip
        if not found:
            if own:
                self._internal += 1
            else:
                self._leave(part, file, call, "not found")
            return
        # `api.acme.com` is no stranger to a component whose home page is `acme.com`.
        strange = [h for h in base if not h.startswith("host:") or not self._is_own(part, h[5:])]
        certainty, reason = self._judge(found, call, path, strange)
        for match in found:
            self._route(part, file, call, match, certainty, reason)

    @staticmethod
    def _sure(match: _Found, call: RouteCall) -> Certainty:
        if call.method is None or match.vague:
            return "candidate"
        return "confirmed" if match.exact else "likely"

    @staticmethod
    def _judge(
        found: Sequence[_Found], call: RouteCall, path: str, base: Sequence[str]
    ) -> tuple[Certainty, str]:
        """Certainty when nothing says which service is meant."""
        match = found[0]
        if _is_common(path):
            return "candidate", "many services have this path"
        if len(found) > 1:
            return "candidate", f"{len(found)} components serve this route"
        if call.method is None:
            return "candidate", "the method is not known"
        if match.vague:
            return "candidate", "a part of the path is not known"
        if any(hint.startswith("host:") and not _is_local(hint[5:]) for hint in base):
            return "candidate", "the default address is another host"
        if not match.exact:
            words = [s for s in path.split("/") if s and "{" not in s]
            if len(words) < 2:
                return "candidate", "only the end of the route's path matches"
            return "likely", "one component serves a route that ends like this"
        return "likely", "only one component serves this route"

    def _route(
        self, part: _Part, file: FileFacts, call: RouteCall, match: _Found, certainty: Certainty,
        reason: str,
    ) -> None:  # fmt: skip
        if match.part.ref == part.ref:
            return
        self._links.append(
            Link(
                source=part.ref, target=match.part.ref, kind="calls",
                through=f"{match.serve.method or call.method or 'ANY'} {match.serve.path}",
                certainty=certainty, reason=reason,
                places=[Evidence(path=file.path, line=call.line)], count=1,
            )
        )  # fmt: skip

    def _leave(
        self, part: _Part, file: FileFacts, call: RouteCall,
        reason: Literal["external", "no such route", "not found", "run time", "no code"],
    ) -> None:  # fmt: skip
        self._unmatched.append(
            Unmatched(
                source=part.ref, method=call.method, path=call.path, base=call.base,
                reason=reason, place=Evidence(path=file.path, line=call.line),
            )
        )  # fmt: skip

    def _rewrite(self, part: _Part, path: str) -> tuple[list[str], str] | None:
        rules = [
            r for f in part.repository.files if f.component == part.component.path
            for r in f.rewrites
        ] + part.repository.rewrites  # fmt: skip
        fitting = [(rule, rest) for rule in rules if (rest := _rest(rule, path)) is not None]
        if not fitting:
            return None
        rule, rest = max(fitting, key=lambda pair: len(pair[0].match))
        return rule.base, re.sub(r"/+", "/", rule.path.replace("*", rest)) or "/"

    def _matches(
        self, part: _Part, method: str | None, path: str, *, exactly: bool = False
    ) -> list[_Found]:
        found = _reached(self._near[part.ref], method, path)
        return _best(m for m in found if m.exact or not exactly)

    def _matches_anywhere(self, method: str | None, path: str) -> list[_Found]:
        """The best match in each component, if its path says anything."""
        if (method, path) not in self._anywhere:
            groups: dict[int, list[_Found]] = defaultdict(list)
            for match in _reached(self._near_all, method, path):
                groups[id(match.part)].append(match)
            self._anywhere[method, path] = [
                m for group in groups.values() for m in _best(group) if _has_words(m.serve.path)
            ]
        return self._anywhere[method, path]

    # --- which service a base address means -----------------------------------------------------

    def _identify(self, part: _Part, base: Sequence[str]) -> _Target | None:
        """None: not known. Settings say more than the default address in the code."""
        variables = [hint[4:] for hint in base if hint.startswith("env:")]
        for hint in base:
            if hint.startswith("component:"):
                target = self._named(part, hint[10:])
                return _Target(target, "named in .arango-hub.yml") if target else None
        for variable in variables:
            stated = part.repository.stated_services.get(variable)
            if stated and (target := self._named(part, stated)):
                return _Target(target, f"{variable} is set in .arango-hub.yml")
            hosts, own = self._given(part, variable)
            targets = [t for h in sorted(hosts) if (t := self._host(part, h)) is not None]
            found = {t.part.ref if t.part else None: t for t in targets}
            if len(found) == 1:
                known = targets[0]
                if known.part is None:
                    return known
                where = "" if own else " in another component's settings"
                return _Target(known.part, f"{variable} points to it{where}", sure=own)
        for hint in base:
            if hint.startswith("host:"):
                known_host = self._host(part, hint[5:])
                if known_host is not None:
                    return known_host
                if self._is_own(part, hint[5:]):
                    continue
                if not variables and _is_external(hint[5:]):
                    return _Target(None, "external")
        return None

    @staticmethod
    def _is_own(part: _Part, host: str) -> bool:
        name, site = host.partition(":")[0], part.component.site
        return site is not None and (name == site or name.endswith("." + site))

    def _given(self, part: _Part, variable: str) -> tuple[set[str], bool]:
        """Addresses that deployment files give to a variable, and whether they give them to this
        component."""
        services = part.repository.services
        mine = [s for s in services if s.component == part.component.path]
        for group in (mine, services):
            if hosts := {s.addresses[variable] for s in group if variable in s.addresses}:
                return hosts, group is mine
        return set(), False

    def _host(self, part: _Part, host: str) -> _Target | None:
        """`billing:8000` and `billing.shop.svc.cluster.local` mean the service `billing`."""
        name = host.partition(":")[0]
        if _is_local(name):
            return None
        refs = self._hosts.get(name, set())
        if len(refs) == 1:
            described = self._by_ref[next(iter(refs))]
            # The description may lie beside the service, or be a copy of someone else's.
            return _Target(described, f"its API description names {name}", sure=False)
        if "." in name and ".svc" not in name:
            return None
        label = name.partition(".")[0]
        here = [part.repository]
        for group in (here, [r for r in self._repositories if r is not part.repository]):
            named = [(r, s) for r in group for s in r.services if s.name == label]
            parts = {
                found.ref: found for r, s in named
                if s.component and (found := self._at.get((r.repository, s.component)))
            }  # fmt: skip
            if len(parts) == 1:
                return _Target(next(iter(parts.values())), f"{label} is a service name")
            if parts:
                return None
            if named and group is here:
                return _NO_CODE  # an image, such as a database
        # A repository's only service, called by the name of that repository or component.
        by_name = [p for p in self._parts if p.component.name == label and self._routes[p.ref]]
        if len(by_name) == 1:
            return _Target(by_name[0], f"{label} is the component's name")
        return None

    def _named(self, part: _Part, name: str) -> _Part | None:
        """A component as a person writes it: an id, a name, a folder, or `repository/name`."""
        found = self._having(part.repository, name)
        return found[0] if len(found) == 1 else None

    def _having(
        self, repository: RepositoryFacts, name: str, *, own: bool = False
    ) -> list[_Part]:
        """The components with this name, those of `repository` first."""
        named = [p for p in self._parts if name in self._all_names[p.ref]]
        mine = [p for p in named if p.repository is repository]
        return mine if mine or own else named


def covers(stated: StatedRoute, method: str | None, path: str) -> bool:
    """Whether a stated route means this one."""
    if stated.method and method and stated.method != method:
        return False
    head, rest, _ = stated.path.partition("{*}")
    return f"{path}/".startswith(head) if rest else path == stated.path


def _key(ref: Ref) -> tuple[str, str]:
    return ref.repository, ref.component


def _names(part: _Part) -> set[str]:
    component, address = part.component, part.repository.repository
    own = {component.id, component.name, component.path, component.stated_id or component.id}
    short = address.rsplit("/", 1)[-1]
    names = own | {f"{short}/{n}" for n in own} | {f"{address}/{n}" for n in own}
    services = [c for c in part.repository.components if c.kind == "service"]
    if services == [component] or len(part.repository.components) == 1:
        names |= {address, short, "/".join(address.split("/")[-2:])}
    return names


def _reached(routes: _Routes, method: str | None, path: str) -> Iterator[_Found]:
    answers = {method, "GET"} if method == "HEAD" else {method}
    asked = path.strip("/").split("/")
    for part, serve, segments in routes.near(asked):
        if method and serve.method and serve.method not in answers:
            continue
        fit = _fit_segments(asked, segments)
        if fit is not None:
            yield _Found(part, serve, exact=fit[0], vague=fit[1])


def _is_local(host: str) -> bool:
    return host.partition(":")[0] in ("localhost", "127", "127.0.0.1", "0.0.0.0", "::1") or (
        host.startswith(("host.docker.internal", "["))
    )


def _is_external(host: str) -> bool:
    return "." in host and ".svc" not in host and not _is_local(host)


def _rest(rule: Rewrite, path: str) -> str | None:
    """What `*` stands for, if the rule covers the path."""
    head, star, _ = rule.match.partition("*")
    if not star:
        fit = _fit(path, rule.match)
        return "" if fit and fit[0] else None
    if path.startswith(head):
        return path[len(head) :]
    return "" if path == head.rstrip("/") else None


def _is_common(path: str) -> bool:
    words = [s for s in path.strip("/").split("/") if not _PREFIX_WORDS.match(s)]
    return len(words) <= 1 and "".join(words).lower() in _COMMON


def _has_words(path: str) -> bool:
    return any(s and "{" not in s for s in path.split("/"))


def _fit(path: str, route: str) -> tuple[bool, bool] | None:
    """(whole route, something left open) if a call to `path` can reach `route`."""
    return _fit_segments(path.strip("/").split("/"), route.strip("/").split("/"))


def _fit_segments(asked: Sequence[str], served: Sequence[str]) -> tuple[bool, bool] | None:
    if (vague := _segments(asked, served)) is not None:
        return True, vague
    missing = len(served) - len(asked)
    # A base address often holds the first part: `https://host/api/v1`.
    if 0 < missing <= _MAX_PREFIX and not any("{" in s for s in served[:missing]):
        vague = _segments(asked, served[missing:])
        if vague is False and asked[0] == served[missing]:
            return False, False
    return None


def _segments(asked: Sequence[str], served: Sequence[str]) -> bool | None:
    vague = False
    for index, segment in enumerate(served):
        if segment == "{*}":
            return vague
        if index >= len(asked):
            return None
        if segment == asked[index] or segment == "{}":
            continue
        # More open parts than this could make a hostile pattern very slow to compare.
        if 0 < segment.count("{}") <= 3 and re.fullmatch(
            re.escape(segment).replace(r"\{\}", ".+"), asked[index]
        ):
            continue
        if asked[index] != "{}":
            return None
        vague = True
    return vague if len(asked) == len(served) else None


def _best(found: Iterable[_Found]) -> list[_Found]:
    """The closest matches: whole routes first, then the ones with the most fixed parts. At most
    one for each component."""

    def closeness(match: _Found) -> tuple[bool, bool, int, int]:
        segments = match.serve.path.split("/")
        fixed = sum("{" not in s for s in segments)
        return not match.exact, match.vague, "{*}" in segments, -fixed

    everything = list(found)
    if not everything:
        return []
    nearest = min(map(closeness, everything))
    chosen: dict[Ref, _Found] = {}
    for match in sorted(everything, key=lambda m: (m.serve.path, m.serve.method or "")):
        if closeness(match) == nearest:
            chosen.setdefault(match.part.ref, match)
    return [chosen[ref] for ref in sorted(chosen, key=lambda r: (r.repository, r.component))]


def _joined(links: Iterable[Link]) -> list[Link]:
    """One link for each pair of components and thing between them. The best evidence decides
    its certainty."""
    groups: dict[tuple[str, ...], list[Link]] = defaultdict(list)
    for item in links:
        source, target = item.source, item.target
        groups[
            source.repository, source.component, target.repository, target.component,
            item.kind, item.through,
        ].append(item)  # fmt: skip
    result = []
    for key in sorted(groups):
        group = sorted(
            groups[key],
            key=lambda i: (_RANK[i.certainty], i.places[0].path, i.places[0].line or 0, i.reason),
        )
        if group[0].certainty != "candidate":  # a guess is no evidence for a better link
            group = [item for item in group if item.certainty != "candidate"]
        places = list(dict.fromkeys(place for item in group for place in item.places))
        result.append(
            group[0].model_copy(update={"places": places[:MAX_PLACES], "count": len(places)})
        )
    return result
