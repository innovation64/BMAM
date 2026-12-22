"""Per-request LLM budget middleware (brain-loop v3 baseline).

Binds a fresh call-stats dict for every HTTP request, so the wrapped
OpenAI clients (``openai_cost.instrument_client``) count chat and
embedding calls made while serving it. On response start the counts go
out as headers and one log line, which is how the v1 baseline and the v3
budget (0 LLM on retrieve) are measured:

  X-BMAM-LLM-Calls, X-BMAM-Embedding-Calls, X-BMAM-LLM-Ms, X-BMAM-Elapsed-Ms

Calls made by background tasks after the response has started are still
counted in the dict but are not reflected in the headers.
"""

from __future__ import annotations

import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.services.openai_cost import (
    bind_request_llm_stats,
    new_request_llm_stats,
    unbind_request_llm_stats,
)

logger = logging.getLogger("bmam.llm_budget")


class LLMBudgetMiddleware:
    """Counts LLM/embedding calls per HTTP request. See module docstring."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        stats = new_request_llm_stats()
        token = bind_request_llm_stats(stats)
        t0 = time.perf_counter()

        async def budget_send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                elapsed_ms = (time.perf_counter() - t0) * 1000
                headers = list(message.get("headers", []))
                headers += [
                    (b"x-bmam-llm-calls", str(int(stats["chat_calls"])).encode()),
                    (b"x-bmam-embedding-calls", str(int(stats["embedding_calls"])).encode()),
                    (b"x-bmam-llm-ms", f"{stats['chat_ms']:.0f}".encode()),
                    (b"x-bmam-elapsed-ms", f"{elapsed_ms:.0f}".encode()),
                ]
                message = {**message, "headers": headers}
                if stats["chat_calls"] or stats["embedding_calls"]:
                    logger.info(
                        "llm_budget path=%s chat=%d embed=%d chat_ms=%.0f embed_ms=%.0f elapsed_ms=%.0f",
                        scope.get("path"), stats["chat_calls"], stats["embedding_calls"],
                        stats["chat_ms"], stats["embedding_ms"], elapsed_ms,
                    )
            await send(message)

        try:
            await self.app(scope, receive, budget_send)
        finally:
            unbind_request_llm_stats(token)
