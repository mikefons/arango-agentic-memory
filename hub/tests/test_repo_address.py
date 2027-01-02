from __future__ import annotations

from pathlib import Path

import pytest

from arango_memory_hub.read.repository import repository_address
from arango_memory_hub.repo_address import AddressError, canonical_address

from .repo_builder import git, make_repo


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:Acme/Billing.git",
        "https://github.com/acme/billing",
        "https://GitHub.com/Acme/Billing/",
        "https://x-access-token:abc123@github.com/acme/billing.git",
        "https://github.com:443/acme/billing.git/",
        "ssh://git@github.com:22/acme/billing",
        "ssh://git@ssh.github.com:443/acme/billing.git",
        "git+ssh://git@github.com/acme/billing.git",
        "git+https://github.com/acme/billing?x=1#egg=billing",
    ],
)
def test_every_form_of_an_address_is_one_repository(url: str) -> None:
    assert canonical_address(url) == "github.com/acme/billing"


def test_other_hosts_keep_case_and_port() -> None:
    assert canonical_address("https://git.acme.dev/Acme/Billing.git") == "git.acme.dev/Acme/Billing"
    assert canonical_address("ssh://git@git.acme.dev:7999/a/b.git") == "git.acme.dev:7999/a/b"


def test_an_ssh_nickname_is_resolved_only_for_ssh() -> None:
    def resolve(alias: str) -> str:
        return {"work": "github.com"}.get(alias, alias)

    assert canonical_address("work:Acme/Billing", resolve=resolve) == "github.com/acme/billing"
    assert canonical_address("https://work/Acme/Billing", resolve=resolve) == "work/Acme/Billing"


@pytest.mark.parametrize(
    "url",
    ["", "/srv/git/billing.git", "../billing", "file:///srv/git/billing", "https://github.com/",
     "https://host:port/a/b", "C:\\code\\billing", "https://github.com/../../etc"],
)  # fmt: skip
def test_what_is_not_a_repository_on_a_host_is_refused(url: str) -> None:
    with pytest.raises(AddressError):
        canonical_address(url)


def test_a_worktree_is_the_same_repository(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "main", {"a.txt": "a"}, "https://token@github.com/Acme/Billing.git")
    git(root, "worktree", "add", "-q", str(tmp_path / "other"), "-b", "other")
    assert repository_address(root) == repository_address(tmp_path / "other")
    assert repository_address(root) == "github.com/acme/billing"
