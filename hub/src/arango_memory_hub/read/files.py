"""Which files may be opened, and how (docs/CODE_GRAPH.md section 9, "What is read")."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from ..errors import ScanError

MAX_FILES = 50_000
MAX_BYTES = 1_000_000
MAX_LOCK_BYTES = 30_000_000
LOCK_FILES = {"package-lock.json", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "yarn.lock"}

_SKIPPED_FOLDERS = {
    "node_modules", "bower_components", "vendor", "third_party", "site-packages",
    "venv", ".venv", "dist", "build", "target", "__pycache__", ".git", ".next", ".yarn",
}
_GENERATED = re.compile(r"(\.min\.(js|css)|\.bundle\.js|_pb2(_grpc)?\.py|\.pb\.go|\.d\.ts|\.map)$")
_MINIFIED_LINE = 5_000

# Files that usually hold secrets. Matched on the lowercased name.
_SECRET_NAMES = (
    ".env", ".env.*", "*.env", ".envrc", ".npmrc", ".pypirc", ".netrc", "_netrc",
    ".git-credentials", ".htpasswd", ".dockercfg", ".pgpass", "kubeconfig",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.ppk", "*.asc", "*.gpg",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.tfvars", "*.tfvars.json", "*.tfstate*",
    "*service-account*.json", "*service_account*.json",
)  # fmt: skip
# Code may be called `secrets.py`; a data file with such a name is not opened.
_SECRET_DATA = re.compile(r"(secret|credential|password|private[-_]?key)")
_DATA_SUFFIXES = {
    "", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".txt", ".xml", ".properties",
}


class ReadError(ScanError):
    """The checkout cannot be read."""


def holds_secrets(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    if any(fnmatchcase(name, pattern) for pattern in _SECRET_NAMES):
        return True
    return PurePosixPath(name).suffix in _DATA_SUFFIXES and bool(_SECRET_DATA.search(name))


def _matches(path: str, pattern: str) -> bool:
    """A `.arango-hub.yml` exclusion. `folder/**` and `folder` both cover everything below it."""
    folder = pattern.removesuffix("/**").rstrip("/")
    return path == folder or path.startswith(folder + "/") or fnmatchcase(path, pattern)


def git(root: Path, *args: str) -> str:
    """Run Git without the repository's own configured programs."""
    command = ["git", "-C", str(root)]
    command += ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    try:
        return subprocess.run(
            [*command, *args],
            capture_output=True, check=True, timeout=60,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        ).stdout.decode("utf-8", "surrogateescape")  # fmt: skip
    except subprocess.CalledProcessError as exc:
        raise ReadError(f"git {args[0]} failed in {root}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f"git could not be run in {root}") from exc


@dataclass
class Checkout:
    """The files of one checkout that may be opened. Everything reads through `read`."""

    root: Path
    paths: list[str]
    skipped: Counter[str] = field(default_factory=Counter)

    def read(self, path: str) -> bytes | None:
        """The file's bytes, or None if it must not or cannot be read."""
        limit = MAX_LOCK_BYTES if PurePosixPath(path).name in LOCK_FILES else MAX_BYTES
        full = self.root / path
        try:
            # A folder may have been swapped for a link since Git listed the file.
            if not full.parent.resolve().is_relative_to(self.root):
                self.skipped["link"] += 1
                return None
            fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        except OSError:
            self.skipped["unreadable"] += 1
            return None
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                self.skipped["not a file"] += 1
                return None
            data = handle.read(limit + 1)
        if len(data) > limit:
            self.skipped["too large"] += 1
            return None
        if b"\0" in data[:8192]:
            self.skipped["binary"] += 1
            return None
        return data


def is_minified(data: bytes) -> bool:
    return any(len(line) > _MINIFIED_LINE for line in data.splitlines()[:50])


def list_files(root: Path, exclude: Sequence[str] = ()) -> Checkout:
    """Files that Git tracks, minus the ones that are never opened."""
    root = root.resolve()
    checkout = Checkout(root, [])
    for path in _tracked(root):
        pure = PurePosixPath(path)
        full = root / path
        if any(_matches(path, pattern) for pattern in exclude):
            reason = "excluded"
        elif _SKIPPED_FOLDERS.intersection(pure.parts[:-1]):
            reason = "vendored"
        elif holds_secrets(path):
            reason = "may hold secrets"
        elif _GENERATED.search(pure.name):
            reason = "generated"
        elif full.is_symlink():
            reason = "link"
        elif not full.is_file():  # a submodule, or deleted in the working tree
            reason = "not a file"
        elif not path.isprintable():
            reason = "unreadable"
        else:
            checkout.paths.append(path)
            continue
        checkout.skipped[reason] += 1
    if len(checkout.paths) > MAX_FILES:
        raise ReadError(f"more than {MAX_FILES} files; exclude folders in .arango-hub.yml")
    checkout.paths.sort()
    return checkout


def _tracked(root: Path) -> Iterable[str]:
    return [p for p in git(root, "ls-files", "-z").split("\0") if p]
