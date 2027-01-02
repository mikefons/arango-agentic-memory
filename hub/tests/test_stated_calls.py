"""Service links that teams state: what they make, what is refused, and who may be warned."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
import yaml

from arango_memory_hub.cli import main
from arango_memory_hub.facts import RepositoryFacts
from arango_memory_hub.hub_file import HubFileError, parse_hub_file
from arango_memory_hub.link import LinkedMap, Ref, link
from arango_memory_hub.notices import notices

from .repo_builder import make_repo
from .test_link import caller, read, service

API = service("api", "GET /users", "POST /users", "GET /users/{id}")


def shop(tmp_path: Path, name: str, stated: str, code: str = "1") -> RepositoryFacts:
    """A repository with two callers, `web` and `worker`."""
    files = {f"{folder}/{path}": text for folder in ("web", "worker")
             for path, text in caller(code, folder).items()}  # fmt: skip
    return read(tmp_path, name, files, stated)


def pairs(found: LinkedMap) -> set[tuple[str, str]]:
    return {(s.source.component, s.target.component) for s in found.stated}


def ref(facts: RepositoryFacts, path: str = ".") -> Ref:
    component = next(c.id for c in facts.components if c.path == path)
    return Ref(repository=facts.repository, component=component)


def test_a_stated_link_needs_no_call(tmp_path: Path) -> None:
    api = read(tmp_path, "api", API)
    web = shop(tmp_path, "shop", 'calls: [{from: web, to: "acme/api"}]')
    found = link([web, api])
    assert pairs(found) == {("pkg:npm/web", "pkg:pypi/api")}
    assert found.links == [] and found.problems == []
    # Nothing stated means not known, never "calls nothing".
    assert found.silent == [ref(api), ref(web, "worker")]

    (notice,) = notices(found, ref(api), "GET", "/users")
    assert "does not prove" in notice.text("web")


def test_calling_nothing_is_not_the_same_as_silence(tmp_path: Path) -> None:
    api = read(tmp_path, "api", API)
    web = shop(tmp_path, "shop", "calls: [{from: web, to: []}]")
    found = link([web, api])
    assert found.stated == [] and found.silent == [ref(api), ref(web, "worker")]

    both = shop(tmp_path, "both", "calls: [{from: web, to: []}, {from: ./web, to: api}]")
    assert [p.written for p in link([both, api]).problems] == ["./web"]
    both = shop(tmp_path, "two", "calls: [{from: web, to: []}, {from: web, to: api}]")
    found = link([both, api])
    assert len(found.stated) == 1 and "no other service" in found.problems[0].reason


def test_without_from_it_is_the_root_folder(tmp_path: Path) -> None:
    api = read(tmp_path, "api", API)
    web = read(tmp_path, "web", caller("1"), "calls: [{to: api}]")
    assert pairs(link([web, api])) == {("pkg:npm/web", "pkg:pypi/api")}
    no_root = shop(tmp_path, "shop", "calls: [{to: api}]")
    found = link([no_root, api])
    assert found.stated == [] and [(p.key, p.written) for p in found.problems] == [("from", ".")]


@pytest.mark.parametrize(
    ("entry", "key", "reason"),
    [
        ("{from: web, to: acme/gone}", "to", "no such component"),
        ("{from: wbe, to: api}", "from", "no such component"),
        ("{from: acme/api, to: worker}", "from", "no such component"),  # not its own
        ("{from: web, to: tool}", "to", "several components have this name"),
        ("{from: web, to: web}", "to", "a component cannot call itself"),
    ],
)
def test_a_wrong_name_is_reported_and_makes_no_link(
    tmp_path: Path, entry: str, key: str, reason: str
) -> None:
    api = read(tmp_path, "api", API | {
        "one/package.json": '{"name": "tool"}', "tool/package.json": '{"name": "x"}',
    })  # fmt: skip
    web = shop(tmp_path, "shop", f"calls: [{entry}]", "fetch(`${API}/users`);")
    found = link([web, api])
    assert found.stated == []
    (problem,) = found.problems
    assert (problem.key, problem.reason) == (key, reason)
    assert len(problem.choices) == (2 if "several" in reason else 0)
    assert all(not notices(found, ref(api, c.path), None, "/users") for c in api.components)


def test_only_stated_links_warn(tmp_path: Path) -> None:
    code = "fetch(`${API}/users`);\nfetch(`${API}/users/1`, { method: m });\n"
    api = read(tmp_path, "api", API)
    web = shop(tmp_path, "shop", "calls: [{from: web, to: api}]", code)
    found = link([web, api])
    by_source = {
        source: {i.suggestion for i in found.links if i.source == ref(web, source)}
        for source in ("web", "worker")
    }
    assert by_source == {"web": {False}, "worker": {True}}

    (notice,) = notices(found, ref(api), "GET", "/users")
    assert notice.source == ref(web, "web") and notice.seen[0].line == 1
    assert "seen at web/src/a.ts:1" in notice.text("web")
    (unsure,) = notices(found, ref(api), "GET", "/users/{}")
    assert not unsure.seen and "may be to this route" in unsure.text("web")


def test_stated_routes_limit_the_warnings(tmp_path: Path) -> None:
    api = read(tmp_path, "api", API)
    web = shop(
        tmp_path, "shop",
        'calls: [{from: web, to: api, routes: ["POST /users", "/users/<int:id>", "GET /gone"]}]',
    )  # fmt: skip
    found = link([web, api])
    told = {
        (method, path) for method in ("GET", "POST") for path in ("/users", "/users/{}")
        if notices(found, ref(api), method, path)
    }  # fmt: skip
    assert told == {("POST", "/users"), ("GET", "/users/{}"), ("POST", "/users/{}")}
    assert [(p.key, p.written) for p in found.problems] == [("routes", "GET /gone")]

    # A second entry without routes means all of them.
    more = 'calls: [{from: web, to: api, routes: ["/users"]}, {from: web, to: [api]}]'
    found = link([shop(tmp_path, "all", more), api])
    assert found.stated[0].routes == []


@pytest.mark.parametrize(
    "calls",
    [
        "{from: web}", "{from: web, to: null}", "{from: null, to: api}", '{from: web, to: ""}',
        "{form: web, to: api}", "{from: web, to: api, route: [/users]}",
        "{from: web, to: api, routes: []}", "{from: web, to: [a, b], routes: [/users]}",
        '{from: web, to: api, routes: ["FETCH /users"]}', "{from: web, to: api, routes: [users]}",
        '{from: web, to: api, routes: ["https://api.acme.com/users"]}',
    ],
)  # fmt: skip
def test_a_malformed_entry_is_refused(calls: str) -> None:
    with pytest.raises(HubFileError, match="calls.0"):
        parse_hub_file(f"calls: [{calls}]".encode())


def test_any_order_gives_the_same_stated_links(tmp_path: Path) -> None:
    repositories = [
        read(tmp_path, "api", API),
        read(tmp_path, "jobs", service("jobs", "GET /users"), "calls: [{to: [api, nope]}]"),
        shop(tmp_path, "shop", "calls: [{from: web, to: [jobs, api]}]", "fetch(`${A}/users`);"),
    ]
    maps = {link(order).model_dump_json() for order in itertools.permutations(repositories)}
    assert len(maps) == 1


def test_suggested_lines_can_be_used_as_they_are(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = "fetch(`${API}/users`); fetch(`${API}/things`);"
    web = make_repo(
        tmp_path / "shop",
        {f"wéb #1/{path}": text for path, text in caller(code).items()}
        | {f"things/{path}": text for path, text in service("things", "GET /things").items()},
        "https://github.com/acme/shop",
    )
    api = make_repo(tmp_path / "api", API | {"x/package.json": "{}"}, "https://github.com/acme/api")
    places = [str(web), str(api)]

    assert main(["suggest", *places]) == 0
    out = capsys.readouterr().out
    assert out.isascii()
    assert yaml.safe_load(out)["calls"] == [
        {"from": "wéb #1", "to": "acme/api"}, {"from": "wéb #1", "to": "things"},
    ]  # fmt: skip
    assert main(["scan", *places]) == 0
    assert "2 service links to state" in capsys.readouterr().out

    (web / ".arango-hub.yml").write_text(out)
    assert main(["scan", *places]) == 0
    shown = capsys.readouterr().out
    assert "service links stated in .arango-hub.yml: 2" in shown
    assert "do not hold" not in shown and "never used for warnings): 0" in shown
    assert main(["suggest", *places]) == 0
    assert "proves nothing" in capsys.readouterr().out
