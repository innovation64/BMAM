"""Legacy compatibility tests.

Patterns A and B from `docs/bmam-2/01-lifecycle.md §Backward
compatibility` must keep working without changes to calling code.
These tests guard against any Phase 1 change that would break
existing callers (the LoCoMo benchmark runner, AURA's
BMAMMemory adapter, etc.).
"""

from __future__ import annotations

import pytest

from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
from src.coordination.lifecycle import LifecycleState


@pytest.mark.asyncio
async def test_legacy_init_then_initialize_drives_to_running():
    """Pattern B from the contract.

        coord = BrainInspiredCoordinator()
        await coord.initialize()

    After this sequence the coordinator must reach RUNNING and
    every existing attribute name (`agents`, `memory_system`,
    `message_bus`, ...) must still be present on the instance.
    """
    coord = BrainInspiredCoordinator()
    await coord.initialize()

    # Lifecycle state must reach RUNNING; legacy code never names
    # the state but downstream tests for it being process-ready
    # depend on this.
    assert coord._lifecycle_state == LifecycleState.RUNNING

    # Existing attribute surface preserved — these names are
    # consumed by the LoCoMo runner and the audit branch's
    # diagnostic probes.
    for attr in ('agents', 'memory_system', 'message_bus_manager',
                'metrics_collector', 'is_running'):
        assert hasattr(coord, attr), \
            f'legacy attribute lost on coordinator: {attr}'


@pytest.mark.asyncio
async def test_legacy_init_does_not_break_when_called_twice():
    """Calling initialize() twice should not error out (idempotent)."""
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    state_after_first = coord._lifecycle_state
    await coord.initialize()
    assert coord._lifecycle_state == state_after_first


@pytest.mark.asyncio
async def test_process_user_input_works_after_legacy_init():
    """The whole point of init is that process_user_input works
    afterward. Trivial query, just check no exception.

    This is the smoke-bar for Phase 1.0: any change that breaks
    this fails the acceptance gate."""
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    result = await coord.process_user_input(
        'hello',
        context={'skip_memory_store': True},
    )
    # ProcessingResult or similar — at minimum it's not None and
    # carries a `.response` field.
    assert result is not None
    assert hasattr(result, 'response')
