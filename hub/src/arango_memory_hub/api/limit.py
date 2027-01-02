"""Refuses a request body that is too large before any of it is read.

This is middleware because FastAPI reads the whole body before it runs a dependency.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

MAX_BODY = 32_000_000


class BodyLimit:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            length = headers.get("content-length", "0")
            refused = None
            if "transfer-encoding" in headers or not length.isdecimal():
                refused = JSONResponse({"detail": "send a Content-Length"}, 411)
            elif int(length) > MAX_BODY:
                refused = JSONResponse({"detail": f"at most {MAX_BODY} bytes at once"}, 413)
            if refused is not None:
                await refused(scope, receive, send)
                return
        await self._app(scope, receive, send)
