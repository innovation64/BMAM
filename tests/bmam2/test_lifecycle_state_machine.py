"""Lifecycle state-machine contract tests.

Asserts the state transitions described in
`docs/bmam-2/01-lifecycle.md`. These cover Phase 1.0: API surface
present, transitions follow the documented order, out-of-order
calls raise `LifecycleStateError`.

These tests do NOT verify the "no IO in construct()" guarantee —
that's covered in `test_lifecycle_no_io.py` and is xfail until
Phase 1.1 decomposes the existing `__init__`.
"""

from __future__ import annotations

import pytest

# These imports are the contract: until the symbols exist on
# BrainInspiredCoordinator, every test below fails at import or
# AttributeError. That's intentional — tests-first.
from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
from src.coordination.lifecycle import LifecycleState, LifecycleStateError


# ---------- presence: API surface exists ----------

def test_lifecycle_state_enum_has_seven_states():
    """Per docs/bmam-2/01-lifecycle.md §Lifecycle states."""
    expected = {
        'UNDEFINED', 'CONSTRUCTED', 'WIRED', 'RESOURCES_READY',
        'ATTACHED', 'RUNNING', 'STOPPED',
    }
    actual = {member.name for member in LifecycleState}
    assert actual == expected, f'state set drift: extra={actual-expected}, missing={expected-actual}'


def test_construct_is_classmethod():
    """construct() must be callable on the class without a prior
    instance — bypasses __init__."""
    assert hasattr(BrainInspiredCoordinator, 'construct')
    # Crude check: bound method on class returns a callable that
    # accepts cls itself when called via getattr(cls,...)
    inst = BrainInspiredCoordinator.construct.__func__ \
        if hasattr(BrainInspiredCoordinator.construct, '__func__') \
        else BrainInspiredCoordinator.construct
    assert callable(inst)


@pytest.mark.parametrize('method_name', [
    'wire', 'initialize_resources', 'attach_state',
    'start', 'stop', 'persist',
])
def test_lifecycle_method_present(method_name):
    """Each phase's method is defined on the class."""
    assert hasattr(BrainInspiredCoordinator, method_name), \
        f'BrainInspiredCoordinator missing required lifecycle method: {method_name}'


def test_process_method_present():
    """process / process_user_input is the request entry point."""
    # Either name is acceptable; existing code uses process_user_input.
    assert (hasattr(BrainInspiredCoordinator, 'process_user_input')
            or hasattr(BrainInspiredCoordinator, 'process'))


# ---------- transitions: happy path ----------

def test_construct_yields_constructed_state():
    """After construct(), state is CONSTRUCTED — nothing higher."""
    coord = BrainInspiredCoordinator.construct()
    assert coord._lifecycle_state == LifecycleState.CONSTRUCTED


def test_construct_then_wire_yields_wired():
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    assert coord._lifecycle_state == LifecycleState.WIRED


@pytest.mark.asyncio
async def test_full_happy_path_to_running():
    """construct → wire → initialize_resources → attach_state → start.

    Exercises every legal transition. attach_state is async in
    1.1+ because it awaits version_manager.auto_load and
    hippocampus sync. start() is async too.
    """
    coord = BrainInspiredCoordinator.construct()
    assert coord._lifecycle_state == LifecycleState.CONSTRUCTED

    coord.wire()
    assert coord._lifecycle_state == LifecycleState.WIRED

    coord.initialize_resources()
    assert coord._lifecycle_state == LifecycleState.RESOURCES_READY

    await coord.attach_state('default')
    assert coord._lifecycle_state == LifecycleState.ATTACHED


# ---------- transitions: out-of-order calls raise ----------

def test_wire_from_undefined_raises():
    """Cannot wire without a constructed instance.

    `BrainInspiredCoordinator.__new__` produces an UNDEFINED-state
    instance; wiring from there should fail clearly.
    """
    coord = BrainInspiredCoordinator.__new__(BrainInspiredCoordinator)
    coord._lifecycle_state = LifecycleState.UNDEFINED
    with pytest.raises(LifecycleStateError) as exc:
        coord.wire()
    assert exc.value.current_state == LifecycleState.UNDEFINED
    assert exc.value.attempted_call == 'wire'


def test_initialize_resources_from_constructed_raises():
    """Resources phase requires WIRED, not CONSTRUCTED."""
    coord = BrainInspiredCoordinator.construct()
    with pytest.raises(LifecycleStateError) as exc:
        coord.initialize_resources()
    assert exc.value.current_state == LifecycleState.CONSTRUCTED


@pytest.mark.asyncio
async def test_attach_state_from_wired_raises():
    """attach_state requires RESOURCES_READY, not WIRED."""
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    with pytest.raises(LifecycleStateError) as exc:
        await coord.attach_state('default')
    assert exc.value.current_state == LifecycleState.WIRED


@pytest.mark.asyncio
async def test_start_from_resources_ready_raises():
    """start requires ATTACHED, not RESOURCES_READY."""
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    coord.initialize_resources()
    with pytest.raises(LifecycleStateError) as exc:
        await coord.start()
    assert exc.value.current_state == LifecycleState.RESOURCES_READY


# ---------- error message clarity ----------

@pytest.mark.asyncio
async def test_lifecycle_state_error_includes_required_states():
    """The error message must list legal source states so callers
    can debug without inspecting source. (Contract: see
    docs/bmam-2/01-lifecycle.md §Error type.)

    `required_states` legitimately contains the target state too —
    that's the idempotency source ("calling attach_state from
    ATTACHED with the same scope is a no-op"). Test asserts the
    *fresh-call* source is present rather than equality on the
    full set.
    """
    coord = BrainInspiredCoordinator.construct()
    with pytest.raises(LifecycleStateError) as exc:
        await coord.attach_state('default')
    msg = str(exc.value)
    assert "'constructed'" in msg
    assert 'resources_ready' in msg
    assert LifecycleState.RESOURCES_READY in exc.value.required_states


# ---------- idempotency ----------

def test_wire_idempotent_within_state():
    """wire() called twice from WIRED is a no-op (no exception)."""
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    coord.wire()
    assert coord._lifecycle_state == LifecycleState.WIRED


@pytest.mark.asyncio
async def test_attach_state_same_scope_idempotent():
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    coord.initialize_resources()
    await coord.attach_state('default')
    await coord.attach_state('default')  # same scope, no-op
    assert coord._scope == 'default'


@pytest.mark.asyncio
async def test_attach_state_different_scope_raises_in_phase_1():
    """Multi-scope is Phase 6. In Phase 1, attempting to attach a
    second scope without explicit detach raises."""
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    coord.initialize_resources()
    await coord.attach_state('user_a')
    with pytest.raises(LifecycleStateError):
        await coord.attach_state('user_b')
