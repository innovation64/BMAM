"""Phase 5.4 — time_travel_view read-only at event_seq.

Pure-function wrapper around ``replay_view`` that materialises a
view's state as it would have been at exactly the first N
physical-log events. No log mutation; result is read-only.

Locked semantics:

  - ``at_event_seq = 0`` → ``initial_state``; ``event_seq=0``,
    ``event_id_at_seq=None``, no events folded.
  - ``at_event_seq = N`` (0 < N <= len(events)) → take the first
    N PHYSICAL events from the input iterable and hand them to
    ``replay_view``. Inside ``replay_view`` they're canonical-
    sorted by (ts, event_id) before folding — the slicing is
    physical, the folding is canonical. This matches Phase 5.3
    undo semantics: "first N physical lines."
  - ``at_event_seq = len(events)`` ≡ ``replay_view(all events)``.
  - ``at_event_seq < 0`` → ``ValueError``.
  - ``at_event_seq > len(events)`` → ``ValueError``.
  - Input ``events`` iterable is NOT mutated. Pure-function
    discipline.
  - When the caller is a ``MemoryEventLog``, the on-disk file
    is byte-equal before and after (verified by snapshot of
    file mtime + content).

Optional scope-naming helper ``make_time_travel_scope_id``:

  Format: ``_tt_<view_id>_<event_seq>``. Distinct from Phase 4's
  ``_replay_<rid8>`` namespace. The helper does NOT touch the
  filesystem; it just produces a stable id string that callers
  may use for a per-time-travel data dir. Phase 4's
  ``_replay_<rid8>`` scopes are mutation-guarded; time-travel
  scopes (if ever materialised) would be read-only by
  convention.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

import pytest


from src.coordination.event_sourcing import (
    MemoryFactView,
    ReplayViewResult,
    make_time_travel_scope_id,                  # red until 5.4 ships
    replay_view,
    time_travel_view,                           # red until 5.4 ships
)
from src.coordination.memory_events import (
    MemoryEvent,
    MemoryEventLog,
    make_event,
)


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _fact(
    *, fact_id: str, value: str, idempotency_key: str,
    ts: float = 1.0,
) -> MemoryEvent:
    base = make_event(
        type='EXTRACT_FACT', source='extractor', scope='default',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )
    return base.__class__(
        event_id=base.event_id,
        schema_version=1, scope='default', ts=ts,
        type='EXTRACT_FACT', source='extractor',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )


# --------------------------------------------------------------------- #
# 1. Boundary values                                                    #
# --------------------------------------------------------------------- #

class TestBoundaryValues:
    def test_seq_zero_returns_initial_state(self) -> None:
        events = [_fact(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )]
        r = time_travel_view(events, MemoryFactView, at_event_seq=0)
        assert isinstance(r, ReplayViewResult)
        assert r.state == MemoryFactView.initial_state()
        assert r.event_seq == 0
        assert r.event_id_at_seq is None
        assert r.events_applied == 0
        assert r.events_skipped == 0

    def test_seq_zero_works_on_empty_event_list(self) -> None:
        r = time_travel_view([], MemoryFactView, at_event_seq=0)
        assert r.state == MemoryFactView.initial_state()
        assert r.event_seq == 0

    def test_seq_equals_length_equals_full_replay(self) -> None:
        events = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(5)
        ]
        tt = time_travel_view(
            events, MemoryFactView, at_event_seq=len(events),
        )
        ref = replay_view(events, MemoryFactView)
        assert MemoryFactView.serialize_state(tt.state) == \
               MemoryFactView.serialize_state(ref.state)
        assert tt.event_seq == ref.event_seq
        assert tt.events_applied == ref.events_applied


# --------------------------------------------------------------------- #
# 2. Out-of-range raises                                                #
# --------------------------------------------------------------------- #

class TestOutOfRange:
    def test_negative_seq_raises_value_error(self) -> None:
        events = [_fact(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )]
        with pytest.raises(ValueError):
            time_travel_view(events, MemoryFactView, at_event_seq=-1)

    def test_seq_larger_than_input_raises(self) -> None:
        events = [_fact(
            fact_id='a', value='alpha',
            idempotency_key='ka', ts=1.0,
        )]
        with pytest.raises(ValueError):
            time_travel_view(events, MemoryFactView, at_event_seq=2)

    def test_seq_on_empty_raises_only_when_positive(self) -> None:
        # at_event_seq=0 on empty events is valid (initial state).
        # at_event_seq=1 on empty events is out of range → raise.
        with pytest.raises(ValueError):
            time_travel_view([], MemoryFactView, at_event_seq=1)


# --------------------------------------------------------------------- #
# 3. Physical slicing, canonical folding                                #
# --------------------------------------------------------------------- #

class TestPhysicalNotCanonical:
    def test_first_n_physical_then_canonical_fold(self) -> None:
        # Physical order: [e_high_ts, e_low_ts, e_mid_ts]. The
        # test takes at_event_seq=2 → physical slice =
        # [e_high_ts, e_low_ts]. replay_view canonical-sorts
        # those by ts → [e_low_ts, e_high_ts] → folds. Result
        # has both facts; e_mid_ts is excluded (NOT in the
        # first-2 physical slice even though its canonical
        # position would be between e_low and e_high).
        e_high = _fact(
            fact_id='hi', value='high',
            idempotency_key='kH', ts=10.0,
        )
        e_low = _fact(
            fact_id='lo', value='low',
            idempotency_key='kL', ts=1.0,
        )
        e_mid = _fact(
            fact_id='mid', value='middle',
            idempotency_key='kM', ts=5.0,
        )
        physical = [e_high, e_low, e_mid]

        r = time_travel_view(
            physical, MemoryFactView, at_event_seq=2,
        )
        flat = MemoryFactView.serialize_state(r.state)
        assert 'high' in flat
        assert 'low' in flat
        assert 'middle' not in flat, (
            'time-travel slices physically; e_mid is the 3rd '
            'physical event and should NOT appear in the seq=2 '
            'view, regardless of its canonical-time position'
        )
        assert r.events_applied == 2
        assert r.event_seq == 2

    def test_canonical_fold_within_slice(self) -> None:
        # Inside the physical slice, replay_view's canonical
        # ordering applies: same fact_id at different ts →
        # later ts wins regardless of physical input order.
        early = _fact(
            fact_id='alice', value='London',
            idempotency_key='k_early', ts=1.0,
        )
        late = _fact(
            fact_id='alice', value='Cambridge',
            idempotency_key='k_late', ts=2.0,
        )
        # Physical order: [late, early]. Slice all 2 →
        # canonical fold = [early, late] → late wins.
        r = time_travel_view(
            [late, early], MemoryFactView, at_event_seq=2,
        )
        flat = MemoryFactView.serialize_state(r.state)
        assert 'Cambridge' in flat
        assert 'London' not in flat


# --------------------------------------------------------------------- #
# 4. Pure function — input not mutated                                  #
# --------------------------------------------------------------------- #

class TestPurity:
    def test_input_events_list_not_mutated(self) -> None:
        events = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(5)
        ]
        # Snapshot identities + content of the input list.
        ids_before = [e.event_id for e in events]
        time_travel_view(events, MemoryFactView, at_event_seq=3)
        ids_after = [e.event_id for e in events]
        assert ids_before == ids_after, (
            'time_travel_view must not mutate input events list'
        )
        # Length unchanged.
        assert len(events) == 5

    def test_consecutive_calls_independent(self) -> None:
        # Two time-travel calls on the same events should not
        # interfere with each other. Pure-fn discipline.
        events = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(5)
        ]
        a = time_travel_view(events, MemoryFactView, at_event_seq=3)
        b = time_travel_view(events, MemoryFactView, at_event_seq=3)
        assert MemoryFactView.serialize_state(a.state) == \
               MemoryFactView.serialize_state(b.state)


# --------------------------------------------------------------------- #
# 5. Read-only over a real MemoryEventLog                               #
# --------------------------------------------------------------------- #

class TestReadOnlyOverEventLog:
    def test_log_file_bytes_unchanged_after_time_travel(
        self, tmp_path: Path,
    ) -> None:
        # Persist some events to a real Phase 2 MemoryEventLog;
        # call time_travel_view on the read_all() output; assert
        # the file is byte-equal before and after.
        log_file = tmp_path / 'events.jsonl'
        log = MemoryEventLog(log_file)
        for i in range(3):
            log.append(_fact(
                fact_id=f'f{i}', value=f'v{i}',
                idempotency_key=f'k{i}', ts=float(i),
            ))
        log.flush()

        assert log_file.is_file()
        before_bytes = log_file.read_bytes()

        # Reopen for reading — DO NOT call append, just read_all.
        log2 = MemoryEventLog(log_file)
        events = log2.read_all()

        # Time-travel; results discarded — purity check only.
        time_travel_view(events, MemoryFactView, at_event_seq=2)

        after_bytes = log_file.read_bytes()
        assert before_bytes == after_bytes, (
            'time_travel_view must not mutate the on-disk event log'
        )


# --------------------------------------------------------------------- #
# 6. make_time_travel_scope_id helper                                   #
# --------------------------------------------------------------------- #

class TestTimeTravelScopeId:
    def test_format_is_locked_prefix(self) -> None:
        sid = make_time_travel_scope_id('memory_facts.v1', 7)
        # Locked format: _tt_<view_id>_<event_seq>
        assert sid == '_tt_memory_facts.v1_7'

    def test_does_NOT_collide_with_replay_namespace(self) -> None:
        # Phase 4's _replay_<rid8> namespace is owned by the
        # mutation-guarded executor. Time-travel scopes MUST
        # use a distinct prefix so a misuse can't accidentally
        # mutate a Phase 4 scope.
        sid = make_time_travel_scope_id('memory_facts.v1', 0)
        assert sid.startswith('_tt_')
        assert not sid.startswith('_replay_'), (
            'time-travel scope id must NOT start with _replay_; '
            'that namespace is owned by Phase 4'
        )

    def test_negative_seq_raises(self) -> None:
        with pytest.raises(ValueError):
            make_time_travel_scope_id('memory_facts.v1', -1)

    def test_empty_view_id_raises(self) -> None:
        with pytest.raises(ValueError):
            make_time_travel_scope_id('', 0)

    def test_view_id_starting_with_replay_rejected(self) -> None:
        # Defence in depth: even if a future view foolishly
        # picked a view_id that starts with '_replay_', the
        # helper rejects it so no _tt_<...>_<replay-something>
        # combination drifts toward Phase 4's namespace.
        with pytest.raises(ValueError):
            make_time_travel_scope_id('_replay_anything', 0)
