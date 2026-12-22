"""Request-counter ASGI middleware.

Increments ``metrics.request_count`` and (on 4xx/5xx)
``metrics.error_count`` exactly once per HTTP response. The
counter wraps the inner ASGI app's ``send`` so it observes
the response start message, captures the status code, and
records it.

WebSocket and lifespan scopes pass through untouched —
non-HTTP traffic doesn't belong in HTTP request counters.

Registered as the INNERMOST HTTP middleware in ``create_app``
so CORS preflights and body-size 413s aren't counted as
user traffic.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.metrics import record_response


class RequestCounterMiddleware:
    """Counts every HTTP response. See module docstring."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Wrap send so we can observe the status code on the
        # http.response.start message, then forward the message
        # downstream unchanged.
        status_holder: list[int] = []

        async def counting_send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                code = message.get("status")
                if isinstance(code, int):
                    status_holder.append(code)
            await send(message)

        try:
            await self.app(scope, receive, counting_send)
        finally:
            # Record exactly one increment per request. If the
            # inner app never produced a response.start (e.g.
            # an upstream exception that bypassed the chain),
            # treat it as a synthetic 500 so error_count
            # reflects the failure.
            status = status_holder[0] if status_holder else 500
            record_response(status)
