"""BMAM-2 Phase 4.2-a — ``ReplayDiff`` comparator.

Pure-function comparator over (original_plan, original_trace) vs
(replay_plan, replay_trace) pairs. No I/O, no coordinator, no
filesystem mutation guard — those land in 4.2-b.

Locked vocabulary (per
``docs/bmam-2/04-replay-dry-run-design.md`` §4):

  ``exact_match``        — identical values
  ``exact_mismatch``     — values differ; counts as failure
  ``set_equal_match``    — set-equal (order/multiplicity ignored)
  ``set_equal_mismatch`` — set difference; counts as failure
  ``tolerant_match``     — within stated tolerance (LLM-bounded)
  ``tolerant_warning``   — out of tolerance; warning, NOT failure
  ``skipped``            — at least one side is empty/missing;
                           recorded with structured reason; NOT
                           a failure

Failure predicate: ``ReplayDiff.has_exact_mismatches`` →
True iff any entry has mode ``exact_mismatch`` or
``set_equal_mismatch``. Tolerant warnings and skips do NOT count.

This module is the load-bearing comparator for Phase 4.3's
``unstable_33`` entropy gate; the executor in 4.2-b consumes it
to produce a structured per-replay outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .execution_trace import ExecutionTrace, TraceStatus
from .route_plan import SchedulerPlan


# --------------------------------------------------------------------- #
# Vocabulary                                                            #
# --------------------------------------------------------------------- #

_VALID_MODES = frozenset({
    'exact_match',
    'exact_mismatch',
    'set_equal_match',
    'set_equal_mismatch',
    'tolerant_match',
    'tolerant_warning',
    'skipped',
})


_FAILURE_MODES = frozenset({'exact_mismatch', 'set_equal_mismatch'})


# Confidence tolerance per design §4.
_CONFIDENCE_TOL = 0.1
# Per-LLM-call response token tolerance per design §4.
_TOKEN_RATIO_TOL = 0.10


# --------------------------------------------------------------------- #
# Data shapes                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class ReplayDiffEntry:
    """One per-field comparison outcome.

    ``score`` (Phase 4.4-e) is populated for tolerant comparisons
    that carry a continuous fidelity measure (e.g. Jaccard for
    ``retrieved_memory_ids``). ``None`` for binary modes; the
    gate's per-field aggregator treats ``score`` as
    field-specific opt-in metadata.
    """
    field: str
    mode: str
    expected: Any
    actual: Any
    reason: Optional[str] = None
    score: Optional[float] = None

    def __post_init__(self) -> None:
        if self.mode not in _VALID_MODES:
            raise ValueError(
                f'invalid ReplayDiffEntry.mode: {self.mode!r}; '
                f'must be one of {sorted(_VALID_MODES)}'
            )


@dataclass
class ReplayDiff:
    """Aggregate of per-field ``ReplayDiffEntry`` outcomes."""
    entries: List[ReplayDiffEntry] = field(default_factory=list)

    @property
    def exact_mismatches(self) -> List[ReplayDiffEntry]:
        return [e for e in self.entries if e.mode in _FAILURE_MODES]

    @property
    def tolerant_warnings(self) -> List[ReplayDiffEntry]:
        return [e for e in self.entries if e.mode == 'tolerant_warning']

    @property
    def skipped(self) -> List[ReplayDiffEntry]:
        return [e for e in self.entries if e.mode == 'skipped']

    @property
    def has_exact_mismatches(self) -> bool:
        return any(e.mode in _FAILURE_MODES for e in self.entries)


# --------------------------------------------------------------------- #
# Per-comparison primitives                                             #
# --------------------------------------------------------------------- #

def _exact(field_name: str, expected: Any, actual: Any) -> ReplayDiffEntry:
    return ReplayDiffEntry(
        field=field_name,
        mode='exact_match' if expected == actual else 'exact_mismatch',
        expected=expected,
        actual=actual,
    )


def _set_equal(
    field_name: str, expected: List[Any], actual: List[Any],
) -> ReplayDiffEntry:
    eq = set(expected) == set(actual)
    return ReplayDiffEntry(
        field=field_name,
        mode='set_equal_match' if eq else 'set_equal_mismatch',
        expected=list(expected),
        actual=list(actual),
    )


def _jaccard(
    field_name: str,
    expected: List[Any],
    actual: List[Any],
    *,
    skip_reason: str,
) -> ReplayDiffEntry:
    """Tolerant set-overlap comparison (Phase 4.4-e).

    Both sides empty → ``skipped(reason=skip_reason)``: no
    signal to score (e.g. ERROR/TIMEOUT cohort produced no
    retrieval on either side).

    Otherwise: ``tolerant_match`` with ``score = |A∩B| / |A∪B|``
    (Jaccard coefficient on sets — order/multiplicity ignored).
    A one-side-empty pair scores 0.0 (real divergence signal,
    NOT skipped).

    The gate (replay_gate.py) classifies pass/fail per-pair by
    threshold, surfacing both the score and the strict-equality
    diagnostic separately.
    """
    expected_set = set(expected)
    actual_set = set(actual)
    if not expected_set and not actual_set:
        return ReplayDiffEntry(
            field=field_name,
            mode='skipped',
            expected=list(expected),
            actual=list(actual),
            reason=skip_reason,
        )
    union = expected_set | actual_set
    inter = expected_set & actual_set
    score = (len(inter) / len(union)) if union else 0.0
    return ReplayDiffEntry(
        field=field_name,
        mode='tolerant_match',
        expected=list(expected),
        actual=list(actual),
        score=score,
    )


def _tolerant_scalar(
    field_name: str,
    expected: Optional[float], actual: Optional[float],
    *,
    abs_tol: float,
    skip_reason: str,
) -> ReplayDiffEntry:
    """Numeric tolerance check with skip-on-None.

    Boundary inclusive: |expected - actual| <= abs_tol → tolerant_match.
    """
    if expected is None or actual is None:
        return ReplayDiffEntry(
            field=field_name,
            mode='skipped',
            expected=expected,
            actual=actual,
            reason=skip_reason,
        )
    delta = abs(float(expected) - float(actual))
    return ReplayDiffEntry(
        field=field_name,
        mode='tolerant_match' if delta <= abs_tol else 'tolerant_warning',
        expected=expected,
        actual=actual,
    )


def _tolerant_text(
    field_name: str, expected: str, actual: str,
) -> ReplayDiffEntry:
    """LLM-bounded text comparison. Identical → tolerant_match; any
    divergence → tolerant_warning. Phase 4.x may swap in an
    LLM-judge here.
    """
    return ReplayDiffEntry(
        field=field_name,
        mode='tolerant_match' if expected == actual else 'tolerant_warning',
        expected=expected,
        actual=actual,
    )


def _skip(
    field_name: str, *, expected: Any = None, actual: Any = None,
    reason: str,
) -> ReplayDiffEntry:
    return ReplayDiffEntry(
        field=field_name, mode='skipped',
        expected=expected, actual=actual, reason=reason,
    )


# --------------------------------------------------------------------- #
# Field-specific comparators                                            #
# --------------------------------------------------------------------- #

def _compare_route_decision(
    original: Dict[str, Any], replay: Dict[str, Any],
) -> ReplayDiffEntry:
    """``plan.route_decision.recommended_strategy``.

    Either side empty → skipped(missing_route_decision). Both
    non-empty → exact match on ``recommended_strategy``.
    """
    if not original or not replay:
        return _skip(
            'route_decision.recommended_strategy',
            expected=original.get('recommended_strategy') if original else None,
            actual=replay.get('recommended_strategy') if replay else None,
            reason='missing_route_decision',
        )
    return _exact(
        'route_decision.recommended_strategy',
        original.get('recommended_strategy'),
        replay.get('recommended_strategy'),
    )


def _compare_learnable_route(
    original: Dict[str, Any], replay: Dict[str, Any],
) -> ReplayDiffEntry:
    """``plan.learnable_route.selected_agents`` (set_equal)."""
    if not original or not replay:
        return _skip(
            'learnable_route.selected_agents',
            expected=(original.get('selected_agents') or []) if original else None,
            actual=(replay.get('selected_agents') or []) if replay else None,
            reason='missing_learnable_route',
        )
    return _set_equal(
        'learnable_route.selected_agents',
        original.get('selected_agents') or [],
        replay.get('selected_agents') or [],
    )


def _compare_capability_decision(
    original: Dict[str, Any], replay: Dict[str, Any],
) -> ReplayDiffEntry:
    """``plan.capability_decision`` (whole dict, exact match).

    Phase 4.2-a treats the orchestrator as composite — the full
    capability_decision dict is compared as a unit. Phase 4.x may
    decompose it after per-step instrumentation lands.
    """
    if not original or not replay:
        return _skip(
            'capability_decision',
            expected=original or None,
            actual=replay or None,
            reason='missing_capability_decision',
        )
    return _exact('capability_decision', original, replay)


def _compare_agent_dispatch(
    original: List[str], replay: List[str],
) -> ReplayDiffEntry:
    """``plan.agent_dispatch`` is locked as ordered (predecessor doc §6)
    — same elements in different order is an exact_mismatch.
    """
    if not original or not replay:
        return _skip(
            'agent_dispatch',
            expected=original or None,
            actual=replay or None,
            reason='missing_agent_dispatch',
        )
    return _exact('agent_dispatch', list(original), list(replay))


def _compare_llm_call_summary(
    original: List[Dict[str, Any]],
    replay: List[Dict[str, Any]],
) -> List[ReplayDiffEntry]:
    """One ``llm_call_summary`` parent skip entry, plus per-call
    entries when both sides are populated.

    If either side is empty → single skip entry only. The
    per-call comparison is per-position (not per-id matching;
    Phase 4.x may add canonical ordering once async dispatch
    sites instrument call_id).
    """
    if not original or not replay:
        return [_skip(
            'llm_call_summary',
            expected=original or None,
            actual=replay or None,
            reason='missing_llm_call_summary',
        )]

    entries: List[ReplayDiffEntry] = []
    n = min(len(original), len(replay))
    for i in range(n):
        oc = original[i]
        rc = replay[i]
        # prompt_sha256 — exact
        entries.append(_exact(
            f'llm_call_summary[{i}].prompt_sha256',
            oc.get('prompt_sha256'),
            rc.get('prompt_sha256'),
        ))
        # model_id — exact
        entries.append(_exact(
            f'llm_call_summary[{i}].model_id',
            oc.get('model_id'),
            rc.get('model_id'),
        ))
        # temperature — exact
        entries.append(_exact(
            f'llm_call_summary[{i}].temperature',
            oc.get('temperature'),
            rc.get('temperature'),
        ))
        # response_token_count — tolerant ±10 % ratio
        entries.append(_compare_token_count(
            f'llm_call_summary[{i}].response_token_count',
            oc.get('response_token_count'),
            rc.get('response_token_count'),
        ))

    if len(original) != len(replay):
        # Length mismatch — still a comparable failure (one side
        # made more LLM calls than the other).
        entries.append(ReplayDiffEntry(
            field='llm_call_summary.length',
            mode='exact_mismatch',
            expected=len(original),
            actual=len(replay),
        ))
    return entries


def _compare_token_count(
    field_name: str,
    expected: Optional[int],
    actual: Optional[int],
) -> ReplayDiffEntry:
    """±10 % ratio tolerance on response_token_count."""
    if expected is None or actual is None:
        return _skip(
            field_name,
            expected=expected, actual=actual,
            reason='missing_response_token_count',
        )
    expected = int(expected)
    actual = int(actual)
    if expected == 0:
        # Avoid div-by-zero; if both are 0 → match, else warning.
        return ReplayDiffEntry(
            field=field_name,
            mode='tolerant_match' if actual == 0 else 'tolerant_warning',
            expected=expected, actual=actual,
        )
    ratio = abs(actual - expected) / abs(expected)
    return ReplayDiffEntry(
        field=field_name,
        mode='tolerant_match' if ratio <= _TOKEN_RATIO_TOL else 'tolerant_warning',
        expected=expected,
        actual=actual,
    )


# --------------------------------------------------------------------- #
# Top-level comparator                                                  #
# --------------------------------------------------------------------- #

def compute_replay_diff(
    *,
    original_plan: SchedulerPlan,
    original_trace: ExecutionTrace,
    replay_plan: SchedulerPlan,
    replay_trace: ExecutionTrace,
) -> ReplayDiff:
    """Compute a structured ``ReplayDiff`` over a (plan, trace) pair
    from the original request and the replay run.

    Per Phase 4.2 design refresh §4, this comparator is the only
    object the executor (4.2-b) and the entropy gate (4.3) read.
    """
    entries: List[ReplayDiffEntry] = []

    # --- Identity / lifecycle (exact) ------------------------------- #

    # Plan and trace each carry request_id; both must match the
    # original. Two entries so a mismatch on either is visible.
    entries.append(_exact(
        'request_id',
        original_trace.request_id, replay_trace.request_id,
    ))
    entries.append(_exact(
        'plan.request_id',
        original_plan.request_id, replay_plan.request_id,
    ))
    entries.append(_exact(
        'scope', original_trace.scope, replay_trace.scope,
    ))
    entries.append(_exact(
        'plan.scope', original_plan.scope, replay_plan.scope,
    ))
    entries.append(_exact(
        'status',
        original_trace.status.value, replay_trace.status.value,
    ))

    # --- Set-equal trace fields ------------------------------------- #

    entries.append(_set_equal(
        'agents_involved',
        original_trace.agents_involved, replay_trace.agents_involved,
    ))
    # Phase 4.4-e: tolerant Jaccard for retrieved_memory_ids.
    # Replaces the strict ``set_equal`` mode so the gate can see
    # partial-overlap improvements that memory-state pinning
    # produces. The strict-equality verdict is recovered as a
    # diagnostic in the gate aggregator (set_equal_count where
    # score == 1.0).
    entries.append(_jaccard(
        'retrieved_memory_ids',
        original_trace.retrieved_memory_ids,
        replay_trace.retrieved_memory_ids,
        skip_reason='missing_retrieved_memory_ids',
    ))
    entries.append(_set_equal(
        'fallbacks_used',
        original_trace.fallbacks_used, replay_trace.fallbacks_used,
    ))

    # --- Plan optional fields (skip-eligible) ----------------------- #

    entries.append(_compare_route_decision(
        original_plan.route_decision, replay_plan.route_decision,
    ))
    entries.append(_compare_learnable_route(
        original_plan.learnable_route, replay_plan.learnable_route,
    ))
    entries.append(_compare_capability_decision(
        original_plan.capability_decision,
        replay_plan.capability_decision,
    ))
    entries.append(_compare_agent_dispatch(
        original_plan.agent_dispatch, replay_plan.agent_dispatch,
    ))
    entries.extend(_compare_llm_call_summary(
        original_plan.llm_call_summary, replay_plan.llm_call_summary,
    ))

    # --- LLM-bounded tolerant fields -------------------------------- #

    entries.append(_tolerant_text(
        'final_answer',
        original_trace.final_answer, replay_trace.final_answer,
    ))
    entries.append(_tolerant_scalar(
        'confidence',
        original_trace.confidence, replay_trace.confidence,
        abs_tol=_CONFIDENCE_TOL,
        skip_reason='missing_confidence',
    ))

    return ReplayDiff(entries=entries)
