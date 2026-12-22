"""Phase 4.4-e — Jaccard-based retrieved_memory_ids comparison.

The Phase 4.4-d third-run note showed that memory-state pinning
moved underlying retrieval overlap from ~0 (uniformly disjoint)
to avg Jaccard 0.62 (4/10 plans above 0.5) — but the gate metric
saw no movement because the strict ``set_equal`` comparator
flips on a single differing element.

This phase replaces the strict ``set_equal_match/mismatch`` mode
for ``retrieved_memory_ids`` with a tolerant ``tolerant_match``
entry whose ``score`` field carries the Jaccard coefficient.
The gate (4.4-e in test_replay_gate_uses_jaccard_*.py) then
classifies pass/fail by threshold and reports both
``jaccard_mean`` and ``set_equal_count`` (diagnostic).

Locked in this file:

  - ``ReplayDiffEntry`` gets one new field: ``score: Optional[float]``.
    None for non-tolerant entries; populated for ``tolerant_match``
    on ``retrieved_memory_ids``.

  - retrieved_memory_ids comparator behaviour:
      * both empty → skipped(reason='missing_retrieved_memory_ids')
        (existing diagnostic-only contract preserved)
      * one empty, one non-empty → tolerant_match, score=0.0
        (ZERO overlap is real signal, NOT skipped)
      * both non-empty → tolerant_match, score=|A∩B|/|A∪B|

  - Score is computed on **sets** (order/multiplicity ignored),
    matching the underlying semantics of the original
    set_equal contract.

  - Round-trips through ReplayDiffEntry's existing
    serialisation/equality (no new dataclass shape, just one
    optional field).
"""

from __future__ import annotations

from typing import List, Optional

import pytest

from src.coordination.replay_diff import (
    ReplayDiff,
    ReplayDiffEntry,
    compute_replay_diff,
)
from src.coordination.execution_trace import (
    ExecutionTrace,
    TraceStatus,
    make_trace,
)
from src.coordination.route_plan import (
    SchedulerPlan,
    make_plan,
)


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _trace(
    *,
    request_id: str = 'r1',
    scope: str = 'default',
    retrieved: Optional[List[str]] = None,
) -> ExecutionTrace:
    return make_trace(
        request_id=request_id,
        scope=scope,
        query='q?',
        started_at=1.0, ended_at=2.0,
        status=TraceStatus.SUCCESS,
        agents_involved=['hippocampus'],
        retrieved_memory_ids=list(retrieved or []),
        strategies_used=[], fallbacks_used=[], errors=[],
        final_answer='ans', confidence=0.7,
    )


def _plan(
    *,
    plan_id: str = 'p1',
    request_id: str = 'r1',
    scope: str = 'default',
) -> SchedulerPlan:
    return make_plan(
        plan_id=plan_id,
        request_id=request_id,
        scope=scope,
        started_at=1.0, ended_at=2.0,
    )


def _retrieve_entry(diff: ReplayDiff) -> ReplayDiffEntry:
    matches = [e for e in diff.entries if e.field == 'retrieved_memory_ids']
    assert len(matches) == 1, (
        f'expected exactly one retrieved_memory_ids entry, got '
        f'{len(matches)}: {matches!r}'
    )
    return matches[0]


# --------------------------------------------------------------------- #
# 1. ReplayDiffEntry has score field                                    #
# --------------------------------------------------------------------- #

class TestEntryShape:
    def test_score_field_defaults_none(self) -> None:
        e = ReplayDiffEntry(
            field='whatever',
            mode='exact_match',
            expected='a',
            actual='a',
        )
        assert hasattr(e, 'score')
        assert e.score is None

    def test_score_field_accepts_float(self) -> None:
        e = ReplayDiffEntry(
            field='retrieved_memory_ids',
            mode='tolerant_match',
            expected=['a'], actual=['a'],
            score=1.0,
        )
        assert e.score == 1.0


# --------------------------------------------------------------------- #
# 2. Identical / disjoint / partial overlap                             #
# --------------------------------------------------------------------- #

class TestJaccardScoring:
    def test_identical_sets_score_1_0(self) -> None:
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'b', 'c']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['c', 'b', 'a']),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(1.0)

    def test_disjoint_sets_score_0_0(self) -> None:
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'b', 'c']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['x', 'y', 'z']),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(0.0)

    def test_partial_overlap_score_correct(self) -> None:
        # |A ∩ B| = 2 ('b', 'c'); |A ∪ B| = 4 ('a','b','c','d')
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'b', 'c']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['b', 'c', 'd']),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(2.0 / 4.0)

    def test_set_semantics_ignore_duplicates(self) -> None:
        # Multiplicity ignored: ['a','a','b'] vs ['a','b'] → score 1.0
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'a', 'b']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['b', 'a']),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(1.0)


# --------------------------------------------------------------------- #
# 3. Empty-set semantics                                                #
# --------------------------------------------------------------------- #

class TestEmptySetSemantics:
    def test_both_empty_skipped(self) -> None:
        # Both retrievals empty (e.g. ERROR/TIMEOUT cohort).
        # Diagnostic-only — no signal to score.
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=[]),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=[]),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'skipped'
        assert e.reason == 'missing_retrieved_memory_ids'
        # No score attached when skipped — there's nothing to score.
        assert e.score is None

    def test_original_empty_replay_nonempty_score_0_0(self) -> None:
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=[]),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['a', 'b']),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(0.0), (
            'one-empty-one-non-empty must produce zero overlap '
            '(real signal, not skipped)'
        )

    def test_original_nonempty_replay_empty_score_0_0(self) -> None:
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'b']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=[]),
        )
        e = _retrieve_entry(d)
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(0.0)


# --------------------------------------------------------------------- #
# 4. ReplayDiff aggregate predicates unaffected                         #
# --------------------------------------------------------------------- #

class TestPredicates:
    def test_tolerant_match_does_NOT_count_as_exact_mismatch(self) -> None:
        # Even with score < 1.0 (partial overlap), the entry is
        # mode='tolerant_match' — has_exact_mismatches stays False.
        # The strict failure predicate is unchanged; gate-side
        # threshold logic is what decides pass/fail.
        d = compute_replay_diff(
            original_plan=_plan(),
            original_trace=_trace(retrieved=['a', 'b']),
            replay_plan=_plan(plan_id='p2', request_id='r2',
                              scope='_replay_r2'),
            replay_trace=_trace(request_id='r2', scope='_replay_r2',
                                retrieved=['c', 'd']),  # score=0
        )
        # The other carve-out fields (request_id, scope etc.) are
        # exact_mismatch by design — but retrieved_memory_ids
        # itself is tolerant_match, NOT mismatch.
        rmi = _retrieve_entry(d)
        assert rmi.mode == 'tolerant_match'
        # And it must NOT appear in exact_mismatches.
        rmi_in_mismatches = [
            x for x in d.exact_mismatches
            if x.field == 'retrieved_memory_ids'
        ]
        assert rmi_in_mismatches == []
