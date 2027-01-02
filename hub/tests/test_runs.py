"""Index runs against a real database: equality, interruptions, and two runs at once."""

from __future__ import annotations

import random
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from arango.database import StandardDatabase
from arango_memory.client import ArangoMemoryClient
from arango_memory.config import ApiKeyEntry
from arango_memory.config import Settings as CoreSettings
from arango_memory.config import settings as core_global
from fastapi.testclient import TestClient

from arango_memory_hub import runs
from arango_memory_hub.api.app import create_app
from arango_memory_hub.config import HubSettings
from arango_memory_hub.derive import DERIVED
from arango_memory_hub.errors import Conflict, NotFound
from arango_memory_hub.facts import RepositoryFacts
from arango_memory_hub.schema import migrate

from .test_link import caller, read, service

API = service("api", "GET /users", "POST /users")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def hub_db(db: StandardDatabase) -> StandardDatabase:
    migrate(db)
    return db


def manifest_of(facts: RepositoryFacts) -> runs.Manifest:
    return runs.Manifest(head=facts.head(), files={f.path: f.packed()[1] for f in facts.files})


def index(
    db: StandardDatabase, facts: RepositoryFacts, tenant: str = "t", *, everything: bool = False
) -> runs.Published:
    """`everything` sends all facts, whether or not the hub asks for them."""
    repo = runs.register(db, tenant, facts.repository)["id"]
    run = runs.start(db, tenant, repo, 30)
    wanted = set(runs.declare(db, tenant, run, manifest_of(facts)))
    runs.receive(db, tenant, run, [f for f in facts.files if everything or f.path in wanted])
    return runs.finish(db, tenant, run, 30)


def stored(db: StandardDatabase, tenant: str = "t") -> dict[str, Any]:
    """The whole map, without the times."""
    state: dict[str, Any] = {}
    for name in (*DERIVED, "hub_files", "hub_repos"):
        found = {d["_key"]: d for d in db.collection(name).all() if d["tenant_id"] == tenant}
        for doc in found.values():
            for volatile in ("_rev", "indexed_at", "registered_at", "current_run"):
                doc.pop(volatile, None)
            if doc.get("missing_since"):
                doc["missing_since"] = True
        state[name] = found
    return state


def summary(db: StandardDatabase, what: str = "hub_map_links") -> set[tuple[str, ...]]:
    return {
        (d["source"], d["target"], d["kind"], d["basis"]) for d in db.collection(what).all()
    }


def changes(db: StandardDatabase) -> list[tuple[str, str]]:
    return sorted((d["what"], d["kind"]) for d in db.collection("hub_changes").all())


def test_a_run_publishes_the_map(hub_db: StandardDatabase, tmp_path: Path) -> None:
    web = read(tmp_path, "web", caller("fetch(`${API}/users`);\nfetch(`${API}/gone`);"))
    result = index(hub_db, web)
    assert (result.components, result.problems) == (1, 0)
    assert summary(hub_db) == set()

    # The other repository's call finds its route when that one arrives.
    index(hub_db, read(tmp_path, "api", API))
    assert summary(hub_db) == {("web", "api", "calls", "suggestion")}
    assert {(d["path"], d["outcome"]) for d in hub_db.collection("hub_calls").all()} == {
        ("/gone", "not found")
    }
    kinds = {d["kind"] for d in hub_db.collection("hub_links").all()}
    assert kinds == {"publishes", "serves", "calls"}
    # A first run is one change, not one for everything in it.
    assert changes(hub_db) == [
        ("hub_map_links", "added"), ("repository", "added"), ("repository", "added"),
    ]  # fmt: skip

    again = index(hub_db, web)
    assert (again.files_changed, again.map_changes) == (0, 0)
    assert hub_db.collection("hub_staging").count() == 0


def test_what_changes_is_recorded(hub_db: StandardDatabase, tmp_path: Path) -> None:
    index(hub_db, read(tmp_path, "web", caller("fetch(`${API}/users`);"), 'calls: [{to: api}]'))
    (repo,) = runs.repositories(hub_db, "t")
    assert [p["reason"] for p in repo["problems"]] == ["no such component"]
    index(hub_db, read(tmp_path, "api", API))
    assert all(not r["problems"] for r in runs.repositories(hub_db, "t"))
    assert summary(hub_db) == {("web", "api", "calls", "stated")}

    hub_db.collection("hub_changes").truncate()
    moved = service("api", "POST /users")
    moved["main.py"] = "# a comment moves every line\n" + moved["main.py"]
    index(hub_db, read(tmp_path, "api2", {}) .model_copy(update={"repository": "x"}))
    hub_db.collection("hub_changes").truncate()
    after = read(tmp_path, "api3", moved).model_copy(update={"repository": "github.com/acme/api"})
    index(hub_db, after)
    (only,) = hub_db.collection("hub_changes").all()
    assert (only["what"], only["kind"], only["before"]["method"]) == (
        "hub_contracts", "removed", "GET"
    )


def _world(seed: int, tmp_path: Path) -> Iterator[RepositoryFacts]:
    """Random edits to three repositories that depend on each other."""
    dice = random.Random(seed)
    files: dict[str, dict[str, str]] = {"web": {}, "api": {}, "lib": {}}
    for step in range(14):
        name = dice.choice(sorted(files))
        mine, folder = files[name], dice.choice(["", "one/", "two/"])
        match dice.randrange(6):
            case 0:
                for path in [p for p in mine if p.startswith(folder)]:
                    del mine[path]
            case 1:
                moved = {f"moved/{p}": t for p, t in mine.items() if not p.startswith("moved/")}
                mine.clear()
                mine.update(moved)
            case 2:
                mine[".arango-hub.yml"] = dice.choice([
                    "calls: [{from: one, to: acme/api}]", "calls: [{to: [lib, api/two]}]", "{}",
                ])  # fmt: skip
            case _ if name == "web":
                code = "".join(
                    f"fetch(`${{A}}/r{dice.randrange(4)}`);\n" for _ in range(dice.randrange(4))
                )
                wanted = '{"name": "%s", "dependencies": {"lib": "%d"}}'
                label = f"web-{folder.strip('/')}"
                mine[f"{folder}package.json"] = wanted % (label, dice.randrange(3))
                mine[f"{folder}src/a.ts"] = code
            case _ if name == "api":
                routes = [f"GET /r{n}" for n in range(4) if dice.random() < 0.5]
                content = service(f"api-{folder.strip('/')}", *routes)
                mine.update({folder + p: t for p, t in content.items()})
            case _:
                mine[f"{folder}package.json"] = f'{{"name": "lib", "version": "{step}"}}'
        stated = mine.get(".arango-hub.yml", "")
        facts = read(tmp_path, f"s{seed}-{step}", dict(mine), stated)
        yield facts.model_copy(update={"repository": f"github.com/acme/{name}"})


@pytest.mark.parametrize("seed", range(6))
def test_an_incremental_run_equals_a_full_one(
    hub_db: StandardDatabase, tmp_path: Path, seed: int
) -> None:
    latest = {}
    for facts in _world(seed, tmp_path):
        latest[facts.repository] = facts
        index(hub_db, facts)
        # The second tenant forgets every file first, so each run has to send all of them.
        hub_db.aql.execute(
            """FOR f IN hub_files FILTER f.tenant_id == "full" AND f.repo == @repo
               REMOVE f IN hub_files""",
            bind_vars={"repo": runs.repo_key("full", facts.repository)},
        )
        index(hub_db, facts, "full", everything=True)
        assert _plain(stored(hub_db)) == _plain(stored(hub_db, "full"))


def _plain(state: dict[str, Any]) -> dict[str, list[str]]:
    """Keys contain the tenant, so compare what the documents say."""
    def words(doc: dict[str, Any]) -> str:
        hidden = ("_id", "_key", "_from", "_to", "tenant_id", "repo", "to_repo", "digest",
                  "component", "from", "to")  # fmt: skip
        return repr(sorted((k, v) for k, v in doc.items() if k not in hidden))

    return {name: sorted(map(words, docs.values())) for name, docs in state.items()}


def test_a_stopped_run_can_be_repeated_at_any_point(
    hub_db: StandardDatabase, tmp_path: Path
) -> None:
    api, web = read(tmp_path, "api", API), read(tmp_path, "web", caller("fetch(`${A}/users`);"))
    index(hub_db, api)
    index(hub_db, web, "other")
    index(hub_db, api, "other")
    repo = runs.register(hub_db, "t", web.repository)["id"]
    for stop in range(4):
        before = stored(hub_db)
        run = runs.start(hub_db, "t", repo, 30)
        if stop > 0:
            runs.declare(hub_db, "t", run, manifest_of(web))
        if stop > 1:
            runs.receive(hub_db, "t", run, web.files[:1])
        if stop > 2:
            runs.receive(hub_db, "t", run, web.files[:1])
        with pytest.raises(Conflict, match="missing|file list"):
            runs.finish(hub_db, "t", run, 30)
        assert stored(hub_db) == before
    # What arrived before the stop is not asked for again.
    run = runs.start(hub_db, "t", repo, 30)
    assert web.files[0].path not in runs.declare(hub_db, "t", run, manifest_of(web))
    runs.receive(hub_db, "t", run, web.files)
    first = runs.finish(hub_db, "t", run, 30)
    assert runs.finish(hub_db, "t", run, 30) == first
    assert _plain(stored(hub_db)) == _plain(stored(hub_db, "other"))


def test_a_failure_while_writing_leaves_the_old_map(
    hub_db: StandardDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index(hub_db, read(tmp_path, "api", API))
    before = stored(hub_db)
    put = runs._put

    def fail(db: Any, collection: str, docs: Any) -> None:
        if collection == "hub_changes":
            raise OSError("gone")
        put(db, collection, docs)

    monkeypatch.setattr(runs, "_put", fail)
    with pytest.raises(OSError, match="gone"):
        index(hub_db, read(tmp_path, "web", caller("1")))
    web = runs.repo_key("t", "github.com/acme/web")
    after = stored(hub_db)
    after["hub_repos"].pop(web)
    assert after == before


def test_runs_at_once(
    core_settings: CoreSettings, hub_db: StandardDatabase, tmp_path: Path
) -> None:
    """Different repositories all get in. Of one repository, the run that started last does."""
    code = "fetch(`${A}/users`);"
    worlds = [read(tmp_path, f"web{n}", caller(code, f"web{n}")) for n in range(5)]
    worlds.append(read(tmp_path, "api", API))

    def one(facts: RepositoryFacts, tenant: str = "t") -> str:
        db = ArangoMemoryClient(core_settings).database(core_settings.arango_db)
        try:
            index(db, facts, tenant)
        except Conflict as exc:
            return str(exc)
        return "published"

    with ThreadPoolExecutor(6) as threads:
        assert list(threads.map(one, worlds)) == ["published"] * 6
    for facts in worlds:
        index(hub_db, facts, "one by one")
    assert _plain(stored(hub_db)) == _plain(stored(hub_db, "one by one"))

    versions = [
        read(tmp_path, f"v{n}", service("api", f"GET /v{n}", "GET /users"))
        .model_copy(update={"repository": "github.com/acme/api"})
        for n in range(4)
    ]  # fmt: skip
    with ThreadPoolExecutor(4) as threads:
        results = list(threads.map(one, versions))
    assert "published" in results
    assert set(results) <= {"published", "this run is replaced"}
    routes = {d["path"] for d in hub_db.collection("hub_contracts").all() if d["tenant_id"] == "t"}
    assert routes in [{f"/v{n}", "/users"} for n in range(4)]


def test_a_component_keeps_its_id_when_it_moves(hub_db: StandardDatabase, tmp_path: Path) -> None:
    def at(name: str, folder: str) -> RepositoryFacts:
        files = {f"{folder}/package.json": '{"name": "ui", "version": "1"}', "x": "1"}
        facts = read(tmp_path, name, files if folder else {"x": "1"})
        return facts.model_copy(update={"repository": "github.com/acme/ui"})

    index(hub_db, at("a", "old"))
    (before,) = hub_db.collection("hub_components").all()
    index(hub_db, at("b", ""))
    (missing,) = hub_db.collection("hub_components").all()
    assert missing["missing_since"] and missing["name"] == "ui"
    assert runs.repositories(hub_db, "t")[0]["components"] == 0
    index(hub_db, at("c", "new"))
    (after,) = hub_db.collection("hub_components").all()
    assert (after["_key"], after["folder"]) == (before["_key"], "new")
    assert "missing_since" not in after


def test_removing_a_repository_leaves_nothing_of_it(
    hub_db: StandardDatabase, tmp_path: Path
) -> None:
    web = read(tmp_path, "web", caller("fetch(`${A}/users`);"), "calls: [{to: api}]")
    index(hub_db, web)
    index(hub_db, web, "other")
    alone, other = stored(hub_db), stored(hub_db, "other")
    api = read(tmp_path, "api", API)
    index(hub_db, api)
    run = runs.start(hub_db, "t", runs.repo_key("t", api.repository), 30)
    runs.declare(hub_db, "t", run, manifest_of(api))
    runs.remove(hub_db, "t", runs.repo_key("t", api.repository))
    assert stored(hub_db) == alone and stored(hub_db, "other") == other
    repo = runs.repo_key("t", api.repository)
    for name in ("hub_runs", "hub_staging", "hub_changes"):
        assert not [d for d in hub_db.collection(name).all() if repo in str(d)]
    with pytest.raises(NotFound):
        runs.remove(hub_db, "t", repo)


# --- over HTTP ----------------------------------------------------------------------------------


@pytest.fixture
def api(core_settings: CoreSettings, db: StandardDatabase) -> Iterator[TestClient]:
    with TestClient(create_app(HubSettings(_env_file=None), core_settings)) as client:
        yield client


def test_a_run_over_http(api: TestClient, tmp_path: Path) -> None:
    facts = read(tmp_path, "api", API)
    addresses = ["git@github.com:Acme/api.git", "https://x:secret@github.com/acme/api"]
    ids = {api.post("/hub/v1/repos", json={"address": a}).json()["id"] for a in addresses}
    (repo,) = ids
    run = api.post(f"/hub/v1/repos/{repo}/runs").json()["run"]
    body = manifest_of(facts).model_dump(mode="json")
    wanted = api.post(f"/hub/v1/runs/{run}/manifest", json=body).json()["wanted"]
    assert sorted(wanted) == [f.path for f in facts.files]
    assert api.post(f"/hub/v1/runs/{run}/finish").status_code == 409
    batch = {"files": [f.model_dump(mode="json") for f in facts.files]}
    assert api.post(f"/hub/v1/runs/{run}/files", json=batch).status_code == 204
    assert api.post(f"/hub/v1/runs/{run}/finish").json()["components"] == 1
    assert api.get(f"/hub/v1/runs/{run}").json()["state"] == "published"
    (listed,) = api.get("/hub/v1/repos").json()["repositories"]
    assert (listed["address"], listed["components"]) == ("github.com/acme/api", 1)
    assert "secret" not in str(listed)
    assert api.get("/hub/v1/repos?tenant_id=other").json()["repositories"] == []
    assert api.delete(f"/hub/v1/repos/{repo}?tenant_id=other").status_code == 404
    assert api.delete(f"/hub/v1/repos/{repo}").status_code == 204


@pytest.mark.parametrize(
    "body",
    [
        {"address": "../../etc"}, {"address": "a b"}, {"address": ""},
        {"address": "acme/x", "access": "restricted"}, {"address": "file:///etc"},
    ],
)  # fmt: skip
def test_wrong_repositories_are_refused(api: TestClient, body: dict[str, str]) -> None:
    assert api.post("/hub/v1/repos", json=body).status_code == 422


def test_hostile_facts_are_refused(api: TestClient) -> None:
    repo = api.post("/hub/v1/repos", json={"address": "acme/x"}).json()["id"]
    run = api.post(f"/hub/v1/repos/{repo}/runs").json()["run"]
    for path in ("../up", "/etc/passwd", "a\u0001"):
        file = {"path": path, "content_hash": "x"}
        assert api.post(f"/hub/v1/runs/{run}/files", json={"files": [file]}).status_code == 422
        body = {"head": {"components": []}, "files": {path: "0" * 64}}
        assert api.post(f"/hub/v1/runs/{run}/manifest", json=body).status_code == 422
    one = {"id": "a", "path": ".", "name": "a", "kind": "app", "found_by": []}
    for other in ({**one, "path": "b"}, {**one, "id": "b"}):
        body = {"head": {"components": [one, other]}, "files": {}}
        assert api.post(f"/hub/v1/runs/{run}/manifest", json=body).status_code == 422
    newer = {"head": {"facts_version": 2, "components": []}, "files": {}}
    assert api.post(f"/hub/v1/runs/{run}/manifest", json=newer).status_code == 422
    chunks = api.post(f"/hub/v1/runs/{run}/files", content=iter([b"{}"]))
    assert chunks.status_code == 411


def test_keys_decide_the_tenant_and_what_it_may_do(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core_global, "api_keys", {
        "reads": ApiKeyEntry(tenant_id="acme", scope="read"),
        "writes": ApiKeyEntry(tenant_id="acme", scope="write"),
        "elsewhere": ApiKeyEntry(tenant_id="other", scope="write"),
    })  # fmt: skip

    def auth(name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {name}"}

    body = {"address": "acme/x"}
    assert api.get("/hub/v1/repos").status_code == 401
    assert api.post("/hub/v1/repos", json=body).status_code == 401
    assert api.post("/hub/v1/repos", json=body, headers=auth("reads")).status_code == 403
    repo = api.post("/hub/v1/repos", json=body, headers=auth("writes")).json()["id"]
    assert len(api.get("/hub/v1/repos", headers=auth("reads")).json()["repositories"]) == 1
    assert api.get("/hub/v1/repos", headers=auth("elsewhere")).json()["repositories"] == []
    assert api.get("/hub/v1/repos?tenant_id=acme", headers=auth("elsewhere")).status_code == 403
    started = api.post(f"/hub/v1/repos/{repo}/runs", headers=auth("elsewhere"))
    assert started.status_code == 404
    run = api.post(f"/hub/v1/repos/{repo}/runs", headers=auth("writes")).json()["run"]
    for name, status in {"elsewhere": 404, "reads": 403}.items():
        assert api.post(f"/hub/v1/runs/{run}/finish", headers=auth(name)).status_code == status
    assert api.get("/health").status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("header", "status"),
    [((b"content-length", b"32000001"), 413), ((b"transfer-encoding", b"chunked"), 411)],
)
async def test_a_large_body_is_refused_unread(header: tuple[bytes, bytes], status: int) -> None:
    sent: list[Any] = []

    async def receive() -> Any:
        raise AssertionError("the body was read")

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "path": "/hub/v1/repos", "raw_path": b"/hub/v1/repos",
        "query_string": b"", "headers": [header], "http_version": "1.1", "scheme": "http",
    }  # fmt: skip
    await create_app(HubSettings(_env_file=None))(scope, receive, send)
    assert sent[0]["status"] == status
