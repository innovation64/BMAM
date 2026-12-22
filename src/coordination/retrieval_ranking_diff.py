"""BMAM-2 Phase 4.6-c — pure comparator over two
``RetrievalRankingTrace`` records.

Reads only what the schema (Phase 4.6-a) carries, returns a
``RankingDiff`` carrying four locked metrics + one classification
label. NO new instrumentation, NO hook, NO state — call
``diff_traces(orig, replay)`` and consume the result.

Locked metric set (design §7):

  - ``candidate_overlap_jaccard``  — set-overlap of memory_ids
    across the full candidate lists, NOT just selected_top_k.
  - ``score_delta_mean`` /
    ``score_delta_max``            — absolute score difference
    over **shared** candidates only. Uses normalized_score when
    available, falls back to raw_score; if neither is available
    on either side, the candidate is excluded from delta. If the
    two traces share no candidates (or none with comparable
    scores), both metrics are ``None`` rather than 0.0 — 0.0
    is a real signal ("identical") and shouldn't be confused
    with "nothing to compare".
  - ``tie_break_divergence_rate`` — fraction of shared candidates
    where ``tie_break_key`` differs. ``None`` when no shared
    candidates.
  - ``selected_top_k_distance``   — normalized ordered edit
    distance over the ``selected_top_k`` lists, in [0, 1]. 0
    when both lists are empty.

Locked diagnosis chain (strict priority — first match wins):

  1. ``insufficient``                  — either trace has 0
                                         candidates.
  2. ``candidate_collection_drift``    — overlap below
                                         ``LOW_OVERLAP_THRESHOLD``.
  3. ``score_drift``                   — high overlap +
                                         score_delta_max above
                                         threshold.
  4. ``tie_break_drift``               — high overlap + low
                                         score_delta + high
                                         tie_break_divergence.
  5. ``llm_bounded_rerank``            — both traces ran rerank
                                         AND selected_top_k
                                         diverges. Attributes
                                         the divergence to LLM
                                         non-determinism.
  6. ``selected_top_k_divergence``     — selected_top_k diverges
                                         and rerank did NOT run
                                         on either side, so the
                                         divergence is NOT
                                         LLM-attributable.
  7. ``stable``                        — fall-through.

Any change to the chain order MUST update the docstring AND the
explicit priority tests in
``tests/bmam2/test_retrieval_ranking_diff.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from .retrieval_ranking_trace import (
    CandidateRecord,
    RetrievalRankingTrace,
)


# --------------------------------------------------------------------- #
# Thresholds                                                            #
# --------------------------------------------------------------------- #

# A jaccard at or above this is considered "same candidate pool".
LOW_OVERLAP_THRESHOLD: float = 0.7

# A score_delta_max above this is a meaningful score-drift signal.
# The score_delta_mean is informational; classification keys off
# the max so a single diverging candidate counts.
HIGH_SCORE_DELTA_MAX_THRESHOLD: float = 0.10

# A tie_break_divergence_rate above this is a meaningful tie-break
# drift signal. Below this, the divergence sits in the noise floor
# (single-shared-pair flips, etc.).
HIGH_TIE_BREAK_DIVERGENCE_THRESHOLD: float = 0.20


# --------------------------------------------------------------------- #
# Diagnosis labels                                                      #
# --------------------------------------------------------------------- #

DIAG_STABLE                       = 'stable'
DIAG_INSUFFICIENT                 = 'insufficient'
DIAG_CANDIDATE_COLLECTION_DRIFT   = 'candidate_collection_drift'
DIAG_SCORE_DRIFT                  = 'score_drift'
DIAG_TIE_BREAK_DRIFT              = 'tie_break_drift'
DIAG_LLM_BOUNDED_RERANK           = 'llm_bounded_rerank'
DIAG_SELECTED_TOP_K_DIVERGENCE    = 'selected_top_k_divergence'


# --------------------------------------------------------------------- #
# RankingDiff                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class RankingDiff:
    """Result of ``diff_traces``. See module docstring for the
    locked metric semantics."""
    candidate_overlap_jaccard: float
    score_delta_mean:          Optional[float]
    score_delta_max:           Optional[float]
    tie_break_divergence_rate: Optional[float]
    selected_top_k_distance:   float
    diagnosis:                 str


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _comparable_score(c: CandidateRecord) -> Optional[float]:
    """Return the score we use for delta computation. Prefer the
    normalized post-rerank score; fall back to the raw similarity.
    None means "no comparable signal on this candidate"."""
    if c.normalized_score is not None:
        return float(c.normalized_score)
    if c.raw_score is not None:
        return float(c.raw_score)
    return None


def _jaccard(a_ids: set, b_ids: set) -> float:
    union = a_ids | b_ids
    if not union:
        return 1.0  # both empty → perfectly overlapping (vacuous)
    return len(a_ids & b_ids) / len(union)


def _levenshtein(a: List[str], b: List[str]) -> int:
    """Standard string-style edit distance over lists of ids.
    Returns absolute count; caller normalizes."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ai in enumerate(a, start=1):
        curr = [i] + [0] * len(b)
        for j, bj in enumerate(b, start=1):
            cost = 0 if ai == bj else 1
            curr[j] = min(
                curr[j - 1] + 1,           # insertion
                prev[j] + 1,               # deletion
                prev[j - 1] + cost,        # substitution
            )
        prev = curr
    return prev[-1]


def _selected_top_k_distance(
    a: List[str], b: List[str],
) -> float:
    """Normalized Levenshtein, in [0, 1]. Identical lists → 0.0."""
    if not a and not b:
        return 0.0
    denom = max(len(a), len(b))
    if denom == 0:
        return 0.0
    return _levenshtein(a, b) / denom


# --------------------------------------------------------------------- #
# Core                                                                  #
# --------------------------------------------------------------------- #

def diff_traces(
    orig: RetrievalRankingTrace,
    replay: RetrievalRankingTrace,
) -> RankingDiff:
    """Compute the four locked metrics + diagnosis label for a
    pair of ranking traces. Pure — no I/O, no side effects.
    """
    a_by_id = {c.memory_id: c for c in orig.candidates}
    b_by_id = {c.memory_id: c for c in replay.candidates}
    a_ids = set(a_by_id)
    b_ids = set(b_by_id)
    shared = a_ids & b_ids

    overlap = _jaccard(a_ids, b_ids)

    # Score deltas over shared candidates with comparable scores
    # on BOTH sides. Excluding one-sided None avoids the "delta is
    # huge because one side is None" trap.
    deltas: List[float] = []
    for mid in shared:
        sa = _comparable_score(a_by_id[mid])
        sb = _comparable_score(b_by_id[mid])
        if sa is None or sb is None:
            continue
        deltas.append(abs(sa - sb))

    score_delta_mean: Optional[float]
    score_delta_max: Optional[float]
    if deltas:
        score_delta_mean = sum(deltas) / len(deltas)
        score_delta_max = max(deltas)
    else:
        score_delta_mean = None
        score_delta_max = None

    # Tie-break divergence over shared candidates. None == None is
    # "same"; None vs string counts as different.
    tie_break_divergence_rate: Optional[float]
    if shared:
        diff_count = 0
        for mid in shared:
            ka = a_by_id[mid].tie_break_key
            kb = b_by_id[mid].tie_break_key
            if ka != kb:
                diff_count += 1
        tie_break_divergence_rate = diff_count / len(shared)
    else:
        tie_break_divergence_rate = None

    selected_top_k_distance = _selected_top_k_distance(
        list(orig.selected_top_k), list(replay.selected_top_k),
    )

    diagnosis = _classify(
        orig=orig,
        replay=replay,
        overlap=overlap,
        score_delta_max=score_delta_max,
        tie_break_divergence_rate=tie_break_divergence_rate,
        selected_top_k_distance=selected_top_k_distance,
    )

    return RankingDiff(
        candidate_overlap_jaccard=overlap,
        score_delta_mean=score_delta_mean,
        score_delta_max=score_delta_max,
        tie_break_divergence_rate=tie_break_divergence_rate,
        selected_top_k_distance=selected_top_k_distance,
        diagnosis=diagnosis,
    )


# --------------------------------------------------------------------- #
# Classifier                                                            #
# --------------------------------------------------------------------- #

def _classify(
    *,
    orig: RetrievalRankingTrace,
    replay: RetrievalRankingTrace,
    overlap: float,
    score_delta_max: Optional[float],
    tie_break_divergence_rate: Optional[float],
    selected_top_k_distance: float,
) -> str:
    # 1. insufficient — nothing to compare against.
    if not orig.candidates or not replay.candidates:
        return DIAG_INSUFFICIENT

    # 2. candidate_collection_drift — most fundamental drift.
    if overlap < LOW_OVERLAP_THRESHOLD:
        return DIAG_CANDIDATE_COLLECTION_DRIFT

    # 3. score_drift — high overlap, but scores diverge.
    if (score_delta_max is not None
            and score_delta_max >= HIGH_SCORE_DELTA_MAX_THRESHOLD):
        return DIAG_SCORE_DRIFT

    # 4. tie_break_drift — high overlap, low score_delta, high
    #    tie-break divergence.
    if (tie_break_divergence_rate is not None
            and tie_break_divergence_rate
                >= HIGH_TIE_BREAK_DIVERGENCE_THRESHOLD):
        return DIAG_TIE_BREAK_DRIFT

    # 5/6. selected_top_k diverges — attribute to rerank if either
    #      ran rerank, else flag as a non-LLM divergence.
    if selected_top_k_distance > 0.0:
        if orig.rerank_used and replay.rerank_used:
            return DIAG_LLM_BOUNDED_RERANK
        return DIAG_SELECTED_TOP_K_DIVERGENCE

    return DIAG_STABLE
