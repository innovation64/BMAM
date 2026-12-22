#!/usr/bin/env python3
"""Phase 4.6-d — pair original vs replay RetrievalRankingTrace
records and report per-pair RankingDiff + diagnosis aggregate.

Reads:
  - ``data/<orig_scope>/retrieval_traces/<DAY>/retrieval_traces.jsonl``
  - ``data/_replay_<rid8>/retrieval_traces/<DAY>/retrieval_traces.jsonl``

Pairs by ``original_request_id[:8] == replay_scope_id[len('_replay_'):]``.

Run it after a fresh capture+replay cycle (both env vars set):

    rm -rf data/_replay_*/
    rm -rf data/default/retrieval_traces/
    BMAM2_RETRIEVAL_TRACE=1 BMAM2_PIN_EMBEDDING_CACHE=1 \
        python tests/test_unstable_33.py --limit 12
    BMAM2_RETRIEVAL_TRACE=1 BMAM2_PIN_EMBEDDING_CACHE=1 \
        python scripts/bmam2/evaluate_replay_gate.py --all
    python scripts/bmam2/pair_ranking_diff.py --orig-scope default

Pure analysis tool — no fixes, no instrumentation.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from src.coordination.retrieval_ranking_diff import diff_traces  # noqa: E402
from src.coordination.retrieval_ranking_trace import (              # noqa: E402
    RetrievalRankingTrace,
    RetrievalRankingTraceLog,
)


REPLAY_PREFIX = '_replay_'


def _read_traces(root: Path) -> List[RetrievalRankingTrace]:
    log = RetrievalRankingTraceLog(root, scope='_unused')
    return log.read_all()


def _scope_dirs_with_traces(data_root: Path) -> List[Path]:
    """Every direct child of ``data/`` that has a
    ``retrieval_traces`` subdir."""
    return sorted(
        p for p in data_root.iterdir()
        if p.is_dir() and (p / 'retrieval_traces').is_dir()
    )


def _pair(
    data_root: Path, orig_scope: str,
) -> List[Tuple[RetrievalRankingTrace, RetrievalRankingTrace, str]]:
    """Return list of (original_trace, replay_trace, replay_scope_id).

    Pairing key: first 8 chars of original_trace.request_id ==
    suffix of replay scope dir name (`_replay_<rid8>`).
    """
    orig_root = data_root / orig_scope / 'retrieval_traces'
    if not orig_root.exists():
        return []
    orig_traces = _read_traces(orig_root)
    by_rid8: Dict[str, RetrievalRankingTrace] = {}
    for t in orig_traces:
        by_rid8.setdefault(t.request_id[:8], t)

    pairs: List[Tuple[RetrievalRankingTrace,
                       RetrievalRankingTrace, str]] = []
    for d in _scope_dirs_with_traces(data_root):
        name = d.name
        if not name.startswith(REPLAY_PREFIX):
            continue
        rid8 = name[len(REPLAY_PREFIX):]
        orig = by_rid8.get(rid8)
        if orig is None:
            continue
        replays = _read_traces(d / 'retrieval_traces')
        if not replays:
            continue
        pairs.append((orig, replays[0], name))
    pairs.sort(key=lambda p: p[2])
    return pairs


def _fmt(v: Optional[float], spec: str = '.4f') -> str:
    return 'None' if v is None else format(v, spec)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--data-root', default='data')
    p.add_argument('--orig-scope', default='default',
                   help='Scope where original traces live')
    args = p.parse_args()

    data_root = Path(args.data_root).resolve()
    if not data_root.exists():
        print(f'error: data-root {data_root} does not exist',
              file=sys.stderr)
        return 2

    pairs = _pair(data_root, args.orig_scope)
    if not pairs:
        print('no trace pairs found — did you run capture + gate '
              'with BMAM2_RETRIEVAL_TRACE=1?', file=sys.stderr)
        return 1

    # Header
    plan_count = len({p[0].plan_id for p in pairs})
    print(f'plan_count={plan_count}  pair_count={len(pairs)}')
    print()
    print(
        f"{'replay_scope':<24} | "
        f"{'overlap':>8} | "
        f"{'sd_max':>8} | "
        f"{'tb_div':>8} | "
        f"{'top_k':>6} | "
        f"diagnosis"
    )
    print('-' * 90)

    diagnoses = Counter()
    for orig, replay, scope in pairs:
        d = diff_traces(orig, replay)
        diagnoses[d.diagnosis] += 1
        print(
            f"{scope:<24} | "
            f"{d.candidate_overlap_jaccard:>8.4f} | "
            f"{_fmt(d.score_delta_max):>8} | "
            f"{_fmt(d.tie_break_divergence_rate):>8} | "
            f"{d.selected_top_k_distance:>6.3f} | "
            f"{d.diagnosis}"
        )

    print()
    print('aggregate diagnosis counts:')
    for label, cnt in sorted(diagnoses.items(), key=lambda x: -x[1]):
        print(f'  {label:<32} {cnt:>3} / {len(pairs)}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
