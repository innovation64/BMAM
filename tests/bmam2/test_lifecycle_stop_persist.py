"""stop / persist contract tests.

Phase 1.0 covers state-machine semantics; the stronger
"stop → persist → reload reproduces state" guarantee is xfail until
Phase 1.1.
"""

from __future__ import annotations

import pytest

from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
from src.coordination.lifecycle import LifecycleState, LifecycleStateError


# ---------- Phase 1.0: state transitions only ----------

@pytest.mark.asyncio
async def test_stop_transitions_running_to_stopped():
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    assert coord._lifecycle_state == LifecycleState.RUNNING

    await coord.stop()
    assert coord._lifecycle_state == LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_stop_idempotent():
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.stop()  # no exception
    assert coord._lifecycle_state == LifecycleState.STOPPED


def test_persist_from_wired_state_raises():
    """persist() requires scope to be loaded (ATTACHED+); WIRED
    has no scope so should raise."""
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    with pytest.raises(LifecycleStateError):
        coord.persist()


@pytest.mark.asyncio
async def test_persist_does_not_change_state():
    """persist() writes to disk but does not alter lifecycle
    state. (Caller decides whether to follow with start() again.)
    """
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    state_before = coord._lifecycle_state
    coord.persist()
    assert coord._lifecycle_state == state_before


# ---------- Phase 1.1 ----------

@pytest.mark.asyncio
async def test_resume_matches_pre_persist_state():
    """Round-trip: process → stop → persist → reload → state matches.

    With Phase 1.1, `wire()` actually builds the object graph and
    `attach_state()` actually loads scope state via
    version_manager.auto_load + hippocampus sync. The new chain
    construct → wire → initialize_resources → attach_state
    therefore produces a coordinator whose brain regions mirror
    the persisted snapshot — same coarse signal as the legacy
    instance.
    """
    coord1 = BrainInspiredCoordinator()
    await coord1.initialize()
    await coord1.process_user_input(
        'remember this fact',
        context={'skip_memory_store': False},
    )
    await coord1.stop()
    coord1.persist()

    coord2 = BrainInspiredCoordinator.construct()
    coord2.wire()
    coord2.initialize_resources()
    await coord2.attach_state('default')
    # Coarse equality: both hippocampi populated to the same size.
    # Tighter structural equality is a Phase 1.2 / Phase 5
    # (event-sourcing) concern.
    n1 = len(getattr(coord1.hippocampus, 'memories', []))
    n2 = len(getattr(coord2.hippocampus, 'memories', []))
    assert n1 == n2, f'pre-persist {n1} memories, post-attach {n2}'
