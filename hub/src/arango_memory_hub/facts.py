"""What the reader produces: names, locations and hashes, never source text.

The models refuse unknown fields, absolute paths and paths that leave the repository, because in
later phases they arrive over the network.
"""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

FACTS_VERSION: Literal[1] = 1

Ecosystem = Literal["go", "npm", "pypi"]
Group = Literal["runtime", "dev", "optional", "peer"]
ComponentKind = Literal["service", "library", "app", "workspace"]


def _inside(path: str) -> str:
    """A repository path: relative, `/`-separated, with no step upwards. The root is `.`"""
    pure = PurePosixPath(path)
    if (
        not path
        or pure.is_absolute()
        or ".." in pure.parts
        or "\\" in path
        or any(ord(c) < 32 for c in path)
    ):
        raise ValueError("not a path inside the repository")
    if str(pure) != path:
        raise ValueError("path is not in its simplest form")
    return path


RepoPath = Annotated[str, AfterValidator(_inside), Field(max_length=1024)]
Name = Annotated[str, Field(min_length=1, max_length=300)]


class Fact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Package(Fact):
    """A package that a component's manifest defines."""

    ecosystem: Ecosystem
    name: Name
    version: str | None = None
    # Marked as not for publishing, so another repository cannot depend on it by name.
    private: bool = False


class Dependency(Fact):
    """A package that a manifest asks for."""

    ecosystem: Ecosystem
    name: Name
    spec: str | None = None
    version: str | None = None  # from the lockfile
    group: Group = "runtime"
    line: int | None = None
    local: RepoPath | None = None  # the folder it comes from, when that is in this repository
    repository: str | None = None  # the canonical address it comes from, when installed from Git


Method = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
# A route's path: parameters are `{}`, and `{*}` stands for the rest of the path.
RoutePath = Annotated[str, Field(pattern=r"^/[^\s?#]*$", max_length=500)]


class Place(Fact):
    path: RepoPath
    start: int
    end: int


class Serve(Fact):
    """A route that this repository answers, or that an OpenAPI file describes."""

    method: Method | None = None  # None: any method, or not known
    path: RoutePath
    source: Literal["code", "openapi"] = "code"
    framework: str
    registration: Place
    handler: Place | None = None
    models: list[Place] = []


class RouteCall(Fact):
    """A call to an HTTP route. Without a path, it is a call the map does not cover."""

    method: Method | None = None
    path: RoutePath | None = None
    # What is known about the server: `env:BILLING_URL`, `host:billing:8080`, `name:base_url`.
    # Empty: the path alone, which a browser sends to the server the page came from.
    base: list[str] = []
    via: str
    line: int
    missing: str | None = None


class Rewrite(Fact):
    """A gateway or proxy rule. `*` stands for the rest of the path."""

    match: RoutePath
    base: list[str]
    path: RoutePath
    line: int


class Service(Fact):
    """A named service in a Compose file or a cluster manifest."""

    name: Name
    source: Literal["compose", "kubernetes"]
    path: RepoPath
    component: RepoPath | None = None
    # Variables that hold an address, as host or host:port. Other values are not kept.
    addresses: dict[str, str] = {}


class FileFacts(Fact):
    path: RepoPath
    content_hash: str
    status: Literal["read", "partial", "failed"] = "read"
    component: RepoPath | None = None
    depends: list[Dependency] = []
    serves: list[Serve] = []
    calls: list[RouteCall] = []
    rewrites: list[Rewrite] = []
    hosts: list[str] = []  # servers that an OpenAPI file names

    def packed(self) -> tuple[str, str]:
        """These facts as text, and a hash of it. The hub asks only for hashes it does not have.

        It is a hash of the facts and not of the file, because facts also depend on other files:
        a router's prefix, for example, can be set somewhere else.
        """
        text = self.model_dump_json(exclude_defaults=True)
        return text, hashlib.sha256(text.encode()).hexdigest()

    def matters(self) -> bool:
        """Whether the linker has any use for this file."""
        return bool(self.depends or self.serves or self.calls or self.rewrites or self.hosts)


class Component(Fact):
    """A service, library or app. `path` is its folder; `id` outlives a move of that folder."""

    id: Name
    path: RepoPath
    name: Name
    kind: ComponentKind
    found_by: list[str]
    packages: list[Package] = []
    site: str | None = None  # the host of its home page
    stated_id: str | None = None


class StatedRoute(Fact):
    method: Method | None = None  # None: every method
    path: RoutePath


class StatedCall(Fact):
    """A team's own word that a component calls another one. The names are as they were written."""

    source: Name
    target: Name | None  # None: it calls no other service
    routes: list[StatedRoute] = []  # empty: any route


class RepositoryHead(Fact):
    """Everything about a repository except its files."""

    facts_version: Literal[1] = FACTS_VERSION
    commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40,64}$")] | None = None
    components: list[Component] = Field(max_length=5_000)
    services: list[Service] = Field(default=[], max_length=10_000)
    # From `.arango-hub.yml`. They hold for the whole repository.
    rewrites: list[Rewrite] = []
    stated_services: dict[str, str] = {}
    stated_calls: list[StatedCall] = []
    skipped: dict[str, int] = {}

    @model_validator(mode="after")
    def _components_differ(self) -> Self:
        for values in ([c.id for c in self.components], [c.path for c in self.components]):
            if len(set(values)) < len(values):
                raise ValueError("two components have the same id or folder")
        return self


class RepositoryFacts(RepositoryHead):
    repository: Name
    files: list[FileFacts]

    def head(self) -> RepositoryHead:
        fields = {name: getattr(self, name) for name in RepositoryHead.model_fields}
        return RepositoryHead.model_construct(**fields)
