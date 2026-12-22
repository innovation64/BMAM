"""BMAM-2 Phase 4.3-a — `unstable_33` replay entropy gate metric.

Pure-math aggregation over a list of ``ReplayDiff`` outcomes,
plus a thin async orchestration entry point that drives
``ReplayDryRunExecutor`` against on-disk plan_ids and produces
a ``ReplayGateReport``.

Contract: ``docs/bmam-2/04-unstable33-replay-gate.md`` §3-§7.
Invariants:

  - Skipped fields are excluded from the divergence_rate
    denominator (§4 skip policy).
  - A field is gated only if ``populated_pairs >= min_populated``
    (default 5). Below that, the rate is too noisy to gate on.
  - ``divergence_rate <= threshold`` (default 0.10) passes.
  - Report verdict is ``pass`` only if every gated field passes
    AND ``executor_failures / replay_count <= 0.05``.
  - 4.3-a is N=1 only. The ``n_replays`` parameter is reserved
    for 4.3-b and currently asserts to 1.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
)

from .replay_diff import ReplayDiff, ReplayDiffEntry
from .replay_executor import ReplayDryRunExecutor


logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1


# Five fields the §3 metric scores. Order is the report-display
# order; aggregation key order does not affect verdict.
GATED_FIELDS: Tuple[str, ...] = (
    'route_decision.recommended_strategy',
    'agent_dispatch',
    'agents_involved',
    'retrieved_memory_ids',
    'status',
)


# Modes the comparator emits, bucketed for the gate. Tolerant
# warnings/matches don't apply to the gated fields, but bucketed
# defensively so a future comparator change can't silently miscount.
_MATCH_MODES = frozenset({'exact_match', 'set_equal_match', 'tolerant_match'})
_MISMATCH_MODES = frozenset({'exact_mismatch', 'set_equal_mismatch'})


# Default executor failure ceiling, per §5. Independent of
# per-field threshold because executor failure means we have no
# diff at all — different signal.
_EXECUTOR_FAILURE_CEILING = 0.05


# Phase 4.4-e: fields whose ReplayDiff entries carry a Jaccard
# score in ``ReplayDiffEntry.score``. The aggregator classifies
# each pair pass/fail by ``score >= JACCARD_MATCH_THRESHOLD``
# (instead of mode==set_equal_match) and records ``jaccard_mean``
# + ``set_equal_count`` as diagnostics on the FieldOutcome.
JACCARD_FIELDS: Tuple[str, ...] = (
    'retrieved_memory_ids',
)


# Per-pair Jaccard cutoff. v1 value per Phase 4.4-e design:
# avg observed Jaccard 0.62, 4/10 plans above 0.5, 2/10 perfect.
# Cutting at 0.5 lets a half-overlap pair pass; tightening later
# is a deliberate gate change, not a comparator change.
JACCARD_MATCH_THRESHOLD: float = 0.5


# --------------------------------------------------------------------- #
# Dataclasses                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class FieldOutcome:
    """Per-field aggregate over N replays.

    ``populated_pairs == matches + mismatches`` by construction;
    ``skipped`` is tracked separately and never enters the
    denominator (§4 skip policy).

    Phase 4.4-e adds two optional diagnostics for fields in
    ``JACCARD_FIELDS``:

      - ``jaccard_mean``: mean of ReplayDiffEntry.score across
        populated pairs. ``None`` for non-Jaccard fields.
      - ``set_equal_count``: count of populated pairs whose
        score == 1.0 (i.e. the strict-set-equal verdict the
        old comparator used to emit). ``None`` for non-Jaccard
        fields.

    Both are diagnostic-only — they don't change pass/fail.
    The gate's verdict still uses ``divergence_rate``.
    """
    field: str
    populated_pairs: int
    matches: int
    mismatches: int
    skipped: int
    jaccard_mean: Optional[float] = None
    set_equal_count: Optional[int] = None

    @property
    def divergence_rate(self) -> float:
        if self.populated_pairs == 0:
            return 0.0
        return self.mismatches / self.populated_pairs

    def to_dict(self) -> Dict[str, Any]:
        return {
            'field':            self.field,
            'populated_pairs':  self.populated_pairs,
            'matches':          self.matches,
            'mismatches':       self.mismatches,
            'skipped':          self.skipped,
            'divergence_rate':  self.divergence_rate,
            'jaccard_mean':     self.jaccard_mean,
            'set_equal_count':  self.set_equal_count,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'FieldOutcome':
        return cls(
            field=d['field'],
            populated_pairs=int(d['populated_pairs']),
            matches=int(d['matches']),
            mismatches=int(d['mismatches']),
            skipped=int(d['skipped']),
            jaccard_mean=(
                float(d['jaccard_mean'])
                if d.get('jaccard_mean') is not None else None
            ),
            set_equal_count=(
                int(d['set_equal_count'])
                if d.get('set_equal_count') is not None else None
            ),
        )


@dataclass(frozen=True)
class ReplayGateReport:
    """One gate run's verdict + per-field breakdown.

    Schema v1 — locked. Additive changes only when a new field
    lands (e.g. ``capability_decision``); removals require a
    schema_version bump.
    """
    schema_version: int
    generated_at: str
    snapshot_root: str
    input_scope: str
    request_count: int
    replay_count: int
    executor_failures: int
    fields: Dict[str, FieldOutcome]
    overall_rate: float
    verdict: str             # 'pass' | 'fail'
    failing_fields: List[str]
    git_commit: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'schema_version':     self.schema_version,
            'generated_at':       self.generated_at,
            'snapshot_root':      self.snapshot_root,
            'input_scope':        self.input_scope,
            'request_count':      self.request_count,
            'replay_count':       self.replay_count,
            'executor_failures':  self.executor_failures,
            'fields':             {k: v.to_dict() for k, v in self.fields.items()},
            'overall_rate':       self.overall_rate,
            'verdict':            self.verdict,
            'failing_fields':     list(self.failing_fields),
            'git_commit':         self.git_commit,
        }

    def to_json(self, *, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'ReplayGateReport':
        return cls(
            schema_version=int(d['schema_version']),
            generated_at=str(d['generated_at']),
            snapshot_root=str(d['snapshot_root']),
            input_scope=str(d['input_scope']),
            request_count=int(d['request_count']),
            replay_count=int(d['replay_count']),
            executor_failures=int(d['executor_failures']),
            fields={
                k: FieldOutcome.from_dict(v)
                for k, v in (d.get('fields') or {}).items()
            },
            overall_rate=float(d['overall_rate']),
            verdict=str(d['verdict']),
            failing_fields=list(d.get('failing_fields') or []),
            git_commit=d.get('git_commit'),
        )

    @classmethod
    def from_json(cls, payload: str) -> 'ReplayGateReport':
        return cls.from_dict(json.loads(payload))


# --------------------------------------------------------------------- #
# Aggregation                                                           #
# --------------------------------------------------------------------- #

def aggregate_field_outcomes(
    diffs: Iterable[Optional[ReplayDiff]],
) -> Dict[str, FieldOutcome]:
    """Bucket per-field comparison outcomes across N diffs.

    ``None`` entries represent executor failures and contribute
    nothing — the gate's report tracks them separately via
    ``executor_failures``. Diff entries for fields outside
    ``GATED_FIELDS`` are ignored (e.g. ``final_answer``,
    ``request_id``, ``scope``).

    For fields in ``JACCARD_FIELDS`` (Phase 4.4-e), tolerant_match
    entries are bucketed by ``score >= JACCARD_MATCH_THRESHOLD``
    instead of treating tolerant_match as a generic match. Score
    sums + set_equal_count (score == 1.0) are tracked alongside
    so the FieldOutcome can surface them as diagnostics.
    """
    counts: Dict[str, Dict[str, int]] = {
        f: {'matches': 0, 'mismatches': 0, 'skipped': 0}
        for f in GATED_FIELDS
    }
    # Per-Jaccard-field running stats. Lazy init so non-Jaccard
    # fields keep ``jaccard_mean=None`` / ``set_equal_count=None``.
    jaccard_stats: Dict[str, Dict[str, Any]] = {
        f: {'score_sum': 0.0, 'set_equal_count': 0}
        for f in JACCARD_FIELDS
    }
    for d in diffs:
        if d is None:
            continue
        for entry in d.entries:
            if entry.field not in counts:
                continue
            bucket = counts[entry.field]
            is_jaccard = entry.field in JACCARD_FIELDS

            if is_jaccard and entry.mode == 'tolerant_match':
                # Score-aware bucketing.
                score = float(entry.score) if entry.score is not None else 0.0
                if score >= JACCARD_MATCH_THRESHOLD:
                    bucket['matches'] += 1
                else:
                    bucket['mismatches'] += 1
                stats = jaccard_stats[entry.field]
                stats['score_sum'] += score
                if score == 1.0:
                    stats['set_equal_count'] += 1
                continue

            if entry.mode in _MISMATCH_MODES:
                bucket['mismatches'] += 1
            elif entry.mode in _MATCH_MODES:
                bucket['matches'] += 1
            elif entry.mode == 'skipped':
                bucket['skipped'] += 1
            else:
                # tolerant_warning shouldn't reach a non-Jaccard
                # gated field under the current comparator
                # vocabulary; if a future field becomes tolerant,
                # treat warning as mismatch (it's a divergence
                # the caller asked us to flag) and match as match.
                logger.debug(
                    f'replay_gate: unbucketed mode {entry.mode!r} on '
                    f'field {entry.field!r}; treating as mismatch'
                )
                bucket['mismatches'] += 1
    out: Dict[str, FieldOutcome] = {}
    for f in GATED_FIELDS:
        populated = counts[f]['matches'] + counts[f]['mismatches']
        if f in JACCARD_FIELDS:
            stats = jaccard_stats[f]
            jaccard_mean = (
                stats['score_sum'] / populated if populated > 0 else 0.0
            )
            set_equal_count = int(stats['set_equal_count'])
        else:
            jaccard_mean = None
            set_equal_count = None
        out[f] = FieldOutcome(
            field=f,
            populated_pairs=populated,
            matches=counts[f]['matches'],
            mismatches=counts[f]['mismatches'],
            skipped=counts[f]['skipped'],
            jaccard_mean=jaccard_mean,
            set_equal_count=set_equal_count,
        )
    return out


# --------------------------------------------------------------------- #
# Stop-line                                                             #
# --------------------------------------------------------------------- #

def apply_gate(
    outcomes: Dict[str, FieldOutcome],
    *,
    min_populated: int = 5,
    threshold: float = 0.10,
) -> Tuple[str, List[str]]:
    """Return ``(verdict, failing_fields)``.

    Per §5: a field is gated only if ``populated_pairs >=
    min_populated``. Among gated fields, any with
    ``divergence_rate > threshold`` fails.
    """
    failing: List[str] = []
    for fname, fo in outcomes.items():
        if fo.populated_pairs < min_populated:
            continue
        if fo.divergence_rate > threshold:
            failing.append(fname)
    failing.sort()
    return ('fail' if failing else 'pass'), failing


# --------------------------------------------------------------------- #
# Executor orchestration                                                #
# --------------------------------------------------------------------- #

CoordinatorFactory = Callable[[], Any]


def _utc_now_iso() -> str:
    # 'YYYY-MM-DDTHH:MM:SSZ' — drop subseconds, append Z explicitly
    # so the JSON output is readable.
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _git_commit() -> Optional[str]:
    """Best-effort current commit short hash. ``None`` outside a
    git workdir or when git is unavailable — the metric file is
    still emitted, just without commit attribution."""
    try:
        out = subprocess.check_output(
            ['git', 'rev-parse', '--short', 'HEAD'],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        return out.decode('ascii').strip() or None
    except Exception:  # noqa: BLE001
        return None


def _overall_rate(outcomes: Dict[str, FieldOutcome]) -> float:
    total_mis = sum(fo.mismatches for fo in outcomes.values())
    total_pop = sum(fo.populated_pairs for fo in outcomes.values())
    return (total_mis / total_pop) if total_pop > 0 else 0.0


async def evaluate_replay_gate(
    *,
    snapshot_root: Path,
    plan_ids: Iterable[str],
    coordinator_factory: CoordinatorFactory,
    n_replays: int = 1,
    min_populated: int = 5,
    threshold: float = 0.10,
    input_scope: str = 'default',
    keep_replay_data_on_failure: bool = False,
) -> ReplayGateReport:
    """Run ``ReplayDryRunExecutor`` over each plan_id and
    aggregate the resulting per-field outcomes.

    Phase 4.3-a is N=1 only. ``n_replays`` is accepted (locked
    API for 4.3-b) but must equal 1; anything else raises so a
    misuse is loud.
    """
    if n_replays != 1:
        raise NotImplementedError(
            f'Phase 4.3-a supports n_replays=1 only; got {n_replays!r}. '
            f'Phase 4.3-b lifts this restriction.'
        )
    snapshot_root = Path(snapshot_root)

    executor = ReplayDryRunExecutor(
        snapshot_root=snapshot_root,
        coordinator_factory=coordinator_factory,
    )

    plan_id_list = list(plan_ids)
    diffs: List[Optional[ReplayDiff]] = []
    executor_failures = 0
    for pid in plan_id_list:
        try:
            res = await executor.replay(
                pid, keep_replay_data=keep_replay_data_on_failure,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f'replay_gate: executor raised on plan_id={pid!r}: {e}'
            )
            executor_failures += 1
            diffs.append(None)
            continue
        if res.error is not None or res.diff is None:
            executor_failures += 1
            diffs.append(None)
            # Best-effort cleanup — the executor keeps the replay
            # scope on failure for inspection. The gate is not the
            # right place to second-guess that, so leave it.
            _ = res  # readable
            continue
        diffs.append(res.diff)

    outcomes = aggregate_field_outcomes(diffs)
    verdict, failing = apply_gate(
        outcomes, min_populated=min_populated, threshold=threshold,
    )

    # Executor-failure ceiling: if too many replays raised, the
    # gate fails even when surviving replays look clean.
    replay_count = len(plan_id_list)
    if replay_count > 0:
        failure_rate = executor_failures / replay_count
        if failure_rate > _EXECUTOR_FAILURE_CEILING:
            verdict = 'fail'
            if 'executor' not in failing:
                failing = sorted(failing + ['executor'])

    return ReplayGateReport(
        schema_version=SCHEMA_VERSION,
        generated_at=_utc_now_iso(),
        snapshot_root=str(snapshot_root),
        input_scope=input_scope,
        request_count=replay_count,
        replay_count=replay_count,
        executor_failures=executor_failures,
        fields=outcomes,
        overall_rate=_overall_rate(outcomes),
        verdict=verdict,
        failing_fields=failing,
        git_commit=_git_commit(),
    )
