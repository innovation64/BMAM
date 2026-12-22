"""BMAM-2 Phase 4.2-b — replay-executor utilities + dry-run executor.

  - **Phase 4.2-b1:** filesystem snapshot + replay-scope helpers.
    Pure utilities, no coordinator. Used by b2 to enforce the
    mutation-guard invariant from
    ``docs/bmam-2/04-replay-dry-run-design.md`` §3.

  - **Phase 4.2-b2:** ``ReplayDryRunExecutor`` +
    ``ReplayDryRunResult``. Wires the utilities to a coordinator
    factory and (a) byte-snapshots the original scope before
    replay, (b) constructs a derived ``_replay_<rid8>`` scope,
    (c) copies read-only subtrees, (d) attaches a fresh coordinator
    to the replay scope and re-runs the original query,
    (e) re-snapshots the original scope and records mutation
    verdict, (f) computes a ``ReplayDiff`` between original and
    replay plan/trace pairs, (g) deletes the replay scope on a
    clean run or keeps it on failure / mutation / explicit
    ``keep_replay_data=True`` for inspection.

Locked utility contracts:

  ``snapshot_directory(root) -> Dict[str, Tuple[int, str]]``
      Walks ``root`` and returns ``{relpath: (size, sha256_hex)}``
      for every regular file. Missing root returns ``{}``. Relpaths
      are POSIX-style (forward slashes) so snapshots compare
      byte-identically across operating systems.

  ``compare_snapshots(before, after) ->
      Dict[str, List[str]]``
      Returns ``{'added': [...], 'removed': [...],
      'modified': [...]}`` — relpaths only, sorted, no metadata.
      ``modified`` covers any change in ``(size, sha256_hex)`` for
      a relpath present in both inputs.

  ``derive_replay_scope_id(request_id) -> str``
      Returns ``_replay_<request_id[:8]>``. Validates the result
      against ``ScopePathResolver`` allowlist
      (``^[a-zA-Z0-9._-]{1,64}$``).

  ``copy_scope_subtrees(source_scope_root, dest_scope_root,
      subtrees=('memory','vector','state')) -> List[str]``
      Copies each named subtree from source to dest if it exists.
      Returns the list of subtrees actually copied. Raises
      ``FileExistsError`` if a destination subtree already exists
      (no overwrite semantics — replay must start clean).
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    Union,
)

from .execution_trace import ExecutionTrace, ExecutionTraceLog
from .replay_diff import ReplayDiff, compute_replay_diff
from .route_plan import RoutePlanLog, SchedulerPlan
from .scope_paths import validate_scope_id


logger = logging.getLogger(__name__)


# Default subtrees that ``copy_scope_subtrees`` migrates from the
# original scope into the replay scope. These hold the read-only
# state that replay needs to read back the same world the original
# request observed: ``memory/`` (SQLite + identity JSONs),
# ``vector/`` (FAISS index + sidecar), ``state/`` (routing weights
# / portraits / soul state JSONs). Append-only logs that the
# replay coordinator will write fresh — ``traces``, ``signals``,
# ``plasticity_applications``, ``route_plans``, ``events`` — are
# deliberately NOT in this list.
_DEFAULT_REPLAY_SUBTREES: Tuple[str, ...] = ('memory', 'vector', 'state')


# --------------------------------------------------------------------- #
# Filesystem snapshot                                                   #
# --------------------------------------------------------------------- #

# Read in 1 MiB chunks. Streams arbitrary file sizes (FAISS index,
# SQLite db) without holding the full payload in memory.
_HASH_CHUNK = 1 << 20


def _hash_file(path: Path) -> Tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as fp:
        while True:
            buf = fp.read(_HASH_CHUNK)
            if not buf:
                break
            size += len(buf)
            h.update(buf)
    return size, h.hexdigest()


def snapshot_directory(root: Path) -> Dict[str, Tuple[int, str]]:
    """Walk ``root`` and return a per-file ``(size, sha256_hex)``
    map keyed by POSIX-style relative path.

    A missing ``root`` returns ``{}`` — the mutation guard treats a
    not-yet-created scope as an empty baseline.
    """
    root = Path(root)
    if not root.exists():
        return {}
    out: Dict[str, Tuple[int, str]] = {}
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        out[rel] = _hash_file(path)
    return out


def compare_snapshots(
    before: Dict[str, Tuple[int, str]],
    after: Dict[str, Tuple[int, str]],
) -> Dict[str, List[str]]:
    """Three-way diff between two snapshots."""
    before_keys = set(before.keys())
    after_keys = set(after.keys())
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    modified = sorted(
        rel for rel in (before_keys & after_keys)
        if before[rel] != after[rel]
    )
    return {'added': added, 'removed': removed, 'modified': modified}


# --------------------------------------------------------------------- #
# Replay-scope id                                                       #
# --------------------------------------------------------------------- #

def derive_replay_scope_id(request_id: str) -> str:
    """Build the canonical ``_replay_<request_id[:8]>`` scope id.

    Per ``docs/bmam-2/04-replay-dry-run-design.md`` §2: the prefix
    keeps replay scopes visually distinct from real user scopes,
    and the 8-char request_id slice is enough to disambiguate
    within a debug session while staying inside the resolver's
    1–64 char allowlist.
    """
    if not isinstance(request_id, str):
        raise ValueError(
            f'request_id must be str, got {type(request_id).__name__}'
        )
    if len(request_id) < 8:
        raise ValueError(
            f'request_id must be at least 8 chars, got {len(request_id)}'
        )
    scope_id = f'_replay_{request_id[:8]}'
    # Belt-and-braces: the 16-char output should always satisfy the
    # resolver allowlist, but if a future request_id encoding ever
    # broke that assumption we want to fail here rather than at the
    # resolver construction site.
    validate_scope_id(scope_id)
    return scope_id


# --------------------------------------------------------------------- #
# Scope subtree copy                                                    #
# --------------------------------------------------------------------- #

def copy_scope_subtrees(
    source_scope_root: Path,
    dest_scope_root: Path,
    *,
    subtrees: Iterable[str] = _DEFAULT_REPLAY_SUBTREES,
) -> List[str]:
    """Copy each named subtree from source to dest scope root.

    Returns the list of subtrees actually copied. Subtrees missing
    from source are silently skipped — that's the v1 behaviour the
    design refresh §3 commits to. Refuses to overwrite an existing
    dest subtree (raises ``FileExistsError``); the replay scope is
    expected to be empty before this call.
    """
    source_scope_root = Path(source_scope_root)
    dest_scope_root = Path(dest_scope_root)

    if not source_scope_root.exists():
        return []

    copied: List[str] = []
    for name in subtrees:
        src_sub = source_scope_root / name
        if not src_sub.exists():
            continue
        dst_sub = dest_scope_root / name
        if dst_sub.exists():
            raise FileExistsError(
                f'replay dest subtree already exists: {dst_sub} — '
                f'replay scope must start empty'
            )
        dest_scope_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_sub, dst_sub)
        copied.append(name)
    return copied


# --------------------------------------------------------------------- #
# Disk loaders — find original plan + trace from snapshot_root          #
# --------------------------------------------------------------------- #
#
# Phase 4.1 lays plans down at
#     ``<snapshot_root>/<scope>/route_plans/<YYYY-MM-DD>/route_plans.jsonl``
# and traces at
#     ``<snapshot_root>/<scope>/traces/<YYYY-MM-DD>/traces.jsonl``.
# The executor takes only ``plan_id`` (per design refresh §"Acceptance"
# point 1), so we walk every scope dir under ``snapshot_root`` and
# stop at the first plan with that id. The plan record itself
# carries the authoritative ``scope`` field, which we use for the
# follow-on trace lookup.
# --------------------------------------------------------------------- #

def _iter_scope_dirs(snapshot_root: Path) -> Iterable[Path]:
    if not snapshot_root.exists():
        return
    for child in sorted(snapshot_root.iterdir()):
        if not child.is_dir():
            continue
        # Skip our own replay scopes — they are derived data, not
        # candidate sources for replay.
        if child.name.startswith('_replay_'):
            continue
        yield child


def _load_original_plan(
    snapshot_root: Path, plan_id: str
) -> Tuple[str, SchedulerPlan]:
    for scope_dir in _iter_scope_dirs(snapshot_root):
        plan_root = scope_dir / 'route_plans'
        if not plan_root.exists():
            continue
        log = RoutePlanLog(plan_root, scope=scope_dir.name)
        for plan in log.read_all():
            if plan.plan_id == plan_id:
                return scope_dir.name, plan
    raise LookupError(
        f'plan_id {plan_id!r} not found under {snapshot_root}'
    )


def _load_original_trace(
    snapshot_root: Path, scope: str, request_id: str
) -> ExecutionTrace:
    trace_root = snapshot_root / scope / 'traces'
    log = ExecutionTraceLog(trace_root, scope=scope)
    for trace in log.read_all():
        if trace.request_id == request_id:
            return trace
    raise LookupError(
        f'trace request_id={request_id!r} not found in scope {scope!r}'
    )


def _load_replay_plan(
    snapshot_root: Path, scope: str
) -> Optional[SchedulerPlan]:
    plan_root = snapshot_root / scope / 'route_plans'
    if not plan_root.exists():
        return None
    log = RoutePlanLog(plan_root, scope=scope)
    plans = log.read_all()
    return plans[-1] if plans else None


def _load_replay_trace(
    snapshot_root: Path, scope: str
) -> Optional[ExecutionTrace]:
    trace_root = snapshot_root / scope / 'traces'
    if not trace_root.exists():
        return None
    log = ExecutionTraceLog(trace_root, scope=scope)
    traces = log.read_all()
    return traces[-1] if traces else None


# --------------------------------------------------------------------- #
# ReplayDryRunResult                                                    #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class ReplayDryRunResult:
    """Outcome of one ``ReplayDryRunExecutor.replay()`` call.

    Surfaced fields per design refresh §4 + §"Acceptance":

      - ``plan_id`` / ``request_id`` / ``original_scope`` —
        what was replayed.
      - ``replay_scope`` — derived ``_replay_<rid8>`` namespace.
      - ``original_plan`` / ``original_trace`` — loaded from disk.
      - ``replay_plan`` / ``replay_trace`` — observed via the
        replay scope (None if the replay raised before emitting).
      - ``diff`` — ``ReplayDiff`` between original and replay
        pairs. ``None`` only when no replay-side records were
        produced (executor-internal failure before the
        coordinator wrote anything).
      - ``original_unchanged`` — mutation-guard verdict.
      - ``snapshot_changes`` — ``{added, removed, modified}``
        relpaths for the original scope, before vs after replay.
      - ``cleanup_performed`` — True iff the replay scope dir was
        deleted at the end of this call.
      - ``error`` — exception traceback string if the coordinator
        raised; ``None`` on success.
    """
    plan_id: str
    request_id: str
    original_scope: str
    replay_scope: str
    original_plan: SchedulerPlan
    original_trace: ExecutionTrace
    replay_plan: Optional[SchedulerPlan]
    replay_trace: Optional[ExecutionTrace]
    diff: Optional[ReplayDiff]
    original_unchanged: bool
    snapshot_changes: Dict[str, List[str]]
    cleanup_performed: bool
    error: Optional[str] = None
    # Phase 5.5: list of view_ids whose ``EventSnapshot`` was
    # successfully loaded + sha-validated for this replay. Empty
    # when the caller didn't request any (Phase 4 fallback path).
    # The view's STATE is loaded but not yet used to rebuild
    # stores — that's a future phase. 5.5 proves the consultation
    # mechanism only.
    event_sourced_views: List[str] = field(default_factory=list)


# --------------------------------------------------------------------- #
# ReplayDryRunExecutor                                                  #
# --------------------------------------------------------------------- #

# A factory that returns an object satisfying the BMAM-2 coordinator
# protocol the executor relies on:
#
#   - ``await coord.attach_state(scope: str)``
#   - ``await coord.process_user_input(query: str)``
#   - ``await coord.stop()``
#   - optional ``coord.routing_manager`` with ``_weights_path``
#
# The factory may be sync (returns a coord directly) or async
# (returns a coroutine that the executor awaits). Async support
# is required for the real BrainInspiredCoordinator, whose
# initialize() is awaited and cannot be wrapped sync on Python
# 3.13. Tests use sync fakes; production callers use async
# builders.
CoordinatorFactory = Callable[[], Any]


# Fields the comparator flags as exact_mismatch by design when
# original vs replay are compared, even on a clean run: replay
# generates a fresh ``request_id`` and runs in a derived scope,
# so identity fields never match. The comparator's general
# ``has_exact_mismatches`` predicate counts these as failures
# (which is correct for an arbitrary diff), but the executor's
# cleanup decision must filter them out — otherwise no replay
# could ever be cleaned up. Tests assert on this carve-out.
_EXPECTED_REPLAY_MISMATCH_FIELDS = frozenset({
    'request_id',
    'plan.request_id',
    'scope',
    'plan.scope',
})


def _has_unexpected_mismatch(diff: Optional[ReplayDiff]) -> bool:
    """Did the diff produce an exact_mismatch on any field OTHER
    than the inherent identity fields that always differ?"""
    if diff is None:
        return False
    return any(
        e.field not in _EXPECTED_REPLAY_MISMATCH_FIELDS
        for e in diff.exact_mismatches
    )


class ReplayDryRunExecutor:
    """Re-runs one historical request in a derived replay scope.

    Lifecycle per ``replay(plan_id)``:

      1. Locate the original ``SchedulerPlan`` and ``ExecutionTrace``
         under ``snapshot_root`` by ``plan_id``.
      2. Snapshot the original scope's directory (for the
         mutation-guard byte check).
      3. Build the derived ``_replay_<request_id[:8]>`` scope name.
      4. Copy read-only subtrees (``memory``/``vector``/``state``)
         from original scope into the replay scope.
      5. Build a fresh coordinator via ``coordinator_factory`` and
         ``await coord.attach_state(replay_scope)``.
      6. Suppress the global routing-weights write path (best-
         effort: ``coord.routing_manager._weights_path = None``).
      7. ``await coord.process_user_input(original_trace.query)``.
         Any exception is captured into ``result.error`` — the
         replay scope is preserved for inspection.
      8. ``await coord.stop()`` runs whether or not (7) raised.
      9. Re-snapshot the original scope and compute mutation diff.
     10. Read the replay-side plan + trace back from disk and
         compute ``ReplayDiff``.
     11. Cleanup: delete the replay scope iff the run was clean
         (no exception, mutation guard passed, no exact_mismatch
         in the diff) AND the caller did not pass
         ``keep_replay_data=True``.

    The executor is reusable — call ``replay()`` more than once
    against the same instance to replay multiple historical
    requests in series.
    """

    def __init__(
        self,
        *,
        snapshot_root: Path,
        coordinator_factory: CoordinatorFactory,
    ) -> None:
        self._snapshot_root = Path(snapshot_root)
        self._factory = coordinator_factory

    async def replay(
        self,
        plan_id: str,
        *,
        keep_replay_data: bool = False,
        event_snapshots: Optional[Dict[str, str]] = None,
    ) -> ReplayDryRunResult:
        # 1. Load original plan + trace by walking scopes.
        original_scope, original_plan = _load_original_plan(
            self._snapshot_root, plan_id
        )
        original_trace = _load_original_trace(
            self._snapshot_root, original_scope, original_plan.request_id
        )

        original_scope_dir = self._snapshot_root / original_scope

        # 2. Derive replay scope.
        replay_scope = derive_replay_scope_id(original_plan.request_id)
        replay_scope_dir = self._snapshot_root / replay_scope

        # Phase 5.5: track which view_ids were consulted via the
        # event-snapshot path. Empty when no event_snapshots arg
        # was passed (pre-5.5 callers — Phase 4 fallback only).
        event_sourced_views: List[str] = []

        # 3. Bootstrap the replay scope.
        # Phase 4.4-c: when the original plan carries a manifest_id,
        # we materialize from the captured snapshot blobs (the
        # original-time state). Otherwise (pre-4.4 plan or capture
        # was deliberately skipped), fall back to copying the live
        # default-scope subtrees — same behaviour as Phase 4.2-b2.
        bootstrap_error: Optional[str] = None
        # Phase 4.5-c: track whether the manifest contained an
        # embedding-cache entry (status 'copied' OR 'missing'). If
        # so, we redirect the replay coord's embedding cache to
        # the replay scope's pinned cache_dir AFTER attach_state.
        manifest_has_cache_entry: bool = False
        if original_plan.manifest_id is not None:
            from .memory_snapshot import (
                EMBEDDING_CACHE_MANIFEST_RELPATH,
                load_manifest_by_id,
                materialize_snapshot_manifest,
            )
            snap_log_root = (
                self._snapshot_root / original_scope / 'memory_snapshots'
            )
            found = load_manifest_by_id(
                snap_log_root, original_plan.manifest_id,
            )
            if found is None:
                bootstrap_error = (
                    f'manifest not found: manifest_id='
                    f'{original_plan.manifest_id!r} '
                    f'under {snap_log_root}'
                )
            else:
                manifest, blob_root = found
                manifest_has_cache_entry = any(
                    e.relative_path == EMBEDDING_CACHE_MANIFEST_RELPATH
                    for e in manifest.entries
                )
                replay_scope_dir.mkdir(parents=True, exist_ok=True)
                try:
                    materialize_snapshot_manifest(
                        manifest,
                        blob_root=blob_root,
                        replay_scope_root=replay_scope_dir,
                    )
                except Exception:  # noqa: BLE001
                    bootstrap_error = traceback.format_exc()
        else:
            # Pre-4.4 fallback: copy live default subtrees
            # (memory/vector/state). Missing subtrees silently skipped.
            copy_scope_subtrees(
                source_scope_root=original_scope_dir,
                dest_scope_root=replay_scope_dir,
            )

        # Phase 5.5: consult event snapshots when explicitly
        # requested by the caller. Strict on missing/corrupt:
        # any failure aborts the replay early with the scope
        # preserved for inspection — same contract as Phase
        # 4.4-c's manifest-not-found path. Loading is read-only;
        # no replay-scope state changes here in 5.5 (the view
        # state will feed actual store reconstruction in a
        # later phase).
        if bootstrap_error is None and event_snapshots:
            from .event_sourcing import load_snapshot_by_id
            event_snap_log_root = (
                self._snapshot_root / original_scope / 'event_snapshots'
            )
            for _view_id, _snap_id in event_snapshots.items():
                try:
                    load_snapshot_by_id(
                        event_snap_log_root,
                        view_id=_view_id, snapshot_id=_snap_id,
                    )
                except (LookupError, RuntimeError) as e:
                    bootstrap_error = (
                        f'event-snapshot consultation failed: '
                        f'view_id={_view_id!r} '
                        f'snapshot_id={_snap_id!r}: {e}'
                    )
                    break
                event_sourced_views.append(_view_id)

        if bootstrap_error is not None:
            # Don't run the coordinator — the replay scope's
            # content is unreliable. Build an early-error result
            # and return; replay scope is preserved (created if
            # needed) for inspection.
            replay_scope_dir.mkdir(parents=True, exist_ok=True)
            after_snap = snapshot_directory(original_scope_dir)
            # Snapshot of original taken now (we never wrote to
            # it, so the diff vs. itself is empty).
            before_snap_for_error = after_snap
            return ReplayDryRunResult(
                plan_id=plan_id,
                request_id=original_plan.request_id,
                original_scope=original_scope,
                replay_scope=replay_scope,
                original_plan=original_plan,
                original_trace=original_trace,
                replay_plan=None,
                replay_trace=None,
                diff=None,
                original_unchanged=True,
                snapshot_changes={
                    'added': [], 'removed': [], 'modified': []
                },
                cleanup_performed=False,
                error=bootstrap_error,
                event_sourced_views=event_sourced_views,
            )

        # 4. Construct replay coordinator.
        # Factory may be sync (returns a coordinator) or async
        # (returns a coroutine that resolves to one). The async
        # form is needed when the real BrainInspiredCoordinator
        # is the target — its initialize() is awaited, and on
        # Python 3.13 a sync factory cannot wrap that with
        # ``new_event_loop().run_until_complete`` while another
        # loop is already running. Accepting either form keeps
        # the fakes in test_replay_dry_run_executor.py unchanged.
        import asyncio as _asyncio_local
        coord = self._factory()
        if _asyncio_local.iscoroutine(coord):
            coord = await coord

        # 5. Mutation-guard baseline. Snapshot AFTER the factory
        # has finished its init so any init-time writes the
        # real BrainInspiredCoordinator does to data/default/
        # (e.g. state JSON saves) do not register as
        # replay-induced mutations. The guard's contract is
        # "replay's user-facing work didn't mutate the original
        # scope", not "the coord lifecycle didn't mutate it".
        before_snap = snapshot_directory(original_scope_dir)

        error_str: Optional[str] = None
        try:
            try:
                await coord.attach_state(replay_scope)
                # 6. Suppress global weights write (best-effort).
                rm = getattr(coord, 'routing_manager', None)
                if rm is not None and hasattr(rm, '_weights_path'):
                    rm._weights_path = None
                # 6b. Phase 4.5-c: if the manifest carried an
                # embedding-cache entry (copied or missing),
                # redirect the coord's embedding cache to the
                # replay scope's pinned cache_dir so retrieval
                # reads original-time embeddings instead of the
                # drifted process-singleton cache. The helper is
                # passive — silently no-ops on coords without an
                # embedding-service hierarchy (test fakes).
                if manifest_has_cache_entry:
                    from .embedding_cache_replay import (
                        REPLAY_EMBEDDING_CACHE_RELDIR,
                        configure_replay_embedding_cache,
                    )
                    pinned_cache_dir = (
                        replay_scope_dir / REPLAY_EMBEDDING_CACHE_RELDIR
                    )
                    configure_replay_embedding_cache(
                        coord, cache_dir=pinned_cache_dir,
                    )
                # 7. Run original query against replay scope.
                await coord.process_user_input(original_trace.query)
            finally:
                # 8. Always stop the coordinator. If stop() itself
                #    raises, that's reported the same as a replay
                #    error — the run is not clean.
                try:
                    await coord.stop()
                except Exception:  # noqa: BLE001
                    if error_str is None:
                        error_str = traceback.format_exc()
                    else:
                        error_str = (
                            error_str + '\n--- and stop() raised ---\n'
                            + traceback.format_exc()
                        )
        except Exception:  # noqa: BLE001
            error_str = traceback.format_exc()

        # 9. Re-snapshot original scope, compute mutation diff.
        after_snap = snapshot_directory(original_scope_dir)
        snapshot_changes = compare_snapshots(before_snap, after_snap)
        original_unchanged = (
            not snapshot_changes['added']
            and not snapshot_changes['removed']
            and not snapshot_changes['modified']
        )

        # 10. Read replay-side records back; compute diff if both
        #     sides have a plan + trace pair.
        replay_plan = _load_replay_plan(self._snapshot_root, replay_scope)
        replay_trace = _load_replay_trace(self._snapshot_root, replay_scope)
        diff: Optional[ReplayDiff] = None
        if replay_plan is not None and replay_trace is not None:
            diff = compute_replay_diff(
                original_plan=original_plan,
                original_trace=original_trace,
                replay_plan=replay_plan,
                replay_trace=replay_trace,
            )

        # 11. Cleanup decision:
        #     - clean run = no exception, mutation guard passed,
        #       and (diff is None OR diff has no exact mismatches).
        #     - keep_replay_data=True forces survive.
        clean_run = (
            error_str is None
            and original_unchanged
            and not _has_unexpected_mismatch(diff)
        )
        cleanup_performed = False
        if clean_run and not keep_replay_data:
            if replay_scope_dir.exists():
                shutil.rmtree(replay_scope_dir)
                cleanup_performed = True

        return ReplayDryRunResult(
            plan_id=plan_id,
            request_id=original_plan.request_id,
            original_scope=original_scope,
            replay_scope=replay_scope,
            original_plan=original_plan,
            original_trace=original_trace,
            replay_plan=replay_plan,
            replay_trace=replay_trace,
            diff=diff,
            original_unchanged=original_unchanged,
            snapshot_changes=snapshot_changes,
            cleanup_performed=cleanup_performed,
            error=error_str,
            event_sourced_views=event_sourced_views,
        )
