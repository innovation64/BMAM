"""Body-size ASGI middleware — security pass §3 layer 1.

Inspects the ``Content-Length`` header on incoming HTTP
requests and 413s any request that exceeds the configured
cap BEFORE the handler runs. WebSocket scope passes through
untouched (the /ws endpoint enforces frame-level size limits
of its own via ``MAX_WS_MESSAGE_BYTES``).

This module-level middleware is intentionally Content-Length-
only. Chunked transfers with no Content-Length header pass
through; clients in production almost always set it, and the
per-field ``max_length`` on Pydantic models catches the
common abuse shape (a giant text field) regardless. A future
slice can wrap ``receive`` to count bytes for chunked clients
if needed.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class BodySizeLimitMiddleware:
    """ASGI middleware that 413s requests over ``max_bytes``."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        # Only inspect HTTP scope; websocket / lifespan pass
        # through without modification.
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Headers come through as a list of (bytes, bytes)
        # tuples on the ASGI scope. Build a dict lookup once
        # and check Content-Length when present.
        content_length: str | None = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    content_length = value.decode("latin-1")
                except UnicodeDecodeError:
                    content_length = None
                break

        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                size = None
            if size is not None and size > self.max_bytes:
                resp = JSONResponse(
                    {
                        "detail": (
                            f"Request body exceeds the limit "
                            f"of {self.max_bytes} bytes. Got "
                            f"{size} bytes."
                        ),
                    },
                    status_code=413,
                )
                await resp(scope, receive, send)
                return

        await self.app(scope, receive, send)
