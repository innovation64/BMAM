"""BMAM-2 Phase 1 — lifecycle state machine.

Contract: ``docs/bmam-2/01-lifecycle.md``.

This module owns the LifecycleState enum and the LifecycleStateError
exception. The state-transition methods live on
``BrainInspiredCoordinator`` (see brain_coordinator_refactored.py)
because the transitions affect coordinator-owned objects.

Phase 1.0 scope: API surface + state machine. Existing ``__init__``
keeps doing all the eager work; it sets state to WIRED at the end so
``initialize()`` continues to drive the rest of the chain. Decomposing
``__init__`` itself is Phase 1.1.
"""

from __future__ import annotations

from enum import Enum
from typing import Iterable


class LifecycleState(Enum):
    """Seven legal lifecycle states.

    Order matters — see the diagram in
    ``docs/bmam-2/01-lifecycle.md`` §Lifecycle states. A coordinator
    can only enter each state from specific predecessors; see
    ``LEGAL_TRANSITIONS`` below.
    """
    UNDEFINED        = 'undefined'
    CONSTRUCTED      = 'constructed'
    WIRED            = 'wired'
    RESOURCES_READY  = 'resources_ready'
    ATTACHED         = 'attached'
    RUNNING          = 'running'
    STOPPED          = 'stopped'


# Map of phase-method-name -> set of states it can be called from.
# Keep this declarative so the state machine is auditable from one
# place rather than scattered across the coordinator.
LEGAL_TRANSITIONS = {
    'wire':                 {LifecycleState.CONSTRUCTED, LifecycleState.WIRED},
    'initialize_resources': {LifecycleState.WIRED, LifecycleState.RESOURCES_READY},
    # Phase 6.3: STOPPED -> ATTACHED allowed for sequential
    # multi-scope re-attach (attach A, stop, attach B). stop()
    # cancels runtime loops + drops scope_paths, but agents stay
    # wired and resources stay open, so a re-attach is cheap.
    'attach_state':         {
        LifecycleState.RESOURCES_READY,
        LifecycleState.ATTACHED,
        LifecycleState.STOPPED,
    },
    'start':                {LifecycleState.ATTACHED, LifecycleState.RUNNING},
    # Phase 6.3: stop is idempotent and may be called from any
    # post-RESOURCES_READY state. ATTACHED -> STOPPED supports
    # the sequential multi-scope flow (attach A, stop, attach B).
    'stop':                 {
        LifecycleState.ATTACHED,
        LifecycleState.RUNNING,
        LifecycleState.STOPPED,
    },
    # persist permits any state where a scope is attached; tests
    # should also accept RUNNING and STOPPED.
    'persist':              {LifecycleState.ATTACHED, LifecycleState.RUNNING, LifecycleState.STOPPED},
    # process_user_input requires RUNNING.
    'process':              {LifecycleState.RUNNING},
}


class LifecycleStateError(RuntimeError):
    """Raised when a lifecycle method is called from an incompatible
    state.

    The exception carries enough context for a caller to debug
    without inspecting source: which call was attempted, what state
    we were in, and what states would have been acceptable.
    """

    def __init__(
        self,
        current_state: LifecycleState,
        attempted_call: str,
        required_states: Iterable[LifecycleState],
    ) -> None:
        self.current_state = current_state
        self.attempted_call = attempted_call
        # Copy to a list so callers can iterate / index without
        # worrying about set ordering.
        self.required_states = list(required_states)
        msg = (
            f"Cannot call {attempted_call} from state "
            f"{current_state.value!r}; "
            f"required: {[s.value for s in self.required_states]!r}"
        )
        super().__init__(msg)


def assert_state(
    current: LifecycleState,
    method: str,
    legal: Iterable[LifecycleState],
) -> None:
    """Convenience: raise LifecycleStateError if current ∉ legal."""
    legal_list = list(legal)
    if current not in legal_list:
        raise LifecycleStateError(current, method, legal_list)
