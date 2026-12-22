"""Phase 4.4-e — replay-gate aggregator + threshold for the
new tolerant ``retrieved_memory_ids`` Jaccard score.

After 4.4-c made memory-state pinning operational, the
underlying retrieval overlap improved (avg Jaccard 0.62, 4/10
above 0.5) but the strict ``set_equal`` metric flagged 80%
mismatch because it flips on any single differing element. This
phase replaces the strict comparison with a tolerant Jaccard
score and updates the gate to:

  - Classify a per-pair pass/fail by Jaccard threshold
    (default 0.5; v1 value per design refresh).
  - Count exactly-equal sets separately as a diagnostic
    (``set_equal_count``).
  - Compute ``jaccard_mean`` over populated pairs.
  - Surface both in the JSON report alongside the existing
    ``divergence_rate``.

Locked in this file:

  - ``FieldOutcome`` for ``retrieved_memory_ids`` exposes
    ``jaccard_mean`` (float, 0.0 if no populated pairs) and
    ``set_equal_count`` (int).
  - Other fields (status, agent_dispatch, etc.) keep
    ``jaccard_mean=None`` and ``set_equal_count=None`` —
    Jaccard semantics are field-specific.
  - ``apply_gate`` for ``retrieved_memory_ids`` defines a pair
    as match iff its Jaccard score >= ``jaccard_threshold``.
    The existing per-field divergence_rate <= threshold rule
    still gates pass/fail.
  - JSON output schema additively gains ``jaccard_mean`` /
    ``set_equal_count`` per field. Round-trip preserves them.
"""

from __future__ import annotations

import json
from typing import List, Optional

import pytest

from src.coordination.replay_diff import (
    ReplayDiff,
    ReplayDiffEntry,
)
from src.coordination.replay_gate import (
    GATED_FIELDS,
    FieldOutcome,
    JACCARD_FIELDS,
    JACCARD_MATCH_THRESHOLD,
    ReplayGateReport,
    aggregate_field_outcomes,
    apply_gate,
)


# --------------------------------------------------------------------- #
# Synthetic ReplayDiff builders                                         #
# --------------------------------------------------------------------- #

def _diff_with_retrieved_score(score: float) -> ReplayDiff:
    """Build a ReplayDiff carrying one ``retrieved_memory_ids``
    tolerant_match entry with a chosen Jaccard score, plus the
    other gated fields all matching exactly. The non-Jaccard
    fields stay ``populated_pairs > 0`` so the gate has signal
    on them; we focus on retrieved_memory_ids behaviour.
    """
    return ReplayDiff(entries=[
        ReplayDiffEntry(
            field='route_decision.recommended_strategy',
            mode='exact_match', expected='hybrid', actual='hybrid',
        ),
        ReplayDiffEntry(
            field='agent_dispatch',
            mode='exact_match', expected=['a'], actual=['a'],
        ),
        ReplayDiffEntry(
            field='agents_involved',
            mode='set_equal_match', expected=['a'], actual=['a'],
        ),
        ReplayDiffEntry(
            field='retrieved_memory_ids',
            mode='tolerant_match',
            expected=['a', 'b', 'c'],
            actual=['a', 'b', 'd'],
            score=score,
        ),
        ReplayDiffEntry(
            field='status',
            mode='exact_match', expected='success', actual='success',
        ),
    ])


def _diff_with_retrieved_skipped() -> ReplayDiff:
    return ReplayDiff(entries=[
        ReplayDiffEntry(field='route_decision.recommended_strategy',
                        mode='exact_match', expected='h', actual='h'),
        ReplayDiffEntry(field='agent_dispatch',
                        mode='exact_match', expected=['a'], actual=['a']),
        ReplayDiffEntry(field='agents_involved',
                        mode='set_equal_match', expected=[], actual=[]),
        ReplayDiffEntry(field='retrieved_memory_ids',
                        mode='skipped', expected=None, actual=None,
                        reason='missing_retrieved_memory_ids'),
        ReplayDiffEntry(field='status',
                        mode='exact_match', expected='success',
                        actual='success'),
    ])


# --------------------------------------------------------------------- #
# 1. JACCARD_FIELDS / threshold constant                                #
# --------------------------------------------------------------------- #

class TestConstants:
    def test_jaccard_fields_includes_retrieved_memory_ids(self) -> None:
        assert 'retrieved_memory_ids' in JACCARD_FIELDS

    def test_default_jaccard_threshold_is_0_5(self) -> None:
        # Per design — v1 value. Tightening later is a deliberate
        # gate change, not a comparator change.
        assert JACCARD_MATCH_THRESHOLD == 0.5


# --------------------------------------------------------------------- #
# 2. aggregator records jaccard_mean + set_equal_count                  #
# --------------------------------------------------------------------- #

class TestAggregateRecordsJaccardStats:
    def test_records_jaccard_mean_over_populated_pairs(self) -> None:
        diffs = [
            _diff_with_retrieved_score(1.0),
            _diff_with_retrieved_score(0.8),
            _diff_with_retrieved_score(0.4),
        ]
        outcomes = aggregate_field_outcomes(diffs)
        rmi = outcomes['retrieved_memory_ids']
        assert rmi.jaccard_mean == pytest.approx(
            (1.0 + 0.8 + 0.4) / 3.0
        )
        # 1/3 had jaccard==1.0
        assert rmi.set_equal_count == 1

    def test_skipped_entries_excluded_from_mean(self) -> None:
        # Skipped + scored mix: skipped does NOT contribute to
        # jaccard_mean's denominator.
        diffs = [
            _diff_with_retrieved_score(1.0),
            _diff_with_retrieved_skipped(),  # contributes nothing
            _diff_with_retrieved_score(0.6),
        ]
        outcomes = aggregate_field_outcomes(diffs)
        rmi = outcomes['retrieved_memory_ids']
        assert rmi.populated_pairs == 2
        assert rmi.skipped == 1
        assert rmi.jaccard_mean == pytest.approx((1.0 + 0.6) / 2.0)
        assert rmi.set_equal_count == 1

    def test_score_at_threshold_counts_as_match(self) -> None:
        # Score exactly equal to the cutoff (0.5) → match (>= rule).
        diffs = [_diff_with_retrieved_score(0.5)]
        outcomes = aggregate_field_outcomes(diffs)
        rmi = outcomes['retrieved_memory_ids']
        assert rmi.matches == 1
        assert rmi.mismatches == 0

    def test_score_below_threshold_counts_as_mismatch(self) -> None:
        diffs = [_diff_with_retrieved_score(0.4)]
        outcomes = aggregate_field_outcomes(diffs)
        rmi = outcomes['retrieved_memory_ids']
        assert rmi.matches == 0
        assert rmi.mismatches == 1

    def test_score_at_one_increments_set_equal_count(self) -> None:
        diffs = [
            _diff_with_retrieved_score(1.0),
            _diff_with_retrieved_score(0.99),  # close, but not exact
            _diff_with_retrieved_score(1.0),
        ]
        outcomes = aggregate_field_outcomes(diffs)
        rmi = outcomes['retrieved_memory_ids']
        assert rmi.set_equal_count == 2

    def test_non_jaccard_fields_have_no_jaccard_mean(self) -> None:
        diffs = [_diff_with_retrieved_score(1.0)]
        outcomes = aggregate_field_outcomes(diffs)
        # status / agent_dispatch / etc. carry None for the new
        # diagnostic fields — Jaccard semantics are field-specific.
        for fname in GATED_FIELDS:
            if fname == 'retrieved_memory_ids':
                continue
            fo = outcomes[fname]
            assert fo.jaccard_mean is None, (
                f'{fname}: jaccard_mean must be None for non-Jaccard '
                f'fields, got {fo.jaccard_mean!r}'
            )
            assert fo.set_equal_count is None


# --------------------------------------------------------------------- #
# 3. apply_gate uses Jaccard threshold for retrieved_memory_ids        #
# --------------------------------------------------------------------- #

class TestApplyGateJaccard:
    def test_gate_passes_when_all_above_threshold(self) -> None:
        diffs = [_diff_with_retrieved_score(s) for s in
                 (1.0, 0.9, 0.8, 0.7, 0.6, 0.5)]
        outcomes = aggregate_field_outcomes(diffs)
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        assert verdict == 'pass'
        assert failing == []

    def test_gate_fails_when_too_many_below_threshold(self) -> None:
        # 6 pairs above + 4 pairs below = 4/10 = 0.40 mismatch rate.
        # Threshold is 0.10 → fail.
        diffs = (
            [_diff_with_retrieved_score(0.9) for _ in range(6)]
            + [_diff_with_retrieved_score(0.3) for _ in range(4)]
        )
        outcomes = aggregate_field_outcomes(diffs)
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        assert verdict == 'fail'
        assert 'retrieved_memory_ids' in failing

    def test_gate_passes_when_one_pair_below_in_ten(self) -> None:
        # 9 above + 1 below = 0.10 mismatch rate; <= 0.10 passes.
        diffs = (
            [_diff_with_retrieved_score(0.9) for _ in range(9)]
            + [_diff_with_retrieved_score(0.3)]
        )
        outcomes = aggregate_field_outcomes(diffs)
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        assert verdict == 'pass'

    def test_low_populated_jaccard_field_not_gated(self) -> None:
        # populated_pairs < min_populated → not gated even if all
        # below threshold.
        diffs = [_diff_with_retrieved_score(0.0) for _ in range(2)]
        outcomes = aggregate_field_outcomes(diffs)
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        assert 'retrieved_memory_ids' not in failing


# --------------------------------------------------------------------- #
# 4. JSON output schema                                                 #
# --------------------------------------------------------------------- #

class TestJSONOutputSchema:
    def _build_report(self) -> ReplayGateReport:
        diffs = [_diff_with_retrieved_score(s) for s in
                 (1.0, 1.0, 0.8, 0.6, 0.5, 0.3)]
        outcomes = aggregate_field_outcomes(diffs)
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        return ReplayGateReport(
            schema_version=1,
            generated_at='2026-05-05T15:00:00Z',
            snapshot_root='data',
            input_scope='default',
            request_count=6,
            replay_count=6,
            executor_failures=0,
            fields=outcomes,
            overall_rate=0.0,
            verdict=verdict,
            failing_fields=failing,
            git_commit=None,
        )

    def test_per_field_payload_includes_jaccard_diagnostics(self) -> None:
        rep = self._build_report()
        payload = json.loads(rep.to_json())
        rmi = payload['fields']['retrieved_memory_ids']
        assert 'jaccard_mean' in rmi
        assert 'set_equal_count' in rmi
        # Sanity values.
        assert isinstance(rmi['jaccard_mean'], (int, float))
        assert isinstance(rmi['set_equal_count'], int)
        assert rmi['set_equal_count'] == 2

    def test_round_trip_preserves_jaccard_diagnostics(self) -> None:
        rep = self._build_report()
        rep2 = ReplayGateReport.from_json(rep.to_json())
        rmi_orig = rep.fields['retrieved_memory_ids']
        rmi_rt = rep2.fields['retrieved_memory_ids']
        assert rmi_rt.jaccard_mean == rmi_orig.jaccard_mean
        assert rmi_rt.set_equal_count == rmi_orig.set_equal_count

    def test_non_jaccard_fields_serialise_jaccard_as_null(self) -> None:
        # Per-field schema is uniform; non-Jaccard fields carry
        # null for the diagnostic keys so consumers can rely on
        # the keys always being present.
        rep = self._build_report()
        payload = json.loads(rep.to_json())
        st = payload['fields']['status']
        assert st.get('jaccard_mean') is None
        assert st.get('set_equal_count') is None
