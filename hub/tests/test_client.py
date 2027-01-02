"""`index`, `status` and the GitHub Action."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from arango.database import StandardDatabase
from arango_memory.config import Settings as CoreSettings
from fastapi.testclient import TestClient

from arango_memory_hub import client
from arango_memory_hub.api.app import create_app
from arango_memory_hub.cli import main
from arango_memory_hub.config import HubSettings
from arango_memory_hub.errors import HubError

from .repo_builder import git, make_repo
from .test_link import caller, read, service

ACTION = yaml.safe_load((Path(__file__).parent.parent / "action.yml").read_text())
STEPS = ACTION["runs"]["steps"]


@pytest.fixture
def hub(
    core_settings: CoreSettings, db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """The commands reach this hub, whatever HUB_URL says."""
    with TestClient(create_app(HubSettings(_env_file=None), core_settings)) as http:
        monkeypatch.setattr(client, "connect", lambda _: http)
        yield http


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise AssertionError("something was sent")

    monkeypatch.setattr(httpx.Client, "send", fail)
    monkeypatch.setattr(client, "connect", fail)


def published(root: Path) -> Path:
    """Makes the current commit the remote's default branch."""
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return root


def shop(tmp_path: Path) -> Path:
    return published(make_repo(tmp_path / "shop", service("shop", "GET /items")))


def test_index_and_status(
    hub: TestClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = shop(tmp_path)
    (root / "notes.txt").write_text("untracked, so never read")
    assert main(["status"]) == 0
    assert "no repositories yet" in capsys.readouterr().out
    assert main(["index", str(root)]) == 0
    assert "github.com/acme/shop: 1 components" in capsys.readouterr().out
    assert main(["index", str(root)]) == 0
    assert "0 files changed, 0 changes to the map" in capsys.readouterr().out
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"github.com/acme/shop  [0-9a-f]{12}  indexed 20.* UTC  1 components", out)


def test_only_what_is_new_is_sent(hub: TestClient, tmp_path: Path) -> None:
    sent: list[list[str]] = []

    def spy(request: httpx.Request) -> None:
        if request.url.path.endswith("/files"):
            sent.append([f["path"] for f in json.loads(request.content)["files"]])

    hub.event_hooks["request"].append(spy)
    files = {f"src/{n}.ts": f"fetch(`${{A}}/x{n}`);" for n in range(1100)}
    first = read(tmp_path, "web", {**caller("1"), **files})
    client.index(hub, first)
    assert [len(batch) for batch in sent] == [500, 500, len(first.files) - 1000]
    sent.clear()
    second = read(tmp_path, "web2", {**caller("1"), **files, "src/7.ts": "fetch(`${A}/new`);"})
    client.index(hub, second.model_copy(update={"repository": first.repository}))
    assert sent == [["src/7.ts"]]


def test_a_wrong_checkout_is_refused(
    hub: TestClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_repo(tmp_path / "shop", service("shop", "GET /items"))
    for why, change in {
        "not known which branch": lambda: None,
        "not on the remote's default": lambda: (
            published(root), git(root, "commit", "--allow-empty", "-m", "mine")
        ),
        "not committed": lambda: (root / "main.py").write_text("changed = 1"),
    }.items():  # fmt: skip
        change()
        assert main(["index", str(root)]) == 2
        assert why in capsys.readouterr().err
    assert hub.get("/hub/v1/repos").json()["repositories"] == []
    assert main(["index", "--anyway", str(root)]) == 0
    # These are not the facts of any commit.
    assert hub.get("/hub/v1/repos").json()["repositories"][0]["commit"] is None
    git(root, "checkout", "main.py")
    assert main(["index", "--anyway", str(root)]) == 0
    assert hub.get("/hub/v1/repos").json()["repositories"][0]["commit"]


@pytest.mark.usefixtures("no_network")
def test_a_dry_run_sends_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_repo(tmp_path / "shop", {
        **service("shop", "GET /items"), "secret.py": "PASSWORD = 'hunter2'  # a comment",
    })  # fmt: skip
    assert main(["index", "--dry-run", str(root)]) == 0
    assert "nothing was sent" in capsys.readouterr().out
    assert main(["index", "--dry-run", "--json", str(root)]) == 0
    out = capsys.readouterr().out
    assert "/items" in out and "hunter2" not in out and "a comment" not in out
    assert set(json.loads(out)) == {"address", "manifest", "files"}


def test_a_dry_run_shows_exactly_what_is_sent(
    hub: TestClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = shop(tmp_path)
    main(["index", "--dry-run", "--json", str(root)])
    shown = json.loads(capsys.readouterr().out)
    bodies: dict[str, Any] = {}

    def keep(request: httpx.Request) -> None:
        if request.content:
            bodies[request.url.path.rpartition("/")[2]] = json.loads(request.content)

    hub.event_hooks["request"].append(keep)
    main(["index", str(root)])
    assert bodies == {
        "repos": {"address": shown["address"]},
        "manifest": shown["manifest"],
        "files": {"files": shown["files"]},
    }


def test_a_replaced_run_is_no_failure(
    hub: TestClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def start_another(response: httpx.Response) -> None:
        if response.request.url.path.endswith("/manifest"):
            repo = hub.get("/hub/v1/repos").json()["repositories"][0]["id"]
            hub.post(f"/hub/v1/repos/{repo}/runs")

    hub.event_hooks["response"].append(start_another)
    assert main(["index", str(shop(tmp_path))]) == 0
    assert "a later run took over" in capsys.readouterr().out


@pytest.mark.parametrize(
    "environment",
    [
        {}, {"HUB_URL": "hub.example.com"}, {"HUB_URL": "ftp://h"}, {"HUB_URL": "http://[x"},
        {"HUB_URL": "https://me:secret@h"}, {"HUB_URL": "http://hub.example.com"},
        {"HUB_URL": "http://localhost.example.com"}, {"HUB_URL": "https://h", "HUB_TOKEN": "é\n"},
    ],
)  # fmt: skip
def test_unsafe_settings_are_refused(environment: dict[str, str]) -> None:
    with pytest.raises(HubError) as caught:
        client.connect({"HUB_TOKEN": "secret", **environment})
    assert "secret" not in str(caught.value) and "é" not in str(caught.value)


def test_a_settings_file_in_the_checkout_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = shop(tmp_path)
    (root / ".env").write_text("HUB_URL=https://attacker.example\n")
    monkeypatch.chdir(root)
    monkeypatch.delenv("HUB_URL", raising=False)
    assert main(["index", "."]) == 2
    assert "set HUB_URL" in capsys.readouterr().err


def test_answers_that_are_lost_or_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    answers: list[Any] = []

    def answer(request: httpx.Request) -> httpx.Response:
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return httpx.Response(*found[:1], **found[1])

    http = httpx.Client(base_url="https://h", transport=httpx.MockTransport(answer))
    good = (200, {"json": {"repositories": []}})
    answers[:] = [httpx.ConnectError("down"), (503, {}), good]
    assert client.repositories(http) == []
    for wrong, message in [
        ([httpx.ConnectError("down")] * 4, "cannot reach the hub: down"),
        ([(401, {"json": {"detail": "no \x1b[31mkey"}})], r"401: no \\x1b\[31mkey"),
        ([(302, {"headers": {"location": "https://elsewhere"}})], "302"),
        ([(200, {"text": "<html>"})], "does not answer like a hub"),
    ]:
        answers[:] = wrong
        with pytest.raises(HubError, match=message):
            client.repositories(http)
        assert not answers


# --- the GitHub Action ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "ref", "dry_run", "allowed"),
    [
        ("push", "refs/heads/main", "false", True),
        ("schedule", "refs/heads/main", "false", True),
        ("workflow_dispatch", "refs/heads/main", "false", True),
        ("push", "refs/heads/feature", "false", False),
        ("push", "refs/tags/main", "false", False),
        ("workflow_dispatch", "refs/heads/feature", "false", False),
        ("pull_request", "refs/pull/1/merge", "false", False),
        ("pull_request_target", "refs/heads/main", "false", False),
        ("workflow_run", "refs/heads/main", "false", False),
        ("issue_comment", "refs/heads/main", "false", False),
        ("pull_request", "refs/pull/1/merge", "true", True),
        ("push", "refs/heads/main", "yes", False),
    ],
)
def test_where_the_action_may_run(event: str, ref: str, dry_run: str, allowed: bool) -> None:
    environment = {"EVENT": event, "REF": ref, "DRY_RUN": dry_run, "DEFAULT_BRANCH": "main"}
    done = subprocess.run(
        ["bash", "-e", "-c", STEPS[0]["run"]], env=environment, capture_output=True
    )
    assert (done.returncode == 0) is allowed


def test_the_action_keeps_the_token_to_its_last_step() -> None:
    assert not [s for s in STEPS if "${{" in s.get("run", "")]  # inputs could hold shell code
    assert [s["name"] for s in STEPS if "token" in json.dumps(s)] == ["Index"]
    assert STEPS[-1]["env"]["HUB_TOKEN"] == (
        "${{ inputs.dry-run == 'false' && inputs.token || '' }}"
    )
