"""Phase 4.2-a — ReplayDiff comparator contract tests.

Pure-function tests against hand-crafted SchedulerPlan +
ExecutionTrace pairs. No coordinator, no I/O. The comparator
implementation lives at ``src/coordination/replay_diff.py``
(red until 4.2-a lands).

Locked vocabulary (from
``docs/bmam-2/04-replay-dry-run-design.md`` §4):

  - ``exact_match``       — values match identically
  - ``exact_mismatch``    — values differ; counts as failure
  - ``set_equal_match``   — set-equal (order/multiplicity ignored)
  - ``set_equal_mismatch``— set difference; counts as failure
  - ``tolerant_match``    — within stated tolerance
  - ``tolerant_warning``  — out of tolerance; warning, NOT failure
  - ``skipped``           — at least one side is empty/missing;
                            recorded with structured reason; NOT
                            a failure

Failure predicate: ``ReplayDiff.has_exact_mismatches`` →
True when ANY entry is exact_mismatch or set_equal_mismatch.
``tolerant_warning`` and ``skipped`` do NOT count as failures.

Tests assert on structured ReplayDiffEntry fields, not on
strings. Skipped fields must NOT pass silently — every
locked-empty case has an explicit "this skip is recorded with
reason X" assertion.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

# Red imports — module does not exist yet.
from src.coordination.replay_diff import (  # noqa: E402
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
# Helpers — hand-crafted plan/trace pairs                               #
# --------------------------------------------------------------------- #

_REQ = 'req_test_001'
_SCOPE = 'default'


def _trace(
    *,
    request_id: str = _REQ,
    scope: str = _SCOPE,
    status: TraceStatus = TraceStatus.SUCCESS,
    agents_involved: Optional[List[str]] = None,
    retrieved_memory_ids: Optional[List[str]] = None,
    final_answer: str = 'pinned answer',
    confidence: Optional[float] = 0.7,
    fallbacks_used: Optional[List[str]] = None,
) -> ExecutionTrace:
    return make_trace(
        request_id=request_id,
        scope=scope,
        query='q?',
        started_at=1.0,
        ended_at=2.0,
        status=status,
        agents_involved=agents_involved or ['hippocampus', 'temporal_lobe'],
        retrieved_memory_ids=retrieved_memory_ids or ['m_a', 'm_b'],
        strategies_used=[],
        fallbacks_used=fallbacks_used or [],
        errors=[],
        final_answer=final_answer,
        confidence=confidence,
    )


def _plan(
    *,
    request_id: str = _REQ,
    scope: str = _SCOPE,
    route_decision: Optional[Dict[str, Any]] = None,
    learnable_route: Optional[Dict[str, Any]] = None,
    capability_decision: Optional[Dict[str, Any]] = None,
    agent_dispatch: Optional[List[str]] = None,
    llm_call_summary: Optional[List[Dict[str, Any]]] = None,
) -> SchedulerPlan:
    return make_plan(
        request_id=request_id,
        scope=scope,
        started_at=1.0,
        ended_at=2.0,
        route_decision=route_decision,
        learnable_route=learnable_route,
        capability_decision=capability_decision,
        agent_dispatch=agent_dispatch,
        llm_call_summary=llm_call_summary,
    )


def _compute(
    *,
    original_trace: Optional[ExecutionTrace] = None,
    replay_trace: Optional[ExecutionTrace] = None,
    original_plan: Optional[SchedulerPlan] = None,
    replay_plan: Optional[SchedulerPlan] = None,
) -> ReplayDiff:
    return compute_replay_diff(
        original_plan=original_plan or _plan(),
        original_trace=original_trace or _trace(),
        replay_plan=replay_plan or _plan(),
        replay_trace=replay_trace or _trace(),
    )


def _modes(diff: ReplayDiff, field: str) -> List[str]:
    return [e.mode for e in diff.entries if e.field == field]


def _entry(diff: ReplayDiff, field: str) -> ReplayDiffEntry:
    matches = [e for e in diff.entries if e.field == field]
    assert len(matches) == 1, (
        f'expected exactly one entry for field={field!r}, got {len(matches)}'
    )
    return matches[0]


# --------------------------------------------------------------------- #
# 1. ReplayDiffEntry shape                                              #
# --------------------------------------------------------------------- #

class TestDiffEntryShape:

    def test_entry_records_field_mode_expected_actual(self):
        e = ReplayDiffEntry(
            field='request_id',
            mode='exact_match',
            expected='req_a',
            actual='req_a',
        )
        assert e.field == 'request_id'
        assert e.mode == 'exact_match'
        assert e.expected == 'req_a'
        assert e.actual == 'req_a'
        assert e.reason is None

    def test_entry_reason_optional(self):
        e = ReplayDiffEntry(
            field='route_decision',
            mode='skipped',
            expected=None,
            actual=None,
            reason='missing_route_decision',
        )
        assert e.reason == 'missing_route_decision'

    def test_entry_mode_must_be_one_of_locked_vocabulary(self):
        """The mode field is the load-bearing classifier — invalid
        values would let bugs in tests pass silently."""
        with pytest.raises((ValueError, AssertionError)):
            ReplayDiffEntry(
                field='x', mode='not_a_real_mode',
                expected=None, actual=None,
            )


# --------------------------------------------------------------------- #
# 2. Exact comparisons                                                  #
# --------------------------------------------------------------------- #

class TestExactComparisons:

    def test_exact_match_no_mismatches(self):
        diff = _compute()
        assert not diff.has_exact_mismatches
        assert not diff.exact_mismatches

    def test_request_id_mismatch_is_exact_mismatch(self):
        diff = _compute(
            original_trace=_trace(request_id='req_a'),
            replay_trace=_trace(request_id='req_b'),
            original_plan=_plan(request_id='req_a'),
            replay_plan=_plan(request_id='req_b'),
        )
        e = _entry(diff, 'request_id')
        assert e.mode == 'exact_mismatch'
        assert e.expected == 'req_a'
        assert e.actual == 'req_b'
        assert diff.has_exact_mismatches

    def test_status_mismatch_is_exact_mismatch(self):
        diff = _compute(
            original_trace=_trace(status=TraceStatus.SUCCESS),
            replay_trace=_trace(status=TraceStatus.ERROR),
        )
        e = _entry(diff, 'status')
        assert e.mode == 'exact_mismatch'
        assert e.expected == TraceStatus.SUCCESS.value
        assert e.actual == TraceStatus.ERROR.value
        assert diff.has_exact_mismatches

    def test_scope_mismatch_is_exact_mismatch(self):
        diff = _compute(
            original_trace=_trace(scope='default'),
            replay_trace=_trace(scope='alice'),
            original_plan=_plan(scope='default'),
            replay_plan=_plan(scope='alice'),
        )
        # Both plan.scope and trace.scope mismatches surface.
        modes = _modes(diff, 'scope')
        assert any(m == 'exact_mismatch' for m in modes)
        assert diff.has_exact_mismatches


# --------------------------------------------------------------------- #
# 3. Set-equal comparisons                                              #
# --------------------------------------------------------------------- #

class TestSetEqualComparisons:

    def test_agents_involved_order_does_not_matter(self):
        """ExecutionTrace.agents_involved compares as a set
        (per design refresh §4)."""
        diff = _compute(
            original_trace=_trace(agents_involved=['a', 'b', 'c']),
            replay_trace=_trace(agents_involved=['c', 'a', 'b']),
        )
        e = _entry(diff, 'agents_involved')
        assert e.mode == 'set_equal_match'
        assert not diff.has_exact_mismatches

    def test_agents_involved_set_difference_is_set_equal_mismatch(self):
        diff = _compute(
            original_trace=_trace(agents_involved=['a', 'b']),
            replay_trace=_trace(agents_involved=['a', 'c']),
        )
        e = _entry(diff, 'agents_involved')
        assert e.mode == 'set_equal_mismatch'
        # has_exact_mismatches counts both exact and set_equal.
        assert diff.has_exact_mismatches

    def test_retrieved_memory_ids_set_equal_yields_jaccard_1_0(self):
        # Phase 4.4-e: this field is now tolerant_match with a
        # Jaccard score (1.0 when sets are equal).
        diff = _compute(
            original_trace=_trace(retrieved_memory_ids=['m1', 'm2', 'm3']),
            replay_trace=_trace(retrieved_memory_ids=['m3', 'm1', 'm2']),
        )
        e = _entry(diff, 'retrieved_memory_ids')
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(1.0)
        # tolerant_match never trips has_exact_mismatches.
        assert not diff.has_exact_mismatches

    def test_retrieved_memory_ids_partial_overlap_yields_partial_jaccard(self):
        # Phase 4.4-e: partial overlap is now a per-pair score in
        # the tolerant_match entry (0.333 here: 1 in common / 3 union).
        # The strict failure predicate stays False — gate-side
        # threshold logic decides pass/fail by the score.
        diff = _compute(
            original_trace=_trace(retrieved_memory_ids=['m1', 'm2']),
            replay_trace=_trace(retrieved_memory_ids=['m1', 'm9']),
        )
        e = _entry(diff, 'retrieved_memory_ids')
        assert e.mode == 'tolerant_match'
        assert e.score == pytest.approx(1.0 / 3.0)
        assert not diff.has_exact_mismatches


# --------------------------------------------------------------------- #
# 4. Skipped fields — empty source plan                                 #
# --------------------------------------------------------------------- #

class TestSkippedFields:
    """Per Phase 4.1's empty-by-default plan reality. Every empty
    field MUST produce a skipped entry with a structured reason —
    never silently passing."""

    def test_empty_route_decision_is_skipped(self):
        diff = _compute()  # default plan has empty route_decision
        e = _entry(diff, 'route_decision.recommended_strategy')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_route_decision'

    def test_empty_llm_call_summary_is_skipped(self):
        diff = _compute()
        e = _entry(diff, 'llm_call_summary')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_llm_call_summary'

    def test_empty_learnable_route_is_skipped(self):
        diff = _compute()
        e = _entry(diff, 'learnable_route.selected_agents')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_learnable_route'

    def test_empty_capability_decision_is_skipped(self):
        diff = _compute()
        e = _entry(diff, 'capability_decision')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_capability_decision'

    def test_empty_agent_dispatch_is_skipped(self):
        diff = _compute()
        e = _entry(diff, 'agent_dispatch')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_agent_dispatch'

    def test_skipped_entries_do_not_count_as_failures(self):
        diff = _compute()  # everything optional is empty
        # The diff has skipped entries.
        assert diff.skipped, 'expected at least one skipped entry'
        # But the failure predicate is False.
        assert not diff.has_exact_mismatches

    def test_skipped_entries_record_field_name(self):
        diff = _compute()
        skipped_fields = {e.field for e in diff.skipped}
        # All five v1-skip-eligible fields are present.
        assert 'route_decision.recommended_strategy' in skipped_fields
        assert 'learnable_route.selected_agents' in skipped_fields
        assert 'capability_decision' in skipped_fields
        assert 'agent_dispatch' in skipped_fields
        assert 'llm_call_summary' in skipped_fields

    def test_skip_when_one_side_populated_and_other_empty(self):
        """If original has data but replay has empty (or vice versa),
        skip with reason — don't count as a mismatch. Phase 4.1
        empty plans are the typical replay-side, so this asymmetric
        case is real."""
        diff = _compute(
            original_plan=_plan(route_decision={'recommended_strategy': 'hybrid'}),
            replay_plan=_plan(route_decision={}),  # empty
        )
        e = _entry(diff, 'route_decision.recommended_strategy')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_route_decision'


# --------------------------------------------------------------------- #
# 5. Populated fields — exact / mismatch                                #
# --------------------------------------------------------------------- #

class TestPopulatedFieldsExact:
    """When BOTH plans have non-empty optional fields, the
    comparator falls through to exact / set_equal as appropriate."""

    def test_route_decision_recommended_strategy_match(self):
        rd = {'recommended_strategy': 'hybrid', 'confidence': 0.8}
        diff = _compute(
            original_plan=_plan(route_decision=rd),
            replay_plan=_plan(route_decision=dict(rd)),
        )
        e = _entry(diff, 'route_decision.recommended_strategy')
        assert e.mode == 'exact_match'
        assert not diff.has_exact_mismatches

    def test_route_decision_recommended_strategy_mismatch(self):
        diff = _compute(
            original_plan=_plan(route_decision={'recommended_strategy': 'hybrid'}),
            replay_plan=_plan(route_decision={'recommended_strategy': 'episodic'}),
        )
        e = _entry(diff, 'route_decision.recommended_strategy')
        assert e.mode == 'exact_mismatch'
        assert e.expected == 'hybrid'
        assert e.actual == 'episodic'
        assert diff.has_exact_mismatches

    def test_agent_dispatch_order_matters_when_populated(self):
        """plan.agent_dispatch is locked as ordered (predecessor doc §6)
        — same elements in different order is a mismatch."""
        diff = _compute(
            original_plan=_plan(agent_dispatch=['a', 'b', 'c']),
            replay_plan=_plan(agent_dispatch=['c', 'b', 'a']),
        )
        e = _entry(diff, 'agent_dispatch')
        assert e.mode == 'exact_mismatch'
        assert diff.has_exact_mismatches

    def test_agent_dispatch_match_when_same_order(self):
        diff = _compute(
            original_plan=_plan(agent_dispatch=['a', 'b', 'c']),
            replay_plan=_plan(agent_dispatch=['a', 'b', 'c']),
        )
        e = _entry(diff, 'agent_dispatch')
        assert e.mode == 'exact_match'

    def test_learnable_route_selected_agents_set_equal(self):
        """plan.learnable_route.selected_agents is set-equal
        (predecessor doc §6 — order may legitimately reshuffle on ties)."""
        diff = _compute(
            original_plan=_plan(
                learnable_route={'selected_agents': ['a', 'b', 'c']}
            ),
            replay_plan=_plan(
                learnable_route={'selected_agents': ['c', 'a', 'b']}
            ),
        )
        e = _entry(diff, 'learnable_route.selected_agents')
        assert e.mode == 'set_equal_match'

    def test_learnable_route_selected_agents_set_difference(self):
        diff = _compute(
            original_plan=_plan(
                learnable_route={'selected_agents': ['a', 'b']}
            ),
            replay_plan=_plan(
                learnable_route={'selected_agents': ['a', 'c']}
            ),
        )
        e = _entry(diff, 'learnable_route.selected_agents')
        assert e.mode == 'set_equal_mismatch'
        assert diff.has_exact_mismatches


# --------------------------------------------------------------------- #
# 6. Tolerant comparisons (LLM-bounded)                                 #
# --------------------------------------------------------------------- #

class TestTolerantComparisons:

    def test_final_answer_match(self):
        """Identical final_answer → tolerant_match. (LLM-bounded
        category; even an exact match is recorded as
        ``tolerant_match`` so the mode always communicates the
        comparison kind.)"""
        diff = _compute(
            original_trace=_trace(final_answer='answer X'),
            replay_trace=_trace(final_answer='answer X'),
        )
        e = _entry(diff, 'final_answer')
        assert e.mode in ('tolerant_match', 'exact_match')
        assert not diff.has_exact_mismatches

    def test_final_answer_divergence_is_tolerant_warning_not_failure(self):
        diff = _compute(
            original_trace=_trace(final_answer='alpha'),
            replay_trace=_trace(final_answer='beta'),
        )
        e = _entry(diff, 'final_answer')
        # v1: any divergence on LLM-bounded final_answer is a
        # warning, NOT an exact_mismatch.
        assert e.mode == 'tolerant_warning'
        assert not diff.has_exact_mismatches  # warnings don't count
        assert diff.tolerant_warnings

    def test_confidence_within_01_tolerated(self):
        diff = _compute(
            original_trace=_trace(confidence=0.70),
            replay_trace=_trace(confidence=0.78),  # |Δ| = 0.08 ≤ 0.1
        )
        e = _entry(diff, 'confidence')
        assert e.mode == 'tolerant_match'
        assert not diff.has_exact_mismatches

    def test_confidence_at_exact_tolerance_boundary(self):
        diff = _compute(
            original_trace=_trace(confidence=0.50),
            replay_trace=_trace(confidence=0.60),  # |Δ| = 0.10 == 0.1
        )
        e = _entry(diff, 'confidence')
        # Boundary inclusive → tolerant_match.
        assert e.mode == 'tolerant_match'

    def test_confidence_outside_01_is_warning(self):
        diff = _compute(
            original_trace=_trace(confidence=0.30),
            replay_trace=_trace(confidence=0.85),  # |Δ| = 0.55
        )
        e = _entry(diff, 'confidence')
        assert e.mode == 'tolerant_warning'
        assert not diff.has_exact_mismatches
        assert diff.tolerant_warnings

    def test_confidence_skipped_if_either_none(self):
        diff = _compute(
            original_trace=_trace(confidence=None),
            replay_trace=_trace(confidence=0.7),
        )
        e = _entry(diff, 'confidence')
        assert e.mode == 'skipped'
        assert e.reason == 'missing_confidence'

    def test_response_token_count_within_10pct_tolerated(self):
        """When llm_call_summary is populated on both sides AND
        the token counts match within ±10%, tolerant_match."""
        original = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'abc', 'response_token_count': 100,
             'elapsed_ms': 200},
        ])
        replay = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'abc', 'response_token_count': 105,
             'elapsed_ms': 220},
        ])
        diff = _compute(original_plan=original, replay_plan=replay)
        # Find the per-call response_token_count entry.
        token_entries = [
            e for e in diff.entries
            if e.field == 'llm_call_summary[0].response_token_count'
        ]
        assert len(token_entries) == 1
        assert token_entries[0].mode == 'tolerant_match'
        assert not diff.has_exact_mismatches

    def test_response_token_count_outside_10pct_warning(self):
        original = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'abc', 'response_token_count': 100},
        ])
        replay = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'abc', 'response_token_count': 200},
        ])
        diff = _compute(original_plan=original, replay_plan=replay)
        token_entries = [
            e for e in diff.entries
            if e.field == 'llm_call_summary[0].response_token_count'
        ]
        assert token_entries[0].mode == 'tolerant_warning'
        assert not diff.has_exact_mismatches

    def test_llm_call_summary_prompt_sha256_exact_when_populated(self):
        original = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'abc', 'response_token_count': 100},
        ])
        replay = _plan(llm_call_summary=[
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'def',  # different prompt
             'response_token_count': 100},
        ])
        diff = _compute(original_plan=original, replay_plan=replay)
        sha_entries = [
            e for e in diff.entries
            if e.field == 'llm_call_summary[0].prompt_sha256'
        ]
        assert sha_entries[0].mode == 'exact_mismatch'
        assert diff.has_exact_mismatches


# --------------------------------------------------------------------- #
# 7. ReplayDiff aggregate predicates                                    #
# --------------------------------------------------------------------- #

class TestReplayDiffPredicates:

    def test_has_exact_mismatches_false_when_only_skipped(self):
        diff = _compute()  # all optionals empty → all skipped
        assert not diff.has_exact_mismatches

    def test_has_exact_mismatches_true_on_request_id_mismatch(self):
        diff = _compute(
            original_trace=_trace(request_id='req_a'),
            replay_trace=_trace(request_id='req_b'),
            original_plan=_plan(request_id='req_a'),
            replay_plan=_plan(request_id='req_b'),
        )
        assert diff.has_exact_mismatches

    def test_tolerant_warnings_do_not_count_as_mismatches(self):
        """Final answer divergence creates a warning, not a
        failure. Replay-entropy aggregation in 4.3 will use
        has_exact_mismatches as the predicate; warnings are
        informational."""
        diff = _compute(
            original_trace=_trace(final_answer='alpha'),
            replay_trace=_trace(final_answer='beta'),
        )
        assert diff.tolerant_warnings
        assert not diff.has_exact_mismatches

    def test_exact_mismatches_property_returns_only_failures(self):
        diff = _compute(
            original_trace=_trace(
                request_id='req_a', agents_involved=['x', 'y'],
                final_answer='same',
            ),
            replay_trace=_trace(
                request_id='req_b', agents_involved=['x', 'z'],
                final_answer='different',
            ),
            original_plan=_plan(request_id='req_a'),
            replay_plan=_plan(request_id='req_b'),
        )
        # Two failures (request_id exact, agents_involved set),
        # one warning (final_answer), several skips.
        failure_modes = [e.mode for e in diff.exact_mismatches]
        assert 'exact_mismatch' in failure_modes
        assert 'set_equal_mismatch' in failure_modes
        assert 'tolerant_warning' not in failure_modes
        assert 'skipped' not in failure_modes


# --------------------------------------------------------------------- #
# 8. Full happy path                                                    #
# --------------------------------------------------------------------- #

class TestHappyPath:
    """Exhaustive single-shot smoke: identical plan + trace
    pairs, fully populated. Should produce zero failures and
    zero skipped entries (on the populated fields)."""

    def test_identical_fully_populated_pair_has_no_failures(self):
        rd = {'recommended_strategy': 'hybrid', 'confidence': 0.8,
              'alpha': 0.5}
        lr = {'selected_agents': ['hippocampus', 'temporal_lobe'],
              'scores': [0.9, 0.7]}
        cd = {'capability': 'fact_recall', 'score': 0.85}
        ad = ['hippocampus', 'temporal_lobe', 'prefrontal']
        lcs = [
            {'model_id': 'gpt-4', 'temperature': 0.0,
             'prompt_sha256': 'sha0', 'response_token_count': 50},
            {'model_id': 'gpt-4', 'temperature': 0.2,
             'prompt_sha256': 'sha1', 'response_token_count': 80},
        ]
        plan = _plan(
            route_decision=rd, learnable_route=lr,
            capability_decision=cd, agent_dispatch=ad,
            llm_call_summary=lcs,
        )
        diff = compute_replay_diff(
            original_plan=plan,
            original_trace=_trace(),
            replay_plan=plan,
            replay_trace=_trace(),
        )
        assert not diff.has_exact_mismatches
        # No skipped entries on populated fields.
        skipped_fields = {e.field for e in diff.skipped}
        assert 'route_decision.recommended_strategy' not in skipped_fields
        assert 'learnable_route.selected_agents' not in skipped_fields
        assert 'capability_decision' not in skipped_fields
        assert 'agent_dispatch' not in skipped_fields
        assert 'llm_call_summary' not in skipped_fields
