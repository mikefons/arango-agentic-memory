"""Named services in Compose files and cluster manifests, and the addresses they are given."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from ..facts import Service
from .parse import load_yaml, mapping

_COMPOSE = re.compile(r"^(docker-)?compose([.-][\w.-]+)?\.ya?ml$")
_WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Service", "Job", "CronJob", "Pod"}
_DEFAULT = re.compile(r"\$\{\w+:?-([^}]*)\}")
# A URL with a host, or `host:port`. A bare word is as likely to be a mode or a name.
_ADDRESS = re.compile(
    r"^(?:(?:https?|grpc|wss?)://(?:[^/@\s]*@)?(?P<url>[A-Za-z0-9][\w.-]*(?::\d+)?)(?:[/?#].*)?"
    r"|(?P<pair>[A-Za-z][\w.-]*:\d{2,5}))$"
)


def address(value: Any) -> str | None:
    """The host, with its port, in a configuration value. None if the value is anything else."""
    if not isinstance(value, str):
        return None
    match = _ADDRESS.match(_DEFAULT.sub(r"\1", value.strip()))
    return (match["url"] or match["pair"]).lower() if match else None


def is_compose(path: str) -> bool:
    return bool(_COMPOSE.match(PurePosixPath(path).name.lower()))


def _environment(value: Any) -> dict[str, str]:
    pairs: Iterator[tuple[Any, Any]]
    if isinstance(value, list):
        pairs = (tuple(v.partition("=")[::2]) for v in value if isinstance(v, str))  # type: ignore[misc]
    else:
        pairs = iter(mapping(value).items())
    return {k: host for k, v in pairs if k and (host := address(v))}


def read_compose(path: str, data: bytes, folders: set[str]) -> list[Service]:
    """`folders` holds every folder with a file in it, to tell which part is built."""
    here = posixpath.dirname(path) or "."
    found = []
    for document in load_yaml(data) or []:
        for name, body in mapping(mapping(document).get("services")).items():
            service = mapping(body)
            build = service.get("build")
            context = build if isinstance(build, str) else mapping(build).get("context")
            folder = None
            if isinstance(build, dict) and context is None:
                context = "."
            if isinstance(context, str) and "://" not in context and "$" not in context:
                folder = posixpath.normpath(posixpath.join(here, context))
                # Building `services/a/Dockerfile` from the root is about `services/a`.
                recipe = mapping(build).get("dockerfile")
                if isinstance(recipe, str) and posixpath.dirname(recipe):
                    folder = posixpath.normpath(posixpath.join(folder, posixpath.dirname(recipe)))
            found.append(
                Service(
                    name=name[:300], source="compose", path=path,
                    component=folder if folder in folders else None,
                    addresses=_environment(service.get("environment")),
                )
            )  # fmt: skip
    return found


def read_cluster(path: str, data: bytes) -> list[Service]:
    if b"apiVersion" not in data or b"kind" not in data:
        return []
    merged: dict[str, dict[str, str]] = {}
    for document in load_yaml(data) or []:
        body = mapping(document)
        name = mapping(body.get("metadata")).get("name")
        if body.get("kind") not in _WORKLOADS or not isinstance(name, str) or not name:
            continue
        addresses = merged.setdefault(name[:300], {})
        spec = mapping(body.get("spec"))
        pod = mapping(mapping(spec.get("template")).get("spec")) or spec
        containers = pod.get("containers")
        for container in containers if isinstance(containers, list) else []:
            entries = mapping(container).get("env")
            for entry in map(mapping, entries if isinstance(entries, list) else []):
                variable, host = entry.get("name"), address(entry.get("value"))
                if isinstance(variable, str) and host:
                    addresses[variable] = host
    return [
        Service(name=name, source="kubernetes", path=path, addresses=addresses)
        for name, addresses in merged.items()
    ]
