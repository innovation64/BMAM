"""Scope-aware OpenAI client manager.

Caches one ``AsyncOpenAI`` instance per scope for both chat
and embedding roles. Per-scope config comes from
``src.services.llm_config.LLMConfigResolver`` — which itself
chains file → env BMAM_API_KEY_SCOPES.llm → global env.

Scope resolution priority at ``get_*_client``:

  1. Explicit ``scope=`` keyword (test-friendly hook).
  2. ``src.api.tenant_scope.current_scope_id()`` ContextVar
     (set per API request by the auth dep).
  3. Literal ``"default"`` — the ContextVar's default value,
     used by benchmarks / CLI / background tasks.

Cache invalidation:

  - ``invalidate_scope(scope)`` drops both chat + embedding
    clients for one scope. Called from PUT / DELETE in
    ``src.api.routes.llm_config`` so manifest edits take
    effect on the next LLM call — no restart needed.
  - ``reset_clients()`` (existing test hook) drops EVERY
    cached client across all scopes.

Cost meter: every constructed client is wrapped via
``instrument_client``, so token/USD accounting is unchanged
for the operator-paid path. Per-scope spend attribution is
Phase 7.6's job — until then, all scopes increment the same
global counters.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from openai import AsyncOpenAI

from ..core.constants import DEFAULT_LLM_MODEL
from ..utils.config import get_logger
from .circuit_breaker import get_circuit_breaker
from .llm_config import LLMConfigResolver
from .openai_cost import instrument_client

logger = get_logger(__name__)


_DEFAULT_SCOPE = "default"


class SharedOpenAIClientManager:
    """Per-scope ``AsyncOpenAI`` cache + chat-completion proxy."""

    _instance: Optional["SharedOpenAIClientManager"] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init_state()
        return cls._instance

    # ------------------------------------------------------------ #
    # Singleton plumbing                                           #
    # ------------------------------------------------------------ #

    def _init_state(self) -> None:
        """Initialise empty caches. Called from __new__ on first
        construction and from _reset_for_tests."""
        self._chat_clients: Dict[str, AsyncOpenAI] = {}
        self._embedding_clients: Dict[str, AsyncOpenAI] = {}
        self._resolver: Optional[LLMConfigResolver] = None
        self._cache_lock = asyncio.Lock()
        self._request_semaphore: Optional[asyncio.Semaphore] = None
        self._semaphore_loop: Optional[asyncio.AbstractEventLoop] = None

    @classmethod
    def _reset_for_tests(cls) -> None:
        """Reset the singleton's caches in place.

        Test-only — production code never calls this. The state
        is reset on the EXISTING instance (not replaced) so any
        module-level ``shared_client_manager`` reference held
        by callers stays valid. A pure-replace approach would
        leave callers pointing at a stale instance.
        """
        if cls._instance is not None:
            cls._instance._init_state()

    # ------------------------------------------------------------ #
    # Scope resolution                                             #
    # ------------------------------------------------------------ #

    def _resolve_scope(self, scope: Optional[str]) -> str:
        """Pick the effective scope: explicit > ContextVar > default."""
        if scope:
            return scope
        try:
            from ..api.tenant_scope import current_scope_id
            return current_scope_id()
        except Exception:
            # Import failure or contextvar not initialised — fall
            # back to the literal default so tests / CLI work.
            return _DEFAULT_SCOPE

    def _get_resolver(self) -> LLMConfigResolver:
        """Lazy-construct the resolver from the current env. Re-
        reads ``BMAM_DATA_ROOT`` each time a fresh resolver is
        needed (after ``reset_clients`` / ``_reset_for_tests``)
        so test monkeypatching of the env propagates."""
        if self._resolver is None:
            data_root = Path(
                os.environ.get("BMAM_DATA_ROOT", "data")
            )
            self._resolver = LLMConfigResolver(data_root=data_root)
        return self._resolver

    def _construct_async_openai(self, scope: str) -> AsyncOpenAI:
        """Resolve config for ``scope``, build a fresh
        ``AsyncOpenAI``, wrap with the cost meter tagged to
        ``scope`` so this client's calls bucket correctly in
        ``openai_cost.per_scope_usage``. The resolved
        ``quota_usd_daily`` is closed over the wrapper for
        Phase 8.5 pre-call enforcement; PUT on the manifest
        invalidates this client so a fresh quota propagates."""
        config = self._get_resolver().resolve(scope)
        kwargs: Dict[str, Any] = {
            "api_key": config.api_key,
            "timeout": 30.0,
            "max_retries": 0,
        }
        if config.base_url:
            kwargs["base_url"] = config.base_url
        client = AsyncOpenAI(**kwargs)
        return instrument_client(
            client,
            scope=scope,
            quota_usd_daily=config.quota_usd_daily,
        )

    # ------------------------------------------------------------ #
    # Public — chat / embedding clients                            #
    # ------------------------------------------------------------ #

    async def get_chat_client(
        self, scope: Optional[str] = None,
    ) -> AsyncOpenAI:
        """Return the cached chat client for ``scope`` (lazily
        constructed on first ask)."""
        effective = self._resolve_scope(scope)
        if effective in self._chat_clients:
            return self._chat_clients[effective]
        async with self._cache_lock:
            if effective not in self._chat_clients:
                self._chat_clients[effective] = (
                    self._construct_async_openai(effective)
                )
                logger.info(
                    "构建 chat client (scope=%s)", effective,
                )
        return self._chat_clients[effective]

    async def get_embedding_client(
        self, scope: Optional[str] = None,
    ) -> AsyncOpenAI:
        """Return the cached embedding client for ``scope``.

        Chat and embedding caches are SEPARATE — same scope gets
        two ``AsyncOpenAI`` instances (different httpx pools,
        different circuit-breaker scope)."""
        effective = self._resolve_scope(scope)
        if effective in self._embedding_clients:
            return self._embedding_clients[effective]
        async with self._cache_lock:
            if effective not in self._embedding_clients:
                self._embedding_clients[effective] = (
                    self._construct_async_openai(effective)
                )
                logger.info(
                    "构建 embedding client (scope=%s)", effective,
                )
        return self._embedding_clients[effective]

    # ------------------------------------------------------------ #
    # Cache invalidation                                           #
    # ------------------------------------------------------------ #

    def invalidate_scope(self, scope: str) -> None:
        """Drop both chat + embedding clients for ``scope``.

        Idempotent — invalidating an uncached scope is a no-op.
        Called from PUT / DELETE in routes/llm_config.py so
        manifest changes take effect on the next LLM call.
        """
        if not scope:
            return
        self._chat_clients.pop(scope, None)
        self._embedding_clients.pop(scope, None)
        logger.info("invalidated scope=%s", scope)

    def reset_clients(self) -> None:
        """Drop all per-scope clients across both roles. Also
        clears the request semaphore (the old "fix
        cross-event-loop reuse" purpose).

        The resolver is NOT cleared — the operator's env hasn't
        changed mid-test, only the cached clients have. Tests
        that monkeypatch the env should call _reset_for_tests()
        for a full reset.
        """
        logger.info(
            "重置所有OpenAI客户端 (scopes=%d chat, %d embed)",
            len(self._chat_clients), len(self._embedding_clients),
        )
        self._chat_clients.clear()
        self._embedding_clients.clear()
        self._request_semaphore = None
        self._semaphore_loop = None

    # ------------------------------------------------------------ #
    # Concurrency limit                                            #
    # ------------------------------------------------------------ #

    def get_request_semaphore(self) -> asyncio.Semaphore:
        """Per-event-loop request semaphore — bounded by
        ``OPENAI_MAX_CONCURRENCY`` (default 4)."""
        limit = int(os.getenv("OPENAI_MAX_CONCURRENCY", "4"))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        needs_new = (
            self._request_semaphore is None
            or (loop is not None and self._semaphore_loop is not loop)
        )
        if needs_new:
            self._request_semaphore = asyncio.Semaphore(limit)
            self._semaphore_loop = loop
        return self._request_semaphore

    # ------------------------------------------------------------ #
    # Chat-completion proxy                                        #
    # ------------------------------------------------------------ #

    async def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        use_circuit_breaker: bool = True,
        scope: Optional[str] = None,
        **kwargs,
    ):
        """Convenience proxy. Scope comes from the explicit
        argument or the ContextVar (same as ``get_chat_client``).
        """
        client = await self.get_chat_client(scope=scope)
        if model is None:
            model = os.getenv("OPENAI_MODEL", DEFAULT_LLM_MODEL)
        api_kwargs = {
            "model": model, "messages": messages, **kwargs,
        }
        if max_tokens is not None:
            api_kwargs["max_tokens"] = max_tokens
        if temperature is not None:
            api_kwargs["temperature"] = temperature
        if use_circuit_breaker:
            breaker = get_circuit_breaker()
            return await breaker.call(
                client.chat.completions.create(**api_kwargs)
            )
        return await client.chat.completions.create(**api_kwargs)

    # ------------------------------------------------------------ #
    # Stats / interface compat                                     #
    # ------------------------------------------------------------ #

    def get_stats(self) -> dict:
        breaker = get_circuit_breaker()
        return {
            "status": "scope_aware",
            "cached_chat_scopes":  len(self._chat_clients),
            "cached_embed_scopes": len(self._embedding_clients),
            "circuit_breaker":     breaker.get_stats(),
        }

    def report_connection_error(self) -> None:
        logger.warning("连接错误报告（简化版本）")

    def report_connection_success(self) -> None:
        pass

    async def close(self) -> None:
        """Close every cached client."""
        for cache_name, cache in (
            ("chat", self._chat_clients),
            ("embed", self._embedding_clients),
        ):
            for scope, client in list(cache.items()):
                try:
                    await client.close()
                except Exception as exc:
                    logger.warning(
                        "关闭客户端失败 (%s scope=%s): %s",
                        cache_name, scope, exc,
                    )
            cache.clear()
        logger.info("所有 OpenAI 客户端已关闭")


# Global singleton — production entry point.
shared_client_manager = SharedOpenAIClientManager()
