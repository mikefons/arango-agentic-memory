"""Reads the source files of a checkout: routes served, calls made, and gateway rules."""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ..facts import Rewrite, RouteCall, Serve
from .calls import CallFinder
from .evaluate import Project
from .files import Checkout, is_minified
from .golang import GoFile, GoRoutes, read_go
from .manifests import Manifest
from .parse import load_json, load_yaml, mapping, strings
from .python import read_python
from .routes import RouteFinder, find_rewrites, hosting_rewrites, openapi_hosts, read_openapi
from .syntax import Module
from .typescript import read_typescript

_SCRIPTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"}
# Code that never runs in the deployed system. A test that calls a route is not a dependency.
_SIDE_FOLDERS = {
    "test", "tests", "__tests__", "__mocks__", "testing", "e2e", "spec", "specs", "fixtures",
    "mocks", "cypress", "playwright", "scripts", "stories", "testdata",
}  # fmt: skip
_SIDE_FILES = re.compile(
    r"^(test_.*|.*_test|conftest)\.py$|_test\.go$|\.(test|spec|stories|e2e|mock)\.[cm]?[jt]sx?$"
)
_OPENAPI = re.compile(rb"""(^\s*["']?|[{,]\s*")(openapi|swagger)["']?\s*:""", re.M)


@dataclass
class SourceFacts:
    hashes: dict[str, str] = field(default_factory=dict)
    partial: set[str] = field(default_factory=set)
    serves: dict[str, list[Serve]] = field(default_factory=dict)
    calls: dict[str, list[RouteCall]] = field(default_factory=dict)
    rewrites: dict[str, list[Rewrite]] = field(default_factory=dict)
    hosts: dict[str, list[str]] = field(default_factory=dict)


def is_side_code(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(_SIDE_FOLDERS.intersection(pure.parts[:-1]) or _SIDE_FILES.search(pure.name))


def read_source(checkout: Checkout, manifests: Sequence[Manifest]) -> SourceFacts:
    found = SourceFacts()
    modules: list[Module] = []
    go: list[GoFile] = []
    aliases: dict[str, dict[str, list[str]]] = {}
    for path in checkout.paths:
        pure = PurePosixPath(path)
        is_config = re.match(r"^[tj]sconfig(\.\w+)?\.json$", pure.name)
        is_code = pure.suffix in (".py", ".go") or pure.suffix in _SCRIPTS
        is_data = pure.suffix in (".json", ".yaml", ".yml") and not is_config
        if is_side_code(path) or not (is_code or is_config or is_data):
            continue
        data = checkout.read(path)
        if data is None:
            continue
        if is_config:
            if paths := _aliases(path, data):
                aliases.setdefault(posixpath.dirname(path) or ".", {}).update(paths)
        elif is_data:
            _read_data(path, data, found)
        elif is_minified(data):
            checkout.skipped["generated"] += 1
        elif pure.suffix == ".go":
            go.append(read_go(path, data))
            found.hashes[path] = _hash(data)
        else:
            read = read_python if pure.suffix == ".py" else read_typescript
            module = read(path, data)
            modules.append(module)
            found.hashes[path] = _hash(data)
            if module.partial:
                found.partial.add(path)

    packages = {
        m.package.name: m.folder for m in manifests if m.ecosystem == "npm" and m.package
    }
    uses_next = {m.folder for m in manifests if any(d.name == "next" for d in m.depends)}
    project = Project(modules, aliases, packages)
    for path, serves in RouteFinder(project, uses_next).run().items():
        found.serves.setdefault(path, []).extend(serves)
    go_modules = {m.package.name: m.folder for m in manifests if m.ecosystem == "go" and m.package}
    for path, serves in GoRoutes(go, go_modules).run().items():
        found.serves.setdefault(path, []).extend(serves)
    found.partial.update(file.path for file in go if file.partial)
    found.calls = CallFinder(project).run()
    for path, rules in find_rewrites(project).items():
        found.rewrites.setdefault(path, []).extend(rules)
    return found


def _read_data(path: str, data: bytes, found: SourceFacts) -> None:
    name = PurePosixPath(path).name
    if name == "vercel.json":
        found.rewrites[path] = hosting_rewrites(load_json(data))
    elif _OPENAPI.search(data[:4000]):
        documents = [load_json(data)] if name.endswith(".json") else load_yaml(data) or []
        text = data.decode("utf-8", "replace")
        serves = [s for document in documents for s in read_openapi(path, document, text)]
        if serves:
            found.serves[path] = serves
            found.hosts[path] = sorted({h for d in documents for h in openapi_hosts(d)})
    else:
        return
    found.hashes[path] = _hash(data)


def _aliases(path: str, data: bytes) -> dict[str, list[str]]:
    """`paths` in tsconfig.json, as repository paths."""
    options = mapping(mapping(load_json(data)).get("compilerOptions"))
    base = options.get("baseUrl")
    folder = posixpath.join(posixpath.dirname(path), base if isinstance(base, str) else ".")
    return {
        pattern: [posixpath.normpath(posixpath.join(folder, t)) for t in strings(targets)]
        for pattern, targets in mapping(options.get("paths")).items()
    }


def _hash(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()
