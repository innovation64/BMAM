"""Phase 4.4-c — replay-executor manifest bootstrap contract.

Pure-fn tests for ``load_manifest_by_id`` +
``materialize_snapshot_manifest``, plus an executor smoke that
proves the replay scope is materialized from manifest blobs
(NOT from current-data ``copy_scope_subtrees``) when
``original_plan.manifest_id`` is set.

Locked invariants per
``docs/bmam-2/04-memory-state-pinning.md`` §6, §7:

  - Plan with ``manifest_id`` set → executor MUST use the
    manifest bootstrap path (replay scope content equals the
    manifest's recorded bytes, NOT today's live default-scope).
  - Plan with ``manifest_id = None`` → executor MUST fall back
    to the pre-4.4 ``copy_scope_subtrees`` behaviour. Pre-4.4
    plans on disk keep working.
  - Each ``copied`` entry is sha256-verified BEFORE its blob
    is materialized into the replay scope. Tampered/corrupt
    blob fails the replay loudly (no silent restore of bad
    bytes).
  - Each ``missing`` entry results in NO file at the entry's
    relative_path in the replay scope. The contract is
    "reproduce the missing state", not "fall through to
    current".
  - Materialize writes only under the replay scope root.
    Other scopes (and other locations under data/) are
    untouched.
  - ``manifest_id`` set but log doesn't contain that id →
    replay errors out with a descriptive message; the
    replay scope is kept (executor's inspection contract).
    The original scope remains byte-identical.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Optional

import pytest


# Red imports — helpers don't exist yet.
from src.coordination.memory_snapshot import (  # noqa: E402
    MemorySnapshotEntry,
    MemorySnapshotManifest,
    MemorySnapshotManifestLog,
    blob_root_for,
    load_manifest_by_id,
    make_manifest_id,
    materialize_snapshot_manifest,
)
from src.coordination.replay_executor import (
    ReplayDryRunExecutor,
    ReplayDryRunResult,
    snapshot_directory,
)
from src.coordination.execution_trace import (
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)
from src.coordination.route_plan import (
    RoutePlanLog,
    SchedulerPlan,
    make_plan,
)


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _seed_real_sqlite(path: Path, marker: str = 'orig') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute('CREATE TABLE m (k TEXT)')
        conn.execute(f"INSERT INTO m VALUES ('{marker}')")
        conn.commit()
    finally:
        conn.close()


def _seed_blob(blob_root: Path, relpath: str, payload: bytes) -> Path:
    full = blob_root / relpath
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(payload)
    return full


def _seed_plan_and_trace(
    snapshot_root: Path,
    *,
    scope: str,
    plan_id: str,
    request_id: str,
    manifest_id: Optional[str] = None,
    query: str = 'pinned query',
) -> None:
    plan_root = snapshot_root / scope / 'route_plans'
    trace_root = snapshot_root / scope / 'traces'
    pl = RoutePlanLog(plan_root, scope=scope)
    tl = ExecutionTraceLog(trace_root, scope=scope)
    pl.append(make_plan(
        plan_id=plan_id,
        request_id=request_id,
        scope=scope,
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


def _seed_manifest_with_blobs(
    snapshot_root: Path,
    *,
    scope: str,
    request_id: str,
    day: str,
    entries: dict,   # {relpath: payload_bytes_or_None}
) -> str:
    """Seed a manifest log + blob tree under snapshot_root.

    ``entries`` maps relative_path → bytes (copied) or ``None``
    (missing). Returns the generated manifest_id.
    """
    snap_log_root = snapshot_root / scope / 'memory_snapshots'
    log = MemorySnapshotManifestLog(snap_log_root, scope=scope)
    manifest_id = make_manifest_id()
    blob_root = blob_root_for(
        snap_log_root, day=day, manifest_id=manifest_id,
    )
    blob_root.mkdir(parents=True, exist_ok=True)

    snapshot_entries = []
    for rel, payload in entries.items():
        if payload is None:
            snapshot_entries.append(MemorySnapshotEntry(
                relative_path=rel,
                status='missing',
                size_bytes=0,
                sha256=None,
                blob_path=None,
            ))
        else:
            _seed_blob(blob_root, rel, payload)
            snapshot_entries.append(MemorySnapshotEntry(
                relative_path=rel,
                status='copied',
                size_bytes=len(payload),
                sha256=_sha256_bytes(payload),
                blob_path=rel,
            ))

    # Write the manifests.jsonl directly under the right day dir.
    day_dir = snap_log_root / day
    day_dir.mkdir(parents=True, exist_ok=True)
    manifest = MemorySnapshotManifest(
        manifest_id=manifest_id,
        schema_version=1,
        request_id=request_id,
        scope=scope,
        captured_at=1.0,
        entries=snapshot_entries,
    )
    f = day_dir / 'manifests.jsonl'
    with f.open('a', encoding='utf-8') as fp:
        fp.write(manifest.to_jsonl() + '\n')
    return manifest_id


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# --------------------------------------------------------------------- #
# Fake coordinator (mirrors the b2 pattern but trimmer)                 #
# --------------------------------------------------------------------- #

class _NoopCoord:
    """Minimal coord that emits a plan + trace into the attached
    scope when process_user_input runs. The replay-side records
    are needed so the executor can compute its diff."""

    def __init__(self, snapshot_root: Path, *,
                 replay_request_id: str = 'replay_rid_xxxxxxxxxxxxxxxx') -> None:
        self._root = snapshot_root
        self._fresh_rid = replay_request_id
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


# --------------------------------------------------------------------- #
# 1. load_manifest_by_id                                                #
# --------------------------------------------------------------------- #

class TestLoadManifestById:
    def test_finds_manifest_across_day_dirs(self, tmp_path: Path) -> None:
        snap_log_root = tmp_path / 'memory_snapshots'
        mid = _seed_manifest_with_blobs(
            tmp_path.parent, scope='unused',  # unused via direct path below
            request_id='r1', day='2026-05-05',
            entries={'memory/brain_memory.db': b'X'},
        ) if False else 'X'  # use direct seed below for cleaner test
        # Direct seed — we want explicit control over paths.
        snap_log_root.mkdir()
        day_dir = snap_log_root / '2026-05-05'
        day_dir.mkdir()
        (day_dir / 'blobs').mkdir()
        manifest_id = make_manifest_id()
        blob_dir = day_dir / 'blobs' / manifest_id
        blob_dir.mkdir()
        (blob_dir / 'memory').mkdir()
        (blob_dir / 'memory' / 'brain_memory.db').write_bytes(b'X')
        m = MemorySnapshotManifest(
            manifest_id=manifest_id,
            schema_version=1,
            request_id='r1',
            scope='default',
            captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='copied',
                size_bytes=1,
                sha256=_sha256_bytes(b'X'),
                blob_path='memory/brain_memory.db',
            )],
        )
        (day_dir / 'manifests.jsonl').write_text(m.to_jsonl() + '\n')

        result = load_manifest_by_id(snap_log_root, manifest_id)
        assert result is not None
        loaded, blob_root = result
        assert loaded.manifest_id == manifest_id
        assert blob_root == blob_dir

    def test_returns_none_on_missing_manifest(self, tmp_path: Path) -> None:
        snap_log_root = tmp_path / 'memory_snapshots'
        snap_log_root.mkdir()
        result = load_manifest_by_id(snap_log_root, 'a' * 32)
        assert result is None

    def test_returns_none_when_log_root_missing(self, tmp_path: Path) -> None:
        result = load_manifest_by_id(
            tmp_path / 'never_created', 'a' * 32,
        )
        assert result is None


# --------------------------------------------------------------------- #
# 2. materialize_snapshot_manifest                                      #
# --------------------------------------------------------------------- #

class TestMaterializeSnapshotManifest:
    def _build(self, blob_root: Path, *, copied: dict, missing: list):
        """Return a manifest + populated blob tree.

        ``copied`` maps relpath → payload_bytes;
        ``missing`` is a list of relpaths.
        """
        entries = []
        for rel, payload in copied.items():
            _seed_blob(blob_root, rel, payload)
            entries.append(MemorySnapshotEntry(
                relative_path=rel,
                status='copied',
                size_bytes=len(payload),
                sha256=_sha256_bytes(payload),
                blob_path=rel,
            ))
        for rel in missing:
            entries.append(MemorySnapshotEntry(
                relative_path=rel,
                status='missing',
                size_bytes=0,
                sha256=None,
                blob_path=None,
            ))
        return MemorySnapshotManifest(
            manifest_id=make_manifest_id(),
            schema_version=1,
            request_id='r1',
            scope='default',
            captured_at=1.0,
            entries=entries,
        )

    def test_copied_entries_materialize_under_replay_scope(
        self, tmp_path: Path
    ) -> None:
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        manifest = self._build(
            blob_root,
            copied={'memory/brain_memory.db': b'ORIGINAL_BYTES',
                    'vector/faiss.index': b'IDX'},
            missing=[],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        assert (replay / 'memory' / 'brain_memory.db').read_bytes() == b'ORIGINAL_BYTES'
        assert (replay / 'vector' / 'faiss.index').read_bytes() == b'IDX'

    def test_missing_entries_NOT_materialized(self, tmp_path: Path) -> None:
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        manifest = self._build(
            blob_root,
            copied={'memory/brain_memory.db': b'X'},
            missing=['vector/faiss.index', 'temporal/temporal_lobe.db'],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        assert (replay / 'memory' / 'brain_memory.db').is_file()
        assert not (replay / 'vector' / 'faiss.index').exists()
        assert not (replay / 'temporal' / 'temporal_lobe.db').exists()

    def test_missing_entry_deletes_existing_replay_file(
        self, tmp_path: Path
    ) -> None:
        # If the replay scope was somehow seeded with a stale file
        # at a missing relpath, materialize must delete it. Pins the
        # "ensure absent" contract.
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        replay.mkdir()
        (replay / 'vector').mkdir()
        (replay / 'vector' / 'faiss.index').write_bytes(b'STALE')
        manifest = self._build(
            blob_root,
            copied={},
            missing=['vector/faiss.index'],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        assert not (replay / 'vector' / 'faiss.index').exists()

    def test_corrupt_blob_raises_on_sha256_mismatch(
        self, tmp_path: Path
    ) -> None:
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        # Build a manifest whose recorded sha256 won't match the
        # tampered blob.
        rel = 'memory/brain_memory.db'
        recorded_payload = b'ORIGINAL'
        manifest = self._build(
            blob_root,
            copied={rel: recorded_payload},
            missing=[],
        )
        # Tamper the on-disk blob AFTER the manifest was built.
        tampered = blob_root / rel
        tampered.write_bytes(b'TAMPERED_DIFFERENT_BYTES')

        with pytest.raises((ValueError, RuntimeError)) as exc_info:
            materialize_snapshot_manifest(
                manifest,
                blob_root=blob_root,
                replay_scope_root=replay,
            )
        # Error message names the offending field.
        assert 'sha256' in str(exc_info.value).lower() or \
               'corrupt' in str(exc_info.value).lower() or \
               'mismatch' in str(exc_info.value).lower()

    def test_blob_missing_on_disk_raises(self, tmp_path: Path) -> None:
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        # Manifest claims a blob exists but we never create it.
        rel = 'memory/brain_memory.db'
        manifest = MemorySnapshotManifest(
            manifest_id=make_manifest_id(),
            schema_version=1,
            request_id='r1',
            scope='default',
            captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path=rel,
                status='copied',
                size_bytes=4,
                sha256=_sha256_bytes(b'ABCD'),
                blob_path=rel,
            )],
        )
        with pytest.raises((FileNotFoundError, ValueError, RuntimeError)):
            materialize_snapshot_manifest(
                manifest,
                blob_root=blob_root,
                replay_scope_root=replay,
            )

    def test_writes_only_under_replay_scope(self, tmp_path: Path) -> None:
        # Pin the byte-disjoint contract: materialize MUST NOT
        # touch anything outside replay_scope_root.
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        sibling = tmp_path / 'sibling'
        sibling.mkdir()
        (sibling / 'sentinel.txt').write_bytes(b'untouched')

        manifest = self._build(
            blob_root,
            copied={'memory/brain_memory.db': b'X'},
            missing=['vector/faiss.index'],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        # Sibling intact.
        assert (sibling / 'sentinel.txt').read_bytes() == b'untouched'
        # Replay scope root is the only newly-populated dir
        # outside blobs/.
        replay_files = {p.relative_to(replay).as_posix()
                        for p in replay.rglob('*') if p.is_file()}
        assert replay_files == {'memory/brain_memory.db'}


# --------------------------------------------------------------------- #
# 3. Executor branches on manifest_id                                   #
# --------------------------------------------------------------------- #

ORIG_REQ = 'origrid444444444444444444444444444444444'
ORIG_PID = 'origpid_4_4_c_001'
ORIG_SCOPE = 'default'
TODAY = '2026-05-05'


@pytest.fixture
def snapshot_with_pinned_plan(tmp_path: Path):
    """Snapshot root with:
      - one plan whose manifest_id is set
      - one matching manifest with a 'copied' brain_memory.db
        (payload differs from the live default-scope file, so we
        can prove the bootstrap used the manifest, not the live
        copy_scope_subtrees)
      - one 'missing' faiss.index entry, despite a live faiss.index
        in default — replay must NOT see it
    """
    snapshot_root = tmp_path / 'data'
    snapshot_root.mkdir()
    # Manifest content (the "original-time" bytes).
    manifest_id = _seed_manifest_with_blobs(
        snapshot_root,
        scope=ORIG_SCOPE,
        request_id=ORIG_REQ,
        day=TODAY,
        entries={
            'memory/brain_memory.db': b'ORIGINAL_TIME_BYTES',
            'vector/faiss.index': None,        # missing in original
        },
    )
    _seed_plan_and_trace(
        snapshot_root,
        scope=ORIG_SCOPE,
        plan_id=ORIG_PID,
        request_id=ORIG_REQ,
        manifest_id=manifest_id,
        query='what color is the sky?',
    )
    # Populate live default-scope with DIFFERENT content + a file
    # the manifest says is missing — to prove the executor uses
    # the manifest, not the live state.
    live = snapshot_root / ORIG_SCOPE
    (live / 'memory').mkdir(parents=True, exist_ok=True)
    (live / 'memory' / 'brain_memory.db').write_bytes(b'LIVE_DRIFTED_BYTES')
    (live / 'vector').mkdir(parents=True, exist_ok=True)
    (live / 'vector' / 'faiss.index').write_bytes(b'LIVE_INDEX')
    return {
        'snapshot_root': snapshot_root,
        'manifest_id': manifest_id,
    }


class TestExecutorBranchesOnManifestId:
    def test_manifest_path_uses_pinned_blobs_not_live_copy(
        self, snapshot_with_pinned_plan,
    ) -> None:
        snapshot_root = snapshot_with_pinned_plan['snapshot_root']
        captured: dict = {}

        class _ProbeCoord(_NoopCoord):
            async def attach_state(self, scope: str) -> None:
                await super().attach_state(scope)
                # Capture replay-scope content RIGHT after attach,
                # before process_user_input mutates anything.
                base = self._root / scope
                bm = base / 'memory' / 'brain_memory.db'
                captured['bm_exists'] = bm.is_file()
                captured['bm_bytes'] = bm.read_bytes() if bm.is_file() else None
                fi = base / 'vector' / 'faiss.index'
                captured['fi_exists'] = fi.is_file()

        executor = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _ProbeCoord(snapshot_root),
        )
        result = _run(executor.replay(ORIG_PID, keep_replay_data=True))

        assert captured['bm_exists'] is True
        assert captured['bm_bytes'] == b'ORIGINAL_TIME_BYTES', (
            'replay scope must contain the manifest blob bytes, '
            f'not the live drifted bytes; got {captured["bm_bytes"]!r}'
        )
        # Missing entry → file MUST NOT appear in replay scope,
        # even though the live default-scope has one.
        assert captured['fi_exists'] is False, (
            'manifest says vector/faiss.index is missing — '
            'replay scope must not have it'
        )

    def test_no_manifest_id_falls_back_to_copy_scope_subtrees(
        self, tmp_path: Path,
    ) -> None:
        # Pre-4.4 plan shape: manifest_id=None. The executor must
        # use the existing copy_scope_subtrees behaviour. Live
        # default-scope content reaches the replay scope.
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id='legacy_pid_no_manifest',
            request_id='legacyrid' + 'x' * 30,
            manifest_id=None,
            query='legacy q',
        )
        live = snapshot_root / ORIG_SCOPE
        (live / 'memory').mkdir(parents=True, exist_ok=True)
        (live / 'memory' / 'brain_memory.db').write_bytes(b'LIVE_LEGACY_BYTES')

        captured: dict = {}

        class _ProbeCoord(_NoopCoord):
            async def attach_state(self, scope: str) -> None:
                await super().attach_state(scope)
                bm = self._root / scope / 'memory' / 'brain_memory.db'
                captured['bm_bytes'] = bm.read_bytes() if bm.is_file() else None

        executor = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _ProbeCoord(snapshot_root),
        )
        _run(executor.replay('legacy_pid_no_manifest', keep_replay_data=True))
        # Pre-4.4 fallback: replay scope mirrors current live state.
        assert captured['bm_bytes'] == b'LIVE_LEGACY_BYTES'

    def test_corrupt_blob_keeps_replay_scope_and_errors_loudly(
        self, snapshot_with_pinned_plan,
    ) -> None:
        snapshot_root = snapshot_with_pinned_plan['snapshot_root']
        manifest_id = snapshot_with_pinned_plan['manifest_id']

        # Tamper the manifest's blob on disk.
        blob_path = (snapshot_root / ORIG_SCOPE / 'memory_snapshots'
                     / TODAY / 'blobs' / manifest_id / 'memory'
                     / 'brain_memory.db')
        assert blob_path.is_file(), 'precondition: blob exists'
        blob_path.write_bytes(b'TAMPERED_BAD_BYTES')

        executor = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(executor.replay(ORIG_PID))

        assert isinstance(result, ReplayDryRunResult)
        assert result.error is not None, (
            'corrupt blob must surface as a replay error'
        )
        # Replay scope is preserved for inspection (executor's
        # "keep on failure" contract).
        replay_dir = snapshot_root / result.replay_scope
        assert replay_dir.exists()
        assert result.cleanup_performed is False

    def test_manifest_not_found_errors_and_keeps_original_unchanged(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        # Plan refers to a manifest that doesn't exist on disk.
        bogus_mid = 'b' * 32
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID,
            request_id=ORIG_REQ,
            manifest_id=bogus_mid,
            query='q',
        )
        # Live default has some content — must be unchanged after.
        live = snapshot_root / ORIG_SCOPE
        (live / 'memory').mkdir(parents=True, exist_ok=True)
        (live / 'memory' / 'brain_memory.db').write_bytes(b'LIVE')

        before_snap = snapshot_directory(live)

        executor = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=lambda: _NoopCoord(snapshot_root),
        )
        result = _run(executor.replay(ORIG_PID))

        assert result.error is not None
        assert 'manifest' in result.error.lower()
        after_snap = snapshot_directory(live)
        assert before_snap == after_snap, (
            'original scope must be unchanged when manifest missing'
        )
