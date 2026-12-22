#!/usr/bin/env python3
"""Operator CLI for the hard-delete cascade.

Wraps ``src/coordination/hard_delete.py`` (planner + apply
slices). Dry-run by default; ``--apply`` performs the cascade
and emits a ``DELETE_TOMBSTONE`` event to
``data/<scope>/events/events.jsonl``.

Usage examples::

    # Dry-run plan for a memory_id (safe; no writes):
    python scripts/bmam2/hard_delete.py \\
        --scope alice --memory-id mem_abcd1234

    # Apply the cascade (requires --reason for audit):
    python scripts/bmam2/hard_delete.py \\
        --scope alice --memory-id mem_abcd1234 \\
        --reason 'GDPR request 2026-05-08 ticket #42' \\
        --apply

    # Tombstone a single event by event_id:
    python scripts/bmam2/hard_delete.py \\
        --scope alice --event-id evt_deadbeef --apply \\
        --reason 'mistake on user side'

Privacy / backup contract reminders printed to stderr on
``--apply``:

  - The events.jsonl log is append-only; the tombstone is the
    audit record, not a rewrite of the original event.
  - Backup tarballs taken before now still contain the target.
    If you ever restore an older backup, re-run hard_delete
    for every id in the deletion log.
  - FAISS removal is deferred to a follow-up slice; the
    embedding row is still in the index file (does not affect
    interaction recall, which already filters tombstoned events
    via query_event_log).

Exit codes:

  0 — dry-run found target(s) / actions planned;
      apply succeeded with at least one delete or a tombstoned event;
  1 — no matching target / no actions to take (clean no-op);
  2 — invalid args, scope dir missing, or apply ended_with_failure.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


# Quiet noisy library warnings + info logs so the JSON output
# stays the only thing on stdout (mirrors scope_ops.py).
warnings.filterwarnings('ignore')
logging.getLogger().setLevel(logging.CRITICAL)
for _name in ('src', 'openai', 'httpx', 'httpcore', 'urllib3', 'faiss',
              'sentence_transformers', 'transformers', 'huggingface_hub',
              'filelock'):
    logging.getLogger(_name).setLevel(logging.CRITICAL)
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')


from src.coordination.hard_delete import (   # noqa: E402
    ACTION_LEAVE_INTACT,
    ACTION_TOMBSTONE,
    HardDeletePlan,
    HardDeleteResult,
    HardDeleteSurfaceAction,
    HardDeleteSurfaceResult,
    HardDeleteTarget,
    SURFACE_APPEND_ONLY,
    SURFACE_REWRITEABLE,
    WOULD_MATCH_RUNTIME_DEFERRED,
    apply_hard_delete,
    plan_hard_delete,
)
from src.coordination.memory_events import MemoryEventLog   # noqa: E402


# --------------------------------------------------------------------- #
# Serialisation                                                         #
# --------------------------------------------------------------------- #

def _action_to_dict(a: HardDeleteSurfaceAction) -> Dict[str, Any]:
    return {
        'surface':        a.surface,
        'classification': a.classification,
        'action':         a.action,
        'would_match':    a.would_match,
        'detail':         a.detail,
    }


def _result_to_dict(r: HardDeleteSurfaceResult) -> Dict[str, Any]:
    return {
        'surface':        r.surface,
        'classification': r.classification,
        'action':         r.action,
        'deleted':        r.deleted,
        'ok':             r.ok,
        'error':          r.error,
        'detail':         r.detail,
    }


def _serialize_plan(
    plan: HardDeletePlan, *, scope: str, data_root: str,
) -> Dict[str, Any]:
    return {
        'mode':     'dry-run',
        'scope':    scope,
        'data_root': data_root,
        'target':   {'kind': plan.target.kind, 'id': plan.target.id},
        'linked':   dict(plan.linked),
        'actions':  [_action_to_dict(a) for a in plan.actions],
        'skipped':  [dict(s) for s in plan.skipped],
        'warnings': list(plan.warnings),
    }


def _serialize_result(
    res: HardDeleteResult, *, scope: str, data_root: str,
    operator_reason: str,
) -> Dict[str, Any]:
    # Exclude the tombstone result row from deleted_total — the
    # tombstone always reports deleted=1 (one new audit event
    # written) but that's a meta-action, not user-data deletion.
    deleted_total = sum(
        r.deleted for r in res.results
        if r.deleted > 0 and r.action != ACTION_TOMBSTONE
    )
    return {
        'mode':                'apply',
        'scope':               scope,
        'data_root':           data_root,
        'target':              {
            'kind': res.target.kind, 'id': res.target.id,
        },
        'operator_reason':     operator_reason,
        'results':             [_result_to_dict(r) for r in res.results],
        'tombstone_event_id':  res.tombstone_event_id,
        'ended_with_failure':  res.ended_with_failure,
        'skipped':             [dict(s) for s in res.skipped],
        'deleted_total':       deleted_total,
    }


# --------------------------------------------------------------------- #
# Exit-code logic                                                       #
# --------------------------------------------------------------------- #

def _dryrun_found_anything(plan: HardDeletePlan) -> bool:
    """True iff the plan has at least one rewriteable surface
    that would match (count > 0 or RUNTIME_DEFERRED) OR an
    append-only surface that observed the target (e.g. events.jsonl
    matched an event_id)."""
    for a in plan.actions:
        if a.classification == SURFACE_REWRITEABLE:
            if a.would_match > 0 or \
                    a.would_match == WOULD_MATCH_RUNTIME_DEFERRED:
                return True
        elif (a.classification == SURFACE_APPEND_ONLY
              and a.action == ACTION_LEAVE_INTACT
              and a.would_match > 0):
            return True
    return False


def _apply_found_anything(res: HardDeleteResult) -> bool:
    """True iff apply touched at least one rewriteable surface OR
    the planner-time event-log scan observed a matching event_id.
    The tombstone row is excluded — it ALWAYS emits with
    deleted=1, so counting it would always return True regardless
    of whether the target existed.
    """
    if any(
        r.deleted > 0 and r.action != ACTION_TOMBSTONE
        for r in res.results
    ):
        return True
    for a in res.plan.actions:
        if (a.classification == SURFACE_APPEND_ONLY
                and a.action == ACTION_LEAVE_INTACT
                and a.would_match > 0):
            return True
    return False


# --------------------------------------------------------------------- #
# Main                                                                  #
# --------------------------------------------------------------------- #

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='hard_delete',
        description=__doc__.split('\n\n', 1)[0],
    )
    p.add_argument(
        '--scope', required=True,
        help='Scope id (e.g. "alice"). Required.',
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument(
        '--memory-id',
        help='Target memory_id (brain_memory.db / hippocampus / FAISS '
             'cascade).',
    )
    target.add_argument(
        '--event-id',
        help='Target event_id (events.jsonl tombstone-only).',
    )
    p.add_argument(
        '--data-root', default='data',
        help='Data root. Default: data',
    )
    p.add_argument(
        '--reason', default='',
        help='Operator-supplied reason for the deletion. Required '
             'when --apply is set; written into the DELETE_TOMBSTONE '
             'event payload for audit.',
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        '--apply', dest='apply_mode', action='store_true',
        help='Perform the cascade. Without this flag the CLI does '
             'a dry-run.',
    )
    mode.add_argument(
        '--dry-run', dest='dry_run', action='store_true', default=True,
        help='Explicit dry-run (default).',
    )
    return p


def _err_json(msg: str) -> None:
    print(json.dumps({'error': msg}), file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        # argparse exits 2 by default on bad args; honour that.
        return int(e.code) if e.code is not None else 2

    # --apply requires --reason (audit invariant).
    if args.apply_mode and not args.reason.strip():
        _err_json(
            '--reason is required when --apply is set; the '
            'DELETE_TOMBSTONE payload records the reason for audit.'
        )
        return 2

    # Build the target. HardDeleteTarget validates kind/id; surface
    # the ValueError as an exit-2.
    try:
        if args.memory_id:
            target = HardDeleteTarget(kind='memory_id', id=args.memory_id)
        else:
            target = HardDeleteTarget(kind='event_id', id=args.event_id)
    except (ValueError, TypeError) as e:
        _err_json(f'invalid target: {e}')
        return 2

    data_root = Path(args.data_root)
    scope_root = data_root / args.scope
    if not scope_root.is_dir():
        _err_json(
            f'scope dir not found: {scope_root}; check --scope '
            f'and --data-root'
        )
        return 2

    plan = plan_hard_delete(scope_root, target)

    if not args.apply_mode:
        out = _serialize_plan(
            plan, scope=args.scope, data_root=str(data_root),
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if _dryrun_found_anything(plan) else 1

    # --apply path: open events.jsonl, append tombstone, close.
    events_dir = scope_root / 'events'
    events_dir.mkdir(parents=True, exist_ok=True)
    log = MemoryEventLog(events_dir / 'events.jsonl')
    try:
        result = apply_hard_delete(
            scope_root, plan,
            event_log=log,
            operator_reason=args.reason,
        )
    finally:
        log.close()

    out = _serialize_result(
        result, scope=args.scope, data_root=str(data_root),
        operator_reason=args.reason,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))

    # Stderr reminders for the operator (do not affect JSON parsing
    # of stdout).
    print(
        '# reminder: events.jsonl is append-only — the original '
        'event(s) still exist on disk; the tombstone is the audit '
        'record.\n'
        '# reminder: backups taken before now still contain the '
        'target. Re-run hard_delete after restoring an older '
        'backup.',
        file=sys.stderr,
    )

    if result.ended_with_failure:
        return 2
    return 0 if _apply_found_anything(result) else 1


if __name__ == '__main__':
    sys.exit(main())
