"""The hub's HTTP process. Its own endpoints live under `/hub/v1`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arango_memory.client import ArangoMemoryClient, DatabasePool
from arango_memory.config import Settings as CoreSettings
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..config import HubSettings
from ..schema import ensure_hub_schema
from .limit import BodyLimit
from .map import router

_PROBE_HANDLES = 2
_HANDLES = 8


def health() -> dict[str, str]:
    """Liveness: the process answers."""
    return {"status": "ok"}


def ready(request: Request) -> JSONResponse:
    """Readiness: the database answers."""
    probes: DatabasePool = request.app.state.probes
    try:
        with probes.lease() as db:
            db.version()
    except Exception:  # noqa: BLE001 — any failure means not ready; the transport logs it
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ready"})


def create_app(hub: HubSettings | None = None, core: CoreSettings | None = None) -> FastAPI:
    hub = hub or HubSettings()
    connection = hub.connection(core)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = ArangoMemoryClient(connection)
        # Not `connect()`: that needs `_system`, which the hub's own login may not read.
        ensure_hub_schema(client.database(connection.arango_db))
        app.state.probes = DatabasePool(lambda: client.probe().db, _PROBE_HANDLES)
        app.state.pool = client.pool(_HANDLES)
        app.state.hub = hub
        yield

    app = FastAPI(title="Arango Memory Hub", version=__version__, lifespan=lifespan)
    app.add_api_route("/health", health, methods=["GET"], tags=["system"])
    app.add_api_route("/ready", ready, methods=["GET"], tags=["system"])
    app.add_middleware(BodyLimit)
    app.include_router(router)
    return app
