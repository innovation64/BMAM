"""Phase 4.4-b — capture_memory_snapshot contract tests.

Pure-fn tests against the capture helper plus one integration
smoke that runs `process_user_input` against a real coordinator
and checks the plan picks up the manifest_id (and that capture
failure is swallowed so production never breaks).

Pinned invariants per
``docs/bmam-2/04-memory-state-pinning.md`` §1, §4, §5:

  - Pinned-store list (v1, locked):
      memory/brain_memory.db (+ -wal / -shm)
      vector/faiss.index
      vector/*_mappings.json (glob)
      temporal/temporal_lobe.db (+ -wal / -shm)
      working/working_memory.db (+ -wal / -shm)
      kv/kv_value_store.db (+ -wal / -shm)
  - Files present at capture time → status='copied' with
    sha256/size/blob_path populated; blob bytes written under
    <log_root>/<day>/blobs/<manifest_id>/<relative_path>.
  - Files absent at capture time → status='missing'.
  - SQLite ``.db`` files are captured via the backup helper (so
    consistency holds even with active writers); WAL/SHM /
    sidecars / index files are plain copies.
  - Capture is **passive**: any failure is swallowed and the
    function returns ``None``. The request keeps running.

Locked vocabulary kept narrow: we don't add a new ``status`` for
"present-but-failed-to-capture". A whole-manifest abort is
correct — replay falls back to current data via
``manifest_id=None``, which is exactly the pre-4.4 behaviour.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Callable, List
from unittest.mock import MagicMock

import pytest

# Red imports — capture function doesn't exist yet.
from src.coordination.memory_snapshot import (  # noqa: E402
    PINNED_GLOBS,
    PINNED_RELATIVE_PATHS,
    MemorySnapshotEntry,
    MemorySnapshotManifest,
    MemorySnapshotManifestLog,
    capture_memory_snapshot,
)
from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Fixtures                                                              #
# --------------------------------------------------------------------- #

@pytest.fixture
def scope_setup(tmp_path: Path):
    """Build a ScopePathResolver + ManifestLog rooted in tmp_path."""
    data_root = tmp_path / 'data'
    data_root.mkdir()
    sp = ScopePathResolver(root=data_root, scope='default')
    snap_root = sp.store_root('memory_snapshots')
    snap_root.mkdir(parents=True)
    log = MemorySnapshotManifestLog(snap_root, scope='default')
    return {'data_root': data_root, 'sp': sp, 'log': log,
            'snap_root': snap_root}


def _seed_real_sqlite(path: Path, table: str = 't') -> None:
    """Seed a real SQLite db at ``path`` so the backup API has
    something legit to copy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f'CREATE TABLE {table} (k TEXT, v INTEGER)')
        conn.execute(f"INSERT INTO {table} VALUES ('hello', 42)")
        conn.commit()
    finally:
        conn.close()


def _seed_plain(path: Path, payload: bytes = b'PAYLOAD') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fp:
        while True:
            buf = fp.read(1 << 16)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


# --------------------------------------------------------------------- #
# 1. Pinned constants — locked v1 list                                  #
# --------------------------------------------------------------------- #

class TestPinnedConstants:
    def test_pinned_relative_paths_locked(self) -> None:
        # The user-locked v1 list. If 4.4-c needs more, that's a
        # separate addition; the schema ABI is set here.
        assert set(PINNED_RELATIVE_PATHS) == {
            'memory/brain_memory.db',
            'memory/brain_memory.db-wal',
            'memory/brain_memory.db-shm',
            'vector/faiss.index',
            'temporal/temporal_lobe.db',
            'temporal/temporal_lobe.db-wal',
            'temporal/temporal_lobe.db-shm',
            'working/working_memory.db',
            'working/working_memory.db-wal',
            'working/working_memory.db-shm',
            'kv/kv_value_store.db',
            'kv/kv_value_store.db-wal',
            'kv/kv_value_store.db-shm',
        }

    def test_vector_mappings_glob_present(self) -> None:
        assert 'vector/*_mappings.json' in PINNED_GLOBS


# --------------------------------------------------------------------- #
# 2. Empty scope — every entry should be 'missing'                      #
# --------------------------------------------------------------------- #

class TestAbsentFiles:
    def test_all_entries_missing_when_scope_empty(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        manifest = capture_memory_snapshot(
            scope_paths=sp,
            manifest_log=log,
            request_id='req_empty_001',
        )
        assert manifest is not None
        # Every locked relpath got an entry.
        captured_paths = {e.relative_path for e in manifest.entries}
        assert set(PINNED_RELATIVE_PATHS).issubset(captured_paths)
        for e in manifest.entries:
            assert e.status == 'missing', (
                f'expected missing, got {e.status!r} on {e.relative_path}'
            )
            assert e.size_bytes == 0
            assert e.sha256 is None
            assert e.blob_path is None


# --------------------------------------------------------------------- #
# 3. Present plain files — copied with sha256/size/blob_path            #
# --------------------------------------------------------------------- #

class TestPresentPlainFiles:
    def test_faiss_index_copied(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        scope_root = sp.scope_root
        idx_path = scope_root / 'vector' / 'faiss.index'
        payload = b'FAISS!'   # 6 bytes, exact-size assertion
        _seed_plain(idx_path, payload=payload)

        manifest = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_idx_001',
        )
        assert manifest is not None
        entry = next(
            e for e in manifest.entries
            if e.relative_path == 'vector/faiss.index'
        )
        assert entry.status == 'copied'
        assert entry.size_bytes == len(payload)
        assert entry.sha256 == _sha256_file(idx_path)
        assert entry.blob_path == 'vector/faiss.index'

        # Blob is on disk under the manifest's blob root.
        day_dir = scope_setup['snap_root'] / log._today()
        blob = day_dir / 'blobs' / manifest.manifest_id / 'vector/faiss.index'
        assert blob.is_file()
        assert blob.read_bytes() == payload

    def test_glob_mappings_all_captured(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        vector_dir = sp.scope_root / 'vector'
        vector_dir.mkdir(parents=True)
        (vector_dir / 'episodic_mappings.json').write_text('{"a": 1}')
        (vector_dir / 'semantic_mappings.json').write_text('{"b": 2}')
        # Also seed a non-matching json — must be ignored.
        (vector_dir / 'unrelated.json').write_text('{"c": 3}')

        manifest = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_glob_001',
        )
        assert manifest is not None
        relpaths = {e.relative_path for e in manifest.entries
                    if e.status == 'copied'}
        assert 'vector/episodic_mappings.json' in relpaths
        assert 'vector/semantic_mappings.json' in relpaths
        assert 'vector/unrelated.json' not in relpaths


# --------------------------------------------------------------------- #
# 4. SQLite backup helper used for .db files only                       #
# --------------------------------------------------------------------- #

class TestSqliteBackupRouting:
    def test_backup_helper_called_for_db_files(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        scope_root = sp.scope_root
        db_paths = [
            scope_root / 'memory' / 'brain_memory.db',
            scope_root / 'temporal' / 'temporal_lobe.db',
            scope_root / 'kv' / 'kv_value_store.db',
        ]
        for p in db_paths:
            _seed_real_sqlite(p)

        called_with: List[tuple] = []
        def fake_backup(src: Path, dst: Path) -> None:
            # Mirror what the real backup would do: produce a
            # byte-real file at dst so the post-copy hash works.
            called_with.append((src, dst))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())

        manifest = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_db_001',
            sqlite_backup=fake_backup,
        )
        assert manifest is not None
        # Every present .db was routed through the backup helper.
        backed_up_srcs = {src for (src, _dst) in called_with}
        assert set(db_paths) == backed_up_srcs

    def test_backup_helper_NOT_called_for_non_db_files(
        self, scope_setup
    ) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        scope_root = sp.scope_root
        _seed_plain(scope_root / 'vector' / 'faiss.index')
        _seed_plain(scope_root / 'memory' / 'brain_memory.db-wal')
        _seed_plain(scope_root / 'memory' / 'brain_memory.db-shm')

        backup_calls: List[tuple] = []
        def spy_backup(src: Path, dst: Path) -> None:
            backup_calls.append((src, dst))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())

        capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_non_db_001',
            sqlite_backup=spy_backup,
        )
        # No .db file was present, so backup helper saw zero calls.
        assert backup_calls == []

    def test_default_backup_uses_real_sqlite_api(
        self, scope_setup
    ) -> None:
        """Without a fake backup, the default helper produces a
        readable SQLite file. This pins the production path so a
        future refactor cannot silently switch to plain ``cp``."""
        sp = scope_setup['sp']
        log = scope_setup['log']
        db_path = sp.scope_root / 'memory' / 'brain_memory.db'
        _seed_real_sqlite(db_path)

        manifest = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_default_backup_001',
        )
        assert manifest is not None
        entry = next(
            e for e in manifest.entries
            if e.relative_path == 'memory/brain_memory.db'
        )
        assert entry.status == 'copied'
        # Open the snapshot DB and verify it's a valid SQLite file
        # with the seeded row.
        day_dir = scope_setup['snap_root'] / log._today()
        blob = day_dir / 'blobs' / manifest.manifest_id / entry.blob_path
        conn = sqlite3.connect(str(blob))
        try:
            row = conn.execute('SELECT k, v FROM t').fetchone()
        finally:
            conn.close()
        assert row == ('hello', 42)


# --------------------------------------------------------------------- #
# 5. Manifest log integration                                           #
# --------------------------------------------------------------------- #

class TestManifestLogIntegration:
    def test_capture_appends_one_manifest_to_log(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        before = len(log.read_all())
        manifest = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_log_001',
        )
        log.flush()
        assert manifest is not None
        after = log.read_all()
        assert len(after) == before + 1
        assert after[-1].manifest_id == manifest.manifest_id
        assert after[-1].request_id == 'req_log_001'
        assert after[-1].scope == 'default'


# --------------------------------------------------------------------- #
# 6. Capture failure is swallowed — returns None, log untouched         #
# --------------------------------------------------------------------- #

class TestCaptureFailureSwallowed:
    def test_backup_failure_returns_none(self, scope_setup) -> None:
        sp = scope_setup['sp']
        log = scope_setup['log']
        # Seed one .db so the backup helper would be invoked.
        _seed_real_sqlite(sp.scope_root / 'memory' / 'brain_memory.db')

        def boom(src: Path, dst: Path) -> None:
            raise RuntimeError('simulated backup failure')

        before = len(log.read_all())
        result = capture_memory_snapshot(
            scope_paths=sp, manifest_log=log,
            request_id='req_fail_001',
            sqlite_backup=boom,
        )
        assert result is None, (
            'capture_memory_snapshot must NEVER raise — passive'
            ' observer contract'
        )
        log.flush()
        after = len(log.read_all())
        # No partial manifest persisted.
        assert after == before


# --------------------------------------------------------------------- #
# 7. End-to-end: process_user_input stamps plan.manifest_id             #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
class TestProcessUserInputStampsManifestId:
    async def _new_coord(self):
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )
        coord = BrainInspiredCoordinator()
        await coord.initialize()
        return coord

    async def test_plan_carries_manifest_id_after_normal_request(self):
        coord = await self._new_coord()
        try:
            await coord.process_user_input('what color is the sky?')
            plan = coord.route_plan_log.read_all()[-1]
            assert plan.manifest_id is not None, (
                'plan.manifest_id must be set when capture succeeded'
            )
            # It should look like a uuid hex.
            import re
            assert re.match(r'^[0-9a-f]{32}$', plan.manifest_id)

            # And the manifest log should have a matching record.
            mid = plan.manifest_id
            manifest_log = coord.memory_snapshot_log
            manifests = manifest_log.read_all()
            assert any(m.manifest_id == mid for m in manifests), (
                f'no manifest with id={mid} in log; '
                f'log has {[m.manifest_id for m in manifests]}'
            )
        finally:
            await coord.stop()

    async def test_capture_failure_keeps_manifest_id_none(
        self, monkeypatch,
    ):
        """If capture raises, the request must still complete and
        plan.manifest_id stays None. This guards production
        behaviour from any future capture-helper bug."""
        from src.coordination import memory_snapshot

        def boom(*a, **kw):
            raise RuntimeError('synthetic capture failure')

        # Patch the capture function so the coordinator's call
        # site sees a raising helper. The coordinator must catch
        # and swallow.
        monkeypatch.setattr(
            memory_snapshot, 'capture_memory_snapshot', boom,
        )
        # Also patch the import binding inside the coordinator
        # module — re-import path matters.
        from src.coordination import brain_coordinator_refactored as bc
        if hasattr(bc, 'capture_memory_snapshot'):
            monkeypatch.setattr(
                bc, 'capture_memory_snapshot', boom,
            )

        coord = await self._new_coord()
        try:
            result = await coord.process_user_input('hello')
            assert result is not None, (
                'request must complete even if capture raised'
            )
            plan = coord.route_plan_log.read_all()[-1]
            assert plan.manifest_id is None, (
                f'expected None on capture failure, '
                f'got {plan.manifest_id!r}'
            )
        finally:
            await coord.stop()
