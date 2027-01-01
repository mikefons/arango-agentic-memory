"""`.arango-hub.yml`: what a repository says about itself (docs/CODE_GRAPH.md section 17).

The file is repository content. It can narrow or describe what is read, never widen it.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .facts import Name, RepoPath
from .read.parse import load_yaml, mapping

FILE_NAME = ".arango-hub.yml"


class HubFileError(ValueError):
    """The file is there but cannot be used."""


class _Part(BaseModel):
    # Later phases add keys, and an older reader must still accept the file.
    model_config = ConfigDict(frozen=True, extra="ignore")


class StatedComponent(_Part):
    path: RepoPath
    id: Name | None = None
    name: Name | None = None


class HubFile(_Part):
    exclude: list[str] = Field(default=[], max_length=500)
    components: list[StatedComponent] = Field(default=[], max_length=2000)


def parse_hub_file(data: bytes) -> HubFile:
    documents = load_yaml(data)
    if documents is None or len(documents) > 1:
        raise HubFileError(f"{FILE_NAME} is not one valid YAML document")
    try:
        return HubFile.model_validate(mapping(documents[0]) if documents else {})
    except ValidationError as exc:
        where = ".".join(str(part) for part in exc.errors()[0]["loc"])
        raise HubFileError(f"{FILE_NAME}: {where}: {exc.errors()[0]['msg']}") from exc
