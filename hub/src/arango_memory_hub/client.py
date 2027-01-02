"""Sends one checkout's facts to a hub. It sends facts only, never source code."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .errors import HubError
from .facts import FileFacts, RepositoryFacts
from .read.files import ReadError, git

# Below the limits of the server.
_BATCH_FILES = 500
_BATCH_CHARS = 4_000_000
_ATTEMPTS = 4
_TRY_AGAIN = {502, 503, 504}
_LOCAL = {"localhost", "127.0.0.1", "::1"}


def connect(environment: Mapping[str, str]) -> httpx.Client:
    """Takes the settings from the environment only. A `.env` file may belong to the checkout,
    and could name another server to send the token to."""
    url, token = environment.get("HUB_URL", ""), environment.get("HUB_TOKEN", "")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https") or parts.username or parts.query:
        raise HubError("set HUB_URL to the hub's address, such as https://hub.example.com")
    if token and parts.scheme == "http" and host not in _LOCAL:
        raise HubError("HUB_TOKEN is only sent over https, or to this machine")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        return httpx.Client(base_url=url, headers=headers, timeout=120)
    except (ValueError, httpx.InvalidURL) as exc:  # the message could hold the token
        raise HubError("HUB_URL or HUB_TOKEN has characters that cannot be sent") from exc


def _call(http: httpx.Client, method: str, path: str, body: Any = None) -> httpx.Response:
    """Every request of a run may be sent twice, so a lost answer is no problem."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            answer = http.request(method, f"/hub/v1{path}", json=body)
        except httpx.TransportError as exc:
            if attempt == _ATTEMPTS:
                reason = str(exc) or type(exc).__name__
                raise HubError(f"cannot reach the hub: {reason}") from exc
        else:
            if answer.status_code not in _TRY_AGAIN or attempt == _ATTEMPTS:
                return answer
        time.sleep(2**attempt / 4)
    raise AssertionError


def _ok(answer: httpx.Response) -> Any:
    if answer.is_success:
        try:
            return answer.json() if answer.content else None
        except ValueError as exc:
            raise HubError("this address does not answer like a hub") from exc
    try:
        detail = answer.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = answer.reason_phrase
    if isinstance(detail, list):  # a wrong field; the rest of it would repeat what was sent
        detail = "; ".join(f"{e.get('loc')}: {e.get('msg')}" for e in detail[:3])
    raise HubError(f"the hub answered {answer.status_code}: {ascii(detail)[1:-1]}")


def has_changes(root: Path) -> bool:
    """Untracked files do not count, because they are never read."""
    return bool(git(root, "status", "--porcelain", "--untracked-files=no"))


def off_default_branch(root: Path) -> str | None:
    """Why this commit is not one that others see on the default branch, or None."""
    try:
        default = git(root, "rev-parse", "--verify", "refs/remotes/origin/HEAD").strip()
        head = git(root, "rev-parse", "--verify", "HEAD").strip()
        on_it = git(root, "rev-list", "--max-count=1", head, f"^{default}") == ""
    except ReadError:
        return "it is not known which branch is the default (try `git remote set-head origin -a`)"
    return None if on_it else "this commit is not on the remote's default branch"


def payload(facts: RepositoryFacts) -> tuple[dict[str, Any], dict[str, str]]:
    """The file list as it is sent, and the facts of each file as text."""
    packed = {file.path: file.packed() for file in facts.files}
    head = facts.head().model_dump(mode="json", exclude_defaults=True)
    manifest = {"head": head, "files": {path: digest for path, (_, digest) in packed.items()}}
    return manifest, {path: text for path, (text, _) in packed.items()}


def _batches(files: Sequence[FileFacts], texts: Mapping[str, str]) -> Iterator[list[FileFacts]]:
    batch: list[FileFacts] = []
    size = 0
    for file in files:
        length = len(texts[file.path])
        if batch and (len(batch) == _BATCH_FILES or size + length > _BATCH_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(file)
        size += length
    if batch:
        yield batch


def index(http: httpx.Client, facts: RepositoryFacts) -> dict[str, Any] | None:
    """Sends what the hub does not have and publishes it. None: a later run took over."""
    manifest, texts = payload(facts)
    repo = _ok(_call(http, "POST", "/repos", {"address": facts.repository}))["id"]
    run = _ok(_call(http, "POST", f"/repos/{repo}/runs"))["run"]

    def step(name: str, body: Any = None) -> Any:
        answer = _call(http, "POST", f"/runs/{run}/{name}", body)
        if answer.status_code == 409:
            state = _ok(_call(http, "GET", f"/runs/{run}"))["state"]
            if state == "replaced":
                raise _Replaced
        return _ok(answer)

    try:
        wanted = set(step("manifest", manifest)["wanted"])
        for batch in _batches([f for f in facts.files if f.path in wanted], texts):
            files = [f.model_dump(mode="json", exclude_defaults=True) for f in batch]
            step("files", {"files": files})
        return dict(step("finish"))
    except _Replaced:
        return None


class _Replaced(Exception):
    pass


def repositories(http: httpx.Client) -> list[dict[str, Any]]:
    return list(_ok(_call(http, "GET", "/repos"))["repositories"])
