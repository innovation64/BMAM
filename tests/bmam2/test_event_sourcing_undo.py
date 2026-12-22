"""Phase 5.3 — undo_last_event truncate-and-replay.

Drops the LAST PHYSICAL LINE from a MemoryEvent JSONL log under
an exclusive ``fcntl.flock``, then recomputes the view via
``replay_view`` over the remaining events.

Locked semantics:

  - "Last event" means **last physical line** in the
    append-only log, NOT last canonical-ordered event by
    ``(ts, event_id)``. Undo is a write-log operation, not a
    semantic chronological rollback. The recomputed view IS
    canonical-sorted via ``replay_view``, but truncation
    targets the file's tail only.

  - No new event types. No tombstones. No compensating events.
    Truncation is the rollback. Phase 2's schema stays stable.

  - Lock contention raises ``RuntimeError`` and does NOT
    truncate. The on-disk file is unchanged when the lock
    can't be acquired.

  - Malformed final line raises ``ValueError`` and does NOT
    truncate. We don't know what we'd be removing; fail loudly.

  - Empty log raises ``ValueError``. There is no "no-op undo"
    for an empty log.

  - Lock IS released after success — pinned by a "we can
    acquire it again" follow-up assertion.

  - Duplicate-idempotency-key undo: removing an event whose
    fold was a no-op (because an earlier event with the same
    idempotency_key was already applied) is a strict no-op for
    the view state. The log shrinks by one line; the view's
    serialized state matches the pre-undo state.

POSIX-only: relies on ``fcntl.flock``. Windows would need a
different lock primitive (``msvcrt.locking``); 5.3 doesn't
target Windows. The existing test environment is Linux.
"""

from __future__ import annotations

import fcntl
import json
import threading
import time
from pathlib import Path

import pytest


from src.coordination.event_sourcing import (
    EVENT_SOURCING_SCHEMA_VERSION,
    MemoryFactView,
    UndoResult,                         # red until 5.3 ships
    replay_view,
    undo_last_event,                    # red until 5.3 ships
)
from src.coordination.memory_events import MemoryEvent, make_event


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _fact_event(
    *, fact_id: str, value: str, idempotency_key: str,
    ts: float = 1.0,
) -> MemoryEvent:
    base = make_event(
        type='EXTRACT_FACT', source='extractor', scope='default',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )
    # Override ts for canonical-order control.
    return base.__class__(
        event_id=base.event_id,
        schema_version=1, scope='default', ts=ts,
        type='EXTRACT_FACT', source='extractor',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )


def _seed_log(path: Path, events) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as fp:
        for e in events:
            fp.write(e.to_jsonl() + '\n')


def _read_lines(path: Path) -> list:
    with path.open('r', encoding='utf-8') as fp:
        return [l for l in fp.read().splitlines() if l.strip()]


# --------------------------------------------------------------------- #
# 1. UndoResult shape                                                   #
# --------------------------------------------------------------------- #

class TestUndoResultShape:
    def test_locked_fields(self, tmp_path: Path) -> None:
        log = tmp_path / 'events.jsonl'
        e = _fact_event(
            fact_id='a', value='alpha', idempotency_key='ka',
        )
        _seed_log(log, [e])
        r = undo_last_event(log, MemoryFactView)
        for k in ('removed_event_id', 'remaining_event_count',
                  'view_result', 'log_path'):
            assert hasattr(r, k), f'UndoResult missing field {k!r}'
        assert isinstance(r, UndoResult)


# --------------------------------------------------------------------- #
# 2. Happy path — drop last line                                        #
# --------------------------------------------------------------------- #

class TestHappyPath:
    def test_undo_removes_last_physical_line(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        e2 = _fact_event(
            fact_id='b', value='beta',
            idempotency_key='kb', ts=2.0,
        )
        _seed_log(log, [e1, e2])

        r = undo_last_event(log, MemoryFactView)

        assert r.removed_event_id == e2.event_id
        assert r.remaining_event_count == 1
        # File now has one line — e1's.
        lines = _read_lines(log)
        assert len(lines) == 1
        decoded = json.loads(lines[0])
        assert decoded['event_id'] == e1.event_id

    def test_view_result_matches_replay_view_of_remaining(
        self, tmp_path: Path,
    ) -> None:
        # The recomputed view IS replay_view(events[:-1]).
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        e2 = _fact_event(
            fact_id='b', value='beta',
            idempotency_key='kb', ts=2.0,
        )
        e3 = _fact_event(
            fact_id='c', value='gamma',
            idempotency_key='kc', ts=3.0,
        )
        _seed_log(log, [e1, e2, e3])

        r = undo_last_event(log, MemoryFactView)
        ref = replay_view([e1, e2], MemoryFactView)
        assert MemoryFactView.serialize_state(r.view_result.state) == \
               MemoryFactView.serialize_state(ref.state)
        assert r.view_result.event_seq == ref.event_seq
        # Last applied is e2 (since e3 was the one we removed).
        assert r.view_result.event_id_at_seq == e2.event_id

    def test_log_path_is_returned(self, tmp_path: Path) -> None:
        log = tmp_path / 'events.jsonl'
        e = _fact_event(
            fact_id='a', value='alpha', idempotency_key='ka',
        )
        _seed_log(log, [e])
        r = undo_last_event(log, MemoryFactView)
        assert r.log_path == log


# --------------------------------------------------------------------- #
# 3. Last line is "physical", NOT canonical                             #
# --------------------------------------------------------------------- #

class TestPhysicalNotCanonical:
    def test_undoes_physical_last_even_when_earlier_by_ts(
        self, tmp_path: Path,
    ) -> None:
        # Append-only log written in physical order
        # [e_high_ts, e_low_ts]. Canonical order would put
        # e_low_ts first. Undo MUST remove e_low_ts (the
        # PHYSICAL last line), regardless of canonical order.
        log = tmp_path / 'events.jsonl'
        e_high = _fact_event(
            fact_id='hi', value='high',
            idempotency_key='kH', ts=10.0,
        )
        e_low = _fact_event(
            fact_id='lo', value='low',
            idempotency_key='kL', ts=1.0,
        )
        _seed_log(log, [e_high, e_low])  # physical order

        r = undo_last_event(log, MemoryFactView)
        assert r.removed_event_id == e_low.event_id, (
            'undo must drop the PHYSICAL last line (e_low) '
            'even though canonical order would put e_low first'
        )
        # Remaining file: just e_high.
        lines = _read_lines(log)
        assert len(lines) == 1
        assert json.loads(lines[0])['event_id'] == e_high.event_id


# --------------------------------------------------------------------- #
# 4. Empty log                                                          #
# --------------------------------------------------------------------- #

class TestEmptyLog:
    def test_empty_file_raises_value_error(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        log.touch()  # 0-byte file
        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)

    def test_whitespace_only_file_raises_value_error(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        log.write_text('\n\n   \n')
        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)
        # File was not truncated to 0 bytes.
        assert log.read_text() == '\n\n   \n'

    def test_missing_file_raises_value_error(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'never_created.jsonl'
        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)


# --------------------------------------------------------------------- #
# 5. Malformed final line                                               #
# --------------------------------------------------------------------- #

class TestMalformedFinalLine:
    def test_malformed_final_line_raises_and_preserves_file(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        # Append a non-JSON last line.
        original = e1.to_jsonl() + '\n' + 'not_json_at_all\n'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(original)

        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)

        # File preserved byte-equal — undo refuses to act.
        assert log.read_text() == original

    def test_final_line_missing_required_fields_raises(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        # Last line is JSON but not a valid MemoryEvent.
        original = (
            e1.to_jsonl() + '\n'
            + json.dumps({'not_an_event': True}) + '\n'
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(original)

        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)
        assert log.read_text() == original


# --------------------------------------------------------------------- #
# 6. Lock contention                                                    #
# --------------------------------------------------------------------- #

class TestLockContention:
    def test_lock_held_elsewhere_raises_runtime_error(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        e = _fact_event(
            fact_id='a', value='alpha', idempotency_key='ka',
        )
        _seed_log(log, [e])

        # Another fd holds the exclusive lock.
        holder = open(str(log), 'r+', encoding='utf-8')
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(RuntimeError):
                undo_last_event(
                    log, MemoryFactView,
                    lock_timeout_seconds=0.1,
                )
            # File preserved.
            assert len(_read_lines(log)) == 1
        finally:
            try:
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            holder.close()

    def test_lock_released_after_success(
        self, tmp_path: Path,
    ) -> None:
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        e2 = _fact_event(
            fact_id='b', value='beta',
            idempotency_key='kb', ts=2.0,
        )
        _seed_log(log, [e1, e2])

        undo_last_event(log, MemoryFactView)

        # We can immediately acquire the lock ourselves — proves
        # the lock was released.
        f = open(str(log), 'r+', encoding='utf-8')
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            f.close()

    def test_lock_released_after_failure_paths(
        self, tmp_path: Path,
    ) -> None:
        # Even on the malformed-final-line path, the lock must
        # be released so the next caller doesn't block forever.
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        log.write_text(
            e1.to_jsonl() + '\n' + 'broken_last_line\n'
        )

        with pytest.raises(ValueError):
            undo_last_event(log, MemoryFactView)

        # Lock is free.
        f = open(str(log), 'r+', encoding='utf-8')
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            f.close()


# --------------------------------------------------------------------- #
# 7. Idempotency-duplicate undo                                         #
# --------------------------------------------------------------------- #

class TestIdempotencyDuplicateUndo:
    def test_undoing_a_duplicate_does_not_change_view(
        self, tmp_path: Path,
    ) -> None:
        # Append e then e_dup (same idempotency_key, different
        # event_id). The duplicate is a fold no-op. Undoing it
        # leaves the view state unchanged.
        log = tmp_path / 'events.jsonl'
        e = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='k_dup', ts=1.0,
        )
        e_dup_base = make_event(
            type='EXTRACT_FACT', source='extractor', scope='default',
            content={'fact_id': 'a', 'value': 'alpha'},
            idempotency_key='k_dup',
        )
        e_dup = e_dup_base.__class__(
            event_id=e_dup_base.event_id,
            schema_version=1, scope='default', ts=2.0,
            type='EXTRACT_FACT', source='extractor',
            content={'fact_id': 'a', 'value': 'alpha'},
            idempotency_key='k_dup',
        )
        _seed_log(log, [e, e_dup])

        # Capture pre-undo view via replay_view([e, e_dup]).
        pre = replay_view([e, e_dup], MemoryFactView)
        pre_serialized = MemoryFactView.serialize_state(pre.state)

        r = undo_last_event(log, MemoryFactView)

        assert r.removed_event_id == e_dup.event_id
        assert r.remaining_event_count == 1
        # View state is unchanged (the dup contributed no fold).
        post_serialized = MemoryFactView.serialize_state(
            r.view_result.state,
        )
        assert post_serialized == pre_serialized


# --------------------------------------------------------------------- #
# 8. No tombstone / no new event appended                               #
# --------------------------------------------------------------------- #

class TestNoTombstoneAppended:
    def test_undo_does_not_append_compensating_event(
        self, tmp_path: Path,
    ) -> None:
        # The locked design forbids tombstones / compensating
        # events in 5.x. Pure truncation only.
        log = tmp_path / 'events.jsonl'
        e1 = _fact_event(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )
        e2 = _fact_event(
            fact_id='b', value='beta',
            idempotency_key='kb', ts=2.0,
        )
        _seed_log(log, [e1, e2])

        r = undo_last_event(log, MemoryFactView)

        lines_after = _read_lines(log)
        # Exactly one line (e1) — NO new appended event.
        assert len(lines_after) == 1
        decoded = json.loads(lines_after[0])
        assert decoded['event_id'] == e1.event_id
        # Sanity: nothing in the file references the removed
        # event_id (no tombstone marker).
        full = log.read_text()
        assert e2.event_id not in full
        # And no UNDO-typed event sneaked in.
        assert 'UNDO' not in full
