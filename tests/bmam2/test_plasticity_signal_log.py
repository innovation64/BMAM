"""PlasticitySignalLog contract tests (Phase 3.2).

Layout: <root>/<scope>/<YYYY-MM-DD>/signals.jsonl

Mirrors the Phase 3.1 ExecutionTraceLog shape — same scope/day
layout, same call-return visibility on flush, same idempotent
close. Kept as a parallel file rather than reusing the trace log
because Phase 3.3 may want to gate consumers on signal type alone
without scanning unrelated trace JSON.

Red until src/coordination/plasticity_signal.py exists.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.coordination.plasticity_signal import (
    PlasticitySignal,
    PlasticitySignalLog,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
)


# ---------- helpers ----------

def _signal(
    *,
    scope: str = 'default',
    source: SignalSource = SignalSource.USER,
    reliability: float = 0.9,
    target_id: str = 'factual',
) -> PlasticitySignal:
    return make_signal(
        scope=scope,
        source=source,
        reliability=reliability,
        target=SignalTarget(kind=TargetKind.ROUTE, id=target_id),
        polarity=1.0,
        evidence=['req_test'],
    )


class _FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / 'signals'


# ---------- create / open / close ----------

def test_log_creates_day_directory(root: Path):
    """Phase 6.4: root IS the per-scope signals dir; the log only
    creates <root>/<YYYY-MM-DD>/ inside.
    """
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    log.append(_signal())
    log.flush()
    expected_dir = root / '2026-05-01'
    assert expected_dir.is_dir()
    assert (expected_dir / 'signals.jsonl').is_file()
    log.close()


def test_current_path_reflects_clock_date(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    assert log.current_path() == root / '2026-05-01' / 'signals.jsonl'
    log.close()


def test_close_idempotent(root: Path):
    log = PlasticitySignalLog(root, scope='default')
    log.close()
    log.close()  # no exception


# ---------- append + flush + read ----------

def test_append_then_flush_then_read(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    s = _signal(target_id='temporal')
    log.append(s)
    log.flush()
    signals = log.read_all()
    assert len(signals) == 1
    assert signals[0].signal_id == s.signal_id
    log.close()


def test_multiple_appends_preserve_order(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    ids = []
    for i in range(5):
        s = _signal(target_id=f't{i}')
        log.append(s)
        ids.append(s.signal_id)
    log.flush()
    signals = log.read_all()
    assert [s.signal_id for s in signals] == ids
    log.close()


def test_close_implies_flush(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    s = _signal()
    log.append(s)
    log.close()
    log2 = PlasticitySignalLog(root, scope='default', clock=clock)
    signals = log2.read_all()
    assert len(signals) == 1
    assert signals[0].signal_id == s.signal_id
    log2.close()


def test_reopen_appends_to_existing_day_file(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    s1 = _signal(target_id='a')
    log.append(s1)
    log.close()

    log2 = PlasticitySignalLog(root, scope='default', clock=clock)
    s2 = _signal(target_id='b')
    log2.append(s2)
    log2.close()

    log3 = PlasticitySignalLog(root, scope='default', clock=clock)
    signals = log3.read_all()
    assert [s.signal_id for s in signals] == [s1.signal_id, s2.signal_id]
    log3.close()


# ---------- scope isolation ----------

def test_two_scopes_dont_share_files(root: Path):
    """Phase 6.4: scope isolation comes from the caller-side
    resolver giving each scope its own root."""
    clock = _FakeClock(datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    root_a = root / 'default' / 'signals'
    root_b = root / 'user_b' / 'signals'
    log_a = PlasticitySignalLog(root_a, scope='default', clock=clock)
    log_b = PlasticitySignalLog(root_b, scope='user_b', clock=clock)
    sa = _signal(scope='default', target_id='a')
    sb = _signal(scope='user_b', target_id='b')
    log_a.append(sa)
    log_b.append(sb)
    log_a.close()
    log_b.close()

    a_signals = PlasticitySignalLog(root_a, scope='default', clock=clock).read_all()
    b_signals = PlasticitySignalLog(root_b, scope='user_b', clock=clock).read_all()
    a_ids = [s.signal_id for s in a_signals]
    b_ids = [s.signal_id for s in b_signals]
    assert sa.signal_id in a_ids and sa.signal_id not in b_ids
    assert sb.signal_id in b_ids and sb.signal_id not in a_ids


# ---------- day rotation ----------

def test_day_rollover_writes_new_file(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    s_day1 = _signal(target_id='d1')
    log.append(s_day1)
    log.flush()
    clock.now = datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc)
    s_day2 = _signal(target_id='d2')
    log.append(s_day2)
    log.flush()
    log.close()

    day1_file = root / '2026-05-01' / 'signals.jsonl'
    day2_file = root / '2026-05-02' / 'signals.jsonl'
    assert day1_file.is_file()
    assert day2_file.is_file()
    assert len(day1_file.read_text().splitlines()) == 1
    assert len(day2_file.read_text().splitlines()) == 1


def test_read_all_spans_multiple_days(root: Path):
    clock = _FakeClock(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc))
    log = PlasticitySignalLog(root, scope='default', clock=clock)
    log.append(_signal(target_id='r1'))
    log.flush()
    clock.now = datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc)
    log.append(_signal(target_id='r2'))
    clock.now = datetime(2026, 5, 3, 0, 1, tzinfo=timezone.utc)
    log.append(_signal(target_id='r3'))
    log.close()

    signals = PlasticitySignalLog(root, scope='default', clock=clock).read_all()
    assert [s.target.id for s in signals] == ['r1', 'r2', 'r3']
