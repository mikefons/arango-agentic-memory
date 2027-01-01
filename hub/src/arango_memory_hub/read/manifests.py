"""Package manifests and lockfiles: what a folder publishes, and what it asks for."""

from __future__ import annotations

import ast
import configparser
import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from ..facts import Dependency, Ecosystem, Group, Package
from ..repo_address import AddressError, canonical_address
from .parse import load_json, load_toml, load_yaml, mapping, strings


@dataclass
class Manifest:
    """One manifest file. `folder` is the component it describes."""

    path: str
    folder: str
    ecosystem: Ecosystem
    package: Package | None = None
    depends: list[Dependency] = field(default_factory=list)
    workspace: bool = False
    site: str | None = None


# --- shared helpers ---------------------------------------------------------------------------


def pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


_SHARED_SITES = re.compile(
    r"(^|\.)(github|gitlab|bitbucket|npmjs|pypi|readthedocs|docs\.rs|localhost)\b"
)


def _site(address: Any) -> str | None:
    """The host of a home page, unless it is a place where everyone's projects are."""
    found = re.match(r"https?://(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?=[/:?#]|$)",
                     address.lower()) if isinstance(address, str) else None  # fmt: skip
    return None if found is None or _SHARED_SITES.search(found[1]) else found[1][:200]


def _local(folder: str, target: str) -> str | None:
    """A relative path seen from `folder`, as a repository path. None if it leads outside."""
    if target.startswith(("/", "~")) or "\\" in target or "$" in target:
        return None
    path = posixpath.normpath(posixpath.join(folder, target))
    return None if path == ".." or path.startswith("../") else path


_GIT_REVISION = re.compile(r"(?<=[^/:@])@[^/@]+$")


def _repository(url: str) -> str | None:
    try:
        return canonical_address(_GIT_REVISION.sub("", url.partition("#")[0]))
    except AddressError:
        return None


class _Lines:
    """Finds the line that names a package, for evidence."""

    def __init__(self, text: str) -> None:
        self._lines = text.splitlines()

    def of(self, name: str) -> int | None:
        # Python treats `a-b`, `a_b` and `a.b` as one name.
        spelled = re.escape(name).replace(r"\-", "[-_.]+")
        word = re.compile(rf"(?<![\w@/.-]){spelled}(?![\w/-])", re.I)
        return next((n for n, line in enumerate(self._lines, 1) if word.search(line)), None)


# --- Python -----------------------------------------------------------------------------------

_PEP508 = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9](?:[\w.-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*"
    r"(?:@\s*(?P<url>\S+)|\(?(?P<spec>[^;@()]*)\)?)\s*(?:;.*)?$"
)


def _python_requirement(
    text: str, folder: str, group: Group, line: int | None = None
) -> Dependency | None:
    match = _PEP508.match(text)
    if not match:
        return None
    url = match["url"] or ""
    return Dependency(
        ecosystem="pypi",
        name=pypi_name(match["name"]),
        spec=(match["spec"] or "").strip()[:200] or None,
        group=group,
        line=line,
        local=_local(folder, url.removeprefix("file:")) if url.startswith(("./", "../")) else None,
        repository=_repository(url) if "git+" in url else None,
    )


def _pyproject(path: str, data: bytes) -> Manifest | None:
    document = load_toml(data)
    if document is None:
        return None
    folder = posixpath.dirname(path) or "."
    project, tool = mapping(document.get("project")), mapping(document.get("tool"))
    poetry, uv = mapping(tool.get("poetry")), mapping(tool.get("uv"))
    if not (project or poetry or uv.get("workspace")):
        return None  # only settings for linters and the like
    lines = _Lines(data.decode("utf-8-sig"))
    found: list[Dependency | None] = []

    def add(requirements: Any, group: Group) -> None:
        for text in strings(requirements):
            found.append(_python_requirement(text, folder, group))

    add(project.get("dependencies"), "runtime")
    for requirements in mapping(project.get("optional-dependencies")).values():
        add(requirements, "optional")
    for requirements in mapping(document.get("dependency-groups")).values():
        add(requirements, "dev")
    add(uv.get("dev-dependencies"), "dev")

    def add_poetry(table: Any, group: Group) -> None:
        for name, wanted in mapping(table).items():
            if name.lower() == "python":
                continue
            options = mapping(wanted[0] if isinstance(wanted, list) and wanted else wanted)
            spec = wanted if isinstance(wanted, str) else options.get("version")
            origin, git = options.get("path"), options.get("git")
            found.append(
                Dependency(
                    ecosystem="pypi",
                    name=pypi_name(name),
                    spec=spec[:200] if isinstance(spec, str) else None,
                    group="optional" if options.get("optional") is True else group,
                    local=_local(folder, origin) if isinstance(origin, str) else None,
                    repository=_repository(git) if isinstance(git, str) else None,
                )
            )

    add_poetry(poetry.get("dependencies"), "runtime")
    add_poetry(poetry.get("dev-dependencies"), "dev")
    for name, options in mapping(poetry.get("group")).items():
        group: Group = "runtime" if name == "main" else "dev"
        add_poetry(mapping(options).get("dependencies"), group)

    sources = {pypi_name(name): mapping(v) for name, v in mapping(uv.get("sources")).items()}
    depends = []
    for dependency in filter(None, found):
        source = sources.get(dependency.name, {})
        changes: dict[str, Any] = {"line": lines.of(dependency.name)}
        if isinstance(source.get("path"), str):
            changes["local"] = _local(folder, source["path"])
        if isinstance(source.get("git"), str):
            changes["repository"] = _repository(source["git"])
        depends.append(dependency.model_copy(update=changes))

    title = project.get("name") or poetry.get("name")
    pages = {k.lower(): v for k, v in mapping(project.get("urls")).items()}
    site = _site(pages.get("homepage") or poetry.get("homepage"))
    version = project.get("version") or poetry.get("version")
    package = None
    if isinstance(title, str) and title.strip():
        private = poetry.get("package-mode") is False or any(
            c.startswith("Private ::") for c in strings(project.get("classifiers"))
        )
        package = Package(
            ecosystem="pypi", name=pypi_name(title),
            version=version if isinstance(version, str) else None, private=private,
        )  # fmt: skip
    return Manifest(path, folder, "pypi", package, depends, bool(uv.get("workspace")), site)


_EGG = re.compile(r"[#&]egg=([\w.-]+)")


def _requirements(path: str, data: bytes) -> Manifest | None:
    folder = posixpath.dirname(path) or "."
    if posixpath.basename(folder) == "requirements":
        folder = posixpath.dirname(folder) or "."
    here = posixpath.dirname(path) or "."
    stem = PurePosixPath(path).stem.lower()
    group: Group = "dev" if re.search(r"dev|test|lint|doc|ci", stem) else "runtime"
    depends = []
    text = data.decode("utf-8-sig", "replace").replace("\\\n", " \n")
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.split(r"(?:^|\s)#", raw)[0].strip()
        line = re.sub(r"^(-e|--editable)[\s=]+", "", line)
        line = re.split(r"\s--\w", line)[0].strip()
        if not line or line.startswith("-"):
            continue
        if line.startswith(("./", "../")) or line in (".", ".."):
            target = _local(here, re.sub(r"\[[^\]]*\]$", "", line))
            if target is not None and target != folder:
                name = posixpath.basename(target) or "root"
                depends.append(
                    Dependency(ecosystem="pypi", name=pypi_name(name), group=group,
                               line=number, local=target)
                )  # fmt: skip
            continue
        if line.startswith("git+"):
            repository, egg = _repository(line), _EGG.search(line)
            if repository:
                name = egg[1] if egg else repository.rsplit("/", 1)[-1]
                depends.append(
                    Dependency(ecosystem="pypi", name=pypi_name(name), group=group,
                               line=number, repository=repository)
                )  # fmt: skip
            continue
        if dependency := _python_requirement(line, here, group, number):
            depends.append(dependency)
    return Manifest(path, folder, "pypi", None, depends)


def _setup_cfg(path: str, data: bytes) -> Manifest | None:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(data.decode("utf-8-sig", "replace"))
    except configparser.Error:
        return None
    name = parser.get("metadata", "name", fallback="").strip()
    wanted = parser.get("options", "install_requires", fallback="").splitlines()
    return _setuptools(path, data, name, wanted)


def _constant(data: bytes | None, name: str) -> str:
    """The text that a Python file gives to `name` at its top level."""
    try:
        tree = ast.parse(data or b"")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ""
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    return ""


def _setup_name(path: str, data: bytes, read: Callable[[str], bytes | None]) -> str:
    """The name in `setup(name=NAME)` and `setup(name=package.NAME)`. Nothing is run."""
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or getattr(
            node.func, "id", getattr(node.func, "attr", None)
        ) != "setup":  # fmt: skip
            continue
        given = next((k.value for k in node.keywords if k.arg == "name"), None)
        if isinstance(given, ast.Name):
            return _constant(data, given.id)
        if isinstance(given, ast.Attribute) and isinstance(given.value, ast.Name):
            start = posixpath.join(posixpath.dirname(path), given.value.id)
            for file in (f"{start}/__init__.py", f"{start}.py"):
                if found := _constant(read(file), given.attr):
                    return found
    return ""


def with_setup_name(
    path: str, data: bytes, manifest: Manifest | None, read: Callable[[str], bytes | None]
) -> Manifest | None:
    name = _setup_name(path, data, read)
    if not name:
        return manifest
    manifest = manifest or Manifest(path, posixpath.dirname(path) or ".", "pypi")
    manifest.package = Package(ecosystem="pypi", name=pypi_name(name))
    return manifest


def _setup_py(path: str, data: bytes) -> Manifest | None:
    """Reads literal arguments of `setup(...)`. The file is parsed, never run."""
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(
            node.func, "id", getattr(node.func, "attr", None)
        ) == "setup":  # fmt: skip
            given: dict[str, Any] = {}
            for keyword in node.keywords:
                try:
                    given[keyword.arg or ""] = ast.literal_eval(keyword.value)
                except (ValueError, TypeError, RecursionError, MemoryError):
                    continue
            name = given.get("name")
            return _setuptools(
                path, data, name if isinstance(name, str) else "",
                strings(given.get("install_requires")),
            )  # fmt: skip
    return None


def _setuptools(path: str, data: bytes, name: str, wanted: list[str]) -> Manifest | None:
    folder = posixpath.dirname(path) or "."
    lines = _Lines(data.decode("utf-8-sig", "replace"))
    depends = [
        d.model_copy(update={"line": lines.of(d.name)})
        for d in (_python_requirement(text, folder, "runtime") for text in wanted)
        if d
    ]
    if not name and not depends:
        return None
    package = Package(ecosystem="pypi", name=pypi_name(name)) if name else None
    return Manifest(path, folder, "pypi", package, depends)


# --- JavaScript and TypeScript ----------------------------------------------------------------

_NPM_GROUPS: dict[str, Group] = {
    "dependencies": "runtime",
    "devDependencies": "dev",
    "peerDependencies": "peer",
    "optionalDependencies": "optional",
}
_GITHUB_SHORT = re.compile(r"^(?:github:)?([\w.-]+/[\w.-]+)(?:#.*)?$")


def _npm_dependency(
    name: str, spec: str, folder: str, group: Group, line: int | None
) -> Dependency:
    local = repository = None
    scheme, _, rest = spec.partition(":")
    if scheme in ("file", "link", "portal") or (scheme == "workspace" and rest[:1] == "."):
        local = _local(folder, rest)
    elif scheme == "npm" and (alias := re.match(r"(@?[^@]+)(?:@(.*))?$", rest)):
        name, spec = alias[1], alias[2] or "*"
    elif "://" in spec or spec.startswith("git@"):
        repository = _repository(spec)
        spec = "git" if repository else "url"  # an address may hold a token
    elif short := _GITHUB_SHORT.match(spec):
        repository = f"github.com/{short[1].lower()}".removesuffix(".git")
    return Dependency(
        ecosystem="npm", name=name[:300], spec=spec[:200], group=group,
        line=line, local=local, repository=repository,
    )  # fmt: skip


def _package_json(path: str, data: bytes) -> Manifest | None:
    document = mapping(load_json(data))
    if not document:
        return None
    folder = posixpath.dirname(path) or "."
    lines = _Lines(data.decode("utf-8-sig", "replace"))
    depends: dict[str, Dependency] = {}
    for key, group in _NPM_GROUPS.items():
        for name, spec in mapping(document.get(key)).items():
            if name and isinstance(spec, str):
                # A peer that is also a development dependency keeps the first, stronger group.
                depends.setdefault(
                    name, _npm_dependency(name, spec, folder, group, lines.of(name))
                )
    title, version = document.get("name"), document.get("version")
    workspace = bool(document.get("workspaces"))
    if not (title or depends or workspace):
        return None  # only says `"type": "module"` or similar
    package = None
    if isinstance(title, str) and title:
        package = Package(
            ecosystem="npm", name=title[:300],
            version=version if isinstance(version, str) else None,
            private=document.get("private") is True,
        )  # fmt: skip
    site = _site(document.get("homepage"))
    return Manifest(path, folder, "npm", package, list(depends.values()), workspace, site)


# --- Go ---------------------------------------------------------------------------------------

_GO_REPLACE = re.compile(r"^(\S+)(?:\s+v\S+)?\s+=>\s+(\S+)")


def _go_mod(path: str, data: bytes) -> Manifest | None:
    folder = posixpath.dirname(path) or "."
    module, block = "", ""
    wanted: list[tuple[str, str, int]] = []
    replaced: dict[str, str] = {}
    for number, raw in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        code, _, comment = raw.partition("//")
        words = code.split()
        if not words:
            continue
        if words == [")"]:
            block = ""
            continue
        if not block and words[-1] == "(":
            block = words[0]
            continue
        verb, rest = (block, words) if block else (words[0], words[1:])
        if verb == "module" and rest:
            module = rest[0].strip('"')
        elif verb == "require" and len(rest) >= 2 and "indirect" not in comment:
            wanted.append((rest[0], rest[1], number))
        elif verb == "replace" and (match := _GO_REPLACE.match(" ".join(rest))):
            replaced[match[1]] = match[2]
    if not module:
        return None
    return Manifest(
        path, folder, "go", Package(ecosystem="go", name=module[:300]),
        [
            Dependency(
                ecosystem="go", name=name[:300], spec=version, version=version, line=number,
                local=_local(folder, to)
                if (to := replaced.get(name, "")).startswith(".")
                else None,
            )
            for name, version, number in wanted
        ],
    )  # fmt: skip


# --- choosing a reader ------------------------------------------------------------------------

_BY_NAME: dict[str, Callable[[str, bytes], Manifest | None]] = {
    "pyproject.toml": _pyproject,
    "setup.cfg": _setup_cfg,
    "setup.py": _setup_py,
    "package.json": _package_json,
    "go.mod": _go_mod,
}
_REQUIREMENTS = re.compile(r"(^|/)(requirements[\w.-]*\.(?:txt|in)|[\w.-]*-requirements\.txt)$")
_IN_REQUIREMENTS_FOLDER = re.compile(r"(^|/)requirements/[\w.-]+\.txt$")


def manifest_reader(path: str) -> Callable[[str, bytes], Manifest | None] | None:
    if reader := _BY_NAME.get(PurePosixPath(path).name):
        return reader
    if _REQUIREMENTS.search(path) or _IN_REQUIREMENTS_FOLDER.search(path):
        return _requirements
    return None


# --- lockfiles --------------------------------------------------------------------------------


@dataclass
class Lock:
    """Versions from one lockfile. It covers its own folder and the ones below."""

    folder: str
    ecosystem: Ecosystem
    version: Callable[[Dependency, str], str | None]


def _python_lock(path: str, data: bytes) -> Lock | None:
    document = load_toml(data)
    if document is None:
        return None
    versions: dict[str, set[str]] = defaultdict(set)
    packages = document.get("package")
    for package in map(mapping, packages if isinstance(packages, list) else []):
        name, version = package.get("name"), package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions[pypi_name(name)].add(version)

    def find(dependency: Dependency, _: str) -> str | None:
        # Two versions of one package depend on the platform, which is not known here.
        known = versions.get(dependency.name, set())
        return next(iter(known)) if len(known) == 1 else None

    return Lock(posixpath.dirname(path) or ".", "pypi", find)


def _parents(folder: str) -> Iterator[str]:
    while folder not in ("", "."):
        yield folder
        folder = posixpath.dirname(folder)
    yield "."


def _npm_lock(path: str, data: bytes) -> Lock | None:
    document = mapping(load_json(data))
    here = posixpath.dirname(path) or "."
    packages = mapping(document.get("packages"))
    oldest = mapping(document.get("dependencies"))
    if not packages and not oldest:
        return None

    def find(dependency: Dependency, folder: str) -> str | None:
        for parent in _parents(posixpath.relpath(folder, here)):
            prefix = "" if parent == "." else parent + "/"
            entry = mapping(packages.get(f"{prefix}node_modules/{dependency.name}"))
            if entry:
                version = entry.get("version")
                return version if isinstance(version, str) else None
        version = mapping(oldest.get(dependency.name)).get("version")
        return version if isinstance(version, str) else None

    return Lock(here, "npm", find)


def _pnpm_lock(path: str, data: bytes) -> Lock | None:
    documents = load_yaml(data)
    document = mapping(documents[-1]) if documents else {}
    if not document:
        return None
    here = posixpath.dirname(path) or "."
    importers = mapping(document.get("importers")) or {".": document}

    def find(dependency: Dependency, folder: str) -> str | None:
        importer = mapping(importers.get(posixpath.relpath(folder, here)))
        for group in _NPM_GROUPS:
            entry = mapping(importer.get(group)).get(dependency.name)
            version = mapping(entry).get("version", entry)
            if isinstance(version, str) and version[:1].isdigit():
                return re.split(r"[(_]", version)[0]
        return None

    return Lock(here, "npm", find)


_YARN_ENTRY = re.compile(r'"?(@?[^@"\s,]+)@(?:npm:)?([^",]+)"?')


def _yarn_lock(path: str, data: bytes) -> Lock | None:
    versions: dict[tuple[str, str], str] = {}
    heading: list[tuple[str, str]] = []
    for line in data.decode("utf-8", "replace").splitlines():
        if line and not line[0].isspace() and line.endswith(":") and line[0] != "#":
            heading = _YARN_ENTRY.findall(line[:-1])
        elif match := re.match(r'^  version:? "?([^"\s]+)"?$', line):
            for name, spec in heading:
                versions[name, spec.strip()] = match[1]

    def find(dependency: Dependency, _: str) -> str | None:
        return versions.get((dependency.name, dependency.spec or ""))

    return Lock(posixpath.dirname(path) or ".", "npm", find)


LOCK_READERS: dict[str, Callable[[str, bytes], Lock | None]] = {
    "uv.lock": _python_lock,
    "poetry.lock": _python_lock,
    "package-lock.json": _npm_lock,
    "pnpm-lock.yaml": _pnpm_lock,
    "yarn.lock": _yarn_lock,
}


def with_locked_versions(manifest: Manifest, locks: list[Lock]) -> list[Dependency]:
    """The manifest's dependencies, with versions from the nearest lockfile above it."""
    above = list(_parents(manifest.folder))
    nearest = min(
        (x for x in locks if x.ecosystem == manifest.ecosystem and x.folder in above),
        key=lambda x: above.index(x.folder),
        default=None,
    )
    if nearest is None:
        return manifest.depends
    return [
        d
        if d.local or d.version
        else d.model_copy(update={"version": nearest.version(d, manifest.folder)})
        for d in manifest.depends
    ]
