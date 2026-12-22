"""Phase 4.6-c — pure comparison of two RetrievalRankingTrace
records.

Locked metric set per the design doc (§7 ranking_diff):

  - candidate_overlap_jaccard
  - score_delta_mean / score_delta_max  (over SHARED candidates)
  - tie_break_divergence_rate           (over SHARED candidates)
  - selected_top_k_distance             (normalized ordered distance)

Locked diagnosis vocabulary:

  - 'stable'
  - 'candidate_collection_drift'  (low overlap)
  - 'score_drift'                 (high overlap + high score_delta)
  - 'tie_break_drift'             (high overlap + low score_delta +
                                   high tie_break_divergence)
  - 'llm_bounded_rerank'          (both rerank_used + selected_top_k
                                   diverges)
  - 'selected_top_k_divergence'   (selected_top_k diverges WITHOUT
                                   rerank_used on either side — i.e.
                                   not attributable to LLM rerank)
  - 'insufficient'                (either trace has 0 candidates →
                                   nothing to compare)

The classifier is a strict priority chain: insufficient →
candidate_collection_drift → score_drift → tie_break_drift →
llm_bounded_rerank → selected_top_k_divergence → stable. If the
priority order changes a future maintainer needs to update this
docstring AND the explicit priority test below.
"""

from __future__ import annotations

from typing import List, Optional

import pytest


from src.coordination.retrieval_ranking_trace import (
    CandidateRecord,
    RETRIEVAL_TRACE_SCHEMA_VERSION,
    RetrievalRankingTrace,
)
from src.coordination.retrieval_ranking_diff import (   # red until 4.6-c ships
    DIAG_CANDIDATE_COLLECTION_DRIFT,
    DIAG_INSUFFICIENT,
    DIAG_LLM_BOUNDED_RERANK,
    DIAG_SCORE_DRIFT,
    DIAG_SELECTED_TOP_K_DIVERGENCE,
    DIAG_STABLE,
    DIAG_TIE_BREAK_DRIFT,
    HIGH_SCORE_DELTA_MAX_THRESHOLD,
    HIGH_TIE_BREAK_DIVERGENCE_THRESHOLD,
    LOW_OVERLAP_THRESHOLD,
    RankingDiff,
    diff_traces,
)


# ---------------------------------------------------------------------- #
# Helpers                                                                #
# ---------------------------------------------------------------------- #

def _candidate(
    *,
    memory_id: str,
    rank_position: int,
    raw_score: Optional[float] = 0.9,
    normalized_score: Optional[float] = 0.9,
    selected: bool = True,
    tie_break_key: Optional[str] = None,
    source: str = 'semantic',
) -> CandidateRecord:
    return CandidateRecord(
        memory_id=memory_id,
        source=source,
        rank_position=rank_position,
        raw_score=raw_score,
        normalized_score=normalized_score,
        selected=selected,
        tie_break_key=tie_break_key,
    )


def _trace(
    *,
    candidates: List[CandidateRecord],
    selected_top_k: Optional[List[str]] = None,
    rerank_used: bool = True,
    fast_path: bool = False,
    request_id: str = 'req',
    plan_id: str = 'plan',
    scope: str = 'default',
    query_sha256: str = 'a' * 16,
    k_requested: int = 5,
    k_returned: Optional[int] = None,
    captured_at: float = 1.0,
) -> RetrievalRankingTrace:
    if selected_top_k is None:
        selected_top_k = [c.memory_id for c in candidates if c.selected]
    return RetrievalRankingTrace(
        schema_version=RETRIEVAL_TRACE_SCHEMA_VERSION,
        request_id=request_id,
        plan_id=plan_id,
        scope=scope,
        captured_at=captured_at,
        query_sha256=query_sha256,
        k_requested=k_requested,
        k_returned=(k_returned if k_returned is not None
                    else len(candidates)),
        fast_path=fast_path,
        rerank_used=rerank_used,
        candidates=candidates,
        selected_top_k=selected_top_k,
    )


def _candidates_with_scores(
    ids: List[str],
    *,
    score_offset: float = 0.0,
    selected_count: Optional[int] = None,
    tie_break_keys: Optional[List[Optional[str]]] = None,
) -> List[CandidateRecord]:
    if selected_count is None:
        selected_count = len(ids)
    if tie_break_keys is None:
        tie_break_keys = [None] * len(ids)
    out = []
    for i, mid in enumerate(ids):
        out.append(_candidate(
            memory_id=mid,
            rank_position=i,
            raw_score=0.9 - 0.01 * i + score_offset,
            normalized_score=0.9 - 0.01 * i + score_offset,
            selected=(i < selected_count),
            tie_break_key=tie_break_keys[i],
        ))
    return out


# ---------------------------------------------------------------------- #
# 1. Constants pinned                                                    #
# ---------------------------------------------------------------------- #

class TestConstantsPinned:
    def test_priority_thresholds_are_sane(self) -> None:
        # These do not have to be specific values, but they must
        # bound a meaningful "stable" zone.
        assert 0.0 < LOW_OVERLAP_THRESHOLD <= 1.0
        assert HIGH_SCORE_DELTA_MAX_THRESHOLD > 0.0
        assert 0.0 < HIGH_TIE_BREAK_DIVERGENCE_THRESHOLD <= 1.0

    def test_diagnosis_labels_are_distinct(self) -> None:
        labels = {
            DIAG_STABLE,
            DIAG_INSUFFICIENT,
            DIAG_CANDIDATE_COLLECTION_DRIFT,
            DIAG_SCORE_DRIFT,
            DIAG_TIE_BREAK_DRIFT,
            DIAG_LLM_BOUNDED_RERANK,
            DIAG_SELECTED_TOP_K_DIVERGENCE,
        }
        assert len(labels) == 7


# ---------------------------------------------------------------------- #
# 2. RankingDiff dataclass shape                                         #
# ---------------------------------------------------------------------- #

class TestRankingDiffShape:
    def test_has_locked_fields(self) -> None:
        a = b = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        d = diff_traces(a, b)
        for f in ('candidate_overlap_jaccard',
                  'score_delta_mean',
                  'score_delta_max',
                  'tie_break_divergence_rate',
                  'selected_top_k_distance',
                  'diagnosis'):
            assert hasattr(d, f), f'RankingDiff missing field {f!r}'

    def test_is_immutable(self) -> None:
        from dataclasses import FrozenInstanceError
        a = b = _trace(candidates=_candidates_with_scores(['m1']))
        d = diff_traces(a, b)
        with pytest.raises(FrozenInstanceError):
            d.diagnosis = 'something_else'  # type: ignore[misc]


# ---------------------------------------------------------------------- #
# 3. Stable cases                                                        #
# ---------------------------------------------------------------------- #

class TestStable:
    def test_identical_traces_are_stable(self) -> None:
        cs = _candidates_with_scores(['m1', 'm2', 'm3'])
        a = _trace(candidates=cs)
        b = _trace(candidates=cs)
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == 1.0
        assert d.score_delta_mean == 0.0
        assert d.score_delta_max == 0.0
        # tie_break_divergence_rate may be None (no keys present)
        # OR 0.0 (both None counts as same). Both are valid here —
        # the implementation can pick either, but the diagnosis must
        # be 'stable' regardless.
        assert d.tie_break_divergence_rate in (None, 0.0)
        assert d.selected_top_k_distance == 0.0
        assert d.diagnosis == DIAG_STABLE

    def test_tiny_score_deltas_stable(self) -> None:
        # Score offset well below the high-delta threshold.
        a = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3'], score_offset=0.0))
        b = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3'], score_offset=0.001))
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == 1.0
        assert d.score_delta_max < HIGH_SCORE_DELTA_MAX_THRESHOLD
        assert d.diagnosis == DIAG_STABLE


# ---------------------------------------------------------------------- #
# 4. Score drift                                                         #
# ---------------------------------------------------------------------- #

class TestScoreDrift:
    def test_high_score_deltas_score_drift(self) -> None:
        # Same candidate ids, but b's scores are shifted by an
        # amount well over the threshold.
        a = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3'], score_offset=0.0))
        b = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3'],
            score_offset=HIGH_SCORE_DELTA_MAX_THRESHOLD + 0.1))
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == 1.0
        assert d.score_delta_max >= HIGH_SCORE_DELTA_MAX_THRESHOLD
        assert d.diagnosis == DIAG_SCORE_DRIFT

    def test_score_delta_uses_normalized_when_available(self) -> None:
        # raw_scores match, normalized_scores diverge → delta should
        # reflect the diverging signal (normalized).
        a_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.9, normalized_score=0.9),
        ]
        b_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.9, normalized_score=0.5),
        ]
        d = diff_traces(_trace(candidates=a_cs),
                        _trace(candidates=b_cs))
        assert d.score_delta_max == pytest.approx(0.4, abs=1e-9)


# ---------------------------------------------------------------------- #
# 5. Tie-break drift                                                     #
# ---------------------------------------------------------------------- #

class TestTieBreakDrift:
    def test_same_cands_same_scores_diff_tiebreak_is_tie_break_drift(
        self,
    ) -> None:
        # All shared candidates have identical scores; only
        # tie_break_key differs on most of them.
        cs_a = _candidates_with_scores(
            ['m1', 'm2', 'm3', 'm4', 'm5'],
            tie_break_keys=['k1', 'k2', 'k3', 'k4', 'k5'],
        )
        cs_b = _candidates_with_scores(
            ['m1', 'm2', 'm3', 'm4', 'm5'],
            tie_break_keys=['kx', 'ky', 'kz', 'k4', 'kw'],
        )
        a = _trace(candidates=cs_a)
        b = _trace(candidates=cs_b)
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == 1.0
        assert d.score_delta_max < HIGH_SCORE_DELTA_MAX_THRESHOLD
        # 4 of 5 shared have differing tie_break_key → 0.8 rate.
        assert d.tie_break_divergence_rate == pytest.approx(0.8)
        assert d.diagnosis == DIAG_TIE_BREAK_DRIFT


# ---------------------------------------------------------------------- #
# 6. Candidate collection drift                                          #
# ---------------------------------------------------------------------- #

class TestCandidateCollectionDrift:
    def test_low_overlap_is_candidate_collection_drift(self) -> None:
        a = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3', 'm4', 'm5']))
        b = _trace(candidates=_candidates_with_scores(
            ['m6', 'm7', 'm8', 'm9', 'm10']))
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == 0.0
        assert d.diagnosis == DIAG_CANDIDATE_COLLECTION_DRIFT

    def test_partial_overlap_below_threshold(self) -> None:
        # 1 shared out of 9 distinct ids → jaccard = 1/9 < 0.7.
        a = _trace(candidates=_candidates_with_scores(
            ['m1', 'm2', 'm3', 'm4', 'm5']))
        b = _trace(candidates=_candidates_with_scores(
            ['m1', 'm10', 'm11', 'm12', 'm13']))
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard < LOW_OVERLAP_THRESHOLD
        assert d.diagnosis == DIAG_CANDIDATE_COLLECTION_DRIFT


# ---------------------------------------------------------------------- #
# 7. selected_top_k divergence                                           #
# ---------------------------------------------------------------------- #

class TestSelectedTopKDivergence:
    def test_reordered_selected_no_rerank_is_selected_top_k_divergence(
        self,
    ) -> None:
        # Same candidates, identical scores, no rerank ran on
        # either side. selected_top_k order differs.
        cs = _candidates_with_scores(['m1', 'm2', 'm3'])
        a = _trace(
            candidates=cs,
            selected_top_k=['m1', 'm2', 'm3'],
            rerank_used=False, fast_path=True,
        )
        b = _trace(
            candidates=cs,
            selected_top_k=['m3', 'm2', 'm1'],
            rerank_used=False, fast_path=True,
        )
        d = diff_traces(a, b)
        assert d.selected_top_k_distance > 0.0
        assert d.diagnosis == DIAG_SELECTED_TOP_K_DIVERGENCE

    def test_reordered_selected_with_rerank_is_llm_bounded(
        self,
    ) -> None:
        cs = _candidates_with_scores(['m1', 'm2', 'm3'])
        a = _trace(
            candidates=cs,
            selected_top_k=['m1', 'm2', 'm3'],
            rerank_used=True,
        )
        b = _trace(
            candidates=cs,
            selected_top_k=['m3', 'm2', 'm1'],
            rerank_used=True,
        )
        d = diff_traces(a, b)
        assert d.selected_top_k_distance > 0.0
        assert d.diagnosis == DIAG_LLM_BOUNDED_RERANK

    def test_distance_normalized_to_unit_interval(self) -> None:
        cs = _candidates_with_scores(['m1', 'm2', 'm3'])
        a = _trace(candidates=cs, selected_top_k=['m1', 'm2', 'm3'])
        b = _trace(candidates=cs, selected_top_k=['m3', 'm2', 'm1'])
        d = diff_traces(a, b)
        assert 0.0 <= d.selected_top_k_distance <= 1.0


# ---------------------------------------------------------------------- #
# 8. Empty / insufficient                                                #
# ---------------------------------------------------------------------- #

class TestInsufficient:
    def test_orig_has_no_candidates_is_insufficient(self) -> None:
        a = _trace(candidates=[],
                   selected_top_k=[], k_requested=0, k_returned=0)
        b = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        d = diff_traces(a, b)
        assert d.diagnosis == DIAG_INSUFFICIENT

    def test_replay_has_no_candidates_is_insufficient(self) -> None:
        a = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        b = _trace(candidates=[],
                   selected_top_k=[], k_requested=0, k_returned=0)
        d = diff_traces(a, b)
        assert d.diagnosis == DIAG_INSUFFICIENT


# ---------------------------------------------------------------------- #
# 9. Score-delta semantics                                               #
# ---------------------------------------------------------------------- #

class TestScoreDeltaSemantics:
    def test_no_shared_candidates_yields_none(self) -> None:
        a = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        b = _trace(candidates=_candidates_with_scores(['m3', 'm4']))
        d = diff_traces(a, b)
        # No shared candidates → no score_delta to compute.
        assert d.score_delta_mean is None
        assert d.score_delta_max is None

    def test_score_delta_mean_is_average_over_shared(self) -> None:
        a_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.9, normalized_score=0.9),
            _candidate(memory_id='m2', rank_position=1,
                       raw_score=0.8, normalized_score=0.8),
        ]
        b_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.7, normalized_score=0.7),
            _candidate(memory_id='m2', rank_position=1,
                       raw_score=0.6, normalized_score=0.6),
        ]
        d = diff_traces(_trace(candidates=a_cs),
                        _trace(candidates=b_cs))
        # |0.2| and |0.2| → mean 0.2, max 0.2.
        assert d.score_delta_mean == pytest.approx(0.2)
        assert d.score_delta_max == pytest.approx(0.2)


# ---------------------------------------------------------------------- #
# 10. Jaccard semantics                                                  #
# ---------------------------------------------------------------------- #

class TestJaccardSemantics:
    def test_full_overlap_is_one(self) -> None:
        a = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        b = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        assert diff_traces(a, b).candidate_overlap_jaccard == 1.0

    def test_no_overlap_is_zero(self) -> None:
        a = _trace(candidates=_candidates_with_scores(['m1', 'm2']))
        b = _trace(candidates=_candidates_with_scores(['m3', 'm4']))
        assert diff_traces(a, b).candidate_overlap_jaccard == 0.0

    def test_partial_overlap(self) -> None:
        # |∩| = 2 (m1, m2), |∪| = 4 (m1..m4) → 0.5.
        a = _trace(candidates=_candidates_with_scores(['m1', 'm2', 'm3']))
        b = _trace(candidates=_candidates_with_scores(['m1', 'm2', 'm4']))
        d = diff_traces(a, b)
        assert d.candidate_overlap_jaccard == pytest.approx(2 / 4)


# ---------------------------------------------------------------------- #
# 11. Diagnosis priority                                                 #
# ---------------------------------------------------------------------- #

class TestDiagnosisPriority:
    def test_collection_drift_beats_score_drift(self) -> None:
        # Low overlap AND high score_delta on the (one) shared id.
        # Collection drift is more fundamental → wins.
        a_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.9, normalized_score=0.9),
            _candidate(memory_id='m2', rank_position=1,
                       raw_score=0.8, normalized_score=0.8),
            _candidate(memory_id='m3', rank_position=2,
                       raw_score=0.7, normalized_score=0.7),
        ]
        b_cs = [
            _candidate(memory_id='m1', rank_position=0,
                       raw_score=0.1, normalized_score=0.1),  # huge delta
            _candidate(memory_id='m99', rank_position=1,
                       raw_score=0.8, normalized_score=0.8),
            _candidate(memory_id='m100', rank_position=2,
                       raw_score=0.7, normalized_score=0.7),
        ]
        d = diff_traces(_trace(candidates=a_cs),
                        _trace(candidates=b_cs))
        # 1 of 5 unique ids overlaps → jaccard = 0.2 < 0.7.
        assert d.candidate_overlap_jaccard < LOW_OVERLAP_THRESHOLD
        assert d.diagnosis == DIAG_CANDIDATE_COLLECTION_DRIFT

    def test_score_drift_beats_tie_break_drift(self) -> None:
        # High overlap, high score_delta, AND high tie-break
        # divergence — score_drift wins.
        cs_a = _candidates_with_scores(
            ['m1', 'm2', 'm3'],
            tie_break_keys=['k1', 'k2', 'k3'],
        )
        cs_b = _candidates_with_scores(
            ['m1', 'm2', 'm3'],
            score_offset=HIGH_SCORE_DELTA_MAX_THRESHOLD + 0.1,
            tie_break_keys=['kA', 'kB', 'kC'],
        )
        d = diff_traces(_trace(candidates=cs_a),
                        _trace(candidates=cs_b))
        assert d.candidate_overlap_jaccard == 1.0
        assert d.score_delta_max >= HIGH_SCORE_DELTA_MAX_THRESHOLD
        assert d.diagnosis == DIAG_SCORE_DRIFT
