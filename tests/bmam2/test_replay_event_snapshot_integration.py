"""Phase 5.5 — ReplayDryRunExecutor consults EventSnapshot for
covered views. Additive over Phase 4: file-pinning stays as
fallback for everything not covered by an event snapshot.

Narrow scope locked per the design:

  - Only ``MemoryFactView`` is supported. No new view types.
  - 5.5 proves the **selection / consultation mechanism**, not
    full memory-state replay. The view's state is loaded and
    validated, but ``MemoryFactView`` alone cannot rebuild
    SQLite or FAISS — those still come from Phase 4 file pins.
  - No SchedulerPlan schema bump. The caller passes
    ``event_snapshots={"memory_facts.v1": "<snapshot_id>"}`` as
    a kwarg to ``ReplayDryRunExecutor.replay``.

Locked behaviour:

  - When the caller supplies ``event_snapshots``: the executor
    loads each (view_id, snapshot_id) pair from the snapshot
    log, sha-validates the state at construction, and records
    ``view_id`` in ``ReplayDryRunResult.event_sourced_views``.
  - When omitted (the default): ``event_sourced_views == []``.
    Existing Phase 4 behaviour byte-equal — pre-5.5 replay
    tests still pass.
  - Strict-on-explicit-request: if a caller asks for a snapshot
    that doesn't exist OR is corrupt, ``result.error`` carries
    the diagnosis and ``cleanup_performed=False`` (replay scope
    preserved for inspection — same contract as Phase 4.4-c
    manifest-not-found / corrupt-blob).
  - File-pinning still runs when ``manifest_id`` is on the plan,
    independent of whether event snapshots were consulted. The
    two paths are additive.

The new ``load_snapshot_by_id(log_root, *, view_id, snapshot_id)``
helper distinguishes "not found" (``LookupError``) from "found
but corrupt" (``RuntimeError``); both surface in the executor as
a structured ``result.error``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import List, Optional

import pytest


from src.coordination.event_sourcing import (
    EVENT_SOURCING_SCHEMA_VERSION,
    EventSnapshot,
    EventSnapshotLog,
    MemoryFactView,
    load_snapshot_by_id,                         # red until 5.5 ships
    make_snapshot_id,
)
from src.coordination.execution_trace import (
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)
from src.coordination.memory_events import make_event
from src.coordination.replay_executor import (
    ReplayDryRunExecutor,
    ReplayDryRunResult,
)
from src.coordination.route_plan import (
    RoutePlanLog,
    SchedulerPlan,
    make_plan,
)


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

ORIG_REQ = 'origrid55c55c55c55c55c55c55c55c55c55c5555'
ORIG_PID = 'origpid_5_5_001'
ORIG_SCOPE = 'default'


def _seed_plan_and_trace(
    snapshot_root: Path, *,
    scope: str, plan_id: str, request_id: str,
    manifest_id: Optional[str] = None,
    query: str = 'replay me',
) -> None:
    plan_root = snapshot_root / scope / 'route_plans'
    trace_root = snapshot_root / scope / 'traces'
    pl = RoutePlanLog(plan_root, scope=scope)
    tl = ExecutionTraceLog(trace_root, scope=scope)
    pl.append(make_plan(
        plan_id=plan_id, request_id=request_id, scope=scope,
        started_at=1.0, ended_at=2.0,
        manifest_id=manifest_id,
    ))
    pl.flush(); pl.close()
    tl.append(make_trace(
        request_id=request_id, scope=scope, query=query,
        started_at=1.0, ended_at=2.0,
        status=TraceStatus.SUCCESS,
        agents_involved=['hippocampus'],
        retrieved_memory_ids=[],
        strategies_used=[], fallbacks_used=[], errors=[],
        final_answer='ans', confidence=0.7,
    ))
    tl.flush(); tl.close()


def _seed_event_snapshot(
    snapshot_root: Path, *,
    scope: str = ORIG_SCOPE,
    state: Optional[dict] = None,
    event_seq: int = 1,
    event_id_at_seq: str = 'evt_x',
) -> str:
    """Persist one MemoryFactView EventSnapshot under the
    per-scope event_snapshots root and return its snapshot_id.
    """
    snap_log_root = snapshot_root / scope / 'event_snapshots'
    log = EventSnapshotLog(
        snap_log_root, scope=scope,
        view_id=MemoryFactView.view_id,
    )
    if state is None:
        state = MemoryFactView.apply(
            MemoryFactView.initial_state(),
            make_event(
                type='EXTRACT_FACT', source='extractor', scope=scope,
                content={'fact_id': 'a', 'value': 'alpha'},
                idempotency_key='ka',
            ),
        )
    serialized = MemoryFactView.serialize_state(state)
    snap = EventSnapshot(
        snapshot_id=make_snapshot_id(),
        schema_version=EVENT_SOURCING_SCHEMA_VERSION,
        view_id=MemoryFactView.view_id,
        scope=scope,
        event_seq=event_seq,
        event_id_at_seq=event_id_at_seq,
        created_at=1.0,
        state_sha256=hashlib.sha256(serialized.encode('utf-8')).hexdigest(),
        state=state,
    )
    log.append(snap)
    log.flush(); log.close()
    return snap.snapshot_id


class _NoopCoord:
    """Minimal coord that emits a paired plan + trace into the
    attached scope on process_user_input. Reused from Phase 4
    integration tests' shape."""

    def __init__(self, snapshot_root: Path, *,
                 fresh_request_id: str = 'replay_rid_xxxxxxxxxxxxxxxx') -> None:
        self._root = snapshot_root
        self._fresh_rid = fresh_request_id
        self._scope: Optional[str] = None
        self.routing_manager = None

    async def attach_state(self, scope: str) -> None:
        self._scope = scope

    async def process_user_input(self, query: str):
        assert self._scope is not None
        _seed_plan_and_trace(
            self._root, scope=self._scope,
            plan_id='replay_plan_xxxxxxxxxxx',
            request_id=self._fresh_rid,
            query=query,
        )

    async def stop(self) -> None:
        pass


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# --------------------------------------------------------------------- #
# 1. load_snapshot_by_id helper                                         #
# --------------------------------------------------------------------- #

class TestLoadSnapshotByIdHelper:
    def test_finds_existing_snapshot(self, tmp_path: Path) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        snap_id = _seed_event_snapshot(snapshot_root)
        snap = load_snapshot_by_id(
            snapshot_root / ORIG_SCOPE / 'event_snapshots',
            view_id=MemoryFactView.view_id,
            snapshot_id=snap_id,
        )
        assert isinstance(snap, EventSnapshot)
        assert snap.snapshot_id == snap_id

    def test_missing_snapshot_id_raises_lookup_error(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        _seed_event_snapshot(snapshot_root)  # one snap exists,
        # but we ask for a different id.
        with pytest.raises(LookupError):
            load_snapshot_by_id(
                snapshot_root / ORIG_SCOPE / 'event_snapshots',
                view_id=MemoryFactView.view_id,
                snapshot_id='b' * 32,
            )

    def test_missing_view_dir_raises_lookup_error(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        # Don't seed anything — view dir doesn't exist.
        with pytest.raises(LookupError):
            load_snapshot_by_id(
                snapshot_root / ORIG_SCOPE / 'event_snapshots',
                view_id=MemoryFactView.view_id,
                snapshot_id='c' * 32,
            )

    def test_corrupt_snapshot_raises_runtime_error(
        self, tmp_path: Path,
    ) -> None:
        # Manually write a snapshots.jsonl line whose sha256
        # doesn't match the embedded state. The helper finds the
        # snapshot_id and tries to construct → ValueError →
        # surfaces as RuntimeError.
        snapshot_root = tmp_path / 'data'
        snap_log_root = snapshot_root / ORIG_SCOPE / 'event_snapshots'
        view_dir = snap_log_root / MemoryFactView.view_id / '2026-05-06'
        view_dir.mkdir(parents=True)
        target_id = 'd' * 32
        bad_record = {
            'snapshot_id': target_id,
            'schema_version': EVENT_SOURCING_SCHEMA_VERSION,
            'view_id': MemoryFactView.view_id,
            'scope': ORIG_SCOPE,
            'event_seq': 1,
            'event_id_at_seq': 'evt_x',
            'created_at': 1.0,
            'state_sha256': 'e' * 64,            # ← wrong sha
            'state': {'facts': {'a': {}}, 'seen_idempotency_keys': []},
        }
        (view_dir / 'snapshots.jsonl').write_text(
            json.dumps(bad_record) + '\n'
        )

        with pytest.raises(RuntimeError) as exc_info:
            load_snapshot_by_id(
                snap_log_root,
                view_id=MemoryFactView.view_id,
                snapshot_id=target_id,
            )
        msg = str(exc_info.value).lower()
        assert 'corrupt' in msg or 'mismatch' in msg or 'sha' in msg


# --------------------------------------------------------------------- #
# 2. Executor — pre-5.5 behaviour unchanged when event_snapshots unset  #
# --------------------------------------------------------------------- #

class TestPre55BehaviorUnchanged:
    def test_no_event_snapshots_arg_keeps_event_sourced_views_empty(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
        )
        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(ex.replay(ORIG_PID))
        # New field exists, defaults to [].
        assert hasattr(result, 'event_sourced_views')
        assert result.event_sourced_views == []
        # Otherwise pre-5.5 behaviour is identical — replay
        # completes, original is unchanged, etc.
        assert result.original_unchanged is True


# --------------------------------------------------------------------- #
# 3. Executor — event snapshot consulted on explicit request            #
# --------------------------------------------------------------------- #

class TestEventSnapshotConsulted:
    def test_consulting_snapshot_records_view_id(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        snap_id = _seed_event_snapshot(snapshot_root)
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
        )

        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(ex.replay(
            ORIG_PID,
            event_snapshots={MemoryFactView.view_id: snap_id},
        ))
        assert result.error is None
        assert result.event_sourced_views == [MemoryFactView.view_id]


# --------------------------------------------------------------------- #
# 4. Executor — strict on missing                                       #
# --------------------------------------------------------------------- #

class TestStrictOnMissing:
    def test_missing_snapshot_returns_error_keeps_replay_scope(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
        )
        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        bogus_id = 'a' * 32
        result = _run(ex.replay(
            ORIG_PID,
            event_snapshots={MemoryFactView.view_id: bogus_id},
        ))
        assert result.error is not None
        assert 'snapshot' in result.error.lower()
        # Replay scope preserved for inspection.
        replay_dir = snapshot_root / result.replay_scope
        assert replay_dir.exists()
        assert result.cleanup_performed is False

    def test_corrupt_snapshot_returns_error(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snap_log_root = snapshot_root / ORIG_SCOPE / 'event_snapshots'
        view_dir = snap_log_root / MemoryFactView.view_id / '2026-05-06'
        view_dir.mkdir(parents=True)
        target_id = 'd' * 32
        bad_record = {
            'snapshot_id': target_id,
            'schema_version': EVENT_SOURCING_SCHEMA_VERSION,
            'view_id': MemoryFactView.view_id,
            'scope': ORIG_SCOPE,
            'event_seq': 1,
            'event_id_at_seq': 'evt_x',
            'created_at': 1.0,
            'state_sha256': 'e' * 64,            # wrong sha
            'state': {'facts': {}, 'seen_idempotency_keys': []},
        }
        (view_dir / 'snapshots.jsonl').write_text(
            json.dumps(bad_record) + '\n'
        )
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
        )
        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(ex.replay(
            ORIG_PID,
            event_snapshots={MemoryFactView.view_id: target_id},
        ))
        assert result.error is not None
        # Replay scope preserved.
        replay_dir = snapshot_root / result.replay_scope
        assert replay_dir.exists()
        assert result.cleanup_performed is False


# --------------------------------------------------------------------- #
# 5. File-pinning still runs when both paths are active                 #
# --------------------------------------------------------------------- #

class TestFilePinningStillRuns:
    def test_manifest_bootstrap_still_fires_with_event_snapshot(
        self, tmp_path: Path,
    ) -> None:
        # Plan has manifest_id (Phase 4.4-b path) AND we pass an
        # event_snapshots arg (Phase 5.5 path). Both must apply.
        # The manifest's brain_memory.db blob lands in the replay
        # scope, AND event_sourced_views records the consulted
        # view.
        from src.coordination.memory_snapshot import (
            MemorySnapshotEntry,
            MemorySnapshotManifest,
            blob_root_for,
            make_manifest_id,
        )

        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()

        # Seed a Phase 4 manifest with one copied entry.
        snap_log_root = snapshot_root / ORIG_SCOPE / 'memory_snapshots'
        manifest_id = make_manifest_id()
        day = '2026-05-06'
        blob_root = blob_root_for(
            snap_log_root, day=day, manifest_id=manifest_id,
        )
        blob_root.mkdir(parents=True)
        (blob_root / 'memory').mkdir()
        bm_payload = b'manifest-pinned-bytes'
        (blob_root / 'memory' / 'brain_memory.db').write_bytes(bm_payload)
        manifest = MemorySnapshotManifest(
            manifest_id=manifest_id, schema_version=1,
            request_id=ORIG_REQ, scope=ORIG_SCOPE, captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='copied',
                size_bytes=len(bm_payload),
                sha256=hashlib.sha256(bm_payload).hexdigest(),
                blob_path='memory/brain_memory.db',
            )],
        )
        day_dir = snap_log_root / day
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / 'manifests.jsonl').write_text(
            manifest.to_jsonl() + '\n'
        )

        # Seed a Phase 5 event snapshot.
        ev_snap_id = _seed_event_snapshot(snapshot_root)

        # Plan references the manifest_id.
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
            manifest_id=manifest_id,
        )

        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(ex.replay(
            ORIG_PID,
            event_snapshots={MemoryFactView.view_id: ev_snap_id},
            keep_replay_data=True,
        ))
        assert result.error is None
        # Phase 5 path:
        assert result.event_sourced_views == [MemoryFactView.view_id]
        # Phase 4 path:
        replay_blob = (
            snapshot_root / result.replay_scope
            / 'memory' / 'brain_memory.db'
        )
        assert replay_blob.is_file()
        assert replay_blob.read_bytes() == bm_payload, (
            'Phase 4 file-pin must still materialise even when '
            'Phase 5 event-snapshot consultation is active'
        )
