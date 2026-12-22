"""ExecutionTrace lifecycle contract on the coordinator (Phase 3.1).

Asserts the passive-observer contract from docs/bmam-2/03-trace.md:

    construct           trace_log = None
    wire                trace_log placeholder created
    initialize_resources mkdir -p data/traces
    attach_state(scope) trace_log opens <root>/<scope>/<date>/traces.jsonl
    process_user_input  emits exactly one trace per call
                        (SUCCESS / ERROR / TIMEOUT)
    stop                trace_log.close()

All trace tests are red until commit 3 lands the implementation.
The contract is binding: a trace is the byproduct of every request,
visible in the scope log after the call returns, with no impact on
the user-facing answer if the trace persistence itself fails.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest


# ---------- helpers ----------

async def _new_coord():
    """Default lifecycle: legacy `BrainInspiredCoordinator()` + initialize().

    Phase 3.1 contract requires this path to wire trace_log and open
    the scoped file just like the bus.
    """
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    return coord


# ---------- coordinator wiring ----------

def test_construct_has_no_trace_log():
    """Per §03-trace lifecycle table, construct() must not open a log."""
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator.construct()
    # Either attribute missing, or present but unattached.
    log = getattr(coord, 'trace_log', None)
    if log is not None:
        is_open = getattr(log, 'is_open', False)
        assert not is_open, 'construct() must not open trace file'


@pytest.mark.asyncio
async def test_initialize_legacy_path_opens_trace_log():
    coord = await _new_coord()
    assert coord.trace_log is not None
    assert coord.trace_log.is_open


@pytest.mark.asyncio
async def test_stop_closes_trace_log():
    coord = await _new_coord()
    assert coord.trace_log.is_open
    await coord.stop()
    assert not coord.trace_log.is_open


# ---------- one trace per request ----------

@pytest.mark.asyncio
async def test_process_user_input_writes_exactly_one_trace():
    coord = await _new_coord()
    before = len(coord.trace_log.read_all())
    await coord.process_user_input(
        'hello',
        context={'skip_memory_store': True},
    )
    after = coord.trace_log.read_all()
    assert len(after) == before + 1, (
        f'expected exactly one new trace, got {len(after) - before}'
    )


@pytest.mark.asyncio
async def test_two_calls_produce_distinct_request_ids():
    coord = await _new_coord()
    await coord.process_user_input('q1', context={'skip_memory_store': True})
    await coord.process_user_input('q2', context={'skip_memory_store': True})
    traces = coord.trace_log.read_all()
    assert len(traces) >= 2
    last_two = traces[-2:]
    assert last_two[0].request_id != last_two[1].request_id


@pytest.mark.asyncio
async def test_trace_scope_matches_coordinator_scope():
    coord = await _new_coord()
    await coord.process_user_input('hello', context={'skip_memory_store': True})
    trace = coord.trace_log.read_all()[-1]
    assert trace.scope == (coord._scope or 'default')


@pytest.mark.asyncio
async def test_trace_query_matches_user_input():
    coord = await _new_coord()
    await coord.process_user_input(
        'who painted the bridge?',
        context={'skip_memory_store': True},
    )
    trace = coord.trace_log.read_all()[-1]
    assert 'painted the bridge' in trace.query


@pytest.mark.asyncio
async def test_trace_started_before_ended():
    coord = await _new_coord()
    await coord.process_user_input('hi', context={'skip_memory_store': True})
    trace = coord.trace_log.read_all()[-1]
    assert trace.ended_at >= trace.started_at


# ---------- agents_involved sourced from contextvar ----------

@pytest.mark.asyncio
async def test_trace_records_agents_involved_from_contextvar():
    """Phase 3.1 reuses the existing _request_agent_trace ContextVar
    so agents_involved on the trace mirrors what the coordinator
    already produces in ProcessingResult. We do not assert specific
    agent names (they vary by routing), only that the trace's list
    matches the result's list — the same source of truth."""
    coord = await _new_coord()
    result = await coord.process_user_input(
        'hello',
        context={'skip_memory_store': True},
    )
    trace = coord.trace_log.read_all()[-1]
    # The coordinator may default to ['conversation'] when nothing
    # matched; either both are empty/default, or both share members.
    assert set(trace.agents_involved) == set(result.agents_involved or []) or (
        # tolerate the 'conversation' fallback which is added at
        # ProcessingResult build time but may not be in the contextvar
        set(trace.agents_involved).issubset(set(result.agents_involved or []))
        or set(result.agents_involved or []).issubset(set(trace.agents_involved))
    )


# ---------- status: SUCCESS / ERROR / TIMEOUT ----------

@pytest.mark.asyncio
async def test_status_success_on_normal_return():
    from src.coordination.execution_trace import TraceStatus
    coord = await _new_coord()
    await coord.process_user_input('hello', context={'skip_memory_store': True})
    trace = coord.trace_log.read_all()[-1]
    assert trace.status == TraceStatus.SUCCESS


@pytest.mark.asyncio
async def test_status_error_when_impl_raises(monkeypatch):
    """If the inner pipeline raises, the trace must still be written
    with status=ERROR and the error message captured. The exception
    is allowed to propagate to the caller — Phase 3.1 does NOT
    swallow request errors, it only observes them."""
    from src.coordination.execution_trace import TraceStatus
    coord = await _new_coord()

    async def _boom(self, user_input, context=None):
        raise RuntimeError('synthetic failure')

    monkeypatch.setattr(
        type(coord),
        '_process_user_input_impl',
        _boom,
    )

    with pytest.raises(RuntimeError):
        await coord.process_user_input(
            'will_fail',
            context={'skip_memory_store': True},
        )

    trace = coord.trace_log.read_all()[-1]
    assert trace.status == TraceStatus.ERROR
    assert any('synthetic failure' in e for e in trace.errors)


@pytest.mark.asyncio
async def test_status_timeout_on_asyncio_timeout(monkeypatch):
    """The existing wait_for branch returns a fallback ProcessingResult
    on timeout; the trace must record status=TIMEOUT for that path."""
    from src.coordination.execution_trace import TraceStatus
    coord = await _new_coord()

    async def _slow(self, user_input, context=None):
        await asyncio.sleep(5.0)
        raise AssertionError('should have been cancelled')

    monkeypatch.setattr(
        type(coord),
        '_process_user_input_impl',
        _slow,
    )
    # CoordinatorConfig is a frozen dataclass, so we override the
    # getter inside the coordinator module to return a stub config
    # with a tiny timeout for this one call.
    import dataclasses
    from src.core import config as core_config_module
    from src.coordination import brain_coordinator_refactored as bcr
    real_cfg = core_config_module.get_config()
    fast_coord_cfg = dataclasses.replace(
        real_cfg.coordinator, request_timeout=0.05
    )
    fast_full_cfg = dataclasses.replace(real_cfg, coordinator=fast_coord_cfg)
    monkeypatch.setattr(bcr, 'get_core_config', lambda: fast_full_cfg)

    result = await coord.process_user_input(
        'will_timeout',
        context={'skip_memory_store': True},
    )

    assert result.success is False
    trace = coord.trace_log.read_all()[-1]
    assert trace.status == TraceStatus.TIMEOUT


# ---------- emit failure does not break request ----------

@pytest.mark.asyncio
async def test_trace_append_failure_does_not_break_request(monkeypatch):
    """If trace_log.append raises (disk full, file vanished, etc.),
    process_user_input must still return a valid response. Phase 3.1
    is passive: trace persistence is best-effort.
    """
    coord = await _new_coord()

    def _broken_append(trace):
        raise OSError('disk gone')

    monkeypatch.setattr(coord.trace_log, 'append', _broken_append)
    result = await coord.process_user_input(
        'hello',
        context={'skip_memory_store': True},
    )
    assert result is not None
    # The user-visible response should not be empty/None.
    assert result.response is not None


@pytest.mark.asyncio
async def test_trace_log_flushed_on_return():
    """Per the §Q3-style visibility contract generalised to traces:
    after process_user_input returns, a fresh reader sees the trace
    on disk (no per-request fsync, but call-return-visibility)."""
    from src.coordination.execution_trace import ExecutionTraceLog
    coord = await _new_coord()
    await coord.process_user_input('hello', context={'skip_memory_store': True})

    # Re-open the log fresh (mirrors how a debugger or replay tool
    # would read mid-session) — the just-written trace must be visible.
    fresh = ExecutionTraceLog(
        coord.trace_log.root,
        scope=coord._scope or 'default',
    )
    traces = fresh.read_all()
    assert len(traces) >= 1
    fresh.close()
