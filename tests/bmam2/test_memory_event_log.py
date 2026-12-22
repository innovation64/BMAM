"""Scoped append-only JSONL log contract.

Asserts the durability rule from §Q3 (call-return visibility, NOT
per-emit fsync) and the scope isolation rule from §Q6 (one file
per scope, no cross-scope leakage).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.coordination.memory_events import (
    MemoryEvent,
    MemoryEventLog,
    make_event,
)


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / 'default' / 'events.jsonl'


@pytest.fixture
def alt_log_path(tmp_path: Path) -> Path:
    return tmp_path / 'user_b' / 'events.jsonl'


# ---------- create / open / close ----------

def test_log_creates_parent_directory(log_path: Path):
    """Phase 2 contract: log must mkdir -p its parent."""
    assert not log_path.parent.exists()
    log = MemoryEventLog(log_path)
    log.close()
    assert log_path.parent.is_dir()


def test_log_path_property(log_path: Path):
    log = MemoryEventLog(log_path)
    assert log.path == log_path
    log.close()


def test_close_idempotent(log_path: Path):
    log = MemoryEventLog(log_path)
    log.close()
    log.close()  # no exception


# ---------- append + flush + read ----------

def test_append_then_flush_then_read(log_path: Path):
    log = MemoryEventLog(log_path)
    e = make_event(type='INGEST', source='s', scope='default', content={'x': 1})
    log.append(e)
    log.flush()
    events = log.read_all()
    assert len(events) == 1
    assert events[0].event_id == e.event_id
    log.close()


def test_multiple_appends_preserve_order(log_path: Path):
    log = MemoryEventLog(log_path)
    ids = []
    for i in range(5):
        e = make_event(
            type='INGEST', source='s', scope='default',
            content={'i': i},
        )
        log.append(e)
        ids.append(e.event_id)
    log.flush()
    events = log.read_all()
    assert [e.event_id for e in events] == ids
    log.close()


def test_close_implies_flush(log_path: Path):
    """close() must flush whatever was buffered so a fresh
    read_all sees the events. This is the call-return-visibility
    contract from §Q3 generalised to "after close, all appended
    events are durable on disk."
    """
    log = MemoryEventLog(log_path)
    e = make_event(type='INGEST', source='s', scope='default', content={})
    log.append(e)
    log.close()
    assert log_path.is_file(), 'log file must exist after close'
    # Re-open fresh, read directly from disk.
    log2 = MemoryEventLog(log_path)
    events = log2.read_all()
    assert len(events) == 1
    assert events[0].event_id == e.event_id
    log2.close()


def test_reopen_appends_to_existing_log(log_path: Path):
    """Lifecycle: a coordinator restarted after stop+persist must
    continue appending to the existing scope log, not truncate."""
    log = MemoryEventLog(log_path)
    e1 = make_event(type='INGEST', source='s', scope='default', content={'i': 1})
    log.append(e1)
    log.close()

    log2 = MemoryEventLog(log_path)
    e2 = make_event(type='INGEST', source='s', scope='default', content={'i': 2})
    log2.append(e2)
    log2.close()

    log3 = MemoryEventLog(log_path)
    events = log3.read_all()
    assert [e.event_id for e in events] == [e1.event_id, e2.event_id]
    log3.close()


# ---------- scope isolation ----------

def test_two_logs_in_different_scopes_dont_share(
    log_path: Path, alt_log_path: Path
):
    """One JSONL per scope. Writing to scope A must not appear in
    scope B's log file (basic but non-negotiable for namespace
    isolation in Phase 6)."""
    log_a = MemoryEventLog(log_path)
    log_b = MemoryEventLog(alt_log_path)
    e_a = make_event(type='INGEST', source='s', scope='default', content={'a': 1})
    e_b = make_event(type='INGEST', source='s', scope='user_b', content={'b': 1})
    log_a.append(e_a)
    log_b.append(e_b)
    log_a.close()
    log_b.close()

    a_events = MemoryEventLog(log_path).read_all()
    b_events = MemoryEventLog(alt_log_path).read_all()
    a_ids = [e.event_id for e in a_events]
    b_ids = [e.event_id for e in b_events]
    assert e_a.event_id in a_ids and e_a.event_id not in b_ids
    assert e_b.event_id in b_ids and e_b.event_id not in a_ids


# ---------- buffering visibility ----------

def test_append_alone_may_be_buffered(log_path: Path):
    """Phase 2 contract: append may buffer; only flush/close
    guarantees disk visibility. This test is loose by design — we
    do not assert that append leaves the file empty (Python's
    default buffering can flush early), just that flush makes
    the appended events visible to a fresh reader.
    """
    log = MemoryEventLog(log_path)
    e = make_event(type='INGEST', source='s', scope='default', content={})
    log.append(e)
    log.flush()
    events_visible = MemoryEventLog(log_path).read_all()
    assert len(events_visible) == 1
    log.close()
