"""Cache invalidation contract tests (Phase 6.1).

Locks L3 from docs/bmam-2/06-namespace-isolation.md:

  - every wired agent's clear_caches() runs on attach_state(scope)
  - same-scope re-attach also clears (no optimised skip path)
  - legacy agent without clear_caches() does not crash but logs
    a warning, so the agent-by-agent migration in 6.2/6.3 can
    ship one agent at a time

Plus the load-bearing missing-scope guard:
  - coord.scope_paths raises ScopeNotAttachedError before
    attach_state has run

All tests fail until commit 6.3 lands the
_invalidate_in_memory_caches hook in attach_state.
"""

from __future__ import annotations

from typing import List

import pytest


# ---------- helpers ----------

class _FakeAgent:
    """Records every clear_caches() invocation."""

    def __init__(self) -> None:
        self.clear_calls = 0

    def clear_caches(self) -> None:
        self.clear_calls += 1


class _LegacyAgent:
    """Has no clear_caches() method — represents an unmigrated agent."""

    def __init__(self) -> None:
        self.touched = False


async def _new_coord():
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    return coord


# ---------- ScopeNotAttachedError on coordinator ----------

def test_coordinator_scope_paths_raises_before_attach():
    """Pinned in 6.1 per user instruction: missing-scope must be
    loud at the API surface, not silent via a 'or default'
    fallback."""
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    from src.coordination.scope_paths import ScopeNotAttachedError
    coord = BrainInspiredCoordinator.construct()
    with pytest.raises(ScopeNotAttachedError):
        _ = coord.scope_paths


@pytest.mark.asyncio
async def test_coordinator_scope_paths_resolves_after_attach():
    coord = await _new_coord()
    # After initialize() (legacy path → attach_state('default'))
    # scope_paths must be a real ScopePathResolver bound to the
    # current scope.
    sp = coord.scope_paths
    assert sp is not None
    assert sp.scope_id == (coord._scope or 'default')


# ---------- clear_caches() on attach_state ----------

@pytest.mark.asyncio
async def test_attach_state_invokes_clear_caches_on_each_agent():
    """Replace each scope-dependent agent with a _FakeAgent and
    assert that re-attaching the scope calls clear_caches() on
    every replaced agent exactly once.
    """
    coord = await _new_coord()
    # Stop, then swap agents, then re-attach. Stop drops the
    # ATTACHED state so attach_state() can run again on the same
    # scope.
    await coord.stop()

    fakes: List[_FakeAgent] = []
    for attr in (
        'hippocampus', 'temporal_lobe', 'amygdala',
        'prefrontal_storage', 'basal_ganglia',
    ):
        fake = _FakeAgent()
        setattr(coord, attr, fake)
        fakes.append(fake)

    # Phase 1 lifecycle: STOPPED → ATTACHED requires only
    # attach_state. (The lifecycle table allows STOPPED → ATTACHED
    # for scope rebinding.)
    await coord.attach_state(coord._scope or 'default')

    for f in fakes:
        assert f.clear_calls == 1, (
            f'expected one clear_caches() per agent on attach; got {f.clear_calls}'
        )


@pytest.mark.asyncio
async def test_same_scope_reattach_still_clears(monkeypatch):
    """Per L3 doc revision: same-scope attach is NOT a no-op.
    The simplest reliable rule is "clear unconditionally"; an
    optimiser that detects "nothing changed" risks silently
    surviving across a real scope change.
    """
    coord = await _new_coord()
    scope = coord._scope or 'default'
    await coord.stop()

    fake = _FakeAgent()
    coord.hippocampus = fake

    # First attach to scope.
    await coord.attach_state(scope)
    first = fake.clear_calls
    assert first == 1

    # Second attach to the SAME scope (after stop).
    await coord.stop()
    await coord.attach_state(scope)
    assert fake.clear_calls == first + 1, (
        'same-scope re-attach must still clear (simple is reliable)'
    )


@pytest.mark.asyncio
async def test_legacy_agent_without_clear_caches_does_not_crash(caplog):
    """An agent without clear_caches() must NOT block attach_state.
    The 6.3 wiring should log a warning naming the agent so the
    migration can fix one agent at a time."""
    import logging
    coord = await _new_coord()
    await coord.stop()

    coord.hippocampus = _LegacyAgent()  # no clear_caches method

    # bmam2/conftest.py silences `src` loggers down to CRITICAL for
    # readable test output; bind caplog explicitly to that logger so
    # WARNING records propagate to the capture handler.
    with caplog.at_level(logging.WARNING, logger='src'):
        # Must not raise.
        await coord.attach_state(coord._scope or 'default')

    # A warning should mention either 'clear_caches' or the
    # offending attribute. Loose match — Phase 6.3 picks the
    # exact wording.
    msgs = ' '.join(rec.getMessage() for rec in caplog.records)
    assert 'clear_caches' in msgs or 'hippocampus' in msgs, (
        f'no warning logged about missing clear_caches; '
        f'caplog={[r.getMessage() for r in caplog.records]}'
    )


# ---------- cross-scope rebinding (sequential) ----------

@pytest.mark.asyncio
async def test_attach_to_different_scope_clears_then_rebinds():
    """attach_state(B) after attach_state(A) must clear A's
    in-memory caches before serving requests under B. Phase 6
    Q4 requires sequential — this tests stop+attach+stop+attach,
    not concurrent attach.
    """
    coord = await _new_coord()
    await coord.stop()

    fake = _FakeAgent()
    coord.hippocampus = fake

    # Attach to scope alpha.
    await coord.attach_state('alpha')
    assert fake.clear_calls == 1
    assert coord._scope == 'alpha'
    assert coord.scope_paths.scope_id == 'alpha'

    # Stop + re-attach to a different scope.
    await coord.stop()
    await coord.attach_state('beta')
    assert fake.clear_calls == 2, (
        'cross-scope re-attach must invoke clear_caches a second time'
    )
    assert coord._scope == 'beta'
    assert coord.scope_paths.scope == 'beta'
