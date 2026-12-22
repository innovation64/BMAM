"""Storage isolation tests (Phase 6.1).

Locks the three invariants the user named:

  1. scope A writes are not visible under scope B (Phase-2/3 logs)
  2. events/traces/signals isolation does NOT regress when the
     resolver migrates them to the new layout
  3. default-scope writes go to the new layout only

This file uses the real Phase-2/3 log classes (MemoryEventLog,
ExecutionTraceLog, PlasticitySignalLog) but constructs them
against ScopePathResolver-issued paths under tmp_path. Heavy
stores (memory DB, FAISS, KG) are out of scope for 6.1 — the
storage_isolation test for those lands in 6.5.

Red until commit 6.2 lands src/coordination/scope_paths.py.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.coordination.execution_trace import (
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)
from src.coordination.memory_events import (
    MemoryEventLog,
    make_event,
)
from src.coordination.plasticity_signal import (
    PlasticitySignalLog,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
)
from src.coordination.scope_paths import ScopePathResolver


class _FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def fixed_clock():
    return _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))


# ---------- events log ----------

def test_event_log_isolation(tmp_path: Path):
    a = ScopePathResolver(tmp_path, scope='alpha')
    b = ScopePathResolver(tmp_path, scope='beta')

    log_a = MemoryEventLog(a.path_for('events', 'events.jsonl'))
    log_b = MemoryEventLog(b.path_for('events', 'events.jsonl'))
    try:
        e = make_event(
            type='INGEST', source='s', scope='alpha', content={'x': 1},
        )
        log_a.append(e)
        log_a.flush()
        # Fresh reader on B sees nothing.
        b_seen = MemoryEventLog(b.path_for('events', 'events.jsonl')).read_all()
        assert b_seen == [], (
            f'scope beta must not see scope alpha events; got {b_seen}'
        )
    finally:
        log_a.close()
        log_b.close()


# ---------- traces log ----------

def test_trace_log_isolation(tmp_path: Path, fixed_clock):
    a = ScopePathResolver(tmp_path, scope='alpha')
    b = ScopePathResolver(tmp_path, scope='beta')

    log_a = ExecutionTraceLog(a.store_root('traces'), scope='alpha', clock=fixed_clock)
    log_b = ExecutionTraceLog(b.store_root('traces'), scope='beta', clock=fixed_clock)
    try:
        t = make_trace(
            request_id='r', scope='alpha', query='q',
            started_at=0.0, ended_at=1.0,
            status=TraceStatus.SUCCESS,
            agents_involved=[], retrieved_memory_ids=[],
            strategies_used=[], fallbacks_used=[], errors=[],
            final_answer='', confidence=None,
        )
        log_a.append(t)
        log_a.flush()
        # ExecutionTraceLog reads only paths under its own root.
        b_seen = ExecutionTraceLog(
            b.store_root("traces"), scope='beta', clock=fixed_clock,
        ).read_all()
        assert b_seen == [], (
            f'scope beta must not see scope alpha traces; got {b_seen}'
        )
    finally:
        log_a.close()
        log_b.close()


# ---------- signals log ----------

def test_signal_log_isolation(tmp_path: Path, fixed_clock):
    a = ScopePathResolver(tmp_path, scope='alpha')
    b = ScopePathResolver(tmp_path, scope='beta')

    log_a = PlasticitySignalLog(a.store_root("signals"), scope='alpha', clock=fixed_clock)
    log_b = PlasticitySignalLog(b.store_root("signals"), scope='beta', clock=fixed_clock)
    try:
        s = make_signal(
            scope='alpha',
            source=SignalSource.USER,
            reliability=0.9,
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            polarity=1.0,
            evidence=['req_1'],
        )
        log_a.append(s)
        log_a.flush()
        b_seen = PlasticitySignalLog(
            b.store_root("signals"), scope='beta', clock=fixed_clock,
        ).read_all()
        assert b_seen == [], (
            f'scope beta must not see scope alpha signals; got {b_seen}'
        )
    finally:
        log_a.close()
        log_b.close()


# ---------- A → B → A round trip ----------

def test_sequential_a_b_a_round_trip_preserves_a_writes(tmp_path: Path):
    """A writes; switch to B; B reads empty; switch back to A;
    A's earlier writes are still visible."""
    a = ScopePathResolver(tmp_path, scope='alpha')
    b = ScopePathResolver(tmp_path, scope='beta')

    log_a = MemoryEventLog(a.path_for("events", "events.jsonl"))
    e = make_event(
        type='INGEST', source='s', scope='alpha', content={'x': 1},
    )
    log_a.append(e)
    log_a.close()

    # B is empty.
    assert MemoryEventLog(b.path_for("events", "events.jsonl")).read_all() == []

    # Re-open A (mimicking attach_state(alpha) after stop).
    a_again = MemoryEventLog(a.path_for("events", "events.jsonl")).read_all()
    assert len(a_again) == 1
    assert a_again[0].event_id == e.event_id


# ---------- default scope writes new layout, not legacy ----------

def test_default_scope_event_log_writes_to_new_layout(tmp_path: Path):
    """L4: writes for the default scope land at
    data/default/events/events.jsonl, NOT at the legacy
    data/events/default/events.jsonl path. The legacy path may
    exist after migration as a leftover but must not receive
    fresh writes from the resolver-driven flow.
    """
    resolver = ScopePathResolver(tmp_path, scope='default')
    log = MemoryEventLog(resolver.path_for("events", "events.jsonl"))
    try:
        e = make_event(
            type='INGEST', source='s', scope='default', content={'x': 1},
        )
        log.append(e)
        log.flush()
    finally:
        log.close()
    # New path exists.
    assert (tmp_path / 'default' / 'events' / 'events.jsonl').is_file()
    # Legacy path was NOT created by this write.
    legacy = tmp_path / 'events' / 'default' / 'events.jsonl'
    assert not legacy.exists(), (
        f'resolver must not write to legacy layout; found {legacy}'
    )


def test_default_scope_trace_log_writes_to_new_layout(
    tmp_path: Path, fixed_clock,
):
    resolver = ScopePathResolver(tmp_path, scope='default')
    log = ExecutionTraceLog(
        resolver.store_root("traces"), scope='default', clock=fixed_clock,
    )
    try:
        t = make_trace(
            request_id='r', scope='default', query='q',
            started_at=0.0, ended_at=1.0,
            status=TraceStatus.SUCCESS,
            agents_involved=[], retrieved_memory_ids=[],
            strategies_used=[], fallbacks_used=[], errors=[],
            final_answer='', confidence=None,
        )
        log.append(t)
        log.flush()
    finally:
        log.close()
    new_file = (
        tmp_path / 'default' / 'traces' / '2026-05-01' / 'traces.jsonl'
    )
    assert new_file.is_file()
    legacy = (
        tmp_path / 'traces' / 'default' / '2026-05-01' / 'traces.jsonl'
    )
    assert not legacy.exists()


def test_default_scope_signal_log_writes_to_new_layout(
    tmp_path: Path, fixed_clock,
):
    resolver = ScopePathResolver(tmp_path, scope='default')
    log = PlasticitySignalLog(
        resolver.store_root("signals"), scope='default', clock=fixed_clock,
    )
    try:
        s = make_signal(
            scope='default',
            source=SignalSource.USER,
            reliability=0.9,
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            polarity=1.0,
            evidence=['req_1'],
        )
        log.append(s)
        log.flush()
    finally:
        log.close()
    new_file = (
        tmp_path / 'default' / 'signals' / '2026-05-01' / 'signals.jsonl'
    )
    assert new_file.is_file()
    legacy = (
        tmp_path / 'signals' / 'default' / '2026-05-01' / 'signals.jsonl'
    )
    assert not legacy.exists()
