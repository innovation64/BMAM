"""ExecutionTraceLog contract tests.

Asserts:
- per-scope, per-day file layout: <root>/<scope>/<YYYY-MM-DD>/traces.jsonl
- call-return visibility after flush/close (same rule as Phase 2 §Q3)
- scope isolation
- idempotent close
- reopen appends (no truncation)
- day rotation when wall clock advances past midnight

These tests are red until src/coordination/execution_trace.py exists.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.coordination.execution_trace import (
    ExecutionTrace,
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)


# ---------- helpers ----------

def _trace(request_id: str = 'r', scope: str = 'default') -> ExecutionTrace:
    return make_trace(
        request_id=request_id, scope=scope, query='q',
        started_at=0.0, ended_at=1.0,
        status=TraceStatus.SUCCESS,
        agents_involved=[], retrieved_memory_ids=[],
        strategies_used=[], fallbacks_used=[], errors=[],
        final_answer='', confidence=None,
    )


class _FakeClock:
    """Mutable clock for deterministic day-rotation tests."""
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / 'traces'


# ---------- create / open / close ----------

def test_log_creates_day_directory(root: Path):
    """Phase 6.4: root IS the per-scope traces dir; the log only
    creates <root>/<YYYY-MM-DD>/ inside. The scope segment lives
    at the resolver layer, not inside this class.
    """
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    log.append(_trace())
    log.flush()
    expected_dir = root / '2026-05-01'
    assert expected_dir.is_dir()
    assert (expected_dir / 'traces.jsonl').is_file()
    log.close()


def test_current_path_reflects_clock_date(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    assert log.current_path() == root / '2026-05-01' / 'traces.jsonl'
    log.close()


def test_close_idempotent(root: Path):
    log = ExecutionTraceLog(root, scope='default')
    log.close()
    log.close()  # no exception


# ---------- append + flush + read ----------

def test_append_then_flush_then_read(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    t = _trace(request_id='req_abc')
    log.append(t)
    log.flush()
    traces = log.read_all()
    assert len(traces) == 1
    assert traces[0].request_id == 'req_abc'
    log.close()


def test_multiple_appends_preserve_order(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    ids = []
    for i in range(5):
        t = _trace(request_id=f'req_{i}')
        log.append(t)
        ids.append(t.request_id)
    log.flush()
    traces = log.read_all()
    assert [t.request_id for t in traces] == ids
    log.close()


def test_close_implies_flush(root: Path):
    """After close, all appended traces must be durable on disk."""
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    t = _trace(request_id='req_close')
    log.append(t)
    log.close()
    # Re-open fresh, read directly from disk.
    log2 = ExecutionTraceLog(root, scope='default', clock=clock)
    traces = log2.read_all()
    assert len(traces) == 1
    assert traces[0].request_id == 'req_close'
    log2.close()


def test_reopen_appends_to_existing_day_file(root: Path):
    """Restart on the same day must continue the same file."""
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    t1 = _trace(request_id='req_1')
    log.append(t1)
    log.close()

    log2 = ExecutionTraceLog(root, scope='default', clock=clock)
    t2 = _trace(request_id='req_2')
    log2.append(t2)
    log2.close()

    log3 = ExecutionTraceLog(root, scope='default', clock=clock)
    traces = log3.read_all()
    assert [t.request_id for t in traces] == ['req_1', 'req_2']
    log3.close()


# ---------- scope isolation ----------

def test_two_scopes_dont_share_files(root: Path):
    """Phase 6.4: scope isolation comes from the caller-side
    resolver giving each scope its own root, NOT from the log
    class concatenating scope into the path. Test mirrors that —
    each scope gets its own root directory under tmp.
    """
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    root_a = root / 'default' / 'traces'
    root_b = root / 'user_b' / 'traces'
    log_a = ExecutionTraceLog(root_a, scope='default', clock=clock)
    log_b = ExecutionTraceLog(root_b, scope='user_b', clock=clock)

    t_a = _trace(request_id='req_a', scope='default')
    t_b = _trace(request_id='req_b', scope='user_b')
    log_a.append(t_a)
    log_b.append(t_b)
    log_a.close()
    log_b.close()

    a_traces = ExecutionTraceLog(root_a, scope='default', clock=clock).read_all()
    b_traces = ExecutionTraceLog(root_b, scope='user_b', clock=clock).read_all()
    a_ids = [t.request_id for t in a_traces]
    b_ids = [t.request_id for t in b_traces]
    assert 'req_a' in a_ids and 'req_a' not in b_ids
    assert 'req_b' in b_ids and 'req_b' not in a_ids


# ---------- day rotation ----------

def test_day_rollover_writes_new_file(root: Path):
    """When the clock advances past midnight, subsequent appends
    must land in a new <YYYY-MM-DD>/traces.jsonl file. The previous
    day's file remains untouched.
    """
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)

    t_day1 = _trace(request_id='req_day1')
    log.append(t_day1)
    log.flush()

    # Roll over.
    clock.now = datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc)
    t_day2 = _trace(request_id='req_day2')
    log.append(t_day2)
    log.flush()
    log.close()

    day1_file = root / '2026-05-01' / 'traces.jsonl'
    day2_file = root / '2026-05-02' / 'traces.jsonl'
    assert day1_file.is_file()
    assert day2_file.is_file()

    # Each day's file contains only its own trace.
    day1_lines = day1_file.read_text().splitlines()
    day2_lines = day2_file.read_text().splitlines()
    assert len(day1_lines) == 1
    assert len(day2_lines) == 1
    assert 'req_day1' in day1_lines[0]
    assert 'req_day2' in day2_lines[0]


def test_read_all_spans_multiple_days(root: Path):
    """read_all() must return every trace under the scope, ordered
    by day then by append order, so a debugger can scan a session
    that crossed midnight without juggling files."""
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    log.append(_trace(request_id='r1'))
    log.flush()
    clock.now = datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc)
    log.append(_trace(request_id='r2'))
    clock.now = datetime(2026, 5, 3, 0, 1, tzinfo=timezone.utc)
    log.append(_trace(request_id='r3'))
    log.close()

    traces = ExecutionTraceLog(root, scope='default', clock=clock).read_all()
    assert [t.request_id for t in traces] == ['r1', 'r2', 'r3']


# ---------- buffering visibility ----------

def test_append_alone_may_be_buffered(root: Path):
    """Loose contract: append may buffer; flush/close guarantees
    disk visibility (mirrors Phase 2 §Q3)."""
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = ExecutionTraceLog(root, scope='default', clock=clock)
    log.append(_trace(request_id='buffered'))
    log.flush()
    visible = ExecutionTraceLog(root, scope='default', clock=clock).read_all()
    assert len(visible) == 1
    assert visible[0].request_id == 'buffered'
    log.close()
