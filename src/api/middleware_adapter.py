"""MiddlewareAdapter — the single translation layer between REST API and Coordinator.

This is the *only* new class that touches BrainInspiredCoordinator. All routes
delegate to this adapter; no route imports coordinator internals directly.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from datetime import datetime
from inspect import isawaitable
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar

from src.api.tenant_scope import (
    canonicalize_scope,
    current_scope_id,
    validate_scope_id,
)
from src.memory import media as _media
from src.api.models.memory import (
    MemoryCreateRequest,
    MemoryCreateResponse,
    MemoryResponse,
    MemoryListResponse,
    MemoryUpdateRequest,
)
from src.coordination.brain_loop import integration as _brain_loop
from src.api.models.search import (
    SearchRequest,
    SearchResponse,
    SearchResultItem,
)
from src.api.models.brain import (
    BrainRetrieveRequest,
    BrainRetrieveResponse,
    ProcessInputRequest,
    ProcessInputResponse,
    ConsolidateRequest,
    ForgetRequest,
    FeedbackRequest,
    FeedbackResponse,
    PreferencesResponse,
)
from src.api.models.system import (
    HealthResponse,
    SystemStatsResponse,
    ArchiveExportRequest,
    ArchiveImportRequest,
    ArchiveResponse,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")


# Phase 9.4 — per-request coordinator override. In pool mode,
# ``scoped_coordinator`` sets this ContextVar to the pool-issued
# coordinator before yielding; ``MiddlewareAdapter.coordinator``
# (a property) reads it so the 19 existing ``self.coordinator.``
# call sites don't have to change. ``None`` = use the legacy
# single-instance attribute. Async tasks isolate naturally via
# the ContextVar — different scopes' requests see different
# coordinators concurrently.
_request_coordinator_cv: ContextVar[Optional[Any]] = ContextVar(
    "bmam_request_coordinator", default=None,
)


class MiddlewareAdapter:
    """Translates REST CRUD semantics into BrainInspiredCoordinator calls.

    Instantiated once at application startup and shared across all requests
    via FastAPI dependency injection.

    Phase 9.4: the legacy `MiddlewareAdapter(coordinator)` constructor
    keeps the single-coordinator + serialized-scope-lock behaviour for
    backward compatibility. `MiddlewareAdapter.from_pool(pool)` switches
    to per-scope coordinator pool mode — concurrent requests against
    different scopes parallelise.
    """

    def __init__(self, coordinator) -> None:
        """
        Args:
            coordinator: A fully-initialised ``BrainInspiredCoordinator``.
        """
        self._static_coordinator = coordinator
        self._pool = None
        if coordinator is not None:
            self.memory_system = coordinator.memory_system
            if self.memory_system is None:
                raise RuntimeError(
                    "Coordinator memory_system is None — "
                    "ensure the coordinator is fully initialised before creating the adapter."
                )
        else:
            self.memory_system = None
        # Private-alpha productization: one process-local coordinator is
        # reused across API requests. Scope switches must therefore be
        # serialized for the full operation, not just for attach_state().
        # Pool mode skips this lock — each scope's coordinator is
        # independent and per-scope construction is serialized inside
        # the pool itself.
        self._scope_lock = asyncio.Lock()

    @classmethod
    def from_pool(cls, pool) -> "MiddlewareAdapter":
        """Phase 9.4 constructor — adapter dispatches every request
        through a CoordinatorPool. memory_system / coordinator are
        resolved per-request via the ContextVar set by
        scoped_coordinator(). Concurrent requests for different scopes
        run in parallel; same-scope concurrent requests serialize
        only on the pool's per-scope construction lock (cheap; only
        on first access).
        """
        adapter = cls.__new__(cls)
        adapter._static_coordinator = None
        adapter._pool = pool
        adapter.memory_system = None  # resolved per-request
        adapter._scope_lock = asyncio.Lock()  # unused in pool mode
        return adapter

    # ------------------------------------------------------------------
    # Pool / property plumbing                                          #
    # ------------------------------------------------------------------

    @property
    def coordinator(self):
        """Per-request coordinator. In pool mode this reads the
        ContextVar that ``scoped_coordinator`` sets; in legacy mode
        it's always the single instance passed to the constructor.
        """
        from_cv = _request_coordinator_cv.get()
        if from_cv is not None:
            return from_cv
        return self._static_coordinator

    @coordinator.setter
    def coordinator(self, value) -> None:
        # Existing tests set this attribute for monkey-patch
        # purposes. Honour the assignment in legacy mode so we
        # don't break the test suite.
        self._static_coordinator = value

    @asynccontextmanager
    async def scoped_coordinator(self):
        """Yield the coordinator attached to the current tenant scope.

        Legacy mode: one process-local coordinator, serialized via
        ``_scope_lock``, lifecycle driven by ``_activate_scope_locked``.

        Pool mode (Phase 9.4): the pool resolves a per-scope
        coordinator; that coordinator is stored in
        ``_request_coordinator_cv`` for the duration of the request
        so ``self.coordinator`` reads the right one. No process-wide
        lock — concurrent requests against different scopes
        parallelize.
        """

        scope_id = current_scope_id()
        if self._pool is not None:
            # Pool mode — per-scope coordinator, no global lock.
            coordinator = await self._pool.get(scope_id)
            token = _request_coordinator_cv.set(coordinator)
            try:
                # Memory-system mirror; set per-request so the
                # legacy `self.memory_system` reads work.
                self.memory_system = getattr(
                    coordinator, "memory_system", None,
                )
                yield coordinator, scope_id
            finally:
                _request_coordinator_cv.reset(token)
            return
        async with self._scope_lock:
            await self._activate_scope_locked(scope_id)
            yield self._static_coordinator, scope_id

    async def _run_scoped(
        self,
        operation: Callable[[str], Awaitable[T]],
    ) -> T:
        async with self.scoped_coordinator() as (_, scope_id):
            return await operation(scope_id)

    @staticmethod
    async def _maybe_await(value: Any) -> Any:
        if isawaitable(value):
            return await value
        return value

    async def _activate_scope_locked(self, scope_id: str) -> None:
        """Drive the Phase-1 lifecycle to RUNNING for ``scope_id``.

        Mock coordinators used by legacy API tests do not expose the
        real lifecycle enum. Those remain no-op managed here.
        """

        canonical = canonicalize_scope(scope_id)
        validate_scope_id(canonical)

        state = self._lifecycle_state_value()
        if state is None:
            return

        current = getattr(self.coordinator, "_scope", None)
        if state == "running" and current == canonical:
            return

        if state == "running":
            await self._maybe_await(self.coordinator.stop())
            state = self._lifecycle_state_value()

        if state == "constructed":
            self.coordinator.wire()
            state = self._lifecycle_state_value()

        if state == "wired":
            self.coordinator.initialize_resources()
            state = self._lifecycle_state_value()

        if state in {"resources_ready", "stopped"}:
            await self._maybe_await(self.coordinator.attach_state(canonical))
            state = self._lifecycle_state_value()
        elif state == "attached" and current != canonical:
            await self._maybe_await(self.coordinator.stop())
            await self._maybe_await(self.coordinator.attach_state(canonical))
            state = self._lifecycle_state_value()

        if state == "attached":
            await self._maybe_await(self.coordinator.start())

    def _lifecycle_state_value(self) -> str | None:
        state = getattr(self.coordinator, "_lifecycle_state", None)
        value = getattr(state, "value", state)
        return value if isinstance(value, str) else None

    # ------------------------------------------------------------------
    # Memory CRUD
    # ------------------------------------------------------------------

    async def add(self, req: MemoryCreateRequest) -> MemoryCreateResponse:
        """Store a new memory (Mem0 ``add()`` equivalent)."""
        async def _op(scope_id: str) -> MemoryCreateResponse:
            try:
                content = req.resolved_content()
                timestamp = req.timestamp or datetime.now()
                if timestamp.tzinfo is not None:
                    # The stores keep naive local time throughout. An aware timestamp from a client used to
                    # reach the event-boundary step and fail there (aware minus naive): every such write was a 500.
                    timestamp = timestamp.astimezone().replace(tzinfo=None)
                # Pictures are stored first (per scope), then travel to the storage step with the
                # caller's own metadata, which the text-only write path used to drop (src/memory/media.py).
                records = [
                    _media.save_image(scope_id, _media.decode(m.data_b64), m.caption, m.source or "")
                    for m in (req.media or [])
                ]
                content = _media.with_captions(content, records)
                with _media.writing(scope_id, records, req.metadata):
                    result = await self.coordinator.store_memory_with_timestamp(
                        content=content,
                        timestamp=timestamp,
                        speaker=req.speaker,
                        importance=req.importance,
                        user_id=scope_id,
                        context=dict(req.metadata) if req.metadata else req.metadata,
                    )
                memory_id = self._extract_memory_id(result)
                return MemoryCreateResponse(id=memory_id, media=records)
            except Exception as exc:
                logger.error("add() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def get(self, memory_id: str) -> Optional[MemoryResponse]:
        """Get a single memory by ID."""
        async def _op(scope_id: str) -> Optional[MemoryResponse]:
            _ = scope_id
            try:
                raw = await asyncio.to_thread(
                    self.memory_system.db_manager.load_memory, memory_id
                )
                if raw is None:
                    return None
                return self._memory_item_to_response(raw)
            except Exception as exc:
                logger.error("get(%s) failed: %s", memory_id, exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def get_all(
        self,
        user_id: str = "default",
        page: int = 1,
        page_size: int = 50,
    ) -> MemoryListResponse:
        """List all memories with pagination."""
        async def _op(scope_id: str) -> MemoryListResponse:
            _ = (user_id, scope_id)
            try:
                all_memories = await asyncio.to_thread(
                    self.memory_system.db_manager.get_all_memories
                )
                total = len(all_memories)
                start = (page - 1) * page_size
                end = start + page_size
                page_items = all_memories[start:end]
                return MemoryListResponse(
                    memories=[self._dict_to_response(m) for m in page_items],
                    total=total,
                    page=page,
                    page_size=page_size,
                )
            except Exception as exc:
                logger.error("get_all() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def update(
        self, memory_id: str, req: MemoryUpdateRequest
    ) -> bool:
        """Update a memory's fields."""
        async def _op(scope_id: str) -> bool:
            _ = scope_id
            try:
                updates: Dict[str, Any] = {}
                if req.content is not None:
                    updates["content"] = req.content
                if req.importance is not None:
                    updates["importance"] = req.importance
                if req.emotion_tags is not None:
                    updates["emotion_tags"] = req.emotion_tags
                if req.context_tags is not None:
                    updates["context_tags"] = req.context_tags
                if req.metadata is not None:
                    updates["metadata"] = req.metadata
                if not updates:
                    return True
                return await self.memory_system.update_memory(memory_id, updates)
            except Exception as exc:
                logger.error("update(%s) failed: %s", memory_id, exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def delete(self, memory_id: str) -> bool:
        """Soft-delete a memory."""
        async def _op(scope_id: str) -> bool:
            _ = scope_id
            try:
                return await self.memory_system.delete_memory(memory_id)
            except Exception as exc:
                logger.error("delete(%s) failed: %s", memory_id, exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    async def search(self, req: SearchRequest) -> SearchResponse:
        """Semantic search (Mem0 ``search()`` equivalent).

        When ``use_brain_retrieval`` is *True*, delegates to the full 5-brain-region
        distributed retrieval pipeline.
        """
        async def _op(scope_id: str) -> SearchResponse:
            try:
                context = dict(req.context or {})
                context["user_id"] = scope_id
                if req.image_b64:
                    context["query_image"] = _media.data_url(_media.decode(req.image_b64))
                if req.temporal_filter:
                    context["temporal_filter"] = {
                        "start": (
                            req.temporal_filter.start.isoformat()
                            if req.temporal_filter.start else None
                        ),
                        "end": (
                            req.temporal_filter.end.isoformat()
                            if req.temporal_filter.end else None
                        ),
                    }

                if _brain_loop.enabled():
                    # Both modes use the circuit when enabled; only brain mode may
                    # spend the one bounded adjudication call.
                    loop_ctx = {"allow_escalation": bool(req.use_brain_retrieval), **context}
                    circuit = await _brain_loop.circuit_retrieve(
                        self.coordinator, req.query, req.limit, loop_ctx,
                    )
                    if circuit is not None:
                        mems, _trace = circuit
                        items = [self._dict_to_search_item(m) for m in mems]
                        return SearchResponse(
                            results=items, total=len(items), query=req.query,
                            retrieval_mode="brain_circuit",
                        )

                if req.use_brain_retrieval:
                    brain_result = await self.coordinator.brain_retrieve(
                        query=req.query,
                        k=req.limit,
                        context=context,
                    )
                    items = [
                        self._dict_to_search_item(m)
                        for m in brain_result.memories
                    ]
                    return SearchResponse(
                        results=items,
                        total=len(items),
                        query=req.query,
                        retrieval_mode="brain_distributed",
                    )

                raw = await self.coordinator.smart_retrieve(
                    query=req.query,
                    k=req.limit,
                    strategy=req.strategy,
                    context=context,
                )
                items = [self._dict_to_search_item(m) for m in raw]
                return SearchResponse(
                    results=items,
                    total=len(items),
                    query=req.query,
                    retrieval_mode="semantic",
                )
            except Exception as exc:
                logger.error("search() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    # ------------------------------------------------------------------
    # Brain-specific operations
    # ------------------------------------------------------------------

    async def brain_retrieve(
        self, req: BrainRetrieveRequest
    ) -> BrainRetrieveResponse:
        """5-brain-region distributed retrieval (BMAM exclusive)."""
        async def _op(scope_id: str) -> BrainRetrieveResponse:
            try:
                context = dict(req.context or {})
                context["user_id"] = scope_id
                if _brain_loop.enabled() and not req.force_slow_path:
                    circuit = await _brain_loop.circuit_retrieve(
                        self.coordinator, req.query, req.k, context,
                    )
                    if circuit is not None:
                        mems, trace = circuit
                        return BrainRetrieveResponse(
                            memories=[self._dict_to_search_item(m) for m in mems],
                            path_type=trace["path"],
                            iterations=1,
                            gaps_detected=[],
                            confidence=max(0.0, 1.0 - trace["conflict"]),
                            retrieval_time_ms=trace["timings_ms"].get("total", 0.0),
                            debug_info={"brain_loop": trace},
                        )
                result = await self.coordinator.brain_retrieve(
                    query=req.query,
                    k=req.k,
                    context=context,
                    activation_plan=req.activation_plan,
                    force_slow_path=req.force_slow_path,
                )
                items = [self._dict_to_search_item(m) for m in result.memories]
                return BrainRetrieveResponse(
                    memories=items,
                    path_type=result.path_type,
                    iterations=result.iterations,
                    gaps_detected=result.gaps_detected,
                    confidence=result.confidence,
                    retrieval_time_ms=result.retrieval_time_ms,
                    debug_info=result.debug_info,
                )
            except Exception as exc:
                logger.error("brain_retrieve() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def process_input(
        self, req: ProcessInputRequest
    ) -> ProcessInputResponse:
        """Run the full brain-inspired processing pipeline."""
        async def _op(scope_id: str) -> ProcessInputResponse:
            try:
                context = dict(req.context or {})
                context["user_id"] = scope_id
                result = await self.coordinator.process_user_input(
                    user_input=req.input,
                    context=context,
                )
                return ProcessInputResponse(
                    response=result.response,
                    agents_involved=result.agents_involved,
                    memories_retrieved=result.memories_retrieved,
                    memory_stored=result.memory_stored,
                    processing_time=result.processing_time,
                    success=result.success,
                    error=result.error,
                    insights=result.insights,
                    activation_trace=result.activation_trace,
                )
            except Exception as exc:
                logger.error("process_input() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def consolidate(self, req: ConsolidateRequest) -> Dict[str, Any]:
        """Trigger memory consolidation."""
        async def _op(scope_id: str) -> Dict[str, Any]:
            _ = scope_id
            try:
                return await self.coordinator.consolidate_memories(
                    evaluation_mode=req.evaluation_mode,
                )
            except Exception as exc:
                logger.error("consolidate() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def run_deferred(self, limit: int = 500, budget_s: float | None = None) -> Dict[str, Any]:
        """Replay write-path LLM work queued by BMAM_DEFER_WRITE_LLM (nightly)."""
        from src.coordination import deferred_write

        async def _op(scope_id: str) -> Dict[str, Any]:
            return await deferred_write.run_deferred(self.coordinator, scope_id, limit=limit,
                                                     budget_s=budget_s)

        return await self._run_scoped(_op)

    async def forget(self, req: ForgetRequest) -> Dict[str, Any]:
        """Trigger memory forgetting / pruning."""
        async def _op(scope_id: str) -> Dict[str, Any]:
            _ = scope_id
            try:
                return await self.coordinator.trigger_forgetting(
                    region=req.region,
                    capacity_threshold=req.capacity_threshold,
                )
            except Exception as exc:
                logger.error("forget() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def apply_feedback(self, req: FeedbackRequest) -> FeedbackResponse:
        """Submit reinforcement feedback for a query."""
        async def _op(scope_id: str) -> FeedbackResponse:
            try:
                context = dict(req.context or {})
                context["user_id"] = scope_id
                result = await self.coordinator.apply_feedback(
                    query_type=req.query_type,
                    reward_signal=req.reward_signal,
                    query=req.query,
                    response=req.response,
                    context=context,
                )
                return FeedbackResponse(
                    status=result.get("status", "applied"),
                    query_type=result.get("query_type", req.query_type),
                    reward=result.get("reward", req.reward_signal),
                    weight_delta=result.get("weight_delta", 0.0),
                )
            except Exception as exc:
                logger.error("apply_feedback() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    async def get_preferences(
        self, query: str, user_id: Optional[str] = None, k: int = 5
    ) -> PreferencesResponse:
        """Retrieve user preferences."""
        async def _op(scope_id: str) -> PreferencesResponse:
            _ = user_id
            try:
                prefs = await self.coordinator.get_user_preferences(
                    query=query, user_id=scope_id, k=k
                )
                return PreferencesResponse(preferences=prefs, user_id=scope_id)
            except Exception as exc:
                logger.error("get_preferences() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    # ------------------------------------------------------------------
    # System / health
    # ------------------------------------------------------------------

    def health(self) -> HealthResponse:
        """Return system health."""
        try:
            raw = self.coordinator.get_feature_health()
            pct = raw.get("health_percentage", 0.0)
            if pct >= 80:
                status = "healthy"
            elif pct >= 50:
                status = "degraded"
            else:
                status = "unhealthy"
            return HealthResponse(
                status=status,
                features=raw.get("features", {}),
                healthy_count=raw.get("healthy_count", 0),
                total_count=raw.get("total_count", 0),
                degraded_features=raw.get("degraded_features", []),
                health_percentage=pct,
            )
        except Exception as exc:
            logger.error("health() failed: %s", exc, exc_info=True)
            raise

    async def stats(self) -> SystemStatsResponse:
        """Return memory system statistics."""
        async def _op(scope_id: str) -> SystemStatsResponse:
            _ = scope_id
            try:
                raw = await asyncio.to_thread(
                    self.memory_system.db_manager.get_memory_stats
                )
                return SystemStatsResponse(
                    total_memories=raw.get("total_memories", 0),
                    episodic_memories=raw.get("episodic_memories", 0),
                    semantic_memories=raw.get("semantic_memories", 0),
                    database_url=raw.get("database_url", ""),
                )
            except Exception as exc:
                logger.error("stats() failed: %s", exc, exc_info=True)
                raise

        return await self._run_scoped(_op)

    # ------------------------------------------------------------------
    # Archives (soul transfer)
    # ------------------------------------------------------------------

    @staticmethod
    def _scope_dirs(coordinator, scope_id: str):
        """The scope's two directories (see ``scope_archive``): the coordinator's scope root and
        the runtime dir under ``BMAM_DATA_ROOT``."""
        from src.coordination import scope_archive
        paths = getattr(coordinator, "_scope_paths", None)
        if paths is None:
            raise RuntimeError(f"no coordinator attached to scope {scope_id!r}")
        return Path(paths.scope_root), scope_archive.runtime_dir(scope_id)

    async def export_archive(self, req: ArchiveExportRequest) -> ArchiveResponse:
        """Pack the caller's scope into one archive under ``scope_archive.archive_dir(scope)``.
        ``req.output_dir`` is ignored: archives are never written elsewhere on the server."""
        from src.coordination import scope_archive

        async def _op(scope_id: str) -> ArchiveResponse:
            coordinator = self.coordinator
            core, runtime = self._scope_dirs(coordinator, scope_id)
            persist = getattr(coordinator, "persist", None)
            if callable(persist):
                try:
                    persist()            # brain-region state as of now, not as of the last stop
                except Exception as exc:  # noqa: BLE001
                    logger.warning("export: persist() failed, packing what is on disk: %s", exc)
            details = await asyncio.to_thread(
                scope_archive.export, scope_id, core, runtime, req.archive_name,
                req.description, req.tags, req.metadata,
            )
            return ArchiveResponse(success=True, message="Archive exported", details=details)

        try:
            return await self._run_scoped(_op)
        except scope_archive.ArchiveError as exc:      # the caller's archive or path, not a fault here
            logger.warning("Archive export refused: %s", exc)
            return ArchiveResponse(success=False, message=str(exc))
        except Exception as exc:
            logger.exception("Archive export failed")
            return ArchiveResponse(success=False, message=str(exc))

    async def import_archive(self, req: ArchiveImportRequest) -> ArchiveResponse:
        """Replace the caller's scope with an archive from its own archive directory. The scope's
        coordinator is stopped first (saving its state into the directories that become the
        ``.bak-import`` copies); the next request builds a fresh one from the restored files."""
        from src.coordination import scope_archive

        async def _op(scope_id: str) -> ArchiveResponse:
            path = scope_archive.resolve(scope_id, req.archive_path)
            manifest = scope_archive.read_manifest(path)
            if manifest.get("scope") != scope_id and not req.force:
                raise scope_archive.ArchiveError(
                    f"archive is from scope {manifest.get('scope')!r}; pass force=true to load it into {scope_id!r}")
            coordinator = self.coordinator
            core, runtime = self._scope_dirs(coordinator, scope_id)
            work = lambda: scope_archive.restore(path, core, runtime)  # noqa: E731
            if self._pool is not None:
                details = await self._pool.swap_out(scope_id, work)
            else:
                # Single-coordinator mode: _run_scoped holds _scope_lock, so no other request can
                # use the coordinator until it is re-attached to the restored files.
                await self._maybe_await(coordinator.stop())
                details = work()
            return ArchiveResponse(success=True, message="Archive imported", details=details)

        try:
            return await self._run_scoped(_op)
        except scope_archive.ArchiveError as exc:      # the caller's archive or path, not a fault here
            logger.warning("Archive import refused: %s", exc)
            return ArchiveResponse(success=False, message=str(exc))
        except Exception as exc:
            logger.exception("Archive import failed")
            return ArchiveResponse(success=False, message=str(exc))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_memory_id(result: Any) -> str:
        """Best-effort extraction of the memory ID from coordinator result."""
        if isinstance(result, dict):
            for key in ("memory_id", "id", "stored_id"):
                if key in result:
                    return str(result[key])
        if isinstance(result, str):
            return result
        return str(result) if result else "unknown"

    @staticmethod
    def _memory_item_to_response(item) -> MemoryResponse:
        """Convert a MemoryItem dataclass to MemoryResponse."""
        return MemoryResponse(
            id=item.id,
            content=item.content,
            memory_type=item.memory_type,
            importance=item.importance,
            brain_region=item.brain_region,
            consolidation_level=item.consolidation_level,
            access_frequency=item.access_frequency,
            timestamp=(
                item.timestamp.isoformat()
                if isinstance(item.timestamp, datetime) else str(item.timestamp)
            ),
            emotion_tags=item.emotion_tags or [],
            context_tags=item.context_tags or [],
            metadata=item.metadata or {},
        )

    @staticmethod
    def _dict_to_response(d: Dict[str, Any]) -> MemoryResponse:
        """Convert a raw dict (from db_manager.get_all_memories) to MemoryResponse."""
        return MemoryResponse(
            id=d.get("id", ""),
            content=d.get("content", ""),
            memory_type=d.get("memory_type", "episodic"),
            importance=d.get("importance", 0.5),
            brain_region=d.get("brain_region", "hippocampus"),
            consolidation_level=d.get("consolidation_level", 0),
            access_frequency=d.get("access_frequency", 0),
            timestamp=d.get("timestamp"),
            emotion_tags=d.get("emotion_tags", []),
            context_tags=d.get("context_tags", []),
            metadata=d.get("metadata", {}),
        )

    @staticmethod
    def _dict_to_search_item(d: Dict[str, Any]) -> SearchResultItem:
        """Convert a raw memory dict to SearchResultItem."""
        return SearchResultItem(
            id=d.get("id", d.get("memory_id", "")),
            content=d.get("content", ""),
            score=d.get("score", d.get("relevance_score", 0.0)),
            memory_type=d.get("memory_type", "episodic"),
            brain_region=d.get("brain_region", "hippocampus"),
            timestamp=d.get("timestamp"),
            metadata=d.get("metadata", {}),
        )
