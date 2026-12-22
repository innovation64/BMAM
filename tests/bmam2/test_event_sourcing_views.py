"""Phase 5.1 — MaterializedView protocol + MemoryFactView +
EventSnapshot schema/log.

Schema-only. No replay_view (5.2), no undo (5.3), no time-travel
(5.4), no Phase 4 executor integration (5.5).

Locked vocabulary per ``docs/bmam-2/05-event-sourcing.md``:

  - ``MaterializedView`` is a namespace of pure-function
    reducers + a stable ``view_id``. State is held externally
    and threaded through ``apply(state, event) -> state'``.
    The view class never holds mutable state of its own.
  - ``MemoryFactView`` (``view_id = 'memory_facts.v1'``)
    consumes ONLY ``EXTRACT_FACT`` events and folds them into
    a dict-of-current-facts. The other Phase 2 event types
    (INGEST / INGEST_TURN / EXTRACT_PREF / KG_TRIPLE) pass
    through untouched.
  - Idempotency is enforced inside ``apply``: an event whose
    ``idempotency_key`` has already been applied is a no-op
    (state returned unchanged).
  - Output JSON is canonical: sorted keys, no whitespace.
    ``serialize_state(s)`` is byte-stable across calls and
    across processes.
  - ``EventSnapshot`` carries
    ``snapshot_id / schema_version / view_id / scope /
      event_seq / event_id_at_seq / created_at /
      state_sha256 / state``. ``state_sha256`` validates the
    serialized state.
  - Log layout::
        <root>/<view_id>/<YYYY-MM-DD>/snapshots.jsonl
    where ``<root>`` is the per-scope event_snapshots dir
    (``ScopePathResolver.store_root('event_snapshots')``).

The implementation file ``src/coordination/event_sourcing.py``
does not exist when this test file is written. Imports below
are RED until 5.1 lands.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest


from src.coordination.event_sourcing import (  # noqa: E402
    EVENT_SOURCING_SCHEMA_VERSION,
    EventSnapshot,
    EventSnapshotLog,
    MemoryFactView,
    make_snapshot_id,
)
from src.coordination.memory_events import make_event


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

def _fact_event(
    *,
    fact_id: str,
    value: str,
    idempotency_key: str,
    scope: str = 'default',
    ts: float = 1.0,
):
    """Build one EXTRACT_FACT event whose content carries
    ``fact_id`` and ``value`` — the shape MemoryFactView consumes."""
    return make_event(
        type='EXTRACT_FACT',
        source='extractor',
        scope=scope,
        content={'fact_id': fact_id, 'value': value},
        idempotency_key=idempotency_key,
    )


def _other_event(
    *,
    event_type: str,
    scope: str = 'default',
):
    """Build one event whose type is NOT EXTRACT_FACT — must be
    a no-op for MemoryFactView per the filter contract."""
    return make_event(
        type=event_type,
        source='someone',
        scope=scope,
        content={'whatever': 'ignored'},
    )


class _FakeClock:
    def __init__(self, now: datetime):
        self._now = now

    def __call__(self) -> datetime:
        return self._now


_FIXED_DAY = datetime(2026, 5, 6, 12, 0, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------- #
# 1. MaterializedView protocol shape                                    #
# --------------------------------------------------------------------- #

class TestMaterializedViewProtocol:
    """The protocol is implicit (any class with the locked
    methods can play). We exercise it via MemoryFactView and
    pin the exact shape so a future view writer can mirror it."""

    def test_view_id_is_class_attribute(self) -> None:
        # view_id sits on the class, not an instance. The replayer
        # in 5.2 references ``view_class.view_id`` without
        # constructing an instance.
        assert hasattr(MemoryFactView, 'view_id')
        assert isinstance(MemoryFactView.view_id, str)

    def test_view_id_is_stable_versioned_string(self) -> None:
        # Lock the v1 id so 5.2 / 5.5 can rely on it as a key.
        # When a future MemoryFactView v2 ships, that's a NEW
        # class with a NEW view_id, NOT a quiet edit here.
        assert MemoryFactView.view_id == 'memory_facts.v1'

    def test_initial_state_returns_a_fresh_dict(self) -> None:
        s1 = MemoryFactView.initial_state()
        s2 = MemoryFactView.initial_state()
        assert isinstance(s1, dict)
        assert s1 == s2
        # Different instances — apply on one must not bleed into
        # the other.
        assert s1 is not s2

    def test_apply_signature_state_event_returns_state(self) -> None:
        # Pure-function fold: takes (state, event), returns new
        # state. The view class itself never holds mutable state.
        s = MemoryFactView.initial_state()
        e = _fact_event(fact_id='f1', value='v1', idempotency_key='k1')
        out = MemoryFactView.apply(s, e)
        assert isinstance(out, dict)

    def test_serialize_state_returns_str(self) -> None:
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(fact_id='f1', value='v1', idempotency_key='k1'),
        )
        out = MemoryFactView.serialize_state(s)
        assert isinstance(out, str)

    def test_deserialize_state_recovers_state(self) -> None:
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(fact_id='f1', value='v1', idempotency_key='k1'),
        )
        payload = MemoryFactView.serialize_state(s)
        recovered = MemoryFactView.deserialize_state(payload)
        assert recovered == s


# --------------------------------------------------------------------- #
# 2. MemoryFactView — filter contract                                   #
# --------------------------------------------------------------------- #

class TestMemoryFactViewFilter:
    def test_extract_fact_modifies_state(self) -> None:
        s0 = MemoryFactView.initial_state()
        e = _fact_event(
            fact_id='f1', value='hello', idempotency_key='k1',
        )
        s1 = MemoryFactView.apply(s0, e)
        assert s1 != s0, 'EXTRACT_FACT must update the state'

    @pytest.mark.parametrize('event_type', [
        'INGEST', 'INGEST_TURN', 'EXTRACT_PREF', 'KG_TRIPLE',
    ])
    def test_non_fact_events_pass_through_unchanged(
        self, event_type: str,
    ) -> None:
        s0 = MemoryFactView.initial_state()
        e = _other_event(event_type=event_type)
        s1 = MemoryFactView.apply(s0, e)
        # Pure pass-through: state must equal initial state.
        assert s1 == s0


# --------------------------------------------------------------------- #
# 3. MemoryFactView — fold semantics + idempotency                      #
# --------------------------------------------------------------------- #

class TestMemoryFactViewFold:
    def test_two_distinct_facts_both_recorded(self) -> None:
        s = MemoryFactView.initial_state()
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='f1', value='alpha', idempotency_key='k1',
        ))
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='f2', value='beta', idempotency_key='k2',
        ))
        # Both folded — exact storage shape is implementation
        # detail, but the values must be retrievable.
        flat = MemoryFactView.serialize_state(s)
        assert 'alpha' in flat and 'beta' in flat

    def test_duplicate_idempotency_key_is_no_op(self) -> None:
        s0 = MemoryFactView.initial_state()
        e = _fact_event(
            fact_id='f1', value='alpha', idempotency_key='k_dup',
        )
        s1 = MemoryFactView.apply(s0, e)
        s2 = MemoryFactView.apply(s1, e)  # same event twice
        # Second apply must be a no-op (state unchanged).
        assert s2 == s1, (
            'duplicate idempotency_key must be a no-op; '
            'apply(apply(s, e), e) == apply(s, e)'
        )

    def test_apply_does_not_mutate_input_state(self) -> None:
        s0 = MemoryFactView.initial_state()
        # Snapshot s0 before apply for byte-equal comparison.
        s0_serialized_before = MemoryFactView.serialize_state(s0)
        e = _fact_event(
            fact_id='f1', value='alpha', idempotency_key='k1',
        )
        s1 = MemoryFactView.apply(s0, e)
        # The new state IS different from s0, but s0 itself is
        # UNCHANGED — pure-function discipline.
        s0_serialized_after = MemoryFactView.serialize_state(s0)
        assert s0_serialized_before == s0_serialized_after, (
            'apply must NOT mutate input state; pure fold contract'
        )
        assert s1 != s0

    def test_fact_id_keys_when_present(self) -> None:
        # When event.content carries fact_id, the dict is keyed by
        # that fact_id (not the idempotency_key). This makes
        # multiple different events for the same fact (e.g.
        # corrections) collapse onto one key.
        s = MemoryFactView.initial_state()
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='alice_birthplace',
            value='London',
            idempotency_key='ext_2026_01_01_a',
        ))
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='alice_birthplace',
            value='Cambridge',
            idempotency_key='ext_2026_05_06_b',  # different key
        ))
        # Both events landed; the dict should reflect the LATER
        # fact's value at fact_id 'alice_birthplace'. Exact key
        # name in the state dict is implementation detail — but
        # the value must be 'Cambridge' (last-write-wins on same
        # fact_id).
        flat = MemoryFactView.serialize_state(s)
        assert 'Cambridge' in flat
        # The earlier value should be GONE (overwritten on same
        # fact_id), unless the implementation deliberately keeps
        # history. For v1, last-write-wins is locked.
        assert 'London' not in flat, (
            'last-write-wins on same fact_id; previous value '
            'should be replaced'
        )

    def test_idempotency_key_used_when_no_fact_id(self) -> None:
        # When content has no fact_id, idempotency_key is the
        # fallback dict key. Different events stored separately.
        s = MemoryFactView.initial_state()
        e1 = make_event(
            type='EXTRACT_FACT', source='x', scope='default',
            content={'value': 'alpha'},  # no fact_id
            idempotency_key='k1',
        )
        e2 = make_event(
            type='EXTRACT_FACT', source='x', scope='default',
            content={'value': 'beta'},
            idempotency_key='k2',
        )
        s = MemoryFactView.apply(s, e1)
        s = MemoryFactView.apply(s, e2)
        flat = MemoryFactView.serialize_state(s)
        assert 'alpha' in flat
        assert 'beta' in flat


# --------------------------------------------------------------------- #
# 4. Canonical serialisation                                            #
# --------------------------------------------------------------------- #

class TestCanonicalSerialization:
    def test_serialize_is_byte_stable(self) -> None:
        s = MemoryFactView.initial_state()
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='f2', value='beta', idempotency_key='k2',
        ))
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='f1', value='alpha', idempotency_key='k1',
        ))
        # Two consecutive serialise calls produce identical bytes.
        a = MemoryFactView.serialize_state(s)
        b = MemoryFactView.serialize_state(s)
        assert a == b

    def test_serialize_is_order_independent(self) -> None:
        # Same set of events applied in different orders should
        # produce the same canonical state IF the events have
        # disjoint fact_id (no last-write-wins ambiguity).
        e_a = _fact_event(
            fact_id='f1', value='alpha', idempotency_key='k1',
        )
        e_b = _fact_event(
            fact_id='f2', value='beta', idempotency_key='k2',
        )
        s_ab = MemoryFactView.apply(
            MemoryFactView.apply(MemoryFactView.initial_state(), e_a),
            e_b,
        )
        s_ba = MemoryFactView.apply(
            MemoryFactView.apply(MemoryFactView.initial_state(), e_b),
            e_a,
        )
        # Canonical JSON must collapse to identical bytes.
        assert MemoryFactView.serialize_state(s_ab) == \
               MemoryFactView.serialize_state(s_ba)

    def test_serialize_uses_sorted_keys(self) -> None:
        s = MemoryFactView.initial_state()
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='zzz', value='last', idempotency_key='kZ',
        ))
        s = MemoryFactView.apply(s, _fact_event(
            fact_id='aaa', value='first', idempotency_key='kA',
        ))
        out = MemoryFactView.serialize_state(s)
        # 'aaa' must appear before 'zzz' in the JSON when sorted.
        assert out.index('aaa') < out.index('zzz')

    def test_serialize_no_whitespace(self) -> None:
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(fact_id='f', value='v', idempotency_key='k'),
        )
        out = MemoryFactView.serialize_state(s)
        # Canonical JSON: no space after ':' or ','.
        assert ': ' not in out
        assert ', ' not in out


# --------------------------------------------------------------------- #
# 5. EventSnapshot dataclass                                            #
# --------------------------------------------------------------------- #

class TestEventSnapshotShape:
    def _build(self, **overrides) -> EventSnapshot:
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(
                fact_id='f1', value='alpha', idempotency_key='k1',
            ),
        )
        serialized = MemoryFactView.serialize_state(s)
        sha256 = hashlib.sha256(serialized.encode('utf-8')).hexdigest()
        defaults = dict(
            snapshot_id='a' * 32,
            schema_version=EVENT_SOURCING_SCHEMA_VERSION,
            view_id=MemoryFactView.view_id,
            scope='default',
            event_seq=1,
            event_id_at_seq='evt_test_001',
            created_at=1.0,
            state_sha256=sha256,
            state=s,
        )
        defaults.update(overrides)
        return EventSnapshot(**defaults)

    def test_locked_top_level_fields(self) -> None:
        snap = self._build()
        for k in ('snapshot_id', 'schema_version', 'view_id',
                  'scope', 'event_seq', 'event_id_at_seq',
                  'created_at', 'state_sha256', 'state'):
            assert hasattr(snap, k), f'EventSnapshot missing field {k!r}'

    def test_snapshot_id_format(self) -> None:
        # uuid hex, 32-char lowercase.
        for _ in range(8):
            sid = make_snapshot_id()
            assert isinstance(sid, str)
            assert re.match(r'^[0-9a-f]{32}$', sid), (
                f'snapshot_id must be 32-char lowercase hex, got {sid!r}'
            )

    def test_state_sha256_validates_serialized_state(self) -> None:
        snap = self._build()
        recomputed = hashlib.sha256(
            MemoryFactView.serialize_state(snap.state).encode('utf-8')
        ).hexdigest()
        assert snap.state_sha256 == recomputed

    def test_to_dict_round_trip(self) -> None:
        snap = self._build()
        d = snap.to_dict()
        snap2 = EventSnapshot.from_dict(d)
        assert snap2 == snap

    def test_to_jsonl_canonical_no_newline(self) -> None:
        snap = self._build()
        line = snap.to_jsonl()
        assert '\n' not in line
        # Sorted top-level keys in the JSON (canonical-JSON path).
        parsed = json.loads(line)
        keys = list(parsed.keys())
        assert keys == sorted(keys)

    def test_invalid_sha256_raises(self) -> None:
        # state_sha256 must match sha256(serialize_state(state)).
        # An EventSnapshot with a bad sha is a tampered-or-corrupt
        # record; constructor refuses it.
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(fact_id='f', value='v', idempotency_key='k'),
        )
        with pytest.raises(ValueError):
            EventSnapshot(
                snapshot_id='a' * 32,
                schema_version=EVENT_SOURCING_SCHEMA_VERSION,
                view_id=MemoryFactView.view_id,
                scope='default',
                event_seq=1,
                event_id_at_seq='evt_test_001',
                created_at=1.0,
                state_sha256='b' * 64,   # ← wrong
                state=s,
            )


# --------------------------------------------------------------------- #
# 6. EventSnapshotLog                                                   #
# --------------------------------------------------------------------- #

class TestEventSnapshotLog:
    def _seed_snapshot(self) -> EventSnapshot:
        s = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            _fact_event(
                fact_id='f1', value='alpha', idempotency_key='k1',
            ),
        )
        serialized = MemoryFactView.serialize_state(s)
        return EventSnapshot(
            snapshot_id=make_snapshot_id(),
            schema_version=EVENT_SOURCING_SCHEMA_VERSION,
            view_id=MemoryFactView.view_id,
            scope='default',
            event_seq=1,
            event_id_at_seq='evt_test_001',
            created_at=1.0,
            state_sha256=hashlib.sha256(serialized.encode('utf-8')).hexdigest(),
            state=s,
        )

    def test_current_path_layout(self, tmp_path: Path) -> None:
        # <root>/<view_id>/<YYYY-MM-DD>/snapshots.jsonl
        root = tmp_path / 'event_snapshots'
        log = EventSnapshotLog(
            root, scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        assert log.current_path() == (
            root / 'memory_facts.v1' / '2026-05-06' / 'snapshots.jsonl'
        )

    def test_append_flush_close(self, tmp_path: Path) -> None:
        root = tmp_path / 'event_snapshots'
        log = EventSnapshotLog(
            root, scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        snap = self._seed_snapshot()
        log.append(snap)
        log.flush()
        log.close()
        assert not log.is_open
        path = root / 'memory_facts.v1' / '2026-05-06' / 'snapshots.jsonl'
        assert path.is_file()
        lines = path.read_text(encoding='utf-8').splitlines()
        assert len(lines) == 1
        decoded = json.loads(lines[0])
        recovered = EventSnapshot.from_dict(decoded)
        assert recovered == snap

    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        log = EventSnapshotLog(
            tmp_path / 'event_snapshots', scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        log.close()  # must not raise

    def test_append_after_close_raises(self, tmp_path: Path) -> None:
        log = EventSnapshotLog(
            tmp_path / 'event_snapshots', scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        with pytest.raises(RuntimeError):
            log.append(self._seed_snapshot())

    def test_read_all_returns_appended_snapshots(
        self, tmp_path: Path,
    ) -> None:
        root = tmp_path / 'event_snapshots'
        log = EventSnapshotLog(
            root, scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        a = self._seed_snapshot()
        b = self._seed_snapshot()
        log.append(a)
        log.append(b)
        log.flush()
        log.close()

        log2 = EventSnapshotLog(
            root, scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        records = log2.read_all()
        assert len(records) == 2
        assert records[0].snapshot_id == a.snapshot_id
        assert records[1].snapshot_id == b.snapshot_id

    def test_log_only_reads_its_own_view_id(self, tmp_path: Path) -> None:
        # A log scoped to view_id='memory_facts.v1' MUST NOT
        # surface snapshots from a sibling view dir under the
        # same root. Pins the per-view-isolation contract.
        root = tmp_path / 'event_snapshots'
        # Seed a sibling view dir with a fake-shaped snapshot.
        other = root / 'other_view.v1' / '2026-05-06'
        other.mkdir(parents=True)
        (other / 'snapshots.jsonl').write_text('{"junk":"data"}\n')

        log = EventSnapshotLog(
            root, scope='default',
            view_id=MemoryFactView.view_id,
            clock=_FakeClock(_FIXED_DAY),
        )
        records = log.read_all()
        assert records == [], (
            'log must only read its own view_id subdir; got '
            f'{records!r}'
        )
