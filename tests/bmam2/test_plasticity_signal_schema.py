"""PlasticitySignal schema contract tests (Phase 3.2).

Locks the source-typed reliability ladder and the target vocabulary
from docs/bmam-2/03-trace.md §PlasticitySignal.

Phase 3.2 is schema + passive emit only. Phase 3.3 will decide
which legacy paths consume signals; until then the only enforcement
this schema does is at construction time.
"""

from __future__ import annotations

import json

import pytest

# Until src/coordination/plasticity_signal.py exists these imports
# fail at collection time. That's the intended red state.
from src.coordination.plasticity_signal import (
    PlasticitySignal,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
    make_signal_id,
)


# ---------- vocabulary locks ----------

def test_signal_source_enum_locked():
    expected = {'USER', 'EVALUATOR', 'ENVIRONMENT', 'ARBITER', 'HEURISTIC'}
    actual = {m.name for m in SignalSource}
    assert actual == expected, (
        f'SignalSource drift: extra={actual - expected}, '
        f'missing={expected - actual}'
    )


def test_target_kind_enum_locked():
    expected = {'AGENT', 'ROUTE', 'RETRIEVER', 'MEMORY', 'COMPRESSION_RULE'}
    actual = {m.name for m in TargetKind}
    assert actual == expected, (
        f'TargetKind drift: extra={actual - expected}, '
        f'missing={expected - actual}'
    )


# ---------- signal_id helper ----------

def test_make_signal_id_returns_uuid_hex():
    sid = make_signal_id()
    assert isinstance(sid, str)
    assert len(sid) == 32
    assert all(c in '0123456789abcdef' for c in sid)


def test_make_signal_id_unique():
    assert make_signal_id() != make_signal_id()


# ---------- factory + required fields ----------

def _ok_kwargs(**override):
    base = dict(
        scope='default',
        source=SignalSource.USER,
        reliability=0.9,
        target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
        polarity=1.0,
        evidence=['req_abc'],
    )
    base.update(override)
    return base


def test_make_signal_populates_required_fields():
    s = make_signal(**_ok_kwargs())
    assert s.scope == 'default'
    assert s.source == SignalSource.USER
    assert s.reliability == 0.9
    assert s.target.kind == TargetKind.ROUTE
    assert s.target.id == 'factual'
    assert s.polarity == 1.0
    assert s.evidence == ['req_abc']
    assert s.signal_id and len(s.signal_id) == 32
    assert s.schema_version >= 1
    assert s.ts > 0


def test_make_signal_accepts_source_string():
    s = make_signal(**_ok_kwargs(source='heuristic', reliability=0.3))
    assert s.source == SignalSource.HEURISTIC


def test_make_signal_rejects_unknown_source():
    with pytest.raises(ValueError):
        make_signal(**_ok_kwargs(source='WRONG'))


def test_make_signal_accepts_target_kind_string():
    t = SignalTarget(kind='retriever', id='dense')
    assert t.kind == TargetKind.RETRIEVER


def test_make_signal_rejects_unknown_target_kind():
    with pytest.raises(ValueError):
        SignalTarget(kind='WRONG', id='x')


# ---------- reliability ladder (the locked rule) ----------

def test_heuristic_reliability_capped_at_0_3():
    """HEURISTIC signals must NEVER claim >0.3 reliability — they are
    rule-based guesses, not evidence. Phase 3.3 consumers will gate
    on reliability; raising the cap is a contract change.
    """
    # 0.3 itself is fine (boundary inclusive).
    s = make_signal(**_ok_kwargs(source=SignalSource.HEURISTIC, reliability=0.3))
    assert s.reliability == 0.3
    # Anything above 0.3 must reject.
    for bad in (0.31, 0.5, 0.9, 1.0):
        with pytest.raises(ValueError):
            make_signal(**_ok_kwargs(source=SignalSource.HEURISTIC, reliability=bad))


def test_environment_reliability_capped_at_0_5():
    """ENVIRONMENT is between heuristic and trusted human/arbiter
    sources. It is not in the "allowed >0.5" set, so its hard cap
    is 0.5 inclusive."""
    s = make_signal(**_ok_kwargs(source=SignalSource.ENVIRONMENT, reliability=0.5))
    assert s.reliability == 0.5
    for bad in (0.51, 0.7, 1.0):
        with pytest.raises(ValueError):
            make_signal(
                **_ok_kwargs(source=SignalSource.ENVIRONMENT, reliability=bad)
            )


def test_user_evaluator_arbiter_can_exceed_0_5():
    """The three "trusted" sources are allowed reliability > 0.5,
    up to 1.0 inclusive."""
    for src in (SignalSource.USER, SignalSource.EVALUATOR, SignalSource.ARBITER):
        for r in (0.6, 0.85, 1.0):
            s = make_signal(**_ok_kwargs(source=src, reliability=r))
            assert s.reliability == r


def test_reliability_must_be_in_unit_interval():
    """Hard schema-level guard regardless of source."""
    for bad in (-0.01, -1.0, 1.01, 2.0):
        with pytest.raises(ValueError):
            make_signal(**_ok_kwargs(reliability=bad))


def test_polarity_must_be_in_signed_unit_interval():
    """Polarity is a normalised reward direction in [-1.0, 1.0]."""
    s = make_signal(**_ok_kwargs(polarity=-1.0))
    assert s.polarity == -1.0
    s = make_signal(**_ok_kwargs(polarity=0.0))
    assert s.polarity == 0.0
    for bad in (-1.01, 1.01, 2.0):
        with pytest.raises(ValueError):
            make_signal(**_ok_kwargs(polarity=bad))


# ---------- evidence references ----------

def test_evidence_accepts_request_id_strings():
    s = make_signal(**_ok_kwargs(evidence=['req_1', 'req_2']))
    assert s.evidence == ['req_1', 'req_2']


def test_evidence_accepts_event_id_strings():
    """An evidence entry may equally be a MemoryEvent.event_id —
    Phase 3.2 does not distinguish; consumers in Phase 3.3 will
    look up references against either log."""
    s = make_signal(**_ok_kwargs(evidence=['evt_abc123']))
    assert s.evidence == ['evt_abc123']


def test_evidence_can_be_empty():
    """Some heuristic signals fire from telemetry alone with no
    request bound; empty evidence is allowed but downstream
    consumers should treat unanchored signals with caution."""
    s = make_signal(**_ok_kwargs(
        source=SignalSource.HEURISTIC, reliability=0.3, evidence=[],
    ))
    assert s.evidence == []


# ---------- serialisation ----------

def test_jsonl_roundtrip():
    s = make_signal(**_ok_kwargs(
        source=SignalSource.EVALUATOR,
        reliability=0.8,
        target=SignalTarget(kind=TargetKind.AGENT, id='hippocampus'),
        polarity=-0.5,
        evidence=['req_x', 'evt_y'],
        metadata={'note': 'rebuttal received'},
    ))
    line = s.to_jsonl()
    assert '\n' not in line
    d = json.loads(line)
    s2 = PlasticitySignal.from_dict(d)
    assert s2.signal_id == s.signal_id
    assert s2.source == s.source
    assert s2.reliability == s.reliability
    assert s2.target.kind == s.target.kind
    assert s2.target.id == s.target.id
    assert s2.polarity == s.polarity
    assert s2.evidence == s.evidence
    assert (s2.metadata or {}).get('note') == 'rebuttal received'


def test_jsonl_canonical_form():
    s = make_signal(**_ok_kwargs())
    line = s.to_jsonl()
    parsed = json.loads(line)
    canon = json.dumps(
        parsed, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, default=str,
    )
    assert canon == line


def test_source_and_target_kind_serialised_as_strings():
    s = make_signal(**_ok_kwargs(
        source=SignalSource.ARBITER,
        reliability=0.7,
        target=SignalTarget(kind=TargetKind.MEMORY, id='mem_42'),
    ))
    d = json.loads(s.to_jsonl())
    assert isinstance(d['source'], str)
    assert d['source'] in ('arbiter', 'ARBITER')
    assert isinstance(d['target']['kind'], str)
    assert d['target']['kind'] in ('memory', 'MEMORY')
