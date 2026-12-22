"""Phase 4.5-b — env-gated embedding-cache snapshot capture.

Extends ``capture_memory_snapshot`` (Phase 4.4-b) to optionally
include the live embedding cache file in the manifest. No replay
override yet — that's 4.5-c.

Locked behavior matrix:

  +-----------+----------------+----------+----------+--------------+
  | env       | live cache     | size     | latency  | manifest     |
  +-----------+----------------+----------+----------+--------------+
  | unset     | any            | any      | any      | NO entry     |
  | set       | exists         | <= cap   | <= cap   | copied entry |
  | set       | exists         | > cap    | any      | warn+SKIP    |
  | set       | exists         | <= cap   | > cap    | warn+SKIP    |
  | set       | absent         | n/a      | n/a      | missing entry|
  +-----------+----------------+----------+----------+--------------+

  - "SKIP" = no entry of any kind in the manifest. Replay can't
    reproduce that file; falls back to live (4.5-c will warn or
    fail loudly when this happens).
  - "missing" = explicit MemorySnapshotEntry(status='missing').
    Replay must reproduce the missing state.
  - The rest of the manifest (memory/, vector/, temporal/, etc.)
    is unaffected by the cache decision. Cache-cap trip never
    fails the whole capture.

Latency-cap behaviour: copy first, time it, then decide. If the
copy takes too long, the blob is deleted and no entry is added.
The latency was already spent on the request hot path (capture
runs in asyncio.to_thread), but skipping the entry preserves the
"manifest is reliable or absent" invariant.

Test infra: monkeypatch the env var, override paths via
``EmbeddingCachePinConfig`` directly, inject a fake clock + copy
helper for the latency tests.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import pytest

from src.coordination.embedding_cache_pin import (
    EMBEDDING_CACHE_PIN_ENV,
    EmbeddingCachePinConfig,
    LATENCY_CAP_MS_DEFAULT,
    SIZE_CAP_BYTES_DEFAULT,
)
from src.coordination.memory_snapshot import (
    MemorySnapshotEntry,
    MemorySnapshotManifestLog,
    capture_memory_snapshot,
)
from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Fixtures                                                              #
# --------------------------------------------------------------------- #

CACHE_RELPATH = 'cache/embedding/embeddings.json'


@pytest.fixture
def scope_setup(tmp_path: Path):
    """Identical to the 4.4-b fixture: a fresh ScopePathResolver +
    manifest log under tmp_path so tests don't touch real data/."""
    data_root = tmp_path / 'data'
    data_root.mkdir()
    sp = ScopePathResolver(root=data_root, scope='default')
    snap_root = sp.store_root('memory_snapshots')
    snap_root.mkdir(parents=True)
    log = MemorySnapshotManifestLog(snap_root, scope='default')
    return {
        'data_root': data_root,
        'sp': sp,
        'log': log,
        'snap_root': snap_root,
    }


def _seed_cache_file(path: Path, payload: bytes = b'{"cache": {}}') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _cache_entry(manifest) -> Optional[MemorySnapshotEntry]:
    matches = [
        e for e in manifest.entries
        if e.relative_path == CACHE_RELPATH
    ]
    return matches[0] if matches else None


def _enabled_config(
    *,
    live_cache_path: Path,
    legacy_cache_path: Optional[Path] = None,
    size_cap: int = SIZE_CAP_BYTES_DEFAULT,
    latency_cap: int = LATENCY_CAP_MS_DEFAULT,
) -> EmbeddingCachePinConfig:
    """Build a config explicitly (no env reads) for clean tests."""
    return EmbeddingCachePinConfig(
        enabled=True,
        live_cache_path=live_cache_path,
        legacy_cache_path=(
            legacy_cache_path or live_cache_path.with_name('legacy_unused')
        ),
        size_cap_bytes=size_cap,
        latency_cap_ms=latency_cap,
    )


# --------------------------------------------------------------------- #
# 1. Env unset → no cache entry, core manifest unchanged                #
# --------------------------------------------------------------------- #

class TestEnvUnsetNoCacheEntry:
    def test_no_cache_entry_when_env_unset(
        self, scope_setup, monkeypatch,
    ) -> None:
        monkeypatch.delenv(EMBEDDING_CACHE_PIN_ENV, raising=False)
        # Even with a live cache file present elsewhere, no entry
        # should appear in the manifest.
        live = scope_setup['data_root'] / 'cache' / 'embedding' / 'embeddings.json'
        _seed_cache_file(live)

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_env_unset',
        )
        assert manifest is not None
        assert _cache_entry(manifest) is None, (
            'manifest must NOT carry a cache entry when env is unset; '
            f'got {_cache_entry(manifest)!r}'
        )

    def test_core_entries_still_present_when_env_unset(
        self, scope_setup, monkeypatch,
    ) -> None:
        monkeypatch.delenv(EMBEDDING_CACHE_PIN_ENV, raising=False)
        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_core_intact',
        )
        assert manifest is not None
        # The 13 locked PINNED_RELATIVE_PATHS still get their
        # status='missing' entries (empty scope) — env-gating the
        # cache must not affect the core manifest.
        from src.coordination.memory_snapshot import (
            PINNED_RELATIVE_PATHS,
        )
        relpaths = {e.relative_path for e in manifest.entries}
        for locked in PINNED_RELATIVE_PATHS:
            assert locked in relpaths, (
                f'core relpath {locked!r} missing from manifest'
            )


# --------------------------------------------------------------------- #
# 2. Env set + file present → copied entry                              #
# --------------------------------------------------------------------- #

class TestEnvSetCacheCopied:
    def test_cache_copied_with_sha256_size_blob(
        self, scope_setup, tmp_path,
    ) -> None:
        live = tmp_path / 'data_external' / 'cache' / 'embedding' / 'embeddings.json'
        payload = b'{"cache": {"k": {"embedding": [0.1], "timestamp": "2026-05-05T00:00:00"}}}'
        _seed_cache_file(live, payload)
        cfg = _enabled_config(live_cache_path=live)

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_cache_copied',
            embedding_pin_config=cfg,
        )
        assert manifest is not None
        e = _cache_entry(manifest)
        assert e is not None
        assert e.status == 'copied'
        assert e.size_bytes == len(payload)
        assert e.sha256 == hashlib.sha256(payload).hexdigest()
        assert e.blob_path == CACHE_RELPATH

        # Blob materialised on disk under the manifest's blob root.
        day = scope_setup['log']._today()
        blob = (
            scope_setup['snap_root'] / day / 'blobs'
            / manifest.manifest_id / e.blob_path
        )
        assert blob.is_file()
        assert blob.read_bytes() == payload


# --------------------------------------------------------------------- #
# 3. Env set + file absent → missing entry (NOT skipped)                #
# --------------------------------------------------------------------- #

class TestEnvSetCacheAbsent:
    def test_missing_file_records_missing_entry(
        self, scope_setup, tmp_path,
    ) -> None:
        # File path doesn't exist on disk → missing entry.
        # Replay must reproduce the missing state, not fall back
        # to whatever's in the live cache at replay time.
        absent = tmp_path / 'never_existed' / 'embeddings.json'
        cfg = _enabled_config(live_cache_path=absent)

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_cache_missing',
            embedding_pin_config=cfg,
        )
        assert manifest is not None
        e = _cache_entry(manifest)
        assert e is not None, (
            'env-on + absent file must produce a missing entry, '
            'not skip the cache slot entirely'
        )
        assert e.status == 'missing'
        assert e.size_bytes == 0
        assert e.sha256 is None
        assert e.blob_path is None


# --------------------------------------------------------------------- #
# 4. Size cap exceeded → warn + skip (NO entry)                         #
# --------------------------------------------------------------------- #

class TestSizeCapExceeded:
    def test_oversize_file_skips_entry(
        self, scope_setup, tmp_path, caplog,
    ) -> None:
        # 100-byte file with a 50-byte cap → over.
        live = tmp_path / 'big' / 'embeddings.json'
        _seed_cache_file(live, b'X' * 100)
        cfg = _enabled_config(live_cache_path=live, size_cap=50)

        with caplog.at_level('WARNING', logger='src.coordination.memory_snapshot'):
            manifest = capture_memory_snapshot(
                scope_paths=scope_setup['sp'],
                manifest_log=scope_setup['log'],
                request_id='req_oversize',
                embedding_pin_config=cfg,
            )
        assert manifest is not None
        # No cache entry of any kind (NOT a 'missing' entry —
        # we know the file is there, we just can't safely capture).
        assert _cache_entry(manifest) is None
        # Warning must mention the size cap.
        assert any(
            'size' in rec.message.lower() and 'cap' in rec.message.lower()
            for rec in caplog.records
        ), f'expected size-cap warning, saw {[r.message for r in caplog.records]!r}'

    def test_oversize_does_NOT_break_request(
        self, scope_setup, tmp_path,
    ) -> None:
        # The request must complete even if the cache pin can't
        # take. capture_memory_snapshot's contract: returns the
        # manifest, just without a cache entry.
        live = tmp_path / 'big' / 'embeddings.json'
        _seed_cache_file(live, b'X' * 100)
        cfg = _enabled_config(live_cache_path=live, size_cap=50)

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_oversize_ok',
            embedding_pin_config=cfg,
        )
        # Manifest still produced (core entries intact).
        assert manifest is not None
        assert manifest.manifest_id


# --------------------------------------------------------------------- #
# 5. Latency cap exceeded → warn + skip                                 #
# --------------------------------------------------------------------- #

class TestLatencyCapExceeded:
    def test_slow_copy_skips_entry_and_deletes_blob(
        self, scope_setup, tmp_path, caplog,
    ) -> None:
        live = tmp_path / 'small' / 'embeddings.json'
        payload = b'{"cache": {}}'
        _seed_cache_file(live, payload)
        # Latency cap 100 ms; fake clock advances 500 ms across the
        # copy. The copy itself succeeds, but the post-copy timing
        # exceeds the cap → discard.
        cfg = _enabled_config(
            live_cache_path=live,
            size_cap=10 * 1024 * 1024,
            latency_cap=100,
        )

        # Simulated monotonic clock: each call returns the next value.
        clock_values = iter([0.0, 0.5])  # 0 → start, 0.5s → end (500 ms)

        def fake_monotonic() -> float:
            return next(clock_values)

        # Plain shutil.copy2 — the clock is what's slow, not the IO.
        with caplog.at_level('WARNING', logger='src.coordination.memory_snapshot'):
            manifest = capture_memory_snapshot(
                scope_paths=scope_setup['sp'],
                manifest_log=scope_setup['log'],
                request_id='req_slow_copy',
                embedding_pin_config=cfg,
                cache_capture_monotonic=fake_monotonic,
            )
        assert manifest is not None
        assert _cache_entry(manifest) is None
        # Warning mentions latency.
        assert any(
            'latency' in rec.message.lower()
            or 'too long' in rec.message.lower()
            or ('cap' in rec.message.lower() and 'ms' in rec.message.lower())
            for rec in caplog.records
        ), f'expected latency-cap warning, saw {[r.message for r in caplog.records]!r}'
        # Blob deleted (don't leave a 'taken-but-discarded' artifact).
        day = scope_setup['log']._today()
        # The manifest_id is on the manifest; check no blob/cache file
        # under the day's blobs/manifest_id/ for the cache relpath.
        blob_root = scope_setup['snap_root'] / day / 'blobs' / manifest.manifest_id
        if blob_root.exists():
            stale = blob_root / CACHE_RELPATH
            assert not stale.exists(), (
                f'discarded latency-cap blob must be removed, '
                f'still found at {stale}'
            )


# --------------------------------------------------------------------- #
# 6. Core memory-snapshot entries unaffected by cache pin               #
# --------------------------------------------------------------------- #

class TestCoreEntriesUnaffected:
    def test_core_entries_intact_when_cache_pinned(
        self, scope_setup, tmp_path,
    ) -> None:
        live = tmp_path / 'small' / 'embeddings.json'
        _seed_cache_file(live)
        cfg = _enabled_config(live_cache_path=live)

        # Seed a memory/brain_memory.db so the core path has at
        # least one 'copied' entry to compare against.
        scope_root = scope_setup['sp'].scope_root
        bm = scope_root / 'memory' / 'brain_memory.db'
        bm.parent.mkdir(parents=True, exist_ok=True)
        # Use a real SQLite db so the backup helper won't error.
        import sqlite3
        conn = sqlite3.connect(str(bm))
        try:
            conn.execute('CREATE TABLE t (k TEXT)')
            conn.commit()
        finally:
            conn.close()

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_core_with_cache',
            embedding_pin_config=cfg,
        )
        assert manifest is not None
        # Core entry for memory/brain_memory.db copied.
        bm_entry = next(
            e for e in manifest.entries
            if e.relative_path == 'memory/brain_memory.db'
        )
        assert bm_entry.status == 'copied'
        # Cache entry also copied (env-on, small file).
        ce = _cache_entry(manifest)
        assert ce is not None and ce.status == 'copied'

    def test_cache_capture_failure_does_NOT_break_core(
        self, scope_setup, tmp_path, caplog,
    ) -> None:
        # A pathological cache capture (size cap trip) must not
        # affect any of the 13 core PINNED_RELATIVE_PATHS entries.
        from src.coordination.memory_snapshot import (
            PINNED_RELATIVE_PATHS,
        )
        live = tmp_path / 'big' / 'embeddings.json'
        _seed_cache_file(live, b'X' * 100)
        cfg = _enabled_config(live_cache_path=live, size_cap=10)

        with caplog.at_level('WARNING', logger='src.coordination.memory_snapshot'):
            manifest = capture_memory_snapshot(
                scope_paths=scope_setup['sp'],
                manifest_log=scope_setup['log'],
                request_id='req_cache_skip_core_ok',
                embedding_pin_config=cfg,
            )
        assert manifest is not None
        relpaths = {e.relative_path for e in manifest.entries}
        for locked in PINNED_RELATIVE_PATHS:
            assert locked in relpaths


# --------------------------------------------------------------------- #
# 7. Env-driven config path (default load_embedding_cache_pin_config)   #
# --------------------------------------------------------------------- #

class TestEnvDrivenConfig:
    def test_env_set_and_no_explicit_config_uses_env(
        self, scope_setup, monkeypatch, tmp_path,
    ) -> None:
        # Without explicit embedding_pin_config kwarg, the capture
        # helper must consult the env var and the default
        # BMAMPaths-resolved live-cache location. We point
        # BMAMPaths.EMBEDDING_CACHE_FILE at our tmp via monkeypatch.
        live = tmp_path / 'cache' / 'embedding' / 'embeddings.json'
        _seed_cache_file(live, b'{"cache": {}}')
        monkeypatch.setenv(EMBEDDING_CACHE_PIN_ENV, '1')
        from src.utils import paths as _bmam_paths
        monkeypatch.setattr(
            _bmam_paths.BMAMPaths, 'EMBEDDING_CACHE_FILE', live,
        )
        # legacy path for completeness — pointed at a non-existent
        # location so the test doesn't accidentally read the real
        # legacy file.
        monkeypatch.setattr(
            _bmam_paths.BMAMPaths, 'DATA_DIR', tmp_path,
        )

        manifest = capture_memory_snapshot(
            scope_paths=scope_setup['sp'],
            manifest_log=scope_setup['log'],
            request_id='req_env_driven',
        )
        assert manifest is not None
        e = _cache_entry(manifest)
        assert e is not None and e.status == 'copied'
