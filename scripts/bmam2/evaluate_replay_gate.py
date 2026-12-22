#!/usr/bin/env python3
"""Phase 4.3-a — CLI wrapper for the ``unstable_33`` replay gate.

Reads on-disk plans + traces under ``--data-root``, picks the
plan_ids to replay (``--plan-ids`` explicit list OR ``--all`` to
take every plan in the chosen scope), runs
``ReplayDryRunExecutor`` once per plan, aggregates the per-field
outcomes, and writes a structured ``ReplayGateReport`` to
``metrics/replay/unstable33_replay_<UTC-timestamp>.json``.

This script does NOT itself run the ``unstable_33`` benchmark —
the existing ``tests/test_unstable_33.py`` does that, producing
the route_plans + traces this gate consumes. Phase 4.3-a is
"gate over disk", not "gate AND run".

Usage::

    # Gate every plan currently on disk under data/<scope>/route_plans
    python scripts/bmam2/evaluate_replay_gate.py --all

    # Gate a specific subset
    python scripts/bmam2/evaluate_replay_gate.py \\
        --plan-ids 4f82793da05f4c0892db430e94c6692e,abc123...

    # Dry-run (no metric file written; prints summary only)
    python scripts/bmam2/evaluate_replay_gate.py --all --dry-run

Defaults:
  - ``--data-root``     : ``data``
  - ``--scope``         : ``default``
  - ``--threshold``     : ``0.10``
  - ``--min-populated`` : ``5``

Exit code:
  - 0 on ``verdict == 'pass'``
  - 1 on ``verdict == 'fail'`` (including executor-failure ceiling)
  - 2 on CLI / I/O errors
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


# Quiet the same way the benchmark runner does so the summary is readable.
import warnings
warnings.filterwarnings('ignore')
logging.getLogger().setLevel(logging.CRITICAL)
for _name in ('src', 'openai', 'httpx', 'httpcore', 'urllib3', 'faiss',
              'sentence_transformers', 'transformers', 'huggingface_hub',
              'filelock'):
    logging.getLogger(_name).setLevel(logging.CRITICAL)
import os
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')


from src.coordination.replay_gate import evaluate_replay_gate  # noqa: E402
from src.coordination.route_plan import RoutePlanLog  # noqa: E402


def _list_plan_ids(data_root: Path, scope: str) -> List[str]:
    plan_root = data_root / scope / 'route_plans'
    if not plan_root.exists():
        return []
    log = RoutePlanLog(plan_root, scope=scope)
    return [p.plan_id for p in log.read_all()]


def _build_coordinator_factory():
    """Return an async factory: every call produces a fresh,
    initialized BrainInspiredCoordinator. The Phase 4.2-b2
    executor accepts both sync and async factories — for the
    real coordinator we need the async form, since
    ``initialize()`` is awaited and Python 3.13 forbids running
    ``new_event_loop().run_until_complete`` while the gate's
    own loop is active.
    """
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )

    async def factory() -> BrainInspiredCoordinator:
        coord = BrainInspiredCoordinator()
        # initialize() drives the lifecycle through
        # CONSTRUCTED → WIRED → RESOURCES_READY → ATTACHED →
        # RUNNING (auto-attaching to the default scope). The
        # executor calls attach_state(replay_scope), which is
        # legal only from STOPPED / ATTACHED / RESOURCES_READY,
        # so we drop back to STOPPED here. stop() releases the
        # default-scope resources cleanly.
        await coord.initialize()
        await coord.stop()
        return coord

    # The executor calls factory() and detects whether the result
    # is a coroutine; calling an ``async def`` returns one, so
    # this matches the async path inside the executor.
    return factory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--data-root', default='data')
    parser.add_argument('--scope', default='default')
    parser.add_argument('--plan-ids', default='',
                        help='Comma-separated plan_ids; alternative to --all')
    parser.add_argument('--all', action='store_true',
                        help='Use every plan_id under data/<scope>/route_plans')
    parser.add_argument('--threshold', type=float, default=0.10)
    parser.add_argument('--min-populated', type=int, default=5)
    parser.add_argument('--metrics-dir', default='metrics/replay')
    parser.add_argument('--dry-run', action='store_true',
                        help='Skip writing the metric JSON; print summary only')
    args = parser.parse_args()

    data_root = Path(args.data_root)
    if not data_root.exists():
        print(f'error: data-root {data_root} does not exist', file=sys.stderr)
        return 2

    if args.all and args.plan_ids:
        print('error: pass either --all or --plan-ids, not both',
              file=sys.stderr)
        return 2
    if not args.all and not args.plan_ids:
        print('error: pass --all or --plan-ids ID1,ID2,...',
              file=sys.stderr)
        return 2

    if args.all:
        plan_ids = _list_plan_ids(data_root, args.scope)
    else:
        plan_ids = [p.strip() for p in args.plan_ids.split(',') if p.strip()]

    if not plan_ids:
        print(f'error: no plan_ids found under {data_root / args.scope}',
              file=sys.stderr)
        return 2

    print(f'replay-gate: replaying {len(plan_ids)} plans '
          f'(scope={args.scope}, threshold={args.threshold}, '
          f'min_populated={args.min_populated})')

    factory = _build_coordinator_factory()

    loop = asyncio.new_event_loop()
    try:
        report = loop.run_until_complete(evaluate_replay_gate(
            snapshot_root=data_root,
            plan_ids=plan_ids,
            coordinator_factory=factory,
            min_populated=args.min_populated,
            threshold=args.threshold,
            input_scope=args.scope,
        ))
    finally:
        loop.close()

    print(f'verdict: {report.verdict}')
    print(f'overall_rate: {report.overall_rate:.4f}')
    print(f'executor_failures: {report.executor_failures}/{report.replay_count}')
    print('per-field:')
    for fname, fo in report.fields.items():
        gated = 'gated' if fo.populated_pairs >= args.min_populated else 'not-gated'
        print(f'  {fname:42s} pop={fo.populated_pairs:3d} '
              f'mis={fo.mismatches:3d} skip={fo.skipped:3d} '
              f'rate={fo.divergence_rate:.4f} [{gated}]')
    if report.failing_fields:
        print(f'failing fields: {report.failing_fields}')

    if not args.dry_run:
        metrics_dir = Path(args.metrics_dir)
        metrics_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        out_path = metrics_dir / f'unstable33_replay_{ts}.json'
        out_path.write_text(report.to_json(), encoding='utf-8')
        print(f'metric file: {out_path}')

    return 0 if report.verdict == 'pass' else 1


if __name__ == '__main__':
    sys.exit(main())
