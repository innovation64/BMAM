"""Phase 9.2 red tests — CoordinatorPool contract.

Locks the design from ``docs/bmam-2/09-concurrent-coordinator.md``
Option A: an in-process per-scope coordinator pool with LRU
eviction. Capacity-bounded, isolated, idempotent.

Tests use a tiny FakeCoordinator that implements the
lifecycle surface (``attach_state`` / ``start`` / ``stop``)
the pool actually depends on — the real
``BrainInspiredCoordinator`` is too heavy for unit-layer
TDD. The pool's contract should be agnostic to the
coordinator class; only the lifecycle methods are required.

This file is RED until ``src.coordination.coordinator_pool``
exists with the contract below. Phase 9.3 implements it;
Phase 9.4 wires it into MiddlewareAdapter.
"""

from __future__ import annotations

import asyncio
from typing import Any, List, Optional

import pytest


# --------------------------------------------------------------------- #
# FakeCoordinator — lifecycle surface only                              #
# --------------------------------------------------------------------- #

class _FakeCoordinator:
    """Minimal coordinator surface: tracks lifecycle calls
    + carries a scope tag so isolation tests can verify
    cross-scope contamination doesn't happen."""

    construction_count = 0

    def __init__(self) -> None:
        _FakeCoordinator.construction_count += 1
        self.attached_scope: Optional[str] = None
        self.started = False
        self.stopped = False
        # Per-scope write log — populated when the pool
        # routes a write through this instance.
        self.writes: List[str] = []

    async def attach_state(self, scope: str) -> None:
        self.attached_scope = scope

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True
        self.started = False

    # A test affordance — pool callers route content writes
    # through this so tests can verify isolation.
    async def write(self, content: str) -> None:
        self.writes.append(content)


@pytest.fixture(autouse=True)
def _reset_fake_counter():
    _FakeCoordinator.construction_count = 0
    yield
    _FakeCoordinator.construction_count = 0


# --------------------------------------------------------------------- #
# 1. Capacity + LRU eviction                                            #
# --------------------------------------------------------------------- #

class TestCapacity:
    @pytest.mark.asyncio
    async def test_under_capacity_keeps_all_alive(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=3,
        )
        c1 = await pool.get("alice")
        c2 = await pool.get("bob")
        c3 = await pool.get("carol")
        # All three alive; none stopped.
        assert not c1.stopped
        assert not c2.stopped
        assert not c3.stopped

    @pytest.mark.asyncio
    async def test_over_capacity_evicts_lru(self):
        # capacity=2. alice → bob → alice (touched, MRU) →
        # carol forces eviction. bob is LRU at that point.
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=2,
        )
        c_alice = await pool.get("alice")
        c_bob   = await pool.get("bob")
        # Touch alice — makes alice MRU, bob LRU.
        _    = await pool.get("alice")
        c_carol = await pool.get("carol")
        # Bob should be evicted and stopped.
        assert c_bob.stopped is True
        # Alice + Carol still alive.
        assert not c_alice.stopped
        assert not c_carol.stopped

    @pytest.mark.asyncio
    async def test_evicted_scope_reconstructs_on_re_get(self):
        # After eviction, calling .get(scope) again must
        # build a FRESH coordinator (not return the
        # stopped one).
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=1,
        )
        c1 = await pool.get("alice")
        _  = await pool.get("bob")  # evicts alice
        c2 = await pool.get("alice")  # rebuilds
        assert c1 is not c2
        assert c1.stopped is True
        assert c2.stopped is False


# --------------------------------------------------------------------- #
# 2. Identity — same scope returns the same instance                    #
# --------------------------------------------------------------------- #

class TestIdentity:
    @pytest.mark.asyncio
    async def test_same_scope_same_instance(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=4,
        )
        c1 = await pool.get("alice")
        c2 = await pool.get("alice")
        c3 = await pool.get("alice")
        assert c1 is c2 is c3
        # Only one underlying construction.
        assert _FakeCoordinator.construction_count == 1

    @pytest.mark.asyncio
    async def test_different_scopes_different_instances(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=4,
        )
        c_alice = await pool.get("alice")
        c_bob   = await pool.get("bob")
        assert c_alice is not c_bob
        assert c_alice.attached_scope == "alice"
        assert c_bob.attached_scope   == "bob"

    @pytest.mark.asyncio
    async def test_concurrent_get_same_scope_single_construction(self):
        # Two concurrent .get("alice") calls must NOT
        # double-construct. The pool must serialize
        # construction per-scope.
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=4,
        )
        c1, c2 = await asyncio.gather(
            pool.get("alice"),
            pool.get("alice"),
        )
        assert c1 is c2
        assert _FakeCoordinator.construction_count == 1


# --------------------------------------------------------------------- #
# 3. Lifecycle — start / stop on get / evict                            #
# --------------------------------------------------------------------- #

class TestLifecycle:
    @pytest.mark.asyncio
    async def test_get_runs_attach_then_start(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=2,
        )
        c = await pool.get("alice")
        assert c.attached_scope == "alice"
        assert c.started is True

    @pytest.mark.asyncio
    async def test_evict_runs_stop(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=1,
        )
        c_alice = await pool.get("alice")
        _       = await pool.get("bob")  # evicts alice
        assert c_alice.stopped is True
        assert c_alice.started is False  # stop flipped it

    @pytest.mark.asyncio
    async def test_drain_stops_everything(self):
        # drain() is the test/shutdown hook: stops every
        # cached coordinator and empties the dict.
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=4,
        )
        c_alice = await pool.get("alice")
        c_bob   = await pool.get("bob")
        await pool.drain()
        assert c_alice.stopped is True
        assert c_bob.stopped   is True
        # A subsequent .get builds fresh.
        c_alice_again = await pool.get("alice")
        assert c_alice_again is not c_alice


# --------------------------------------------------------------------- #
# 4. Isolation — cross-scope writes don't bleed                         #
# --------------------------------------------------------------------- #

class TestIsolation:
    @pytest.mark.asyncio
    async def test_writes_stay_per_scope(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=2,
        )
        c_alice = await pool.get("alice")
        c_bob   = await pool.get("bob")
        await c_alice.write("alice's secret")
        await c_bob.write("bob's secret")
        # Each coordinator carries only its own writes.
        assert c_alice.writes == ["alice's secret"]
        assert c_bob.writes   == ["bob's secret"]


# --------------------------------------------------------------------- #
# 5. Telemetry — ops-status pool block                                  #
# --------------------------------------------------------------------- #

class TestTelemetry:
    @pytest.mark.asyncio
    async def test_stats_reports_pool_state(self):
        # Phase 9.5: ops-status gets a coordinator_pool
        # block. The pool exposes the data via .stats().
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=3,
        )
        _ = await pool.get("alice")
        _ = await pool.get("bob")
        s = pool.stats()
        # Locked top-level keys for the ops-status surface.
        for k in ("capacity", "size", "hits", "misses", "evictions"):
            assert k in s, f"missing {k!r} in {s!r}"
        assert s["capacity"]   == 3
        assert s["size"]       == 2
        assert s["misses"]     == 2  # two fresh constructions
        assert s["evictions"]  == 0  # under capacity

    @pytest.mark.asyncio
    async def test_stats_counts_hits(self):
        from src.coordination.coordinator_pool import CoordinatorPool
        pool = CoordinatorPool(
            factory=_FakeCoordinator, capacity=3,
        )
        _ = await pool.get("alice")
        _ = await pool.get("alice")  # hit
        _ = await pool.get("alice")  # hit
        assert pool.stats()["hits"]   == 2
        assert pool.stats()["misses"] == 1
