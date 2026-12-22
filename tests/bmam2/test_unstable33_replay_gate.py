"""Phase 4.3-a — replay entropy gate metric tests.

Pure-math tests against synthetic ``ReplayDiff`` lists for the
aggregator + threshold logic; one fake-coordinator smoke for
``evaluate_replay_gate`` end-to-end. No LoCoMo, no live
``unstable_33`` runner — those land in 4.3-b / 4.x.

Pinned invariants (per
``docs/bmam-2/04-unstable33-replay-gate.md`` §3-§7):

  - Per-field outcome carries ``populated_pairs / matches /
    mismatches / skipped`` and exposes ``divergence_rate`` =
    ``mismatches / populated_pairs`` (or 0.0 when no pairs).
  - Skipped fields are excluded from the denominator (the §4
    skip policy — counting them as silent passes inflates the
    denominator and hides instability).
  - A field passes when ``divergence_rate <= 0.10`` AND
    ``populated_pairs >= min_populated``.
  - A field with ``populated_pairs < min_populated`` is "not
    gated" — neither pass nor fail.
  - Report verdict is ``pass`` only if every gated field passes.
  - JSON output schema includes ``schema_version``,
    ``generated_at``, ``git_commit`` (or null),
    ``request_count``, ``replay_count``, ``executor_failures``,
    per-field outcomes, ``overall_rate``, ``verdict``, and
    ``failing_fields``.
  - Comparison contracts (inherited from ``compute_replay_diff``):
      * ``route_decision.recommended_strategy`` compared exact
        on the strategy key only (other fields like ``confidence``
        / ``scores`` may differ without flagging a mismatch).
      * ``agent_dispatch`` compared as ordered exact list.
      * ``retrieved_memory_ids`` compared as a set
        (order/multiplicity ignored).
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest


# Red imports — module does not exist yet.
from src.coordination.replay_gate import (  # noqa: E402
    GATED_FIELDS,
    FieldOutcome,
    ReplayGateReport,
    aggregate_field_outcomes,
    apply_gate,
    evaluate_replay_gate,
)
from src.coordination.replay_diff import (
    ReplayDiff,
    ReplayDiffEntry,
    compute_replay_diff,
)
from src.coordination.execution_trace import (
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)
from src.coordination.route_plan import (
    RoutePlanLog,
    make_plan,
)


# --------------------------------------------------------------------- #
# Synthetic ReplayDiff builders                                         #
# --------------------------------------------------------------------- #

def _entry(field: str, mode: str, **kw) -> ReplayDiffEntry:
    return ReplayDiffEntry(
        field=field,
        mode=mode,
        expected=kw.get('expected'),
        actual=kw.get('actual'),
        reason=kw.get('reason'),
        score=kw.get('score'),
    )


def _diff(entries: List[ReplayDiffEntry]) -> ReplayDiff:
    return ReplayDiff(entries=list(entries))


def _all_match_diff() -> ReplayDiff:
    return _diff([
        _entry('route_decision.recommended_strategy', 'exact_match',
               expected='hybrid', actual='hybrid'),
        _entry('agent_dispatch', 'exact_match',
               expected=['a', 'b'], actual=['a', 'b']),
        _entry('agents_involved', 'set_equal_match',
               expected=['a', 'b'], actual=['b', 'a']),
        # Phase 4.4-e: retrieved_memory_ids is now tolerant_match
        # with a Jaccard score; 1.0 == strict-equal cohort.
        _entry('retrieved_memory_ids', 'tolerant_match',
               expected=['m1'], actual=['m1'], score=1.0),
        _entry('status', 'exact_match',
               expected='success', actual='success'),
    ])


def _route_mismatch_diff() -> ReplayDiff:
    d = _all_match_diff()
    d.entries[0] = _entry(
        'route_decision.recommended_strategy', 'exact_mismatch',
        expected='hybrid', actual='episodic',
    )
    return d


def _all_skipped_diff() -> ReplayDiff:
    return _diff([
        _entry('route_decision.recommended_strategy', 'skipped',
               reason='missing_route_decision'),
        _entry('agent_dispatch', 'skipped',
               reason='missing_agent_dispatch'),
        _entry('agents_involved', 'set_equal_match',
               expected=[], actual=[]),
        # Phase 4.4-e: retrieved_memory_ids skipped when both
        # sides are empty (the comparator emits a skipped entry
        # rather than a tolerant_match score=0/0).
        _entry('retrieved_memory_ids', 'skipped',
               expected=[], actual=[],
               reason='missing_retrieved_memory_ids'),
        _entry('status', 'exact_match',
               expected='success', actual='success'),
    ])


# --------------------------------------------------------------------- #
# 1. FieldOutcome shape + divergence_rate                               #
# --------------------------------------------------------------------- #

class TestFieldOutcomeShape:
    def test_divergence_rate_uses_populated_pairs_denominator(self) -> None:
        fo = FieldOutcome(
            field='route_decision.recommended_strategy',
            populated_pairs=10, matches=9, mismatches=1, skipped=3,
        )
        assert fo.divergence_rate == pytest.approx(0.1, abs=1e-9)

    def test_zero_populated_pairs_yields_zero_rate(self) -> None:
        fo = FieldOutcome(
            field='agent_dispatch',
            populated_pairs=0, matches=0, mismatches=0, skipped=7,
        )
        # All-skipped: rate is 0.0 by convention (no signal).
        assert fo.divergence_rate == 0.0

    def test_populated_pairs_equals_matches_plus_mismatches(self) -> None:
        # Document the invariant the aggregator must maintain.
        fo = FieldOutcome(
            field='status',
            populated_pairs=12, matches=11, mismatches=1, skipped=0,
        )
        assert fo.populated_pairs == fo.matches + fo.mismatches


# --------------------------------------------------------------------- #
# 2. aggregate_field_outcomes — counts, skip policy                     #
# --------------------------------------------------------------------- #

class TestAggregateOutcomes:
    def test_counts_matches_mismatches_skipped_per_field(self) -> None:
        diffs = [_all_match_diff(), _all_match_diff(),
                 _route_mismatch_diff(), _all_skipped_diff()]
        outcomes = aggregate_field_outcomes(diffs)
        rd = outcomes['route_decision.recommended_strategy']
        # 2 match + 1 mismatch + 1 skipped → populated_pairs=3
        assert rd.matches == 2
        assert rd.mismatches == 1
        assert rd.skipped == 1
        assert rd.populated_pairs == 3

    def test_skipped_excluded_from_denominator(self) -> None:
        # 4 skipped + 1 mismatch → divergence_rate must be 1/1 = 1.0,
        # NOT 1/5 = 0.2. Skipped MUST NOT inflate the denominator.
        diffs = (
            [_all_skipped_diff()] * 4
            + [_route_mismatch_diff()]
        )
        outcomes = aggregate_field_outcomes(diffs)
        rd = outcomes['route_decision.recommended_strategy']
        assert rd.populated_pairs == 1
        assert rd.skipped == 4
        assert rd.divergence_rate == pytest.approx(1.0, abs=1e-9)

    def test_all_gated_fields_present_in_outcomes(self) -> None:
        outcomes = aggregate_field_outcomes([_all_match_diff()])
        assert set(outcomes.keys()) == set(GATED_FIELDS)

    def test_unrelated_diff_entries_ignored(self) -> None:
        # Diff entries the gate doesn't gate on (e.g. final_answer
        # tolerant_match) must NOT contribute to any field bucket.
        d = _all_match_diff()
        d.entries.append(_entry(
            'final_answer', 'tolerant_match',
            expected='pinned', actual='pinned'
        ))
        outcomes = aggregate_field_outcomes([d])
        assert 'final_answer' not in outcomes
        # Sanity: gated fields still 5.
        assert len(outcomes) == 5

    def test_none_diff_skipped_silently(self) -> None:
        # An executor failure shows up as None in the diffs list;
        # the aggregator must skip it without raising. The gate's
        # report tracks executor_failures separately.
        diffs: List[Optional[ReplayDiff]] = [
            _all_match_diff(), None, _all_match_diff()
        ]
        outcomes = aggregate_field_outcomes(diffs)
        rd = outcomes['route_decision.recommended_strategy']
        assert rd.matches == 2
        assert rd.populated_pairs == 2


# --------------------------------------------------------------------- #
# 3. apply_gate — per-field threshold + min_populated                   #
# --------------------------------------------------------------------- #

class TestApplyGate:
    def test_field_passes_when_rate_within_threshold(self) -> None:
        fo = FieldOutcome(
            field='status',
            populated_pairs=10, matches=10, mismatches=0, skipped=0,
        )
        verdict, failing = apply_gate(
            {'status': fo}, min_populated=5, threshold=0.10,
        )
        assert verdict == 'pass'
        assert failing == []

    def test_field_fails_when_rate_above_threshold(self) -> None:
        fo = FieldOutcome(
            field='agent_dispatch',
            populated_pairs=10, matches=8, mismatches=2, skipped=0,
        )
        # rate = 0.20 — over the 0.10 threshold.
        verdict, failing = apply_gate(
            {'agent_dispatch': fo}, min_populated=5, threshold=0.10,
        )
        assert verdict == 'fail'
        assert failing == ['agent_dispatch']

    def test_field_at_exactly_threshold_passes(self) -> None:
        fo = FieldOutcome(
            field='route_decision.recommended_strategy',
            populated_pairs=10, matches=9, mismatches=1, skipped=0,
        )
        # rate = 0.10 — exactly at threshold; <= passes.
        verdict, failing = apply_gate(
            {'route_decision.recommended_strategy': fo},
            min_populated=5, threshold=0.10,
        )
        assert verdict == 'pass'

    def test_low_populated_field_not_gated(self) -> None:
        # populated_pairs < min_populated → field is NOT gated:
        # it neither contributes to a fail nor masks a fail
        # elsewhere. A second field with a real failure still
        # fails the report.
        weak = FieldOutcome(
            field='retrieved_memory_ids',
            populated_pairs=2, matches=1, mismatches=1, skipped=0,
        )  # rate would be 0.5 if gated — ignored due to low count
        good = FieldOutcome(
            field='status',
            populated_pairs=10, matches=10, mismatches=0, skipped=0,
        )
        verdict, failing = apply_gate(
            {'retrieved_memory_ids': weak, 'status': good},
            min_populated=5, threshold=0.10,
        )
        assert verdict == 'pass'
        assert failing == []

    def test_low_populated_does_not_mask_other_failure(self) -> None:
        weak = FieldOutcome(
            field='retrieved_memory_ids',
            populated_pairs=2, matches=2, mismatches=0, skipped=0,
        )  # not gated
        bad = FieldOutcome(
            field='agent_dispatch',
            populated_pairs=10, matches=7, mismatches=3, skipped=0,
        )  # 0.30 — over threshold
        verdict, failing = apply_gate(
            {'retrieved_memory_ids': weak, 'agent_dispatch': bad},
            min_populated=5, threshold=0.10,
        )
        assert verdict == 'fail'
        assert failing == ['agent_dispatch']

    def test_report_passes_only_if_every_gated_field_passes(self) -> None:
        ok = FieldOutcome(field='status', populated_pairs=10,
                          matches=10, mismatches=0, skipped=0)
        bad1 = FieldOutcome(field='agent_dispatch', populated_pairs=10,
                            matches=7, mismatches=3, skipped=0)
        bad2 = FieldOutcome(field='agents_involved', populated_pairs=10,
                            matches=8, mismatches=2, skipped=0)
        verdict, failing = apply_gate(
            {'status': ok, 'agent_dispatch': bad1, 'agents_involved': bad2},
            min_populated=5, threshold=0.10,
        )
        assert verdict == 'fail'
        # Both fields named — the report must surface every
        # failure, not just the first one.
        assert sorted(failing) == ['agent_dispatch', 'agents_involved']


# --------------------------------------------------------------------- #
# 4. Comparison contracts                                               #
# --------------------------------------------------------------------- #
#
# These tests pin invariants the gate inherits from the underlying
# ReplayDiff comparator. If a future refactor of compute_replay_diff
# changes one of these contracts, the gate's interpretation flips —
# the test catches that before it ships.
# --------------------------------------------------------------------- #

class TestComparisonContracts:
    def _trace(self, *, request_id: str, scope: str,
               agents=None, memories=None, status=TraceStatus.SUCCESS,
               final_answer='ans', confidence=0.7):
        return make_trace(
            request_id=request_id,
            scope=scope,
            query='q?',
            started_at=1.0, ended_at=2.0,
            status=status,
            agents_involved=list(agents or ['hippocampus']),
            retrieved_memory_ids=list(memories or []),
            strategies_used=[],
            fallbacks_used=[],
            errors=[],
            final_answer=final_answer,
            confidence=confidence,
        )

    def test_route_decision_compares_recommended_strategy_only(self) -> None:
        # Same recommended_strategy, different confidence/scores
        # → must MATCH (the comparator narrows to the strategy key).
        original_plan = make_plan(
            plan_id='p1', request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
            route_decision={
                'recommended_strategy': 'hybrid',
                'confidence': 0.9,
                'scores': {'hybrid': 0.9},
            },
        )
        replay_plan = make_plan(
            plan_id='p1', request_id='r1', scope='_replay_r1',
            started_at=3.0, ended_at=4.0,
            route_decision={
                'recommended_strategy': 'hybrid',
                'confidence': 0.4,
                'scores': {'hybrid': 0.4, 'episodic': 0.1},
            },
        )
        d = compute_replay_diff(
            original_plan=original_plan,
            original_trace=self._trace(request_id='r1', scope='default'),
            replay_plan=replay_plan,
            replay_trace=self._trace(request_id='r1', scope='_replay_r1'),
        )
        outcomes = aggregate_field_outcomes([d])
        rd = outcomes['route_decision.recommended_strategy']
        assert rd.matches == 1
        assert rd.mismatches == 0

    def test_agent_dispatch_is_ordered_exact(self) -> None:
        # Same agents in different order → MISMATCH.
        original_plan = make_plan(
            plan_id='p1', request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
            agent_dispatch=['a', 'b', 'c'],
        )
        replay_plan = make_plan(
            plan_id='p1', request_id='r1', scope='_replay_r1',
            started_at=3.0, ended_at=4.0,
            agent_dispatch=['b', 'a', 'c'],
        )
        d = compute_replay_diff(
            original_plan=original_plan,
            original_trace=self._trace(request_id='r1', scope='default'),
            replay_plan=replay_plan,
            replay_trace=self._trace(request_id='r1', scope='_replay_r1'),
        )
        outcomes = aggregate_field_outcomes([d])
        ad = outcomes['agent_dispatch']
        assert ad.matches == 0
        assert ad.mismatches == 1

    def test_retrieved_memory_ids_is_set_equal(self) -> None:
        # Same ids, different order → MATCH (set semantics).
        original_plan = make_plan(
            plan_id='p1', request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
        )
        replay_plan = make_plan(
            plan_id='p1', request_id='r1', scope='_replay_r1',
            started_at=3.0, ended_at=4.0,
        )
        d = compute_replay_diff(
            original_plan=original_plan,
            original_trace=self._trace(
                request_id='r1', scope='default',
                memories=['m1', 'm2', 'm3'],
            ),
            replay_plan=replay_plan,
            replay_trace=self._trace(
                request_id='r1', scope='_replay_r1',
                memories=['m3', 'm1', 'm2'],
            ),
        )
        outcomes = aggregate_field_outcomes([d])
        rm = outcomes['retrieved_memory_ids']
        assert rm.matches == 1
        assert rm.mismatches == 0


# --------------------------------------------------------------------- #
# 5. ReplayGateReport JSON schema                                       #
# --------------------------------------------------------------------- #

class TestReplayGateReportJSON:
    def _sample_report(self) -> ReplayGateReport:
        outcomes = aggregate_field_outcomes(
            [_all_match_diff() for _ in range(6)]
            + [_route_mismatch_diff()]
        )
        verdict, failing = apply_gate(
            outcomes, min_populated=5, threshold=0.10,
        )
        return ReplayGateReport(
            schema_version=1,
            generated_at='2026-05-04T15:00:00Z',
            snapshot_root='data',
            input_scope='default',
            request_count=7,
            replay_count=7,
            executor_failures=0,
            fields=outcomes,
            overall_rate=1.0 / 7.0,
            verdict=verdict,
            failing_fields=failing,
            git_commit='deadbeef',
        )

    def test_schema_required_top_level_keys(self) -> None:
        rep = self._sample_report()
        payload = json.loads(rep.to_json())
        required = {
            'schema_version', 'generated_at', 'snapshot_root',
            'input_scope', 'request_count', 'replay_count',
            'executor_failures', 'fields', 'overall_rate',
            'verdict', 'failing_fields', 'git_commit',
        }
        assert required.issubset(payload.keys()), (
            f'missing keys: {required - set(payload.keys())}'
        )

    def test_schema_version_is_one(self) -> None:
        rep = self._sample_report()
        payload = json.loads(rep.to_json())
        assert payload['schema_version'] == 1

    def test_generated_at_is_iso8601(self) -> None:
        rep = self._sample_report()
        payload = json.loads(rep.to_json())
        # Loose ISO8601 sanity: starts with YYYY-MM-DDTHH:MM:SS.
        assert re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}',
                        payload['generated_at'])

    def test_per_field_payload_includes_rate_and_counts(self) -> None:
        rep = self._sample_report()
        payload = json.loads(rep.to_json())
        for fname in GATED_FIELDS:
            entry = payload['fields'][fname]
            for k in ('populated_pairs', 'matches',
                      'mismatches', 'skipped', 'divergence_rate'):
                assert k in entry, (
                    f'field {fname!r} missing key {k!r}'
                )

    def test_git_commit_can_be_null(self) -> None:
        # Reports built outside a git workdir still serialise.
        outcomes = aggregate_field_outcomes([_all_match_diff()])
        verdict, failing = apply_gate(
            outcomes, min_populated=1, threshold=0.10,
        )
        rep = ReplayGateReport(
            schema_version=1,
            generated_at='2026-05-04T15:00:00Z',
            snapshot_root='data',
            input_scope='default',
            request_count=1,
            replay_count=1,
            executor_failures=0,
            fields=outcomes,
            overall_rate=0.0,
            verdict=verdict,
            failing_fields=failing,
            git_commit=None,
        )
        payload = json.loads(rep.to_json())
        assert payload['git_commit'] is None

    def test_round_trip(self) -> None:
        rep = self._sample_report()
        rep2 = ReplayGateReport.from_json(rep.to_json())
        assert rep2.schema_version == rep.schema_version
        assert rep2.generated_at == rep.generated_at
        assert rep2.input_scope == rep.input_scope
        assert rep2.request_count == rep.request_count
        assert rep2.verdict == rep.verdict
        assert rep2.failing_fields == rep.failing_fields
        assert set(rep2.fields.keys()) == set(rep.fields.keys())
        for fname, fo in rep.fields.items():
            fo2 = rep2.fields[fname]
            assert fo2.populated_pairs == fo.populated_pairs
            assert fo2.matches == fo.matches
            assert fo2.mismatches == fo.mismatches
            assert fo2.skipped == fo.skipped


# --------------------------------------------------------------------- #
# 6. evaluate_replay_gate — end-to-end with a fake coordinator          #
# --------------------------------------------------------------------- #
#
# Reuses the FakeCoordinator pattern from test_replay_dry_run_executor.
# We define a minimal local fake here rather than crossing test files —
# 4.3-a is just one smoke that exercises the full pipeline.
# --------------------------------------------------------------------- #

def _seed_pair(snapshot_root: Path, *, scope: str,
               plan_id: str, request_id: str,
               agents=None, memories=None,
               route_strategy='hybrid',
               agent_dispatch=None) -> None:
    plan_root = snapshot_root / scope / 'route_plans'
    trace_root = snapshot_root / scope / 'traces'
    pl = RoutePlanLog(plan_root, scope=scope)
    tl = ExecutionTraceLog(trace_root, scope=scope)
    pl.append(make_plan(
        plan_id=plan_id, request_id=request_id, scope=scope,
        started_at=1.0, ended_at=2.0,
        route_decision={'recommended_strategy': route_strategy,
                        'confidence': 0.7, 'scores': {route_strategy: 0.7}},
        agent_dispatch=list(agent_dispatch or agents or ['hippocampus']),
    ))
    pl.flush(); pl.close()
    tl.append(make_trace(
        request_id=request_id, scope=scope, query='q?',
        started_at=1.0, ended_at=2.0,
        status=TraceStatus.SUCCESS,
        agents_involved=list(agents or ['hippocampus']),
        retrieved_memory_ids=list(memories or []),
        strategies_used=[], fallbacks_used=[], errors=[],
        final_answer='ans', confidence=0.7,
    ))
    tl.flush(); tl.close()


class _StableFakeCoord:
    """Replay produces an output identical to the original, modulo
    request_id / scope identity carve-outs already handled by the
    executor. Used for the happy-path smoke."""

    def __init__(self, snapshot_root: Path, *,
                 fresh_request_id: str = 'replay_rid_xxxxxxxx') -> None:
        self._root = snapshot_root
        self._fresh_rid = fresh_request_id
        self._scope: Optional[str] = None
        self.routing_manager = None

    async def attach_state(self, scope: str) -> None:
        self._scope = scope

    async def process_user_input(self, query: str):
        # Same shape as the original: hybrid strategy, same agents,
        # same memories. The diff for this pair will exact_match on
        # all gated fields except request_id/scope (carve-outs).
        assert self._scope is not None
        _seed_pair(
            self._root, scope=self._scope,
            plan_id='replay_plan_xxxxxxxx',
            request_id=self._fresh_rid,
            agents=['hippocampus', 'temporal_lobe'],
            memories=['m1', 'm2'],
            route_strategy='hybrid',
            agent_dispatch=['hippocampus', 'temporal_lobe'],
        )

    async def stop(self) -> None:
        pass


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestEvaluateReplayGate:
    def test_smoke_passes_on_stable_replay(self, tmp_path: Path) -> None:
        snapshot = tmp_path / 'data'
        snapshot.mkdir()
        # Seed 6 originals — enough to exceed min_populated=5.
        for i in range(6):
            rid = f'origrid{i}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
            _seed_pair(
                snapshot, scope='default',
                plan_id=f'origpid{i}',
                request_id=rid,
                agents=['hippocampus', 'temporal_lobe'],
                memories=['m1', 'm2'],
                route_strategy='hybrid',
                agent_dispatch=['hippocampus', 'temporal_lobe'],
            )
        plan_ids = [f'origpid{i}' for i in range(6)]

        report = _run(evaluate_replay_gate(
            snapshot_root=snapshot,
            plan_ids=plan_ids,
            coordinator_factory=lambda: _StableFakeCoord(snapshot),
            min_populated=5,
            threshold=0.10,
        ))
        assert report.verdict == 'pass', (
            f'expected pass, got {report.verdict} '
            f'failing={report.failing_fields}'
        )
        assert report.request_count == 6
        assert report.replay_count == 6
        assert report.executor_failures == 0
        # All 5 fields should have populated_pairs == 6 here
        # (every replay produces a clean diff against every original).
        for fname in GATED_FIELDS:
            fo = report.fields[fname]
            assert fo.populated_pairs == 6, (
                f'{fname}: populated_pairs={fo.populated_pairs}'
            )
            assert fo.mismatches == 0
