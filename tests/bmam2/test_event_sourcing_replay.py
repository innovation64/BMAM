"""Phase 5.2 — replay_view pure-fn replayer.

Pure function fold over a MemoryEvent log into a
``MaterializedView``. Tests verify determinism, ordering,
filter pass-through, idempotency, snapshot bootstrap, and
the audit fields of ``ReplayViewResult``.

No file locking (5.3), no time-travel wrapper (5.4), no
executor integration (5.5).

Locked invariants:

  - Internal canonical sort: ``(event.ts ASC, event.event_id ASC)``.
    Same input shuffled into different list orders ⇒ same
    serialized output state.
  - ``until_event_id`` is **inclusive**: the named event IS
    folded, then the loop stops.
  - ``until_event_id`` not present in the input list raises
    ``ValueError`` (loud over silent).
  - ``snapshot`` is the starting state; ``event_seq`` starts
    at ``snapshot.event_seq``; the caller is responsible for
    passing ONLY the suffix events that aren't already
    represented (5.2 doesn't try to detect overlap).
  - ``snapshot.view_id`` must match ``view_class.view_id`` —
    raises ``ValueError`` otherwise.
  - Duplicate idempotency_key counts as ``events_skipped``,
    not ``events_applied``.
  - Out-of-vocab events count as ``events_skipped`` and don't
    change state.
  - ``event_id_at_seq`` records the last APPLIED event's id.
    Filtered/duplicate-skipped events do NOT update it.
  - Empty events + no snapshot → ``initial_state()``,
    ``event_seq=0``, ``event_id_at_seq=None``.
  - ``replay_view(events)`` × 2 produces byte-identical
    serialized state — the determinism contract.
"""

from __future__ import annotations

import hashlib
from typing import List

import pytest


from src.coordination.event_sourcing import (
    EVENT_SOURCING_SCHEMA_VERSION,
    EventSnapshot,
    MemoryFactView,
    make_snapshot_id,
)
from src.coordination.event_sourcing import (  # noqa: E402 — red until 5.2 ships
    ReplayViewResult,
    replay_view,
)
from src.coordination.memory_events import MemoryEvent, make_event


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _fact(
    *, fact_id: str, value: str, idempotency_key: str,
    ts: float = 1.0,
) -> MemoryEvent:
    return make_event(
        type='EXTRACT_FACT', source='extractor',
        scope='default',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    ).__class__(
        # Reconstruct with ts override so we can pin canonical
        # ordering. make_event picks current time; we want
        # control.
        event_id=make_event(
            type='EXTRACT_FACT', source='extractor',
            scope='default',
            content={'fact_id': fact_id, 'value': value},
            idempotency_key=idempotency_key,
        ).event_id,
        schema_version=1,
        scope='default',
        ts=ts,
        type='EXTRACT_FACT',
        source='extractor',
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )


def _other(
    *, event_type: str, ts: float = 1.0,
    idempotency_key: str = 'kx',
) -> MemoryEvent:
    base = make_event(
        type=event_type, source='someone',
        scope='default',
        content={'whatever': 'ignored'},
        idempotency_key=idempotency_key,
    )
    return base.__class__(
        event_id=base.event_id,
        schema_version=1,
        scope='default',
        ts=ts,
        type=event_type,
        source='someone',
        content={'whatever': 'ignored'},
        idempotency_key=idempotency_key,
    )


def _snapshot_from_state(
    state, *, event_seq: int, event_id_at_seq: str,
) -> EventSnapshot:
    serialized = MemoryFactView.serialize_state(state)
    return EventSnapshot(
        snapshot_id=make_snapshot_id(),
        schema_version=EVENT_SOURCING_SCHEMA_VERSION,
        view_id=MemoryFactView.view_id,
        scope='default',
        event_seq=event_seq,
        event_id_at_seq=event_id_at_seq,
        created_at=0.0,
        state_sha256=hashlib.sha256(serialized.encode('utf-8')).hexdigest(),
        state=state,
    )


# --------------------------------------------------------------------- #
# 1. ReplayViewResult shape                                             #
# --------------------------------------------------------------------- #

class TestResultShape:
    def test_locked_fields(self) -> None:
        # Empty replay — pin the field set on the cheapest call.
        r = replay_view([], MemoryFactView)
        for k in ('view_id', 'state', 'event_seq', 'event_id_at_seq',
                  'events_applied', 'events_skipped',
                  'stopped_at_event_id'):
            assert hasattr(r, k), f'ReplayViewResult missing field {k!r}'
        assert isinstance(r, ReplayViewResult)


# --------------------------------------------------------------------- #
# 2. Empty input                                                        #
# --------------------------------------------------------------------- #

class TestEmptyInput:
    def test_empty_events_no_snapshot_returns_initial_state(self) -> None:
        r = replay_view([], MemoryFactView)
        assert r.view_id == MemoryFactView.view_id
        assert r.state == MemoryFactView.initial_state()
        assert r.event_seq == 0
        assert r.event_id_at_seq is None
        assert r.events_applied == 0
        assert r.events_skipped == 0
        assert r.stopped_at_event_id is None

    def test_empty_events_with_snapshot_returns_snapshot_state(self) -> None:
        # Snapshot at event_seq=5 → empty fold returns snapshot
        # state, event_seq=5, event_id_at_seq from snapshot.
        seed_state = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact(fact_id='x', value='y', idempotency_key='kx'),
        )
        snap = _snapshot_from_state(
            seed_state, event_seq=5, event_id_at_seq='evt_snap_last',
        )
        r = replay_view([], MemoryFactView, snapshot=snap)
        assert r.event_seq == 5
        assert r.event_id_at_seq == 'evt_snap_last'
        assert r.state == seed_state
        assert r.events_applied == 0
        assert r.events_skipped == 0


# --------------------------------------------------------------------- #
# 3. Canonical ordering                                                 #
# --------------------------------------------------------------------- #

class TestCanonicalOrdering:
    def test_shuffled_events_yield_same_serialized_state(self) -> None:
        # Disjoint fact_ids so the order doesn't change semantics
        # AND distinct ts so the canonical sort is well-defined.
        a = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        b = _fact(fact_id='b', value='beta',  idempotency_key='kb', ts=2.0)
        c = _fact(fact_id='c', value='gamma', idempotency_key='kc', ts=3.0)

        for ordering in ([a, b, c], [c, a, b], [b, c, a]):
            r = replay_view(ordering, MemoryFactView)
            ref = replay_view([a, b, c], MemoryFactView)
            assert MemoryFactView.serialize_state(r.state) == \
                   MemoryFactView.serialize_state(ref.state), (
                f'shuffled ordering {[e.event_id for e in ordering]} '
                f'must produce same serialized state as reference'
            )

    def test_equal_ts_tie_break_by_event_id(self) -> None:
        # Two events with identical ts but different fact_ids.
        # Canonical sort is (ts, event_id) — both event_ids are
        # uuid hex so the lexicographic order on event_id is the
        # tie-break. Same input → same output across runs.
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        e2 = _fact(fact_id='b', value='beta',  idempotency_key='kb', ts=1.0)

        ref_state = replay_view([e1, e2], MemoryFactView).state
        flipped_state = replay_view([e2, e1], MemoryFactView).state
        # Both fact_ids land regardless of order — pin the
        # determinism property (NOT the specific value collision
        # case, which doesn't apply for disjoint fact_ids).
        assert MemoryFactView.serialize_state(ref_state) == \
               MemoryFactView.serialize_state(flipped_state)

    def test_canonical_sort_resolves_same_fact_id_collisions(
        self,
    ) -> None:
        # Two events for the SAME fact_id at different ts —
        # the LATER one (higher ts) wins. Test that the ordering
        # is honored even when input is reversed.
        early = _fact(
            fact_id='alice', value='London',
            idempotency_key='k_early', ts=1.0,
        )
        late = _fact(
            fact_id='alice', value='Cambridge',
            idempotency_key='k_late', ts=2.0,
        )
        # Sort canonical: early < late by ts. So late writes last.
        for ordering in ([early, late], [late, early]):
            r = replay_view(ordering, MemoryFactView)
            flat = MemoryFactView.serialize_state(r.state)
            assert 'Cambridge' in flat
            assert 'London' not in flat, (
                f'late-ts event must overwrite earlier; '
                f'got {flat!r} for ordering '
                f'{[e.event_id for e in ordering]}'
            )


# --------------------------------------------------------------------- #
# 4. Determinism — replay × 2 = byte-identical                          #
# --------------------------------------------------------------------- #

class TestDeterminism:
    def test_two_calls_produce_byte_equal_state(self) -> None:
        events = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(10)
        ]
        a = replay_view(events, MemoryFactView)
        b = replay_view(events, MemoryFactView)
        sa = MemoryFactView.serialize_state(a.state)
        sb = MemoryFactView.serialize_state(b.state)
        assert sa == sb
        # Audit fields also match.
        assert a.event_seq == b.event_seq
        assert a.event_id_at_seq == b.event_id_at_seq
        assert a.events_applied == b.events_applied
        assert a.events_skipped == b.events_skipped


# --------------------------------------------------------------------- #
# 5. until_event_id semantics                                           #
# --------------------------------------------------------------------- #

class TestUntilEventId:
    def test_until_is_inclusive(self) -> None:
        # 3 events; stop AT event 2. Both event 1 and event 2
        # should be folded (inclusive); event 3 is skipped.
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        e2 = _fact(fact_id='b', value='beta',  idempotency_key='kb', ts=2.0)
        e3 = _fact(fact_id='c', value='gamma', idempotency_key='kc', ts=3.0)

        r = replay_view(
            [e1, e2, e3], MemoryFactView,
            until_event_id=e2.event_id,
        )
        assert r.events_applied == 2
        assert r.event_seq == 2
        assert r.stopped_at_event_id == e2.event_id
        # e1 + e2 in state, e3 absent.
        flat = MemoryFactView.serialize_state(r.state)
        assert 'alpha' in flat
        assert 'beta' in flat
        assert 'gamma' not in flat

    def test_until_event_id_missing_raises(self) -> None:
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        with pytest.raises(ValueError):
            replay_view(
                [e1], MemoryFactView,
                until_event_id='not_a_real_event_id_' + 'x' * 20,
            )

    def test_until_event_id_none_processes_all(self) -> None:
        events = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(5)
        ]
        r = replay_view(events, MemoryFactView)
        assert r.events_applied == 5
        assert r.event_seq == 5
        assert r.stopped_at_event_id is None


# --------------------------------------------------------------------- #
# 6. Snapshot bootstrap                                                 #
# --------------------------------------------------------------------- #

class TestSnapshotBootstrap:
    def test_snapshot_state_is_starting_state(self) -> None:
        # Build a snapshot with one fact, then fold one more
        # event. Result has BOTH facts.
        seed_state = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact(fact_id='a', value='alpha', idempotency_key='ka'),
        )
        snap = _snapshot_from_state(
            seed_state, event_seq=1, event_id_at_seq='evt_snap_a',
        )
        next_event = _fact(
            fact_id='b', value='beta', idempotency_key='kb', ts=2.0,
        )
        r = replay_view(
            [next_event], MemoryFactView, snapshot=snap,
        )
        flat = MemoryFactView.serialize_state(r.state)
        assert 'alpha' in flat, (
            'snapshot state must seed the fold'
        )
        assert 'beta' in flat
        assert r.event_seq == 2  # snapshot.event_seq (1) + applied (1)
        assert r.event_id_at_seq == next_event.event_id

    def test_snapshot_view_id_mismatch_raises(self) -> None:
        # Snapshot tagged with a different view_id is incompatible.
        seed = MemoryFactView.initial_state()
        # Fabricate a snapshot whose view_id doesn't match. We
        # bypass the helper and construct directly with a wrong
        # view_id; sha256 still has to be valid for the state.
        serialized = MemoryFactView.serialize_state(seed)
        bad = EventSnapshot(
            snapshot_id=make_snapshot_id(),
            schema_version=EVENT_SOURCING_SCHEMA_VERSION,
            view_id='memory_preferences.v1',  # ← wrong
            scope='default',
            event_seq=0, event_id_at_seq='evt_x',
            created_at=0.0,
            state_sha256=hashlib.sha256(
                serialized.encode('utf-8'),
            ).hexdigest(),
            state=seed,
        )
        with pytest.raises(ValueError):
            replay_view([], MemoryFactView, snapshot=bad)

    def test_event_seq_is_offset_by_snapshot(self) -> None:
        # Snapshot at event_seq=10, then 3 events apply → final
        # event_seq=13. Skipped events do NOT count.
        seed = MemoryFactView.initial_state()
        snap = _snapshot_from_state(
            seed, event_seq=10, event_id_at_seq='evt_seed_10',
        )
        applied = [
            _fact(fact_id=f'f{i}', value=f'v{i}',
                  idempotency_key=f'k{i}', ts=float(i))
            for i in range(3)
        ]
        skipped = _other(event_type='INGEST', ts=99.0,
                         idempotency_key='ksk')
        r = replay_view(
            applied + [skipped], MemoryFactView, snapshot=snap,
        )
        assert r.event_seq == 13
        assert r.events_applied == 3
        assert r.events_skipped == 1

    def test_empty_events_with_snapshot_keeps_snapshot_event_id(
        self,
    ) -> None:
        seed_state = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact(fact_id='x', value='y', idempotency_key='kx'),
        )
        snap = _snapshot_from_state(
            seed_state, event_seq=7, event_id_at_seq='evt_x',
        )
        r = replay_view([], MemoryFactView, snapshot=snap)
        # No events applied → event_id_at_seq remains snapshot's.
        assert r.event_id_at_seq == 'evt_x'


# --------------------------------------------------------------------- #
# 7. Idempotency + filter counts                                        #
# --------------------------------------------------------------------- #

class TestSkipCounting:
    def test_duplicate_idempotency_key_counts_as_skipped(self) -> None:
        # Same idempotency_key twice → first applies, second is
        # a no-op. events_skipped == 1.
        e = _fact(
            fact_id='a', value='alpha', idempotency_key='k_dup', ts=1.0,
        )
        # Fabricate a second event with the SAME idempotency_key.
        # Need different event_id for the canonical sort to be
        # well-defined.
        e_dup = make_event(
            type='EXTRACT_FACT', source='extractor', scope='default',
            content={'fact_id': 'a', 'value': 'alpha'},
            idempotency_key='k_dup',
        )
        e_dup = e_dup.__class__(
            event_id=e_dup.event_id,
            schema_version=1, scope='default', ts=2.0,
            type='EXTRACT_FACT', source='extractor',
            content={'fact_id': 'a', 'value': 'alpha'},
            idempotency_key='k_dup',
        )
        r = replay_view([e, e_dup], MemoryFactView)
        assert r.events_applied == 1
        assert r.events_skipped == 1

    def test_non_extract_fact_events_count_as_skipped(self) -> None:
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        e2 = _other(event_type='INGEST',     ts=2.0, idempotency_key='ki')
        e3 = _other(event_type='INGEST_TURN', ts=3.0, idempotency_key='kit')
        e4 = _other(event_type='EXTRACT_PREF',ts=4.0, idempotency_key='kp')
        e5 = _other(event_type='KG_TRIPLE',  ts=5.0, idempotency_key='kt')

        r = replay_view([e1, e2, e3, e4, e5], MemoryFactView)
        assert r.events_applied == 1   # only e1
        assert r.events_skipped == 4   # e2, e3, e4, e5
        assert r.event_seq == 1
        assert r.event_id_at_seq == e1.event_id


# --------------------------------------------------------------------- #
# 8. event_id_at_seq tracks the last APPLIED event                      #
# --------------------------------------------------------------------- #

class TestEventIdAtSeqTracking:
    def test_last_applied_event_id_recorded(self) -> None:
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        e2 = _fact(fact_id='b', value='beta',  idempotency_key='kb', ts=2.0)
        e3 = _fact(fact_id='c', value='gamma', idempotency_key='kc', ts=3.0)
        r = replay_view([e1, e2, e3], MemoryFactView)
        assert r.event_id_at_seq == e3.event_id

    def test_until_filter_keeps_last_applied_not_until_target(
        self,
    ) -> None:
        # If the until_event_id is itself an out-of-vocab event,
        # the loop stops AT it — but event_id_at_seq is the LAST
        # APPLIED event before it, NOT the until-target.
        e1 = _fact(fact_id='a', value='alpha', idempotency_key='ka', ts=1.0)
        e2 = _other(event_type='INGEST', ts=2.0, idempotency_key='ki')
        # ^ until_event_id will be e2 — non-EXTRACT_FACT → not applied.
        r = replay_view(
            [e1, e2], MemoryFactView,
            until_event_id=e2.event_id,
        )
        # We hit e2 → stopped_at_event_id == e2.event_id.
        assert r.stopped_at_event_id == e2.event_id
        # But event_id_at_seq is e1's (the last APPLIED event).
        assert r.event_id_at_seq == e1.event_id
        assert r.events_applied == 1
        assert r.events_skipped == 1

    def test_no_applied_events_no_snapshot_yields_none(self) -> None:
        # All events are non-EXTRACT_FACT → 0 applied → event_id_at_seq=None.
        r = replay_view(
            [_other(event_type='INGEST', ts=1.0, idempotency_key='k1'),
             _other(event_type='INGEST_TURN', ts=2.0, idempotency_key='k2')],
            MemoryFactView,
        )
        assert r.events_applied == 0
        assert r.events_skipped == 2
        assert r.event_id_at_seq is None
