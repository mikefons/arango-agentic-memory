"""The linker: every certainty, near misses, and independence from order."""

from __future__ import annotations

import itertools
import json
import random
from pathlib import Path

import pytest

from arango_memory_hub.cli import main
from arango_memory_hub.facts import Component, Place, RepositoryFacts, Serve
from arango_memory_hub.hub_file import HubFile, parse_hub_file
from arango_memory_hub.link import LinkedMap, _fit, _Part, _Routes, link
from arango_memory_hub.read.repository import read_repository

from .repo_builder import make_repo

Short = tuple[str, str, str, str]


def read(tmp_path: Path, name: str, files: dict[str, str], stated: str = "") -> RepositoryFacts:
    root = make_repo(tmp_path / name, files, f"https://github.com/acme/{name}")
    return read_repository(root, hub_file=parse_hub_file(stated.encode()) if stated else None)


def short(found: LinkedMap, *repositories: RepositoryFacts) -> set[Short]:
    names = {(r.repository, c.id): c.name for r in repositories for c in r.components}
    return {
        (
            names[i.source.repository, i.source.component],
            names[i.target.repository, i.target.component],
            i.through, i.certainty,
        )
        for i in found.links
    }  # fmt: skip


def service(name: str, *routes: str) -> dict[str, str]:
    """`GET /users` and so on, as a FastAPI service."""
    lines = ["from fastapi import FastAPI", "app = FastAPI()"]
    for number, route in enumerate(routes):
        method, path = route.split(" ")
        lines += [f"@app.{method.lower()}('{path}')", f"def f{number}(): ..."]
    return {
        "pyproject.toml": f'[project]\nname = "{name}"\nversion = "1"\n',
        "main.py": "\n".join(lines) + "\n",
    }


def caller(code: str, name: str = "web") -> dict[str, str]:
    package = json.dumps({"name": name, "private": True})
    return {"package.json": package, "src/a.ts": code}


# --- packages ---------------------------------------------------------------------------------


def test_packages_between_repositories(tmp_path: Path) -> None:
    money = read(tmp_path, "money", {
        "pyproject.toml": '[project]\nname = "Acme_Money"\nversion = "2.0"\n',
        "tool/package.json": '{"name": "tool", "private": true}',
    })  # fmt: skip
    shop = read(tmp_path, "shop", {
        "pyproject.toml": (
            '[project]\nname = "shop"\nversion = "1"\n'
            'dependencies = ["acme-money==1.2", "httpx"]\n'
        ),
        "web/package.json": '{"name": "web", "private": true, "dependencies": {"tool": "1"}}',
    })  # fmt: skip
    found = link([shop, money])
    # A private `tool` elsewhere is not the package that npm installs.
    assert short(found, shop, money) == {("shop", "acme-money", "pypi:acme-money", "confirmed")}
    only = found.links[0]
    assert (only.wanted, only.offered) == ("==1.2", "2.0")
    assert [(p.path, p.line) for p in only.places] == [("pyproject.toml", 4)]


def test_two_publishers_of_one_name_are_candidates(tmp_path: Path) -> None:
    library = '[project]\nname = "money"\nversion = "1"\n'
    one = read(tmp_path, "one", {"pyproject.toml": library})
    fork = read(tmp_path, "fork", {"pyproject.toml": library})
    user = read(tmp_path, "user", {"requirements.txt": "money>=1\n"})
    assert {(i.target.repository, i.certainty) for i in link([one, fork, user]).links} == {
        ("github.com/acme/one", "candidate"), ("github.com/acme/fork", "candidate"),
    }  # fmt: skip

    from_git = read(tmp_path, "pinned", {
        "requirements.txt": "money @ git+https://github.com/Acme/fork.git@main\n"
    })  # fmt: skip
    assert [(i.target.repository, i.certainty) for i in link([one, fork, from_git]).links] == [
        ("github.com/acme/fork", "confirmed")
    ]


def test_a_stated_package(tmp_path: Path) -> None:
    lib = read(tmp_path, "lib", {"BUILD": "x"}, 'publishes: ["pypi:Acme.Odd"]')
    user = read(tmp_path, "user", {"requirements.txt": "acme-odd\n"})
    assert {c for *_, c in short(link([lib, user]), lib, user)} == {"confirmed"}


# --- routes -----------------------------------------------------------------------------------


def test_one_match_is_likely_and_two_are_candidates(tmp_path: Path) -> None:
    web = read(tmp_path, "web", caller("fetch(`${API}/users/${id}`); fetch(`${API}/nope`);"))
    users = read(tmp_path, "users", service("users", "GET /users/{id}", "POST /nope"))
    other = read(tmp_path, "other", service("other", "GET /users/{key}"))

    found = link([web, users])
    assert short(found, web, users) == {("web", "users", "GET /users/{}", "likely")}
    # The path of the second call exists, but only for another method.
    assert [(u.path, u.reason) for u in found.unmatched] == [("/nope", "not found")]

    assert {c for *_, c in short(link([web, users, other]), web, users, other)} == {"candidate"}


@pytest.mark.parametrize("path", ["/health", "/api/v1/health", "/ready", "/metrics", "/"])
def test_common_paths_are_only_candidates(tmp_path: Path, path: str) -> None:
    web = read(tmp_path, "web", caller(f"fetch(`${{API}}{path}`);"))
    api = read(tmp_path, "api", service("api", f"GET {path}"))
    assert {c for *_, c in short(link([web, api]), web, api)} <= {"candidate"}


def test_unknown_parts_make_a_candidate(tmp_path: Path) -> None:
    code = (
        "fetch(`${API}/users`, { method: m }); fetch(`${API}/v1/${kind}`);"
        "fetch((process.env.A ?? 'https://api.github.com') + '/repos');"
    )
    web = read(tmp_path, "web", caller(code))
    api = read(tmp_path, "api", service("api", "POST /users", "GET /v1/store", "GET /repos"))
    assert short(link([web, api]), web, api) == {
        ("web", "api", "POST /users", "candidate"),
        ("web", "api", "GET /v1/store", "candidate"),
        ("web", "api", "GET /repos", "candidate"),
    }


def test_external_hosts_never_match(tmp_path: Path) -> None:
    web = read(tmp_path, "web", caller("fetch('https://api.github.com/users/1');"))
    api = read(tmp_path, "api", service("api", "GET /users/{id}"))
    found = link([web, api])
    assert found.links == [] and [u.reason for u in found.unmatched] == ["external"]


def test_deployment_files_identify_the_service(tmp_path: Path) -> None:
    compose = (
        "services:\n"
        "  web: {build: ./web, environment: {BILLING_URL: 'http://billing:8000'}}\n"
        "  billing: {build: ./billing}\n"
        "  users: {build: ./users}\n"
        "  db: {image: arangodb, ports: ['8529:8529']}\n"
    )
    code = (
        "const B = process.env.BILLING_URL;\n"
        "fetch(`${B}/items`); fetch(`${B}/health`); fetch(`${B}/gone`);\n"
        "fetch('http://db:8529/items');\n"
    )
    files = {"compose.yaml": compose}
    for folder, content in {
        "web": caller(code), "billing": service("billing", "GET /items", "GET /health"),
        "users": service("users", "GET /items", "GET /health"),
    }.items():  # fmt: skip
        files |= {f"{folder}/{path}": text for path, text in content.items()}
    shop = read(tmp_path, "shop", files)
    found = link([shop])
    assert short(found, shop) == {
        ("web", "billing", "GET /items", "confirmed"),
        ("web", "billing", "GET /health", "confirmed"),
    }
    assert {(u.path, u.reason) for u in found.unmatched} == {
        ("/gone", "no such route"), ("/items", "no code"),
    }  # fmt: skip


def test_a_setting_of_another_component_is_weaker(tmp_path: Path) -> None:
    compose = (
        "services:\n  a: {build: ./a, environment: {API_URL: 'http://api:80'}}\n"
        "  api: {build: ./api}\n"
    )
    code = "const A = process.env.API_URL; fetch(`${A}/items`); fetch(`${A}/health`);"
    files = {"compose.yaml": compose, "a/x.js": "1"}
    files |= {f"web/{path}": text for path, text in caller(code).items()}
    routes = service("api", "GET /items", "GET /health")
    files |= {f"api/{path}": text for path, text in routes.items()}
    shop = read(tmp_path, "shop", files)
    assert short(link([shop]), shop) == {
        ("web", "api", "GET /items", "likely"), ("web", "api", "GET /health", "candidate"),
    }  # fmt: skip


def test_stated_services_and_rewrites(tmp_path: Path) -> None:
    web = read(
        tmp_path, "web",
        caller("fetch('/api/billing/items'); fetch(`${process.env.USERS}/me`);"),
        'services: {USERS: "acme/users"}\n'
        'rewrites: [{from: "/api/billing/*", to: "acme/billing:/v2/*"}]\n',
    )  # fmt: skip
    billing = read(tmp_path, "billing", service("billing", "GET /v2/items", "GET /me"))
    users = read(tmp_path, "users", service("users", "GET /me"))
    found = link([web, billing, users])
    assert short(found, web, billing, users) == {
        ("web", "billing", "GET /v2/items", "confirmed"),
        ("web", "users", "GET /me", "confirmed"),
    }


def test_a_relative_call_follows_the_gateway(tmp_path: Path) -> None:
    web = read(tmp_path, "web", {
        "package.json": '{"name": "web", "dependencies": {"next": "15"}}',
        "next.config.js": (
            "module.exports = { rewrites: async () => [\n"
            "  { source: '/api/:path*', destination: 'http://billing:8000/v1/:path*' }] };\n"
        ),
        "app/api/own/route.ts": "export async function GET() {}\n",
        "app/page.tsx": "fetch('/api/invoices'); fetch('/api/own');\n",
    })  # fmt: skip
    billing = read(tmp_path, "billing", service("billing", "GET /v1/invoices", "GET /v1/own"))
    found = link([web, billing])
    assert short(found, web, billing) == {("web", "billing", "GET /v1/invoices", "confirmed")}
    assert "rewrite" in found.links[0].reason
    assert found.internal == 1


def test_a_base_address_may_hold_the_first_part_of_the_path(tmp_path: Path) -> None:
    web = read(tmp_path, "web", caller(
        "const c = axios.create({ baseURL: process.env.API });\n"
        "c.get('/users/me'); c.get('/users'); c.get('/x/users/me');\n"
    ))  # fmt: skip
    api = read(tmp_path, "api", service("api", "GET /api/v1/users/me", "GET /api/v1/users"))
    assert short(link([web, api]), web, api) == {
        ("web", "api", "GET /api/v1/users/me", "likely"),
        ("web", "api", "GET /api/v1/users", "candidate"),
    }


def test_the_closest_route_is_chosen(tmp_path: Path) -> None:
    web = read(tmp_path, "web", caller("fetch(`${API}/users/me`);"))
    api = read(tmp_path, "api", service(
        "api", "GET /users/{id}", "GET /users/me", "GET /{rest:path}"
    ))  # fmt: skip
    assert short(link([web, api]), web, api) == {("web", "api", "GET /users/me", "likely")}


def test_an_openapi_file_in_a_client_library_serves_nothing(tmp_path: Path) -> None:
    spec = '{"openapi": "3.1.0", "paths": {"/things": {"get": {}}}}'
    sdk = read(tmp_path, "sdk", {"package.json": '{"name": "sdk"}', "openapi.json": spec})
    java = read(tmp_path, "java", {
        "Dockerfile": "FROM x\n", "Main.java": "x",
        "openapi.yaml": (
            "openapi: 3.0.0\nservers: [{url: 'https://things.acme.com'}]\n"
            "paths:\n  /things: {get: {}}\n"
        ),
    })  # fmt: skip
    web = read(tmp_path, "web", caller(
        "fetch(`${API}/things`); fetch('https://things.acme.com/things');"
    ))  # fmt: skip
    found = link([sdk, java, web])
    assert short(found, sdk, java, web) == {("web", "java", "GET /things", "likely")}
    assert found.links[0].count == 1  # both calls are on one line


def test_any_order_gives_the_same_map(tmp_path: Path) -> None:
    repositories = [
        read(tmp_path, "web", caller("fetch(`${A}/users`); fetch(`${B}/items`); fetch(x);")),
        read(tmp_path, "users", service("users", "GET /users", "GET /items")),
        read(tmp_path, "items", service("items", "GET /items")),
        read(tmp_path, "jobs", {"requirements.txt": "users\nitems\n"}),
    ]
    maps = {link(order).model_dump_json() for order in itertools.permutations(repositories)}
    assert len(maps) == 1
    with pytest.raises(ValueError, match="twice"):
        link([repositories[0], repositories[0]])


# --- this repository ----------------------------------------------------------------------------


def test_this_repositorys_known_links(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).parents[2]
    stated = HubFile.model_validate({"components": [{"path": "examples/mcp-memory"}]})
    here = read_repository(root, name="here", hub_file=stated)
    found = link([here])
    names = {c.id: c.path for c in here.components}
    summary: dict[tuple[str, str, str], set[str]] = {}
    for item in found.links:
        key = (names[item.source.component], names[item.target.component], item.kind)
        summary.setdefault(key, set()).add(item.certainty)
    assert summary["examples/diligence-room", "packages/client", "depends_on"] == {"confirmed"}
    assert summary["examples/vercel-agent", "packages/vercel", "depends_on"] == {"confirmed"}
    assert "likely" in summary["packages/client", "core", "calls"]
    assert summary["packages/vercel", "core", "calls"] == {"likely"}
    assert summary["examples/mcp-memory", "core", "calls"] == {"candidate"}
    only_path = [
        i for i in found.links
        if names[i.source.component] == "packages/client" and i.certainty != "likely"
    ]  # fmt: skip
    assert {i.through for i in only_path} <= {"GET /health", "GET /ready"}


def test_scan_prints_the_map_without_a_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_repo(tmp_path / "web", caller("fetch(`${API}/users`);"), None)
    make_repo(tmp_path / "api", service("api", "GET /users"), None)
    places = [f"acme/web={tmp_path / 'web'}", f"acme/api={tmp_path / 'api'}"]
    assert main(["scan", *places]) == 0
    assert "web -> api  GET /users" in capsys.readouterr().out
    assert main(["scan", "--json", *places]) == 0
    assert json.loads(capsys.readouterr().out)["map"]["links"][0]["certainty"] == "likely"
    assert main(["scan", str(tmp_path / "web")]) == 2
    assert "NAME=PATH" in capsys.readouterr().err


def test_a_guess_is_no_evidence_for_a_better_link(tmp_path: Path) -> None:
    shop = read(tmp_path, "shop", service("shop", "POST /api/orders/copies/{id}"))
    web = read(tmp_path, "web", caller(
        "fetch(`/api/orders/copies/${id}`, {method: 'POST'});\n"
        "fetch(`/api/orders/${id}/bulk`, {method: 'POST'});\n"
    ))  # fmt: skip
    (only,) = link([shop, web]).links
    assert (only.certainty, [p.line for p in only.places]) == ("likely", [1])


def test_a_host_under_the_components_own_home_page(tmp_path: Path) -> None:
    api = read(tmp_path, "api", service("api", "GET /v1/invoices/{id}"))
    code = "fetch(`https://api.acme.com/v1/invoices/${id}`)"
    for page, expected in {
        "https://www.acme.com/docs": {("sdk", "api", "GET /v1/invoices/{}", "likely")},
        "https://github.com/acme/sdk": set(),
        "https://me.com": set(),
        "https://other.acme.com": set(),
    }.items():
        package = json.dumps({"name": "sdk", "homepage": page})
        sdk = read(tmp_path, f"sdk{len(page)}", {"package.json": package, "src/a.ts": code})
        assert short(link([sdk, api]), sdk, api) == expected, page


def test_the_route_index_misses_nothing() -> None:
    dice = random.Random(1)

    def path(*more: str) -> str:
        words = ["a", "b", "{}", "b.json", *more]
        return "/" + "/".join(dice.choice(words) for _ in range(dice.randrange(6)))

    component = Component(id="x", path=".", name="x", kind="app", found_by=[])
    part = _Part(RepositoryFacts(repository="r", components=[component], files=[]), component)
    here = Place(path="a", start=1, end=1)
    routes = {path("{}.json", "a-{}") for _ in range(300)}
    routes |= {f"{r.rstrip('/')}/{{*}}" for r in sorted(routes)[:30]}
    index = _Routes((part, Serve(path=r, framework="f", registration=here)) for r in sorted(routes))
    for _ in range(500):
        asked = path("c", "{}.json")
        near = {serve.path for _, serve, _ in index.near(asked.strip("/").split("/"))}
        assert {r for r in routes if _fit(asked, r)} <= near, asked
