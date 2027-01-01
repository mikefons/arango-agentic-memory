"""Finds the components of a repository, and keeps each one's id when it moves."""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import PurePosixPath

from .facts import Component, ComponentKind, Package, Service
from .hub_file import HubFile
from .read.manifests import Manifest

_CODE = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".java", ".kt", ".cs",
         ".rs", ".rb", ".php", ".scala", ".ex"}  # fmt: skip
ROOT = "."


def folders_of(paths: Iterable[str]) -> set[str]:
    """Every folder that holds one of the paths, directly or further down."""
    found = {ROOT}
    for path in paths:
        folder = posixpath.dirname(path)
        while folder and folder not in found:
            found.add(folder)
            folder = posixpath.dirname(folder)
    return found


def owner(path: str, folders: Iterable[str]) -> str | None:
    """The deepest of `folders` that holds `path`."""
    holders = [f for f in folders if f == ROOT or path == f or path.startswith(f + "/")]
    return max(holders, key=lambda f: 0 if f == ROOT else len(f), default=None)


def _is_dockerfile(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.split(".")[0] == "Dockerfile" and not name.endswith(".dockerignore")


def _purl(package: Package) -> str:
    return f"{package.ecosystem}/{package.name}"


def find_components(
    paths: Sequence[str],
    manifests: Sequence[Manifest],
    services: Sequence[Service],
    hub_file: HubFile,
    repository: str,
    serving: Iterable[str] = (),
) -> list[Component]:
    """`serving` holds folders with a route-serving application."""
    signs: dict[str, list[str]] = defaultdict(list)
    packages: dict[str, list[Package]] = defaultdict(list)
    workspaces = {m.folder for m in manifests if m.workspace}
    code = folders_of(p for p in paths if PurePosixPath(p).suffix in _CODE)

    for manifest in sorted(manifests, key=lambda m: m.path):
        signs[manifest.folder].append(manifest.path)
        if manifest.package and manifest.package not in packages[manifest.folder]:
            packages[manifest.folder].append(manifest.package)
    for folder, more in hub_file.packages().items():
        signs[folder].append(".arango-hub.yml")
        known = {(p.ecosystem, p.name) for p in packages[folder]}
        packages[folder] += [p for p in more if (p.ecosystem, p.name) not in known]
    for path in paths:
        folder = posixpath.dirname(path) or ROOT
        # A Dockerfile in a folder without code describes some other folder.
        if _is_dockerfile(path) and folder in code:
            signs[folder].append(path)
    deployed = {s.component for s in services if s.component}
    for service in services:
        if service.component and service.component in code:
            signs[service.component].append(f"{service.path}#{service.name}")
    for folder in serving:
        # Inside a known component, the application is that component's.
        if owner(folder, [f for f in signs if f != ROOT or packages[ROOT]]) is None:
            signs[folder].append("serves routes")
    stated = {c.path: c for c in hub_file.components}
    for folder in stated:
        signs[folder].append(".arango-hub.yml")

    found = []
    taken: set[str] = set()
    for folder in sorted(signs):
        mine, said = packages[folder], stated.get(folder)
        kind: ComponentKind = "app"
        if folder in deployed or any(
            _is_dockerfile(s) or s == "serves routes" for s in signs[folder]
        ):
            kind = "service"
        elif folder in workspaces:
            kind = "workspace"
        elif any(not p.private for p in mine):
            kind = "library"
        last = repository.rsplit("/", 1)[-1] if folder == ROOT else posixpath.basename(folder)
        identity = (said and said.id) or (f"pkg:{_purl(mine[0])}" if mine else f"dir:{folder}")
        if identity in taken:  # the same package name twice
            identity = f"dir:{folder}"
        taken.add(identity)
        found.append(
            Component(
                id=identity, path=folder, kind=kind,
                name=(said and said.name) or (mine[0].name if mine else last),
                found_by=sorted(set(signs[folder])), packages=mine,
                site=next((m.site for m in manifests if m.folder == folder and m.site), None),
                stated_id=said.id if said else None,
            )
        )  # fmt: skip
    return found


def keep_ids(
    known: Sequence[Component], found: Sequence[Component]
) -> tuple[list[Component], list[Component]]:
    """Give components found now the ids they had before. Also returns the known ones that no
    longer match anything.

    They are matched by stated id, then package name, then folder. A name that matches several
    decides nothing, unless the folder agrees too.
    """
    kept: dict[str, str] = {}  # folder found now → known id
    left = {c.id: c for c in known}

    def match(signs: Callable[[Component], set[str]]) -> None:
        by_sign: dict[str, list[Component]] = defaultdict(list)
        for old in left.values():
            for sign in signs(old):
                by_sign[sign].append(old)
        open_ones = [c for c in found if c.path not in kept]
        wanted: dict[str, set[str]] = defaultdict(set)
        for new in open_ones:
            olds = {old.id: old for sign in signs(new) for old in by_sign[sign]}
            same_place = [old for old in olds.values() if old.path == new.path]
            if same_place or len(olds) == 1:
                wanted[(same_place or list(olds.values()))[0].id].add(new.path)
        for old_id, claimants in wanted.items():
            path = left[old_id].path
            if path in claimants or len(claimants) == 1:
                kept[path if path in claimants else next(iter(claimants))] = old_id
        for old_id in kept.values():
            left.pop(old_id, None)

    match(lambda c: {c.stated_id} if c.stated_id else set())
    match(lambda c: {_purl(p) for p in c.packages})
    match(lambda c: {c.path})

    reserved = set(kept.values()) | set(left)
    result = []
    for component in found:
        identity = kept.get(component.path, component.id)
        if component.path not in kept and identity in reserved:
            identity = f"dir:{component.path}"
            while identity in reserved:
                identity += "+"
        reserved.add(identity)
        result.append(component.model_copy(update={"id": identity}))
    return result, list(left.values())
