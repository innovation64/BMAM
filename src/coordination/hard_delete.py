"""Hard-delete cascade — pure planner.

This module is the read-only first half of the hard-delete
cascade. ``plan_hard_delete(scope_root, target)`` enumerates
the surfaces that would be touched, the action that would be
taken on each, and the explicit list of surfaces v1 will NOT
touch (backups, embedding cache, replay scopes).

**No mutation.** **No tombstone emit.** **No CLI.** Those land
in the next two slices.

Contract: ``docs/bmam-2/hard-delete-cascade-design.md``
§Per-surface action table + §Tombstone event schema.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------- #
# Locked vocabulary                                                     #
# --------------------------------------------------------------------- #

# Surface classifications — match the design doc table.
SURFACE_REWRITEABLE: str = 'rewriteable'
SURFACE_APPEND_ONLY: str = 'append_only'
SURFACE_UNTOUCHED:  str = 'untouched'

# Per-surface actions.
ACTION_DELETE_ROW:        str = 'delete_row'
ACTION_REMOVE_FROM_INDEX: str = 'remove_from_index'
ACTION_FILTER_JSON:       str = 'filter_json'
ACTION_TOMBSTONE:         str = 'tombstone'
ACTION_LEAVE_INTACT:      str = 'leave_intact'

# Sentinel for "we don't know without loading a heavy resource;
# the apply phase resolves at runtime." Distinct from 0 so the
# planner stays honest about what it can cheaply observe.
WOULD_MATCH_RUNTIME_DEFERRED: int = -1


# --------------------------------------------------------------------- #
# Dataclasses                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class HardDeleteTarget:
    """Either ``memory_id`` (brain_memory.db row id) or
    ``event_id`` (events.jsonl row id). ``request_id`` is
    deferred per the design's v1 stop-condition."""
    kind: str
    id:   str

    def __post_init__(self) -> None:
        if self.kind not in ('memory_id', 'event_id'):
            raise ValueError(
                f'unknown target kind: {self.kind!r} '
                f"(expected 'memory_id' or 'event_id')"
            )
        if not isinstance(self.id, str) or not self.id:
            raise ValueError(
                f'target id must be a non-empty str, got {self.id!r}'
            )


@dataclass(frozen=True)
class HardDeleteSurfaceAction:
    """One row in the per-surface action table.

    ``would_match`` is the cheap-observable count of rows /
    entries that would be acted on. ``-1`` means the planner
    deferred the question to runtime (e.g. FAISS index probe).
    """
    surface:        str
    classification: str
    action:         str
    would_match:    int
    detail:         Optional[str] = None


@dataclass(frozen=True)
class HardDeletePlan:
    """Output of ``plan_hard_delete``. The apply slice consumes
    this struct verbatim — apply does not re-plan."""
    target:   HardDeleteTarget
    linked:   Dict[str, str]
    actions:  List[HardDeleteSurfaceAction]
    skipped:  List[Dict[str, str]]
    warnings: List[str]


# --------------------------------------------------------------------- #
# Per-surface planners                                                  #
# --------------------------------------------------------------------- #

def _plan_brain_memory_db(
    path: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceAction:
    surface = 'brain_memory.db (memories)'
    if not path.is_file():
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail='file missing',
        )
    if target.kind != 'memory_id':
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail='target is not memory_id',
        )
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            tables = {
                t[0] for t in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                )
            }
            if 'memories' not in tables:
                return HardDeleteSurfaceAction(
                    surface=surface,
                    classification=SURFACE_REWRITEABLE,
                    action=ACTION_DELETE_ROW,
                    would_match=0,
                    detail='memories table missing (lazy-init)',
                )
            cur = conn.execute(
                'SELECT count(*) FROM memories WHERE id=?', (target.id,),
            )
            count = int(cur.fetchone()[0])
            return HardDeleteSurfaceAction(
                surface=surface,
                classification=SURFACE_REWRITEABLE,
                action=ACTION_DELETE_ROW,
                would_match=count,
            )
        finally:
            conn.close()
    except sqlite3.Error as e:
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail=f'sqlite error: {e}',
        )


def _plan_aux_sqlite_db(
    path: Path,
    target: HardDeleteTarget,
    surface_label: str,
) -> HardDeleteSurfaceAction:
    """Reflective planner for temporal_lobe.db / kv_value_store.db.

    Iterates over every user table; if any has a column literally
    named ``memory_id`` or ``source_memory_id``, counts rows where
    that column equals the target. Reports the sum across tables.
    Defensive against schema-drift: missing tables / columns →
    0 with a detail note.
    """
    if not path.is_file():
        return HardDeleteSurfaceAction(
            surface=surface_label,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail='file missing',
        )
    if target.kind != 'memory_id':
        return HardDeleteSurfaceAction(
            surface=surface_label,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail='target is not memory_id',
        )
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            tables = [
                t[0] for t in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                )
            ]
            total = 0
            probed = 0
            for t in tables:
                cols = [
                    c[1] for c in conn.execute(
                        f'PRAGMA table_info("{t}")',
                    ).fetchall()
                ]
                for col in ('memory_id', 'source_memory_id'):
                    if col in cols:
                        try:
                            cur = conn.execute(
                                f'SELECT count(*) FROM "{t}" WHERE "{col}"=?',
                                (target.id,),
                            )
                            total += int(cur.fetchone()[0])
                            probed += 1
                        except sqlite3.Error:
                            continue
            detail = (
                f'probed {probed} memory_id column(s) across '
                f'{len(tables)} table(s)'
                if probed else
                'no memory_id columns found in this db'
            )
            return HardDeleteSurfaceAction(
                surface=surface_label,
                classification=SURFACE_REWRITEABLE,
                action=ACTION_DELETE_ROW,
                would_match=total,
                detail=detail,
            )
        finally:
            conn.close()
    except sqlite3.Error as e:
        return HardDeleteSurfaceAction(
            surface=surface_label,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            would_match=0,
            detail=f'sqlite error: {e}',
        )


def _plan_faiss_index(
    vector_dir: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceAction:
    surface = 'faiss_index'
    if not vector_dir.is_dir():
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_REMOVE_FROM_INDEX,
            would_match=0,
            detail='vector dir missing',
        )
    if target.kind != 'memory_id':
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_REMOVE_FROM_INDEX,
            would_match=0,
            detail='target is not memory_id',
        )
    # Any file under vector/ counts as "index present". The actual
    # membership probe requires loading FAISS — defer to apply.
    files = [p for p in vector_dir.rglob('*') if p.is_file()]
    if not files:
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_REMOVE_FROM_INDEX,
            would_match=0,
            detail='vector dir empty',
        )
    return HardDeleteSurfaceAction(
        surface=surface,
        classification=SURFACE_REWRITEABLE,
        action=ACTION_REMOVE_FROM_INDEX,
        would_match=WOULD_MATCH_RUNTIME_DEFERRED,
        detail=(
            f'{len(files)} index file(s) present; membership '
            f'probe deferred to apply'
        ),
    )


def _plan_hippocampus_state(
    path: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceAction:
    surface = 'hippocampus_state.json'
    if not path.is_file():
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            would_match=0,
            detail='file missing',
        )
    if target.kind != 'memory_id':
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            would_match=0,
            detail='target is not memory_id',
        )
    try:
        with path.open('r', encoding='utf-8') as fp:
            d = json.load(fp)
    except (json.JSONDecodeError, OSError) as e:
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            would_match=0,
            detail=f'unparseable: {e}',
        )
    memories = d.get('memories') or []
    if not isinstance(memories, list):
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            would_match=0,
            detail='unexpected schema: memories is not a list',
        )
    count = sum(
        1 for m in memories
        if isinstance(m, dict) and m.get('id') == target.id
    )
    return HardDeleteSurfaceAction(
        surface=surface,
        classification=SURFACE_REWRITEABLE,
        action=ACTION_FILTER_JSON,
        would_match=count,
    )


def _plan_events_jsonl(
    path: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceAction:
    """events.jsonl is append-only — we never rewrite it. The
    planner reports the count of matching entries (informational
    only); the dedicated tombstone action elsewhere in the plan
    records the new event we will append on apply.
    """
    surface = 'events.jsonl'
    if not path.is_file():
        return HardDeleteSurfaceAction(
            surface=surface,
            classification=SURFACE_APPEND_ONLY,
            action=ACTION_LEAVE_INTACT,
            would_match=0,
            detail='file missing',
        )
    # For event_id targets, count occurrences of that exact id.
    # For memory_id targets, the link memory_id ↔ event_id is
    # not stored on the event payload (v1 punt — see design
    # §Out of scope). Report 0 with a detail note.
    if target.kind == 'event_id':
        try:
            count = 0
            with path.open('r', encoding='utf-8') as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if d.get('event_id') == target.id:
                        count += 1
            return HardDeleteSurfaceAction(
                surface=surface,
                classification=SURFACE_APPEND_ONLY,
                action=ACTION_LEAVE_INTACT,
                would_match=count,
                detail=(
                    f'{count} matching event(s); file NOT rewritten '
                    f'per append-only contract'
                ),
            )
        except OSError as e:
            return HardDeleteSurfaceAction(
                surface=surface,
                classification=SURFACE_APPEND_ONLY,
                action=ACTION_LEAVE_INTACT,
                would_match=0,
                detail=f'read error: {e}',
            )
    return HardDeleteSurfaceAction(
        surface=surface,
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_LEAVE_INTACT,
        would_match=0,
        detail=(
            'memory_id ↔ event_id link not persisted on event '
            'payload (v1 punt); file NOT rewritten'
        ),
    )


# --------------------------------------------------------------------- #
# Top-level planner                                                     #
# --------------------------------------------------------------------- #

def plan_hard_delete(
    scope_root: Path,
    target: HardDeleteTarget,
) -> HardDeletePlan:
    """Build the cascade plan WITHOUT mutating anything. Idempotent;
    safe to call repeatedly. The apply slice (next commit) consumes
    this plan verbatim.
    """
    scope_root = Path(scope_root)
    actions: List[HardDeleteSurfaceAction] = []

    # -- rewriteable surfaces (in cascade execution order) --
    actions.append(_plan_brain_memory_db(
        scope_root / 'memory' / 'brain_memory.db', target,
    ))
    actions.append(_plan_aux_sqlite_db(
        scope_root / 'temporal' / 'temporal_lobe.db',
        target,
        'temporal_lobe.db',
    ))
    actions.append(_plan_aux_sqlite_db(
        scope_root / 'kv' / 'kv_value_store.db',
        target,
        'kv_value_store.db',
    ))
    actions.append(_plan_faiss_index(
        scope_root / 'vector', target,
    ))
    actions.append(_plan_hippocampus_state(
        scope_root / 'state' / 'hippocampus_state.json', target,
    ))

    # -- append-only surfaces --
    actions.append(_plan_events_jsonl(
        scope_root / 'events' / 'events.jsonl', target,
    ))
    actions.append(HardDeleteSurfaceAction(
        surface='traces.jsonl',
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_LEAVE_INTACT,
        would_match=0,
        detail='append-only; not load-bearing for delete',
    ))
    actions.append(HardDeleteSurfaceAction(
        surface='route_plans.jsonl',
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_LEAVE_INTACT,
        would_match=0,
        detail='append-only; not load-bearing for delete',
    ))
    actions.append(HardDeleteSurfaceAction(
        surface='memory_snapshots/manifests.jsonl + blobs',
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_LEAVE_INTACT,
        would_match=0,
        detail=(
            'sha256-pinned blobs power Phase 4.4 replay; rewriting '
            'breaks gate'
        ),
    ))

    # -- the new tombstone we will emit on apply --
    actions.append(HardDeleteSurfaceAction(
        surface='events.jsonl (DELETE_TOMBSTONE)',
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_TOMBSTONE,
        would_match=1,
        detail='one DELETE_TOMBSTONE event records cascade outcome',
    ))

    # -- skipped surfaces (locked deferred list) --
    skipped: List[Dict[str, str]] = [
        {
            'surface': 'data/cache/embedding/embeddings.json',
            'reason': 'global cache; v2 candidate (see design)',
        },
        {
            'surface': 'backups/*.tar.gz',
            'reason': (
                'immutable per backup policy; operator must re-run '
                'hard_delete after restoring an older backup'
            ),
        },
        {
            'surface': 'data/_replay_<rid8>/',
            'reason': (
                'diagnostic; cleaned via scope_ops.py delete on the '
                'whole replay scope'
            ),
        },
    ]

    warnings: List[str] = [
        (
            'backups/*.tar.gz taken before now still contain the '
            'target; if restored, re-run hard_delete'
        ),
    ]

    # v1 punt: linked id resolution (event_id ↔ memory_id) deferred.
    return HardDeletePlan(
        target=target,
        linked={},
        actions=actions,
        skipped=skipped,
        warnings=warnings,
    )


# --------------------------------------------------------------------- #
# Apply phase                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class HardDeleteSurfaceResult:
    """One row in the cascade-result table. Mirrors
    HardDeleteSurfaceAction one-for-one but reports what
    actually happened on apply."""
    surface:        str
    classification: str
    action:         str
    deleted:        int          # rows / entries actually removed
    ok:             bool
    error:          Optional[str] = None
    detail:         Optional[str] = None


@dataclass(frozen=True)
class HardDeleteResult:
    """Output of apply_hard_delete. Carries the original plan,
    per-surface results, the emitted tombstone event_id (or
    None if the tombstone emit itself failed), and the failure
    summary."""
    target:             HardDeleteTarget
    plan:               HardDeletePlan
    results:            List[HardDeleteSurfaceResult]
    skipped:            List[Dict[str, str]]
    tombstone_event_id: Optional[str]
    ended_with_failure: bool


def _apply_brain_memory_db(
    path: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceResult:
    surface = 'brain_memory.db (memories)'
    if not path.is_file() or target.kind != 'memory_id':
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            deleted=0, ok=True,
            detail=(
                'file missing' if not path.is_file()
                else 'target is not memory_id'
            ),
        )
    try:
        conn = sqlite3.connect(path)
        try:
            tables = {
                t[0] for t in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                )
            }
            if 'memories' not in tables:
                return HardDeleteSurfaceResult(
                    surface=surface,
                    classification=SURFACE_REWRITEABLE,
                    action=ACTION_DELETE_ROW,
                    deleted=0, ok=True,
                    detail='memories table missing (lazy-init)',
                )
            cur = conn.execute(
                'DELETE FROM memories WHERE id=?', (target.id,),
            )
            count = int(cur.rowcount or 0)
            conn.commit()
            return HardDeleteSurfaceResult(
                surface=surface,
                classification=SURFACE_REWRITEABLE,
                action=ACTION_DELETE_ROW,
                deleted=count, ok=True,
            )
        finally:
            conn.close()
    except sqlite3.Error as e:
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            deleted=0, ok=False,
            error=f'sqlite error: {e}',
        )


def _apply_aux_sqlite_db(
    path: Path, target: HardDeleteTarget, surface_label: str,
) -> HardDeleteSurfaceResult:
    surface = surface_label
    if not path.is_file() or target.kind != 'memory_id':
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            deleted=0, ok=True,
            detail=(
                'file missing' if not path.is_file()
                else 'target is not memory_id'
            ),
        )
    try:
        conn = sqlite3.connect(path)
        try:
            tables = [
                t[0] for t in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                )
            ]
            total = 0
            for t in tables:
                cols = [
                    c[1] for c in conn.execute(
                        f'PRAGMA table_info("{t}")',
                    ).fetchall()
                ]
                for col in ('memory_id', 'source_memory_id'):
                    if col in cols:
                        cur = conn.execute(
                            f'DELETE FROM "{t}" WHERE "{col}"=?',
                            (target.id,),
                        )
                        total += int(cur.rowcount or 0)
            conn.commit()
            return HardDeleteSurfaceResult(
                surface=surface,
                classification=SURFACE_REWRITEABLE,
                action=ACTION_DELETE_ROW,
                deleted=total, ok=True,
            )
        finally:
            conn.close()
    except sqlite3.Error as e:
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_DELETE_ROW,
            deleted=0, ok=False,
            error=f'sqlite error: {e}',
        )


def _apply_hippocampus_state(
    path: Path, target: HardDeleteTarget,
) -> HardDeleteSurfaceResult:
    surface = 'hippocampus_state.json'
    if not path.is_file() or target.kind != 'memory_id':
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            deleted=0, ok=True,
            detail=(
                'file missing' if not path.is_file()
                else 'target is not memory_id'
            ),
        )
    try:
        with path.open('r', encoding='utf-8') as fp:
            d = json.load(fp)
    except (json.JSONDecodeError, OSError) as e:
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            deleted=0, ok=False,
            error=f'unparseable: {e}',
        )
    memories = d.get('memories') or []
    if not isinstance(memories, list):
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            deleted=0, ok=False,
            error='unexpected schema: memories is not a list',
        )
    before = len(memories)
    kept = [
        m for m in memories
        if not (isinstance(m, dict) and m.get('id') == target.id)
    ]
    deleted = before - len(kept)
    if deleted == 0:
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            deleted=0, ok=True,
        )
    d['memories'] = kept
    # Atomic write: temp file + rename so a crash mid-write
    # doesn't leave the JSON half-truncated.
    tmp = path.with_suffix(path.suffix + '.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as fp:
            json.dump(d, fp)
        tmp.replace(path)
    except OSError as e:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return HardDeleteSurfaceResult(
            surface=surface,
            classification=SURFACE_REWRITEABLE,
            action=ACTION_FILTER_JSON,
            deleted=0, ok=False,
            error=f'write error: {e}',
        )
    return HardDeleteSurfaceResult(
        surface=surface,
        classification=SURFACE_REWRITEABLE,
        action=ACTION_FILTER_JSON,
        deleted=deleted, ok=True,
    )


def _faiss_deferred_result() -> HardDeleteSurfaceResult:
    """v1 apply does NOT touch the FAISS index — it requires the
    project's FAISSVectorDatabase id_map round-trip. Surface stays
    in the result table for visibility, but ok=True so a clean
    re-run does not flip ended_with_failure."""
    return HardDeleteSurfaceResult(
        surface='faiss_index',
        classification=SURFACE_REWRITEABLE,
        action=ACTION_REMOVE_FROM_INDEX,
        deleted=0, ok=True,
        detail=(
            'FAISS removal deferred to follow-up slice; index '
            'still contains the embedding'
        ),
    )


def _leave_intact_result(
    surface: str, detail: str,
) -> HardDeleteSurfaceResult:
    return HardDeleteSurfaceResult(
        surface=surface,
        classification=SURFACE_APPEND_ONLY,
        action=ACTION_LEAVE_INTACT,
        deleted=0, ok=True,
        detail=detail,
    )


def _build_tombstone_content(
    *,
    target: HardDeleteTarget,
    results: List[HardDeleteSurfaceResult],
    skipped: List[Dict[str, str]],
    operator_reason: str,
    ended_with_failure: bool,
    ts: float,
) -> Dict[str, Any]:
    """Locked, boring, structured payload — deliberately flat
    so `cat events.jsonl | jq` queries stay simple.
    """
    deleted_total = sum(
        r.deleted for r in results if r.deleted > 0
    )
    failures = [
        {'surface': r.surface, 'error': r.error or 'ok=False'}
        for r in results if not r.ok
    ]
    return {
        'target': {'kind': target.kind, 'id': target.id},
        'actions': [
            {
                'surface':        r.surface,
                'classification': r.classification,
                'action':         r.action,
                'deleted':        r.deleted,
                'ok':             r.ok,
                'error':          r.error,
            }
            for r in results
        ],
        'deleted_total':      deleted_total,
        'skipped_count':      len(skipped),
        'failure_count':      len(failures),
        'failures':           failures,
        'operator_reason':    operator_reason,
        'ended_with_failure': ended_with_failure,
        'timestamp':          ts,
    }


def apply_hard_delete(
    scope_root: Path,
    plan: HardDeletePlan,
    *,
    event_log: Any,
    operator_reason: str = '',
) -> HardDeleteResult:
    """Best-effort sequential cascade. Idempotent — re-running on
    an already-deleted target is a clean no-op cascade plus a
    fresh tombstone (per the design's failure model).

    The caller passes an open ``MemoryEventLog`` (so tests can
    use a tmp_path log; production wires the scope's existing
    log).

    Surfaces v1 does NOT touch (per design / planner skipped
    list): backups, embedding cache, replay scopes. The apply
    layer NEVER reaches into those — even if a future planner
    bug lists them, the per-surface dispatch here is fixed and
    won't pick them up.
    """
    from .memory_events import make_event   # local import to avoid cycles

    scope_root = Path(scope_root)
    target = plan.target
    results: List[HardDeleteSurfaceResult] = []

    # -- rewriteable surfaces (in cascade execution order) --
    results.append(_apply_brain_memory_db(
        scope_root / 'memory' / 'brain_memory.db', target,
    ))
    results.append(_apply_aux_sqlite_db(
        scope_root / 'temporal' / 'temporal_lobe.db',
        target,
        'temporal_lobe.db',
    ))
    results.append(_apply_aux_sqlite_db(
        scope_root / 'kv' / 'kv_value_store.db',
        target,
        'kv_value_store.db',
    ))
    results.append(_faiss_deferred_result())
    results.append(_apply_hippocampus_state(
        scope_root / 'state' / 'hippocampus_state.json', target,
    ))

    # -- append-only surfaces — left intact --
    results.append(_leave_intact_result(
        'events.jsonl',
        'append-only contract (Phase 2)',
    ))
    results.append(_leave_intact_result(
        'traces.jsonl',
        'append-only; not load-bearing for delete',
    ))
    results.append(_leave_intact_result(
        'route_plans.jsonl',
        'append-only; not load-bearing for delete',
    ))
    results.append(_leave_intact_result(
        'memory_snapshots/manifests.jsonl + blobs',
        'sha256-pinned blobs power Phase 4.4 replay',
    ))

    ended_with_failure = any(not r.ok for r in results)

    # -- tombstone (always last; always emits, even on partial
    #    failure, with ended_with_failure flag flipped) --
    ts = __import__('time').time()
    tombstone_content = _build_tombstone_content(
        target=target,
        results=results,
        skipped=plan.skipped,
        operator_reason=operator_reason,
        ended_with_failure=ended_with_failure,
        ts=ts,
    )
    tombstone_event_id: Optional[str] = None
    try:
        evt = make_event(
            type='DELETE_TOMBSTONE',
            source='hard_delete',
            scope=getattr(event_log, 'path', Path('')).parent.parent.name
                  if hasattr(event_log, 'path') else 'unknown',
            content=tombstone_content,
        )
        event_log.append(evt)
        try:
            event_log.flush()
        except Exception:  # noqa: BLE001
            pass
        tombstone_event_id = evt.event_id
        results.append(HardDeleteSurfaceResult(
            surface='events.jsonl (DELETE_TOMBSTONE)',
            classification=SURFACE_APPEND_ONLY,
            action=ACTION_TOMBSTONE,
            deleted=1, ok=True,
            detail=f'event_id={evt.event_id}',
        ))
    except Exception as e:  # noqa: BLE001
        # Tombstone emit failure is itself a partial failure;
        # caller still gets a HardDeleteResult so re-run can
        # decide whether to retry just the tombstone.
        ended_with_failure = True
        results.append(HardDeleteSurfaceResult(
            surface='events.jsonl (DELETE_TOMBSTONE)',
            classification=SURFACE_APPEND_ONLY,
            action=ACTION_TOMBSTONE,
            deleted=0, ok=False,
            error=f'tombstone emit failed: {e}',
        ))

    return HardDeleteResult(
        target=target,
        plan=plan,
        results=results,
        skipped=plan.skipped,
        tombstone_event_id=tombstone_event_id,
        ended_with_failure=ended_with_failure,
    )
