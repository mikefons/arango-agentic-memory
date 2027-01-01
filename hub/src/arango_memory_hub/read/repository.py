"""Reads one checkout into facts."""

from __future__ import annotations

import hashlib
import posixpath
import re
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from ..components import find_components, folders_of, owner
from ..facts import Dependency, FileFacts, RepositoryFacts, Service
from ..hub_file import FILE_NAME, HubFile, parse_hub_file
from ..repo_address import AddressError, canonical_address
from .files import MAX_BYTES, ReadError, git, list_files
from .manifests import (
    LOCK_READERS,
    Lock,
    Manifest,
    manifest_reader,
    with_locked_versions,
    with_setup_name,
)
from .services import is_compose, read_cluster, read_compose
from .source import read_source


def repository_address(root: Path) -> str:
    """The canonical address of `origin`, or of the only remote."""
    config = [line for line in _config(root) if line.startswith("remote.")]
    urls = {
        key.removeprefix("remote.").removesuffix(".url"): url
        for key, _, url in (line.partition("\n") for line in config)
        if key.endswith(".url")
    }
    url = urls.get("origin") or (next(iter(urls.values())) if len(urls) == 1 else None)
    if url:
        try:
            return canonical_address(url)
        except AddressError:
            pass
    raise ReadError(f"{root} has no remote that names a repository; write it as NAME=PATH")


def _config(root: Path) -> list[str]:
    return [x for x in git(root, "config", "--null", "--list").split("\0") if x]


def _commit(root: Path) -> str | None:
    try:
        return git(root, "rev-parse", "--verify", "HEAD").strip()
    except ReadError:
        return None  # no commit yet


def read_repository(
    root: Path, *, name: str | None = None, hub_file: HubFile | None = None
) -> RepositoryFacts:
    """`name` replaces the remote address, and `hub_file` the repository's own `.arango-hub.yml`."""
    root = Path(git(root, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    repository = name or repository_address(root)
    if hub_file is None:
        hub_file = _own_hub_file(root)
    checkout = list_files(root, hub_file.exclude)

    manifests: list[Manifest] = []
    locks: list[Lock] = []
    services: list[Service] = []
    hashes: dict[str, str] = {}
    failed: set[str] = set()
    folders = folders_of(checkout.paths)
    listed = set(checkout.paths)

    def read_listed(path: str) -> bytes | None:
        return checkout.read(path) if path in listed else None

    for path in checkout.paths:
        reader, file_name = manifest_reader(path), PurePosixPath(path).name
        lock_reader = LOCK_READERS.get(file_name)
        is_yaml = file_name.endswith((".yml", ".yaml"))
        if not (reader or lock_reader or is_yaml):
            continue
        data = checkout.read(path)
        if data is None:
            continue
        try:
            if reader:
                hashes[path] = _hash(data)
                manifest = reader(path, data)
                if file_name == "setup.py" and not (manifest and manifest.package):
                    manifest = with_setup_name(path, data, manifest, read_listed)
                if manifest:
                    manifests.append(manifest)
                elif not _is_only_settings(file_name, data):
                    failed.add(path)
            elif lock_reader:
                hashes[path] = _hash(data)
                if lock := lock_reader(path, data):
                    locks.append(lock)
                else:
                    failed.add(path)
            elif is_compose(path):
                services += read_compose(path, data, folders)
            else:
                services += read_cluster(path, data)
        except ValidationError:
            failed.add(path)  # a name or path that no honest repository has
            hashes[path] = _hash(data)

    source = read_source(checkout, manifests)
    hashes |= source.hashes
    serving = {
        posixpath.dirname(path) or "." for path, serves in source.serves.items()
        if any(s.source == "code" for s in serves)
    }  # fmt: skip
    components = find_components(
        checkout.paths, manifests, services, hub_file, repository, serving
    )
    places = [c.path for c in components]
    depends: dict[str, list[Dependency]] = {
        m.path: with_locked_versions(m, locks) for m in manifests
    }
    component_of = {m.path: m.folder for m in manifests}
    return RepositoryFacts(
        repository=repository,
        commit=_commit(root),
        components=components,
        services=sorted(services, key=lambda s: (s.path, s.name)),
        files=[
            FileFacts(
                path=path, content_hash=digest,
                status=(
                    "failed" if path in failed else "partial" if path in source.partial else "read"
                ),
                component=component_of.get(path) or owner(path, places),
                depends=depends.get(path, []),
                serves=source.serves.get(path, []),
                calls=source.calls.get(path, []),
                rewrites=source.rewrites.get(path, []),
                hosts=source.hosts.get(path, []),
            )
            for path, digest in sorted(hashes.items())
        ],
        rewrites=hub_file.rules(),
        stated_services=hub_file.services,
        stated_calls=hub_file.stated_calls(),
        skipped=dict(sorted(checkout.skipped.items())),
    )  # fmt: skip


def _hash(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _is_only_settings(file_name: str, data: bytes) -> bool:
    """A `pyproject.toml` or `package.json` without a project in it is normal, not broken."""
    return bool(
        (file_name == "pyproject.toml" and re.search(rb"^\[tool\.", data, re.M))
        or (file_name == "package.json" and data.strip()[:1] == b"{")
        or file_name in ("setup.cfg", "setup.py")
    )


def _own_hub_file(root: Path) -> HubFile:
    path = root / FILE_NAME
    if path.is_symlink() or not path.is_file():
        return HubFile()
    with path.open("rb") as handle:
        return parse_hub_file(handle.read(MAX_BYTES))
