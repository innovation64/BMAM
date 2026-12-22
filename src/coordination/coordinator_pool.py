"""Per-scope coordinator pool — Phase 9.3.

Implements the design from
``docs/bmam-2/09-concurrent-coordinator.md`` Option A: keep
N coordinators alive at once, keyed by scope, with LRU
eviction when capacity is exceeded.

Contract (locked by ``tests/test_coordinator_pool.py``):

  - ``get(scope)`` is async and idempotent — same scope
    returns the same coordinator instance until the
    coordinator is evicted; eviction triggers a fresh
    construction on next ``get``.
  - LRU ordering: most-recently-accessed at the end of an
    ``OrderedDict``. On capacity overflow the leftmost
    entry is evicted and its ``stop()`` is awaited.
  - Concurrent gets for the same scope are serialized via
    a per-scope ``asyncio.Lock`` — no double-construction
    on contention.
  - ``drain()`` stops every cached coordinator and empties
    the pool. Used for graceful shutdown + tests.
  - ``stats()`` returns the operator-facing dict that Phase
    9.5 surfaces on ``/v1/system/ops-status``.

The pool is coordinator-class-agnostic. ``factory`` is any
no-arg callable that constructs a fresh coordinator whose
shape supports ``async attach_state(scope)``, ``async
start()``, ``async stop()``. ``BrainInspiredCoordinator``
satisfies this; tests use a tiny ``_FakeCoordinator``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Any, Callable, Dict


class CoordinatorPool:
    """LRU-bounded per-scope coordinator cache."""

    def __init__(
        self,
        factory: Callable[[], Any],
        capacity: int = 4,
    ) -> None:
        if capacity < 1:
            raise ValueError(f"capacity must be >= 1, got {capacity}")
        self._factory  = factory
        self._capacity = capacity
        # MRU at the end. dict preserves insertion order in
        # 3.7+; we explicitly move_to_end on access to
        # implement LRU.
        self._slots:   "OrderedDict[str, Any]" = OrderedDict()
        # Per-scope construction lock — guards against
        # racing concurrent gets for the same scope.
        self._scope_locks: Dict[str, asyncio.Lock] = {}
        # Cache-wide lock — guards _slots mutation +
        # eviction sequencing.
        self._lock = asyncio.Lock()
        # Telemetry
        self._hits      = 0
        self._misses    = 0
        self._evictions = 0

    # ------------------------------------------------------------ #
    # Public                                                       #
    # ------------------------------------------------------------ #

    async def get(self, scope: str) -> Any:
        """Return the (cached or freshly-constructed)
        coordinator for ``scope``. Marks it MRU on access.
        """
        # Hot path — already cached.
        async with self._lock:
            if scope in self._slots:
                self._hits += 1
                self._slots.move_to_end(scope)
                return self._slots[scope]

        # Cold path — needs construction. Per-scope lock so
        # concurrent gets for the SAME scope don't construct
        # twice. Other scopes can proceed in parallel.
        scope_lock = self._scope_lock(scope)
        async with scope_lock:
            # Re-check under the per-scope lock — a racer
            # may have constructed while we waited.
            async with self._lock:
                if scope in self._slots:
                    self._hits += 1
                    self._slots.move_to_end(scope)
                    return self._slots[scope]

            # Construct + walk lifecycle to RUNNING. Outside
            # the cache-wide lock so we don't block other
            # scopes' hot-path reads on construction latency.
            #
            # Real BrainInspiredCoordinator returns in
            # 'constructed' state and the lifecycle state
            # machine requires wire() → initialize_resources()
            # → attach_state() → start(). Test fakes that
            # don't have wire / initialize_resources are
            # tolerated via hasattr guards (Phase 9.2 unit
            # tests use a minimal FakeCoordinator).
            coordinator = self._factory()
            await self._walk_lifecycle_to_running(coordinator, scope)

            # Insert, evict if over capacity.
            evict_target = None
            async with self._lock:
                self._slots[scope] = coordinator
                self._slots.move_to_end(scope)
                self._misses += 1
                if len(self._slots) > self._capacity:
                    # popitem(last=False) → LRU.
                    evicted_scope, evict_target = (
                        self._slots.popitem(last=False)
                    )
                    self._evictions += 1
                    # Drop the per-scope lock for the
                    # evicted scope — it'll be re-created
                    # if/when that scope returns.
                    self._scope_locks.pop(evicted_scope, None)

            # Stop the evictee outside the cache-wide lock.
            if evict_target is not None:
                try:
                    await evict_target.stop()
                except Exception:
                    # Eviction failure must not block the
                    # caller from getting their new
                    # coordinator. Log via logger when one
                    # is wired in.
                    pass

            return coordinator

    async def swap_out(self, scope: str, work: Callable[[], Any]) -> Any:
        """Stop ``scope``'s coordinator (saving its state) and run ``work()`` while no new one can
        be built for it; the next ``get(scope)`` builds a fresh coordinator from whatever
        ``work()`` left on disk. Used to restore a scope from an archive."""
        async with self._scope_lock(scope):
            async with self._lock:
                victim = self._slots.pop(scope, None)
            if victim is not None:
                await victim.stop()
            return work()

    async def drain(self) -> None:
        """Stop every cached coordinator and empty the pool.
        Used for graceful shutdown + tests."""
        async with self._lock:
            victims = list(self._slots.values())
            self._slots.clear()
            self._scope_locks.clear()
        for c in victims:
            try:
                await c.stop()
            except Exception:
                pass

    def stats(self) -> Dict[str, int]:
        """Operator-facing telemetry for ops-status."""
        return {
            "capacity":  self._capacity,
            "size":      len(self._slots),
            "hits":      self._hits,
            "misses":    self._misses,
            "evictions": self._evictions,
        }

    # ------------------------------------------------------------ #
    # Internal                                                     #
    # ------------------------------------------------------------ #

    def _scope_lock(self, scope: str) -> asyncio.Lock:
        lock = self._scope_locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._scope_locks[scope] = lock
        return lock

    @staticmethod
    def _lifecycle_state(coordinator: Any) -> str | None:
        """Read ``coordinator._lifecycle_state`` if it's a real
        BrainInspiredCoordinator; return None for test fakes
        (which skip lifecycle gating)."""
        state = getattr(coordinator, "_lifecycle_state", None)
        if state is None:
            return None
        return getattr(state, "value", state)

    async def _walk_lifecycle_to_running(
        self, coordinator: Any, scope: str,
    ) -> None:
        """Drive a freshly-constructed coordinator to the
        RUNNING state for ``scope``. Mirrors
        ``MiddlewareAdapter._activate_scope_locked`` semantics:

            constructed → wire()             → wired
            wired       → initialize_resources() → resources_ready
            resources_ready → attach_state(scope) → attached
            attached    → start()            → running

        Idempotent across re-entry: if the coordinator
        already advanced through a step, the corresponding
        branch is skipped. Test fakes without these methods
        bypass the dance entirely (state == None) — they
        just need attach_state + start.
        """
        state = self._lifecycle_state(coordinator)
        if state is None:
            # Test fake — no lifecycle state machine.
            await coordinator.attach_state(scope)
            await coordinator.start()
            return

        if state == "constructed" and hasattr(coordinator, "wire"):
            coordinator.wire()
            state = self._lifecycle_state(coordinator) or state

        if state == "wired" and hasattr(coordinator, "initialize_resources"):
            coordinator.initialize_resources()
            state = self._lifecycle_state(coordinator) or state

        if state in ("resources_ready", "stopped"):
            await coordinator.attach_state(scope)
            state = self._lifecycle_state(coordinator) or state

        if state == "attached":
            await coordinator.start()
