"""What may be opened. A file that is never opened cannot leak."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from arango_memory_hub.hub_file import HubFileError
from arango_memory_hub.read import files as reader_files
from arango_memory_hub.read.files import ReadError, holds_secrets, list_files
from arango_memory_hub.read.parse import load_json, load_yaml
from arango_memory_hub.read.repository import read_repository

from .repo_builder import git, make_repo

CANARY = "do-not-read-me"


def test_secret_files_are_never_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = [".env", "svc/.env.production", "deploy/server.key", "id_ed25519", ".npmrc",
              "config/secrets.yaml", "gcp-service-account.json", "infra/prod.tfvars"]  # fmt: skip
    shown = {"svc/pyproject.toml": '[project]\nname = "svc"\n', "svc/secrets.py": "x = 1\n"}
    root = make_repo(tmp_path / "r", {**dict.fromkeys(hidden, CANARY), **shown})

    opened: list[str] = []
    real_open = os.open

    def watch(path: object, *args: object, **kwargs: object) -> int:
        opened.append(str(path))
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(reader_files.os, "open", watch)
    facts = read_repository(root)

    assert facts.skipped["may hold secrets"] == len(hidden)
    assert any(path.endswith("svc/pyproject.toml") for path in opened)
    assert not any(path.endswith(tuple(hidden)) for path in opened)
    assert CANARY not in facts.model_dump_json()
    assert not holds_secrets("svc/secrets.py")


def test_ignored_untracked_vendored_and_odd_files_are_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reader_files, "MAX_BYTES", 1000)
    root = make_repo(
        tmp_path / "r",
        {
            "ok.py": "x = 1\n",
            "web/node_modules/dep/index.js": "x",
            "web/app.min.js": "x",
            "legacy/old.py": "x",
            "picture.py": b"\0\1\2",
            "huge.py": "#" * 2000,
        },
    )
    (root / "untracked.py").write_text("x")
    outside = tmp_path / "outside.py"
    outside.write_text(CANARY)
    (root / "link.py").symlink_to(outside)
    git(root, "add", "-A", "link.py")

    checkout = list_files(root, ["legacy/**"])
    assert checkout.paths == ["huge.py", "ok.py", "picture.py"]
    assert checkout.read("ok.py") == b"x = 1\n"
    assert checkout.read("huge.py") is None
    assert checkout.read("picture.py") is None
    assert checkout.skipped == {
        "vendored": 1, "generated": 1, "excluded": 1, "link": 1, "too large": 1, "binary": 1,
    }  # fmt: skip


def test_a_folder_swapped_for_a_link_is_not_followed(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r", {"pkg/a.py": "x"})
    checkout = list_files(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.py").write_text(CANARY)
    (root / "pkg" / "a.py").unlink()
    (root / "pkg").rmdir()
    (root / "pkg").symlink_to(outside)
    assert checkout.read("pkg/a.py") is None


def test_a_program_named_in_the_repositorys_git_settings_is_not_run(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r", {"a.py": "x"})
    ran = tmp_path / "ran"
    program = tmp_path / "monitor.sh"
    program.write_text(f"#!/bin/sh\ntouch {ran}\n")
    program.chmod(0o755)
    git(root, "config", "core.fsmonitor", str(program))
    read_repository(root)
    assert not ran.exists()


def test_nested_yaml_merges_cannot_expand_without_bound() -> None:
    levels = ["a0: &a0 {k: v}"]
    levels += [
        f"a{n}: &a{n}\n  <<: [*a{n - 1}, *a{n - 1}]\n  k{n}: v" for n in range(1, 40)
    ]
    documents = load_yaml("\n".join(levels).encode())
    assert documents is not None and len(documents[0]["a39"]) == 40


def test_broken_data_files_read_as_nothing() -> None:
    assert load_yaml(b"a: [") is None
    assert load_json(b"[" * 200_000) is None
    assert load_json(b'{"a": "// kept", /* gone */ "b": [1,],}') == {"a": "// kept", "b": [1]}


def test_without_a_remote_a_name_is_needed(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r", {"a.py": "x"}, remote=None)
    with pytest.raises(ReadError, match="NAME=PATH"):
        read_repository(root)
    assert read_repository(root, name="scratch").repository == "scratch"


@pytest.mark.parametrize(
    "content",
    ["components: [{path: ../other}]", "components: [{path: /etc}]", "exclude: 3", "a: ["],
)
def test_a_wrong_hub_file_is_reported(tmp_path: Path, content: str) -> None:
    root = make_repo(tmp_path / "r", {".arango-hub.yml": content})
    with pytest.raises(HubFileError):
        read_repository(root)


def test_a_hostile_manifest_fails_alone(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path / "r",
        {
            "bad/package.json": json.dumps({"name": "x", "dependencies": {"y": "file:./a\u0001"}}),
            "broken/pyproject.toml": "[project",
            "good/package.json": json.dumps({"name": "good"}),
        },
    )
    facts = read_repository(root)
    status = {f.path: f.status for f in facts.files}
    assert status == {
        "bad/package.json": "failed", "broken/pyproject.toml": "failed",
        "good/package.json": "read",
    }  # fmt: skip
    assert [c.name for c in facts.components] == ["good"]


def test_long_go_chains_are_read_in_time(tmp_path: Path) -> None:
    chain = "x" + ".\n\t\tNext()" * 2000
    facts = read_repository(make_repo(tmp_path / "repo", {
        "go.mod": "module example.com/a\n",
        "a.go": (
            'package a\nimport "net/http"\nfunc f(x *T) {\n'
            f'\t{chain}\n}}\nfunc g() {{ http.HandleFunc("GET /ok", nil) }}\n'
        ),
    }))  # fmt: skip
    assert [s.path for f in facts.files for s in f.serves] == ["/ok"]
