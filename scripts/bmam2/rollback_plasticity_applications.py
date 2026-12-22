#!/usr/bin/env python3
"""Phase 3.3c gate §3.2 — manual rollback for ``PlasticityApplication`` audit log.

This is the **break-glass** rollback tool for the routing-weight
audit chain shipped in Phase 3.3b. It reverses a contiguous tail
of applications on a chosen target by restoring the *oldest
selected* application's ``before_weight`` to the live weights
file. No coordinator import, no full Phase 5 replay machinery —
just file I/O over ``applications.jsonl`` and the
``routing_weights.json`` snapshot.

Usage::

    python scripts/bmam2/rollback_plasticity_applications.py \\
        --scope default \\
        --target ROUTE:factual \\
        --steps 1                       # dry-run by default

To actually write::

    python scripts/bmam2/rollback_plasticity_applications.py \\
        --scope default \\
        --target ROUTE:factual \\
        --steps 1 \\
        --apply

Defaults:
  - ``--steps``         : 1
  - ``--data-root``     : ``data``
  - ``--weights-path``  : ``<data-root>/<scope>/state/routing_weights.json``

Behaviour:
  1. Read every application JSONL line under
     ``<data-root>/<scope>/applications/<YYYY-MM-DD>/applications.jsonl``,
     ordered by ``ts`` ascending.
  2. Filter by ``target.kind`` and ``target.id``.
  3. Take the last ``--steps`` records.
  4. Restoration target = oldest selected record's
     ``before_weight``. (Reverses the entire selected tail in
     one assignment, not per-step subtraction — simpler and
     exactly equivalent given the replay-parity invariant.)
  5. Print the plan: count, signal_id range, current live
     weight, restored weight, delta.
  6. ``--apply`` writes the new value to the
     ``type_weights`` map in the weights file (atomic
     write via tmp + rename). Otherwise dry-run.

Out of scope (Phase 5 will address):
  - ``strategy_weights`` mirror update (when ``target.id`` is
    also a known strategy name).
  - Rollback marker append-back to ``applications.jsonl`` so
    subsequent replay knows the rollback happened.
  - Cross-scope rollback. Run once per scope.
  - ``target.kind`` other than ``ROUTE``. Only ``type_weights``
    rollback is supported in v1.

Exit codes:
  0 — plan produced (dry-run or apply success).
  1 — no applications matched (nothing to roll back).
  2 — argparse / argument validation error (argparse default).
  3 — weights-file write failed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# --------------------------------------------------------------------- #
# Argument parsing                                                      #
# --------------------------------------------------------------------- #

def _parse_target(s: str) -> Tuple[str, str]:
    """Parse ``KIND:id`` (e.g. ``ROUTE:factual``) into
    ``('route', 'factual')`` — kind is lowered for case-insensitive
    matching against the on-disk JSON, id is verbatim.
    """
    if not s or ':' not in s:
        raise argparse.ArgumentTypeError(
            f"--target must be 'KIND:id' (e.g. 'ROUTE:factual'), got {s!r}"
        )
    kind, _, id_ = s.partition(':')
    kind = kind.strip().lower()
    id_ = id_.strip()
    if not kind or not id_:
        raise argparse.ArgumentTypeError(
            f"--target must be 'KIND:id' (e.g. 'ROUTE:factual'), got {s!r}"
        )
    return kind, id_


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='rollback_plasticity_applications',
        description=(
            'Phase 3.3c gate §3.2 — manual rollback of routing-weight '
            'PlasticityApplication audit records. Default is dry-run; '
            '--apply is required to actually mutate the weights file.'
        ),
    )
    p.add_argument(
        '--scope', required=True,
        help='Scope name (e.g. "default"). Required.',
    )
    p.add_argument(
        '--target', required=True, type=_parse_target,
        help=(
            'Target to roll back, formatted KIND:id '
            '(e.g. ROUTE:factual). Required. Only ROUTE is supported.'
        ),
    )
    p.add_argument(
        '--steps', type=int, default=1,
        help='Number of trailing applications to roll back (default: 1).',
    )
    p.add_argument(
        '--data-root', default='data',
        help='Root data directory. Default: "data".',
    )
    p.add_argument(
        '--weights-path', default=None,
        help=(
            'Path to the weights JSON file. Default: '
            '<data-root>/<scope>/state/routing_weights.json.'
        ),
    )
    p.add_argument(
        '--apply', action='store_true', default=False,
        help='Actually write the rollback to the weights file. '
             'Default behaviour is dry-run.',
    )
    p.add_argument(
        '--dry-run', action='store_true', default=False,
        help='Explicit dry-run. No-op (dry-run is the default); '
             'rejected together with --apply.',
    )
    return p


# --------------------------------------------------------------------- #
# Application log reader                                                #
# --------------------------------------------------------------------- #

def _load_applications(applications_root: Path) -> List[dict]:
    """Read every ``applications.jsonl`` under
    ``applications_root/<YYYY-MM-DD>/`` and return the records
    sorted by ``ts`` ascending. Malformed lines are skipped.
    """
    if not applications_root.exists():
        return []
    records: List[dict] = []
    for day_dir in sorted(p for p in applications_root.iterdir() if p.is_dir()):
        f = day_dir / 'applications.jsonl'
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding='utf-8')
        except Exception:  # noqa: BLE001
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # Skip malformed lines — same forgiving shape the
                # log readers use elsewhere in BMAM-2.
                continue
    records.sort(key=lambda r: r.get('ts', 0))
    return records


def _filter_by_target(
    records: List[dict], kind: str, id_: str,
) -> List[dict]:
    """Filter records by ``target.kind`` (case-insensitive) and
    ``target.id`` (exact)."""
    out: List[dict] = []
    for r in records:
        target = r.get('target', {}) or {}
        rec_kind = str(target.get('kind', '')).strip().lower()
        rec_id = target.get('id')
        if rec_kind == kind and rec_id == id_:
            out.append(r)
    return out


# --------------------------------------------------------------------- #
# Weights file IO                                                       #
# --------------------------------------------------------------------- #

_KIND_TO_DICT: Dict[str, str] = {
    # Phase 3.3 routing migration: ROUTE target ids land in
    # type_weights. The mirror into strategy_weights for shared
    # names ('temporal' is both) is an acknowledged gap — Phase 5
    # rollback executor will own it.
    'route': 'type_weights',
}


def _load_weights(path: Path) -> dict:
    """Load the weights JSON (or return a minimal skeleton if the
    file does not exist)."""
    if not path.exists():
        return {'weights': {}, 'performance': {}, 'type_weights': {}}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"failed to read weights file {path}: {e}") from e


def _write_weights_atomic(path: Path, data: dict) -> None:
    """Atomic write: stage in ``<path>.tmp`` then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    os.replace(tmp, path)


# --------------------------------------------------------------------- #
# Plan + execution                                                      #
# --------------------------------------------------------------------- #

def _format_plan(
    *,
    scope: str,
    kind: str,
    target_id: str,
    selected: List[dict],
    current_weight: Optional[float],
    restored_weight: float,
    apply: bool,
) -> str:
    """Render a human-readable rollback plan."""
    lines: List[str] = []
    lines.append('=' * 72)
    lines.append(f'Plasticity rollback plan ({"APPLY" if apply else "DRY-RUN"})')
    lines.append('=' * 72)
    lines.append(f'  scope         : {scope}')
    lines.append(f'  target        : {kind.upper()}:{target_id}')
    lines.append(f'  selected count: {len(selected)}')
    if selected:
        oldest = selected[0]
        newest = selected[-1]
        lines.append(
            f'  ts range      : '
            f'{oldest.get("ts", 0):.3f} → {newest.get("ts", 0):.3f}'
        )
        lines.append(
            f'  signal_id range: '
            f'{oldest.get("signal_id", "?")[:8]}…  →  '
            f'{newest.get("signal_id", "?")[:8]}…'
        )
    if current_weight is None:
        lines.append('  current weight: <missing in weights file>')
    else:
        lines.append(f'  current weight: {current_weight:.6f}')
    lines.append(f'  restored to   : {restored_weight:.6f}')
    if current_weight is not None:
        lines.append(
            f'  delta         : {restored_weight - current_weight:+.6f}'
        )
    lines.append('=' * 72)
    return '\n'.join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.apply and args.dry_run:
        parser.error('--apply and --dry-run are mutually exclusive')
    apply_changes = bool(args.apply)
    if args.steps <= 0:
        parser.error(f'--steps must be a positive integer, got {args.steps}')

    kind, target_id = args.target

    # Validate kind early — only ROUTE is supported in v1.
    weights_dict_key = _KIND_TO_DICT.get(kind)
    if weights_dict_key is None:
        parser.error(
            f'--target kind {kind!r} unsupported. Only ROUTE is implemented.'
        )

    data_root = Path(args.data_root)
    applications_root = data_root / args.scope / 'applications'
    weights_path = (
        Path(args.weights_path) if args.weights_path
        else data_root / args.scope / 'state' / 'routing_weights.json'
    )

    # 1-3. Load + filter + select last N.
    all_records = _load_applications(applications_root)
    matching = _filter_by_target(all_records, kind, target_id)
    if not matching:
        print(
            f'No applications match scope={args.scope!r} '
            f'target={kind.upper()}:{target_id} under {applications_root}. '
            f'Nothing to roll back.',
            file=sys.stderr,
        )
        return 1
    selected = matching[-args.steps:]

    # 4. Restoration target = OLDEST selected record's before_weight.
    restored_weight = float(selected[0]['before_weight'])

    # Read current weight for the printed diff (best-effort).
    weights_data = _load_weights(weights_path)
    weight_dict = weights_data.get(weights_dict_key) or {}
    current_weight: Optional[float] = (
        float(weight_dict[target_id]) if target_id in weight_dict else None
    )

    # 5. Print the plan.
    print(_format_plan(
        scope=args.scope, kind=kind, target_id=target_id,
        selected=selected,
        current_weight=current_weight,
        restored_weight=restored_weight,
        apply=apply_changes,
    ))

    # 6. Apply if requested.
    if apply_changes:
        weights_data.setdefault(weights_dict_key, {})
        weights_data[weights_dict_key][target_id] = restored_weight
        try:
            _write_weights_atomic(weights_path, weights_data)
        except Exception as e:  # noqa: BLE001
            print(
                f'failed to write weights file {weights_path}: {e}',
                file=sys.stderr,
            )
            return 3
        print(f'Wrote {weights_path}: {target_id} = {restored_weight:.6f}')
    else:
        print('(dry-run — no files written. Re-run with --apply.)')

    return 0


if __name__ == '__main__':
    sys.exit(main())
