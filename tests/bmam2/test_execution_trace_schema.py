"""ExecutionTrace schema contract tests.

Asserts the locked minimum-field schema from
docs/bmam-2/03-trace.md §Q2 plus the user-confirmed naming
(started_at / ended_at / status / strategies_used / fallbacks_used).
"""

from __future__ import annotations

import json

import pytest

# Until src/coordination/execution_trace.py exists, these imports
# fail at collection time. That's the intended red state.
from src.coordination.execution_trace import (
    ExecutionTrace,
    TraceStatus,
    make_request_id,
    make_trace,
)


# ---------- vocabulary ----------

def test_trace_status_enum_locked():
    """Status vocabulary is contracted: SUCCESS / ERROR / TIMEOUT.

    Adding a value is a contract change.
    """
    expected = {'SUCCESS', 'ERROR', 'TIMEOUT'}
    actual = {member.name for member in TraceStatus}
    assert actual == expected, (
        f'TraceStatus drift: extra={actual - expected}, '
        f'missing={expected - actual}'
    )


# ---------- request_id helper ----------

def test_make_request_id_returns_uuid_hex():
    rid = make_request_id()
    assert isinstance(rid, str)
    assert len(rid) == 32, f'expected uuid4 hex (32 chars), got {len(rid)}'
    assert all(c in '0123456789abcdef' for c in rid)


def test_make_request_id_unique():
    a = make_request_id()
    b = make_request_id()
    assert a != b


# ---------- factory + required fields ----------

def test_make_trace_populates_required_fields():
    """Per §Q2 + user-confirmed naming, the 13 fields must exist."""
    t = make_trace(
        request_id='req_abc',
        scope='default',
        query='hello',
        started_at=1000.0,
        ended_at=1001.5,
        status=TraceStatus.SUCCESS,
        agents_involved=['conversation'],
        retrieved_memory_ids=['mem_1', 'mem_2'],
        strategies_used=['hybrid'],
        fallbacks_used=[],
        errors=[],
        final_answer='hi',
        confidence=0.85,
    )
    assert t.request_id == 'req_abc'
    assert t.scope == 'default'
    assert t.query == 'hello'
    assert t.started_at == 1000.0
    assert t.ended_at == 1001.5
    assert t.status == TraceStatus.SUCCESS
    assert t.agents_involved == ['conversation']
    assert t.retrieved_memory_ids == ['mem_1', 'mem_2']
    assert t.strategies_used == ['hybrid']
    assert t.fallbacks_used == []
    assert t.errors == []
    assert t.final_answer == 'hi'
    assert t.confidence == 0.85
    assert t.schema_version >= 1


def test_make_trace_accepts_status_string():
    """Convenience: callers may pass status as a string."""
    t = make_trace(
        request_id='r', scope='s', query='q',
        started_at=0.0, ended_at=1.0,
        status='timeout',
        agents_involved=[], retrieved_memory_ids=[],
        strategies_used=[], fallbacks_used=[], errors=['deadline'],
        final_answer='', confidence=None,
    )
    assert t.status == TraceStatus.TIMEOUT


def test_make_trace_rejects_unknown_status():
    with pytest.raises(ValueError):
        make_trace(
            request_id='r', scope='s', query='q',
            started_at=0.0, ended_at=1.0,
            status='WRONG',
            agents_involved=[], retrieved_memory_ids=[],
            strategies_used=[], fallbacks_used=[], errors=[],
            final_answer='', confidence=None,
        )


def test_confidence_optional():
    """Per user spec: confidence may be None when not available."""
    t = make_trace(
        request_id='r', scope='s', query='q',
        started_at=0.0, ended_at=1.0,
        status=TraceStatus.SUCCESS,
        agents_involved=[], retrieved_memory_ids=[],
        strategies_used=[], fallbacks_used=[], errors=[],
        final_answer='ok', confidence=None,
    )
    assert t.confidence is None


# ---------- serialisation roundtrip ----------

def test_jsonl_roundtrip():
    """to_jsonl / from_dict survive a roundtrip."""
    t = make_trace(
        request_id='req_1', scope='default', query='who painted X?',
        started_at=1.0, ended_at=2.5,
        status=TraceStatus.SUCCESS,
        agents_involved=['hippocampus', 'capability_orchestrator'],
        retrieved_memory_ids=['m1', 'm2', 'm3'],
        strategies_used=['hybrid'],
        fallbacks_used=[],
        errors=[],
        final_answer='Caroline did',
        confidence=0.9,
    )
    line = t.to_jsonl()
    assert '\n' not in line
    d = json.loads(line)
    t2 = ExecutionTrace.from_dict(d)
    assert t2.request_id == t.request_id
    assert t2.scope == t.scope
    assert t2.query == t.query
    assert t2.status == t.status
    assert t2.agents_involved == t.agents_involved
    assert t2.retrieved_memory_ids == t.retrieved_memory_ids
    assert t2.confidence == t.confidence


def test_jsonl_canonical_form():
    """Lines must be deterministic for diffing."""
    t = make_trace(
        request_id='r', scope='s', query='q',
        started_at=0.0, ended_at=1.0,
        status=TraceStatus.SUCCESS,
        agents_involved=['b', 'a'],  # caller-provided order preserved
        retrieved_memory_ids=[], strategies_used=[],
        fallbacks_used=[], errors=[],
        final_answer='', confidence=None,
    )
    line = t.to_jsonl()
    parsed = json.loads(line)
    canon = json.dumps(
        parsed, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, default=str,
    )
    assert canon == line


def test_status_serialised_as_string():
    """Status enum must round-trip as a string in JSON, not as int."""
    t = make_trace(
        request_id='r', scope='s', query='q',
        started_at=0.0, ended_at=1.0,
        status=TraceStatus.ERROR,
        agents_involved=[], retrieved_memory_ids=[],
        strategies_used=[], fallbacks_used=[], errors=['oops'],
        final_answer='', confidence=None,
    )
    d = json.loads(t.to_jsonl())
    assert isinstance(d['status'], str)
    assert d['status'] in ('error', 'ERROR')  # tolerate either case
