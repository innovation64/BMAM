"""Phase 9.4 — MiddlewareAdapter wired to CoordinatorPool.

The legacy ``MiddlewareAdapter(coordinator)`` constructor keeps a
single coordinator and serializes scope switches via a
process-global ``_scope_lock``. Phase 9.4 adds an alternative
constructor ``MiddlewareAdapter.from_pool(pool)`` that resolves
the coordinator per-request via the pool — concurrent requests
against different scopes run in parallel.

Tests lock:

  - ``from_pool`` returns an adapter whose ``coordinator``
    property reads through a ContextVar set by
    ``scoped_coordinator``.
  - Same scope inside one request sees the same instance.
  - Different scopes (set via ``current_scope_id``) yield
    different coordinator instances.
  - ``memory_system`` mirrors the per-request coordinator's
    own memory_system so legacy method bodies that read
    ``self.memory_system.*`` still work.
  - Pool-mode does NOT acquire the single-coordinator
    ``_scope_lock``. Concurrent gathers for different scopes
    parallelize (verified by counting that both are inside
    the context manager simultaneously).
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from src.api.middleware_adapter import MiddlewareAdapter
from src.api.tenant_scope import (
    reset_current_scope_id,
    set_current_scope_id,
)
from src.coordination.coordinator_pool import CoordinatorPool


# --------------------------------------------------------------------- #
# Fixture coordinator with memory_system + counted entries              #
# --------------------------------------------------------------------- #

class _FakeMemorySystem:
    """memory_system surface the adapter reads on the request
    path. Real BrainInspiredCoordinator.memory_system is much
    bigger; we only need a non-None object that survives the
    constructor's None-check."""

    def __init__(self) -> None:
        self.id = id(self)


class _FakeCoordinator:
    """attach_state / start / stop for lifecycle; memory_system
    for the adapter's constructor non-None check."""

    construction_count = 0

    def __init__(self) -> None:
        _FakeCoordinator.construction_count += 1
        self.attached_scope = None
        self.started = False
        self.stopped = False
        self.memory_system = _FakeMemorySystem()
        # Phase 9.4 parallelism observer.
        self._concurrent_observers: List[int] = []

    async def attach_state(self, scope: str) -> None:
        self.attached_scope = scope

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True
        self.started = False


@pytest.fixture(autouse=True)
def _reset_coord_counter():
    _FakeCoordinator.construction_count = 0
    yield
    _FakeCoordinator.construction_count = 0


def _build_adapter(capacity: int = 4) -> MiddlewareAdapter:
    pool = CoordinatorPool(
        factory=_FakeCoordinator, capacity=capacity,
    )
    return MiddlewareAdapter.from_pool(pool)


# --------------------------------------------------------------------- #
# 1. Construction shape                                                  #
# --------------------------------------------------------------------- #

class TestFromPoolConstruction:
    def test_from_pool_returns_adapter(self):
        adapter = _build_adapter()
        assert isinstance(adapter, MiddlewareAdapter)
        # No static coordinator — must be resolved per-request.
        assert adapter._static_coordinator is None
        # Pool stored.
        assert adapter._pool is not None

    def test_coordinator_property_none_outside_context(self):
        adapter = _build_adapter()
        # No scoped_coordinator entered yet — ContextVar is
        # default (None) and _static_coordinator is None.
        assert adapter.coordinator is None


# --------------------------------------------------------------------- #
# 2. scoped_coordinator routes via the pool                             #
# --------------------------------------------------------------------- #

class TestScopedCoordinatorPoolDispatch:
    @pytest.mark.asyncio
    async def test_yields_pool_coordinator(self):
        adapter = _build_adapter()
        token = set_current_scope_id("alice")
        try:
            async with adapter.scoped_coordinator() as (coord, scope_id):
                assert scope_id == "alice"
                assert coord.attached_scope == "alice"
                assert coord.started is True
                # adapter.coordinator inside the CM resolves
                # to the same instance via the ContextVar.
                assert adapter.coordinator is coord
        finally:
            reset_current_scope_id(token)
        # Outside the context, coordinator property returns
        # None again (ContextVar reset).
        assert adapter.coordinator is None

    @pytest.mark.asyncio
    async def test_memory_system_mirrors_per_request(self):
        # The legacy `self.memory_system.*` reads inside route
        # methods must see the per-request coordinator's
        # memory_system, not a stale shared instance.
        adapter = _build_adapter()
        token = set_current_scope_id("alice")
        try:
            async with adapter.scoped_coordinator() as (coord, _):
                assert adapter.memory_system is coord.memory_system
        finally:
            reset_current_scope_id(token)

    @pytest.mark.asyncio
    async def test_same_scope_same_coordinator_across_requests(self):
        # Two sequential requests for the same scope hit the
        # pool's cache — same coordinator instance.
        adapter = _build_adapter()
        token = set_current_scope_id("alice")
        try:
            async with adapter.scoped_coordinator() as (c1, _):
                pass
            async with adapter.scoped_coordinator() as (c2, _):
                pass
            assert c1 is c2
            assert _FakeCoordinator.construction_count == 1
        finally:
            reset_current_scope_id(token)

    @pytest.mark.asyncio
    async def test_different_scopes_different_coordinators(self):
        adapter = _build_adapter()
        # Two sequential requests for different scopes — each
        # builds its own coordinator (or reuses if cached).
        token = set_current_scope_id("alice")
        try:
            async with adapter.scoped_coordinator() as (c_alice, _):
                pass
        finally:
            reset_current_scope_id(token)
        token = set_current_scope_id("bob")
        try:
            async with adapter.scoped_coordinator() as (c_bob, _):
                pass
        finally:
            reset_current_scope_id(token)
        assert c_alice is not c_bob
        assert _FakeCoordinator.construction_count == 2


# --------------------------------------------------------------------- #
# 3. Parallelism — no process-global lock in pool mode                  #
# --------------------------------------------------------------------- #

class TestPoolModeParallelism:
    @pytest.mark.asyncio
    async def test_different_scopes_run_concurrently(self):
        """Two requests against different scopes must overlap
        inside scoped_coordinator. Legacy single-coord mode
        would serialize them via ``_scope_lock``."""
        adapter = _build_adapter()
        inside_a = asyncio.Event()
        inside_b = asyncio.Event()
        release = asyncio.Event()

        async def request_scope_a():
            token = set_current_scope_id("alice")
            try:
                async with adapter.scoped_coordinator():
                    inside_a.set()
                    # Wait for B to also enter, then release
                    # both. If serialized, B never enters.
                    await release.wait()
            finally:
                reset_current_scope_id(token)

        async def request_scope_b():
            token = set_current_scope_id("bob")
            try:
                async with adapter.scoped_coordinator():
                    inside_b.set()
                    await release.wait()
            finally:
                reset_current_scope_id(token)

        task_a = asyncio.create_task(request_scope_a())
        task_b = asyncio.create_task(request_scope_b())
        # Wait both to be inside their context — proves no
        # global lock kept them serial.
        await asyncio.wait_for(
            asyncio.gather(
                inside_a.wait(), inside_b.wait(),
            ),
            timeout=2.0,
        )
        release.set()
        await asyncio.gather(task_a, task_b)
