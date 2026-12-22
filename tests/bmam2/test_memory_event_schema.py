"""MemoryEvent schema + idempotency contract.

Asserts the eight required fields, the controlled `type`
vocabulary, the canonical-JSON idempotency formula, and the
factory's defaults. Contract: docs/bmam-2/02-memory-event.md §Q1,
§Q4, §Q5.
"""

from __future__ import annotations

import json

import pytest

# Until src/coordination/memory_events.py exists, this import fails
# at collection. That's the intended red state.
from src.coordination.memory_events import (
    EVENT_TYPES,
    MemoryEvent,
    make_event,
    make_idempotency_key,
)


# ---------- vocabulary ----------

def test_event_type_vocabulary_locked():
    """Adding a type to the vocabulary is a contract change.

    The doc-locked set started at five Phase 2.x types
    (INGEST / INGEST_TURN / EXTRACT_FACT / EXTRACT_PREF /
    KG_TRIPLE) and the hard-delete-cascade design adds a
    sixth: ``DELETE_TOMBSTONE`` (one operator-issued hard
    delete; tombstones the target id, append-only). Any
    further extension MUST update both the doc and this
    test.
    """
    expected = {
        'INGEST', 'INGEST_TURN',
        'EXTRACT_FACT', 'EXTRACT_PREF', 'KG_TRIPLE',
        'DELETE_TOMBSTONE',
    }
    assert set(EVENT_TYPES) == expected, (
        f'vocabulary drift: extra={set(EVENT_TYPES) - expected}, '
        f'missing={expected - set(EVENT_TYPES)}'
    )


# ---------- DELETE_TOMBSTONE — schema-only contract ----------

class TestDeleteTombstoneSchema:
    """Phase: hard-delete-cascade design §Tombstone event schema.

    These tests pin the SCHEMA shape only — no cascade logic,
    no CLI, no reader filter. The tombstone is just another
    MemoryEvent with a controlled `type`. Future commits add
    the cascade module that constructs these.
    """

    def test_delete_tombstone_in_event_types(self) -> None:
        assert 'DELETE_TOMBSTONE' in EVENT_TYPES

    def test_make_event_accepts_delete_tombstone(self) -> None:
        e = make_event(
            type='DELETE_TOMBSTONE',
            source='hard_delete',
            scope='default',
            content={
                'target_kind': 'memory_id',
                'target_id': 'abc123',
                'cascade': {
                    'brain_memory_db': {'deleted_rows': 1, 'ok': True},
                },
                'skipped': [
                    {'surface': 'events.jsonl',
                     'reason': 'append-only contract'},
                ],
                'operator': {
                    'tool': 'hard_delete.py',
                    'reason': 'GDPR request',
                },
                'ended_with_failure': False,
            },
        )
        assert e.type == 'DELETE_TOMBSTONE'
        assert e.source == 'hard_delete'
        assert e.content['target_id'] == 'abc123'

    def test_delete_tombstone_round_trips_via_to_dict(self) -> None:
        e = make_event(
            type='DELETE_TOMBSTONE',
            source='hard_delete',
            scope='alice',
            content={
                'target_kind': 'event_id',
                'target_id': 'evt_xyz',
                'cascade': {},
                'skipped': [],
                'operator': {'tool': 'hard_delete.py'},
                'ended_with_failure': False,
            },
        )
        recovered = MemoryEvent.from_dict(e.to_dict())
        assert recovered == e
        assert recovered.type == 'DELETE_TOMBSTONE'

    def test_delete_tombstone_round_trips_via_jsonl(self) -> None:
        e = make_event(
            type='DELETE_TOMBSTONE',
            source='hard_delete',
            scope='alice',
            content={
                'target_kind': 'memory_id',
                'target_id': 'mem_777',
                'cascade': {
                    'faiss_index': {
                        'removed': 1, 'ok': True, 'fallback': False,
                    },
                },
                'operator': {'tool': 'hard_delete.py'},
                'ended_with_failure': False,
            },
        )
        line = e.to_jsonl()
        # canonical JSON: one line, no trailing newline
        assert '\n' not in line
        d = json.loads(line)
        recovered = MemoryEvent.from_dict(d)
        assert recovered == e

    def test_delete_tombstone_idempotency_key_stable(self) -> None:
        # Two tombstones for the same target id with the same
        # content payload share an idempotency_key — protects
        # against accidental double-emit during retry.
        content = {
            'target_kind': 'memory_id',
            'target_id': 'mem_dup',
            'cascade': {},
            'skipped': [],
            'operator': {'tool': 'hard_delete.py'},
            'ended_with_failure': False,
        }
        k1 = make_idempotency_key('default', 'DELETE_TOMBSTONE', content)
        k2 = make_idempotency_key('default', 'DELETE_TOMBSTONE', content)
        assert k1 == k2

    def test_delete_tombstone_idempotency_key_differs_by_target(
        self,
    ) -> None:
        a = make_idempotency_key(
            'default', 'DELETE_TOMBSTONE',
            {'target_id': 'mem_a', 'target_kind': 'memory_id'},
        )
        b = make_idempotency_key(
            'default', 'DELETE_TOMBSTONE',
            {'target_id': 'mem_b', 'target_kind': 'memory_id'},
        )
        assert a != b


def test_make_event_rejects_unknown_type():
    with pytest.raises(ValueError) as exc:
        make_event(
            type='WRONG_TYPE',
            source='test',
            scope='default',
            content={'k': 'v'},
        )
    assert 'WRONG_TYPE' in str(exc.value)


# ---------- required fields ----------

def test_make_event_populates_required_fields():
    """Per §Q1 the eight required fields must all be set."""
    e = make_event(
        type='INGEST',
        source='test_source',
        scope='default',
        content={'text': 'hello'},
    )
    assert e.event_id and isinstance(e.event_id, str)
    assert isinstance(e.schema_version, int) and e.schema_version >= 1
    assert e.scope == 'default'
    assert isinstance(e.ts, float) and e.ts > 0
    assert e.type == 'INGEST'
    assert e.source == 'test_source'
    assert e.content == {'text': 'hello'}
    assert e.idempotency_key and isinstance(e.idempotency_key, str)


def test_event_id_unique_across_calls():
    a = make_event(type='INGEST', source='s', scope='default', content={'x': 1})
    b = make_event(type='INGEST', source='s', scope='default', content={'x': 1})
    assert a.event_id != b.event_id, 'event_id must be unique per emission'


# ---------- idempotency formula ----------

def test_idempotency_key_stable_for_same_inputs():
    k1 = make_idempotency_key('default', 'INGEST', {'a': 1, 'b': 2})
    k2 = make_idempotency_key('default', 'INGEST', {'a': 1, 'b': 2})
    assert k1 == k2


def test_idempotency_key_canonical_independent_of_dict_order():
    """sort_keys must canonicalise so emit order doesn't matter."""
    k1 = make_idempotency_key('default', 'INGEST', {'a': 1, 'b': 2})
    k2 = make_idempotency_key('default', 'INGEST', {'b': 2, 'a': 1})
    assert k1 == k2


def test_idempotency_key_differs_by_scope():
    k_a = make_idempotency_key('user_a', 'INGEST', {'x': 1})
    k_b = make_idempotency_key('user_b', 'INGEST', {'x': 1})
    assert k_a != k_b


def test_idempotency_key_differs_by_type():
    k_ingest = make_idempotency_key('default', 'INGEST', {'x': 1})
    k_fact = make_idempotency_key('default', 'EXTRACT_FACT', {'x': 1})
    assert k_ingest != k_fact


def test_idempotency_key_differs_by_content():
    k1 = make_idempotency_key('default', 'INGEST', {'x': 1})
    k2 = make_idempotency_key('default', 'INGEST', {'x': 2})
    assert k1 != k2


def test_idempotency_key_truncated_to_32_hex():
    """128-bit truncation per §Q4."""
    k = make_idempotency_key('default', 'INGEST', {'x': 1})
    assert len(k) == 32
    assert all(c in '0123456789abcdef' for c in k)


def test_make_event_uses_caller_supplied_idempotency_key():
    """Caller may override (e.g. when a stable memory_id exists)."""
    e = make_event(
        type='INGEST', source='s', scope='default',
        content={'x': 1},
        idempotency_key='caller_supplied_key',
    )
    assert e.idempotency_key == 'caller_supplied_key'


# ---------- provenance tier ----------

def test_metadata_optional():
    """Phase 2 schema permits omitted metadata."""
    e = make_event(type='INGEST', source='s', scope='default', content={})
    assert e.metadata is None or isinstance(e.metadata, dict)


def test_metadata_provenance_tier_passes_through():
    e = make_event(
        type='INGEST', source='s', scope='default', content={},
        metadata={'provenance_tier': 1},
    )
    assert e.metadata['provenance_tier'] == 1


# ---------- serialisation roundtrip ----------

def test_jsonl_roundtrip():
    """to_jsonl emits a single line that from_dict can parse back."""
    e = make_event(
        type='INGEST', source='s', scope='default',
        content={'text': 'hi', 'n': 3},
        metadata={'provenance_tier': 1, 'salience': 0.7},
    )
    line = e.to_jsonl()
    assert '\n' not in line, 'jsonl line must not contain its own newline'
    d = json.loads(line)
    e2 = MemoryEvent.from_dict(d)
    assert e2.event_id == e.event_id
    assert e2.scope == e.scope
    assert e2.type == e.type
    assert e2.content == e.content
    assert e2.idempotency_key == e.idempotency_key
    assert e2.metadata == e.metadata


def test_jsonl_serialisation_is_canonical_json():
    """Lines must be deterministic so cat/jq diffs are clean."""
    e = make_event(
        type='INGEST', source='s', scope='default',
        content={'b': 2, 'a': 1},
    )
    line = e.to_jsonl()
    # Simple invariants: no trailing comma, no whitespace runs, valid JSON.
    parsed = json.loads(line)
    assert isinstance(parsed, dict)
    # Re-serialising the parsed object with the same canonical settings
    # should produce the same line.
    canon = json.dumps(parsed, sort_keys=True, separators=(',', ':'),
                       ensure_ascii=False, default=str)
    assert canon == line
