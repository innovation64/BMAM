"""PlasticitySignal passive emit contract (Phase 3.2).

Asserts the locked emit boundary:

  - apply_feedback emits exactly one signal AFTER the legacy
    routing-weight update, with source=USER by default and
    source=EVALUATOR when context flags it.
  - record_low_confidence_decision emits exactly one signal
    with source=HEURISTIC and reliability=0.3, but ONLY when the
    underlying low-confidence guard fires (confidence < 0.5).
  - signal_log lifecycle: opens in attach_state(scope), closes
    in stop().
  - emit failures are swallowed and never break the legacy path.

Phase 3.2 explicitly does NOT consume signals anywhere — these
are passive observations only. Phase 3.3 will design consumption.
"""

from __future__ import annotations

import pytest


# ---------- helpers ----------

async def _new_coord():
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    return coord


# ---------- coordinator wiring ----------

@pytest.mark.asyncio
async def test_initialize_legacy_path_opens_signal_log():
    coord = await _new_coord()
    assert coord.signal_log is not None
    assert coord.signal_log.is_open


@pytest.mark.asyncio
async def test_stop_closes_signal_log():
    coord = await _new_coord()
    assert coord.signal_log.is_open
    await coord.stop()
    assert not coord.signal_log.is_open


# ---------- apply_feedback emit ----------

@pytest.mark.asyncio
async def test_apply_feedback_emits_one_signal():
    from src.coordination.plasticity_signal import (
        SignalSource, TargetKind,
    )
    coord = await _new_coord()
    before = len(coord.signal_log.read_all())

    await coord.apply_feedback(
        query_type='factual',
        reward_signal=1.0,
        query='who painted X?',
    )

    after = coord.signal_log.read_all()
    assert len(after) == before + 1, (
        f'expected one new signal, got {len(after) - before}'
    )
    s = after[-1]
    assert s.source == SignalSource.USER  # default when no evaluator flag
    assert s.target.kind == TargetKind.ROUTE
    assert s.target.id == 'factual'
    # reward 1.0 (full positive) maps to polarity > 0
    assert s.polarity > 0
    # USER source allows reliability > 0.5
    assert s.reliability > 0.5


@pytest.mark.asyncio
async def test_apply_feedback_negative_reward_yields_negative_polarity():
    coord = await _new_coord()
    await coord.apply_feedback(
        query_type='temporal',
        reward_signal=0.0,
        query='when did Y happen?',
    )
    s = coord.signal_log.read_all()[-1]
    assert s.polarity < 0


@pytest.mark.asyncio
async def test_apply_feedback_evaluator_context_emits_evaluator_source():
    """Per docs/bmam-2/03-trace.md §PlasticitySignal: when feedback
    arrives from an automated evaluator (e.g. LoCoMo grading), the
    source must be EVALUATOR, not USER. Phase 3.3 will weight these
    differently."""
    from src.coordination.plasticity_signal import SignalSource
    coord = await _new_coord()
    await coord.apply_feedback(
        query_type='factual',
        reward_signal=1.0,
        query='q',
        context={'source': 'evaluator'},
    )
    s = coord.signal_log.read_all()[-1]
    assert s.source == SignalSource.EVALUATOR


@pytest.mark.asyncio
async def test_apply_feedback_routes_through_consume_signal():
    """Phase 3.3b-finish — apply_feedback now goes through the
    audit-bound consumer rather than calling update_type_weight
    directly. This test pins the new contract: consume_signal must
    be invoked exactly once, with a signal whose target matches the
    feedback's query_type. The legacy direct path is gone (and the
    strict-mode guard would reject it anyway).
    """
    coord = await _new_coord()
    rm = coord.routing_manager
    if rm is None or not hasattr(rm, 'consume_signal'):
        pytest.skip('routing_manager.consume_signal unavailable')
    seen = []

    real = rm.consume_signal

    def _wrap(signal):
        seen.append(signal)
        return real(signal)

    rm.consume_signal = _wrap  # type: ignore[assignment]
    try:
        await coord.apply_feedback(
            query_type='factual', reward_signal=1.0, query='q',
        )
    finally:
        rm.consume_signal = real  # type: ignore[assignment]

    assert len(seen) == 1, (
        f'expected consume_signal called exactly once, got {len(seen)}'
    )
    signal = seen[0]
    assert signal.target.id == 'factual'


# ---------- record_low_confidence_decision emit ----------

@pytest.mark.asyncio
async def test_record_low_confidence_emits_heuristic_signal():
    from src.coordination.plasticity_signal import SignalSource
    coord = await _new_coord()
    before = len(coord.signal_log.read_all())

    await coord.record_low_confidence_decision(
        query='ambiguous query',
        confidence=0.2,
        analysis='router unsure between temporal and factual',
    )

    after = coord.signal_log.read_all()
    assert len(after) == before + 1
    s = after[-1]
    assert s.source == SignalSource.HEURISTIC
    assert s.reliability == 0.3  # locked HEURISTIC cap value
    # Low confidence is a negative observation by construction.
    assert s.polarity <= 0


@pytest.mark.asyncio
async def test_record_low_confidence_does_not_emit_when_above_threshold():
    """The existing guard is `if confidence < 0.5`. The signal
    emit must respect the same guard — high-confidence decisions
    are not interesting plasticity signal sources."""
    coord = await _new_coord()
    before = len(coord.signal_log.read_all())

    await coord.record_low_confidence_decision(
        query='clear query',
        confidence=0.9,
        analysis='router confident',
    )

    after = coord.signal_log.read_all()
    assert len(after) == before, 'no signal when confidence >= 0.5'


# ---------- emit failure isolation ----------

@pytest.mark.asyncio
async def test_signal_log_append_failure_does_not_break_apply_feedback(monkeypatch):
    coord = await _new_coord()

    def _broken_append(signal):
        raise OSError('disk gone')

    monkeypatch.setattr(coord.signal_log, 'append', _broken_append)
    result = await coord.apply_feedback(
        query_type='factual', reward_signal=1.0, query='q',
    )
    # Legacy contract: apply_feedback returns a status dict with
    # 'status': 'applied'. Signal failure must not change that.
    assert isinstance(result, dict)
    assert result.get('status') == 'applied'


@pytest.mark.asyncio
async def test_signal_log_append_failure_does_not_break_low_confidence(monkeypatch):
    coord = await _new_coord()

    def _broken_append(signal):
        raise OSError('disk gone')

    monkeypatch.setattr(coord.signal_log, 'append', _broken_append)
    # Should not raise.
    await coord.record_low_confidence_decision(
        query='q', confidence=0.2, analysis='unsure',
    )
