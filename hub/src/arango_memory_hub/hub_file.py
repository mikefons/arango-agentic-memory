"""`.arango-hub.yml`: what a repository says about itself (docs/CODE_GRAPH.md section 17).

The file is repository content. It can narrow or describe what is read, never widen it.
"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from .errors import ScanError
from .facts import Name, Package, RepoPath, Rewrite, StatedCall, StatedRoute
from .read.manifests import pypi_name
from .read.parse import load_yaml, mapping
from .read.paths import normal

FILE_NAME = ".arango-hub.yml"


class HubFileError(ScanError):
    """The file is there but cannot be used."""


class _Part(BaseModel):
    # Later phases add keys, and an older reader must still accept the file.
    model_config = ConfigDict(frozen=True, extra="ignore")


StatedPackage = Annotated[str, Field(pattern=r"^(go|npm|pypi):\S+$", max_length=320)]


class StatedComponent(_Part):
    path: RepoPath
    id: Name | None = None
    name: Name | None = None
    publishes: list[StatedPackage] = Field(default=[], max_length=200)


class StatedRewrite(_Part):
    """`/api/billing/*` goes to `acme/billing:/*`."""

    match: str = Field(alias="from", pattern=r"^/[^\s?#]*$", max_length=500)
    to: str = Field(pattern=r"^[^\s:]+:/[^\s?#]*$", max_length=800)


def _is_route(text: str) -> str:
    _route(text)
    return text


def _route(text: str) -> StatedRoute:
    method, space, path = text.rpartition(" ")
    known = normal(path, served=True) if path.startswith("/") else None
    if known is None or (space and not method):
        raise ValueError("write a route as `POST /invoices/{id}`, or as the path alone")
    return StatedRoute.model_validate({"method": method or None, "path": known})


class StatedCalls(BaseModel):
    """The services that one component of this repository calls."""

    # Unlike elsewhere, an unknown key is refused: a misspelled `from` would speak for the root
    # folder, and a misspelled `routes` would mean every route.
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: Name = Field(default=".", alias="from")
    to: Name | Annotated[list[Name], Field(max_length=200)]
    routes: list[Annotated[str, AfterValidator(_is_route)]] | None = Field(
        default=None, min_length=1, max_length=500
    )

    @model_validator(mode="after")
    def _routes_of_one_service(self) -> Self:
        if self.routes and len(self.targets()) != 1:
            raise ValueError("`routes` needs exactly one service in `to`")
        return self

    def targets(self) -> list[str]:
        return [self.to] if isinstance(self.to, str) else self.to


class HubFile(_Part):
    exclude: list[str] = Field(default=[], max_length=500)
    components: list[StatedComponent] = Field(default=[], max_length=2000)
    services: dict[Name, Name] = Field(default={}, max_length=2000)
    publishes: list[StatedPackage] = Field(default=[], max_length=200)  # by the root folder
    rewrites: list[StatedRewrite] = Field(default=[], max_length=2000)
    calls: list[StatedCalls] = Field(default=[], max_length=2000)

    def packages(self) -> dict[str, list[Package]]:
        """Folder → packages that no manifest shows."""
        stated = {c.path: list(c.publishes) for c in self.components if c.publishes}
        if self.publishes:
            stated["."] = stated.get(".", []) + self.publishes
        found: dict[str, list[Package]] = {}
        for folder, names in stated.items():
            for ecosystem, _, name in (n.partition(":") for n in names):
                name = pypi_name(name) if ecosystem == "pypi" else name
                package = Package.model_validate({"ecosystem": ecosystem, "name": name})
                found.setdefault(folder, []).append(package)
        return found

    def rules(self) -> list[Rewrite]:
        return [
            Rewrite(match=r.match, base=[f"component:{target}"], path=path, line=1)
            for r in self.rewrites
            for target, _, path in [r.to.partition(":")]
        ]

    def stated_calls(self) -> list[StatedCall]:
        return [
            StatedCall(
                source=entry.source, target=target, routes=[_route(r) for r in entry.routes or []]
            )
            for entry in self.calls
            for target in (entry.targets() or (None,))
        ]


def parse_hub_file(data: bytes) -> HubFile:
    documents = load_yaml(data)
    if documents is None or len(documents) > 1:
        raise HubFileError(f"{FILE_NAME} is not one valid YAML document")
    try:
        return HubFile.model_validate(mapping(documents[0]) if documents else {})
    except ValidationError as exc:
        where = ".".join(str(part) for part in exc.errors()[0]["loc"])
        raise HubFileError(f"{FILE_NAME}: {where}: {exc.errors()[0]['msg']}") from exc
