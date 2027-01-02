"""Endpoints that keep the map current: repositories and index runs."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal

from arango.database import StandardDatabase
from arango_memory.config import scope_allows
from arango_memory.security.auth import Principal, require_principal
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from .. import runs
from ..errors import Conflict, NotFound
from ..facts import Fact, FileFacts
from ..repo_address import AddressError, canonical_address

MAX_FILES_PER_BATCH = 1_000
_NAME = re.compile(r"[\w.-]+(/[\w.-]+)*")


def _tenant(
    principal: Annotated[Principal | None, Depends(require_principal)],
    tenant_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> str:
    """Without sign-in, as in the core, the caller names the tenant."""
    if principal is None:
        return tenant_id or "default"
    if tenant_id not in (None, principal.tenant_id):
        raise HTTPException(403, "not your tenant")
    return str(principal.tenant_id)


def _writer(
    tenant: Annotated[str, Depends(_tenant)],
    principal: Annotated[Principal | None, Depends(require_principal)],
) -> str:
    if principal is not None and not scope_allows(principal.scope, "write"):
        raise HTTPException(403, "this needs write access")
    return tenant


def _database(request: Request) -> Iterator[StandardDatabase]:
    with request.app.state.pool.lease() as db:
        try:
            yield db
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc


Database = Annotated[StandardDatabase, Depends(_database)]
Reader = Annotated[str, Depends(_tenant)]
Writer = Annotated[str, Depends(_writer)]
router = APIRouter(prefix="/hub/v1", tags=["map"])


class NewRepository(Fact):
    # A Git address in any form, or a plain name for a checkout without a remote.
    address: str = Field(min_length=1, max_length=500)
    # Restricted repositories come with CG-1o. Until then none is accepted and shown to everyone.
    access: Literal["tenant"] = "tenant"


class Batch(Fact):
    files: list[FileFacts] = Field(max_length=MAX_FILES_PER_BATCH)


@router.post("/repos")
def register(body: NewRepository, tenant: Writer, db: Database) -> dict[str, Any]:
    address = body.address
    try:
        # The hub's own SSH settings say nothing about the caller's.
        address = canonical_address(address, resolve=lambda host: host)
    except AddressError as exc:
        if not _NAME.fullmatch(address) or ".." in address.split("/"):
            raise HTTPException(422, "not the address or name of a repository") from exc
    return runs.register(db, tenant, address)


@router.get("/repos")
def repositories(tenant: Reader, db: Database) -> dict[str, Any]:
    return {"repositories": runs.repositories(db, tenant)}


@router.delete("/repos/{repo}", status_code=204)
def remove(repo: str, tenant: Writer, db: Database) -> None:
    runs.remove(db, tenant, repo)


@router.post("/repos/{repo}/runs")
def start(repo: str, tenant: Writer, db: Database, request: Request) -> dict[str, str]:
    return {"run": runs.start(db, tenant, repo, request.app.state.hub.history_days)}


@router.post("/runs/{run}/manifest")
def manifest(run: str, body: runs.Manifest, tenant: Writer, db: Database) -> dict[str, Any]:
    return {"wanted": runs.declare(db, tenant, run, body)}


@router.post("/runs/{run}/files", status_code=204)
def files(run: str, body: Batch, tenant: Writer, db: Database) -> None:
    runs.receive(db, tenant, run, body.files)


@router.post("/runs/{run}/finish")
def finish(run: str, tenant: Writer, db: Database, request: Request) -> runs.Published:
    return runs.finish(db, tenant, run, request.app.state.hub.history_days)


@router.get("/runs/{run}")
def run_state(run: str, tenant: Reader, db: Database) -> dict[str, Any]:
    return runs.get_run(db, tenant, run)
