"""Phase 4.5-c — replay-side embedding-cache override.

Three responsibilities:

  1. ``materialize_snapshot_manifest`` (Phase 4.4-c) already
     writes 'copied' entries to their relative_path under the
     replay scope; this file pins that the embedding-cache
     entry (relpath=``cache/embedding/embeddings.json``) lands
     correctly.

  2. New helper ``configure_replay_embedding_cache(coord, *, cache_dir)``
     swaps the coordinator's embedding cache (the one inside
     ``coord.memory_system.embedding_service.service.cache``)
     for a fresh ``EmbeddingCache`` rooted at ``cache_dir`` with
     TTL effectively bypassed (24h × 365 × 100 ≈ never expires).
     The global ``get_embedding_service()`` singleton is NOT
     mutated — we explicitly assert that.

  3. ``ReplayDryRunExecutor`` calls the helper after attach_state
     when the loaded manifest has a cache entry. No-op when the
     manifest has no cache entry (pre-4.5 plans, env-off
     captures) — those keep the existing 4.4 behaviour.

The replay cache_dir layout:

    <replay_scope>/cache/embedding/embeddings.json

(relpath ``cache/embedding/embeddings.json`` resolves under
``replay_scope_root`` via ``materialize_snapshot_manifest``.)

Tests use synthetic coords + manifests so we can pin the contract
without spinning up a real BrainInspiredCoordinator. Decision-gate
items from the 4.5 design doc — sha256 verification, singleton
isolation, TTL bypass — are all explicit assertions here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List, Optional

import pytest


from src.coordination.embedding_cache_replay import (  # noqa: E402
    REPLAY_EMBEDDING_CACHE_RELDIR,
    configure_replay_embedding_cache,
)
from src.coordination.memory_snapshot import (
    EMBEDDING_CACHE_MANIFEST_RELPATH,
    MemorySnapshotEntry,
    MemorySnapshotManifest,
    MemorySnapshotManifestLog,
    blob_root_for,
    make_manifest_id,
    materialize_snapshot_manifest,
)
from src.coordination.replay_executor import (
    ReplayDryRunExecutor,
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
from src.services.openai_embedding_service import (
    EmbeddingCache,
    OpenAIEmbeddingService,
    get_embedding_service,
)


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

CACHE_RELPATH = EMBEDDING_CACHE_MANIFEST_RELPATH    # 'cache/embedding/embeddings.json'


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _make_cache_payload(entries: dict) -> bytes:
    """Serialise an EmbeddingCache-shaped JSON payload.

    EmbeddingCache._load_cache reads {'cache': {key: {'embedding': [...],
    'timestamp': ISO}}} — we mirror that here so the resulting
    JSON is loadable by a real cache instance.
    """
    payload = {'cache': entries}
    return json.dumps(payload).encode('utf-8')


def _seed_cache_file(path: Path, entries: dict) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = _make_cache_payload(entries)
    path.write_bytes(blob)
    return blob


class _FakeInnerService:
    """Stand-in for the OpenAIEmbeddingService held by
    AdvancedMemorySystem. The override helper replaces our
    ``cache`` attribute with a fresh non-singleton EmbeddingCache.
    """
    def __init__(self, cache: EmbeddingCache) -> None:
        self.cache = cache


class _FakeOuterService:
    """Stand-in for memory_system.embedding_service (the
    EmbeddingService wrapper)."""
    def __init__(self, inner: _FakeInnerService) -> None:
        self.service = inner


class _FakeMemorySystem:
    def __init__(self, outer: _FakeOuterService) -> None:
        self.embedding_service = outer


class _FakeCoord:
    """Coord with the embedding_service hierarchy the helper
    needs to find. Matches the AdvancedMemorySystem layout:
        coord.memory_system.embedding_service.service.cache
    """
    def __init__(self, cache: EmbeddingCache) -> None:
        self.memory_system = _FakeMemorySystem(
            _FakeOuterService(_FakeInnerService(cache))
        )


@pytest.fixture
def fresh_singleton(monkeypatch):
    """Rebuild the get_embedding_service() singleton in a
    monkeypatched-clean state per test, then restore the
    original after. The audit must NOT leak singleton mutations
    across tests."""
    from src.services import openai_embedding_service as oe
    original_singleton = oe.embedding_service
    monkeypatch.setattr(oe, 'embedding_service', None)
    yield
    monkeypatch.setattr(oe, 'embedding_service', original_singleton)


# --------------------------------------------------------------------- #
# 1. Materialization                                                    #
# --------------------------------------------------------------------- #

class TestMaterializationToReplayScope:
    def test_copied_cache_entry_lands_under_replay_scope(
        self, tmp_path: Path,
    ) -> None:
        # Seed a manifest blob at <blob_root>/cache/embedding/embeddings.json,
        # then materialise into a replay scope.
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        payload = _make_cache_payload({
            'k1': {
                'embedding': [0.1, 0.2, 0.3],
                'timestamp': '2026-05-06T00:00:00',
            }
        })
        (blob_root / 'cache' / 'embedding').mkdir(parents=True)
        (blob_root / 'cache' / 'embedding' / 'embeddings.json').write_bytes(payload)
        manifest = MemorySnapshotManifest(
            manifest_id=make_manifest_id(),
            schema_version=1,
            request_id='r1',
            scope='default',
            captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path=CACHE_RELPATH,
                status='copied',
                size_bytes=len(payload),
                sha256=_sha256_bytes(payload),
                blob_path=CACHE_RELPATH,
            )],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        target = replay / 'cache' / 'embedding' / 'embeddings.json'
        assert target.is_file()
        assert target.read_bytes() == payload

    def test_replay_cache_sha256_matches_manifest(
        self, tmp_path: Path,
    ) -> None:
        # Materialised file must hash to the manifest's recorded
        # sha256. This is the load-bearing claim for "replay sees
        # original-time cache content" — verified end-to-end.
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        payload = _make_cache_payload({
            'a': {'embedding': [1.0], 'timestamp': '2026-05-06T00:00:00'},
            'b': {'embedding': [2.0], 'timestamp': '2026-05-06T00:00:00'},
        })
        recorded = _sha256_bytes(payload)
        (blob_root / 'cache' / 'embedding').mkdir(parents=True)
        (blob_root / 'cache' / 'embedding' / 'embeddings.json').write_bytes(payload)
        manifest = MemorySnapshotManifest(
            manifest_id=make_manifest_id(), schema_version=1,
            request_id='r1', scope='default', captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path=CACHE_RELPATH,
                status='copied',
                size_bytes=len(payload),
                sha256=recorded,
                blob_path=CACHE_RELPATH,
            )],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        target = replay / 'cache' / 'embedding' / 'embeddings.json'
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        assert actual == recorded

    def test_missing_cache_entry_leaves_replay_scope_without_file(
        self, tmp_path: Path,
    ) -> None:
        # Manifest declares the cache 'missing' → replay must
        # reproduce that. No file under replay scope.
        blob_root = tmp_path / 'blobs'
        replay = tmp_path / 'replay_scope'
        manifest = MemorySnapshotManifest(
            manifest_id=make_manifest_id(), schema_version=1,
            request_id='r1', scope='default', captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path=CACHE_RELPATH,
                status='missing',
                size_bytes=0,
                sha256=None,
                blob_path=None,
            )],
        )
        materialize_snapshot_manifest(
            manifest,
            blob_root=blob_root,
            replay_scope_root=replay,
        )
        target = replay / 'cache' / 'embedding' / 'embeddings.json'
        assert not target.exists()


# --------------------------------------------------------------------- #
# 2. configure_replay_embedding_cache helper                            #
# --------------------------------------------------------------------- #

class TestConfigureHelper:
    def test_helper_replaces_coord_cache_with_pinned_cache_dir(
        self, tmp_path: Path,
    ) -> None:
        # Set up a fake coord with an EmbeddingCache rooted at
        # tmp_path/global. The helper should swap it out for one
        # rooted at tmp_path/pinned.
        global_dir = tmp_path / 'global'
        pinned_dir = tmp_path / 'pinned' / 'cache' / 'embedding'
        # Seed the pinned cache_dir with a small payload so the
        # new EmbeddingCache loads it on construction.
        _seed_cache_file(
            pinned_dir / 'embeddings.json',
            {'pinned': {'embedding': [9.9],
                        'timestamp': '2026-05-06T00:00:00'}},
        )
        original_cache = EmbeddingCache(cache_dir=str(global_dir))
        coord = _FakeCoord(original_cache)
        assert coord.memory_system.embedding_service.service.cache is original_cache

        configure_replay_embedding_cache(coord, cache_dir=pinned_dir)

        new_cache = coord.memory_system.embedding_service.service.cache
        assert new_cache is not original_cache, (
            'helper must REPLACE the cache instance, not mutate '
            'the original in place'
        )
        assert new_cache.cache_dir.resolve() == pinned_dir.resolve()

    def test_helper_loads_pinned_cache_content(
        self, tmp_path: Path,
    ) -> None:
        pinned_dir = tmp_path / 'pinned' / 'cache' / 'embedding'
        _seed_cache_file(
            pinned_dir / 'embeddings.json',
            {'k_pinned': {'embedding': [4.2],
                          'timestamp': '2026-05-06T00:00:00'}},
        )
        coord = _FakeCoord(EmbeddingCache(cache_dir=str(tmp_path / 'global')))
        configure_replay_embedding_cache(coord, cache_dir=pinned_dir)
        new_cache = coord.memory_system.embedding_service.service.cache
        # The replacement cache loaded from the pinned file —
        # entry hash 'k_pinned' is in its in-memory dict.
        assert 'k_pinned' in new_cache._cache
        assert new_cache._cache['k_pinned']['embedding'] == [4.2]

    def test_global_singleton_is_NOT_mutated(
        self, tmp_path: Path, fresh_singleton,
    ) -> None:
        # Force the singleton to exist + take a snapshot of its
        # cache_dir before the helper runs.
        singleton = get_embedding_service()
        before_dir = singleton.cache.cache_dir if singleton.cache else None

        pinned_dir = tmp_path / 'pinned' / 'cache' / 'embedding'
        _seed_cache_file(
            pinned_dir / 'embeddings.json',
            {'k': {'embedding': [1.0],
                   'timestamp': '2026-05-06T00:00:00'}},
        )
        coord = _FakeCoord(EmbeddingCache(cache_dir=str(tmp_path / 'global')))
        configure_replay_embedding_cache(coord, cache_dir=pinned_dir)

        after_dir = singleton.cache.cache_dir if singleton.cache else None
        assert before_dir == after_dir, (
            'configure_replay_embedding_cache must NOT mutate '
            'the global singleton — replay must not bleed into '
            'production traffic'
        )

    def test_ttl_is_bypassed_for_replay_cache(
        self, tmp_path: Path,
    ) -> None:
        # Pre-load a cache file with an entry whose timestamp is
        # 2 years ago — far past the default 24h TTL.
        pinned_dir = tmp_path / 'pinned' / 'cache' / 'embedding'
        old_timestamp = (datetime.now() - timedelta(days=730)).isoformat()
        _seed_cache_file(
            pinned_dir / 'embeddings.json',
            {hashlib.md5(b'q').hexdigest(): {
                'embedding': [0.5],
                'timestamp': old_timestamp,
            }},
        )
        coord = _FakeCoord(EmbeddingCache(cache_dir=str(tmp_path / 'global')))
        configure_replay_embedding_cache(coord, cache_dir=pinned_dir)
        new_cache = coord.memory_system.embedding_service.service.cache
        # Without TTL bypass, get('q') would return None (expired).
        # With bypass, it returns the embedding.
        assert new_cache.get('q') == [0.5], (
            'TTL must be effectively disabled for replay-pinned '
            'caches; old-timestamped entry should still hit'
        )

    def test_helper_is_no_op_when_coord_lacks_memory_system(
        self,
    ) -> None:
        # Bare-bones fake coord with NO memory_system — the
        # helper must silently no-op (some test fakes don't have
        # the full embedding-service stack).
        class _Bare:
            pass

        # Must not raise.
        configure_replay_embedding_cache(
            _Bare(), cache_dir=Path('/never/used'),
        )

    def test_helper_is_no_op_when_embedding_service_absent(
        self,
    ) -> None:
        class _PartialMS:
            embedding_service = None

        class _Coord:
            memory_system = _PartialMS()

        configure_replay_embedding_cache(
            _Coord(), cache_dir=Path('/never/used'),
        )


# --------------------------------------------------------------------- #
# 3. Locked relpath constant                                            #
# --------------------------------------------------------------------- #

class TestRelpathConstants:
    def test_replay_embedding_cache_reldir_locked(self) -> None:
        # The reldir under the replay scope. Materialize uses the
        # MANIFEST relpath; the override helper computes from this
        # constant — they must agree at the dirname level.
        assert REPLAY_EMBEDDING_CACHE_RELDIR == 'cache/embedding'
        # And the manifest relpath is the file inside it.
        assert EMBEDDING_CACHE_MANIFEST_RELPATH.startswith(
            REPLAY_EMBEDDING_CACHE_RELDIR
        )


# --------------------------------------------------------------------- #
# 4. Executor wiring                                                    #
# --------------------------------------------------------------------- #

ORIG_REQ = 'origrid45c45c45c4555c4ccc555c45c5c5c5cccc'
ORIG_PID = 'origpid_4_5_c_001'
ORIG_SCOPE = 'default'
TODAY = '2026-05-06'


def _seed_plan_and_trace(
    snapshot_root: Path, *, scope: str,
    plan_id: str, request_id: str,
    manifest_id: Optional[str] = None,
    query: str = 'q',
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


def _seed_manifest_with_cache_entry(
    snapshot_root: Path, *,
    scope: str, request_id: str, day: str,
    cache_payload: bytes,
) -> str:
    snap_log_root = snapshot_root / scope / 'memory_snapshots'
    manifest_id = make_manifest_id()
    blob_root = blob_root_for(
        snap_log_root, day=day, manifest_id=manifest_id,
    )
    blob_root.mkdir(parents=True, exist_ok=True)
    (blob_root / 'cache' / 'embedding').mkdir(parents=True, exist_ok=True)
    (blob_root / 'cache' / 'embedding' / 'embeddings.json').write_bytes(
        cache_payload
    )
    manifest = MemorySnapshotManifest(
        manifest_id=manifest_id, schema_version=1,
        request_id=request_id, scope=scope, captured_at=1.0,
        entries=[MemorySnapshotEntry(
            relative_path=CACHE_RELPATH,
            status='copied',
            size_bytes=len(cache_payload),
            sha256=_sha256_bytes(cache_payload),
            blob_path=CACHE_RELPATH,
        )],
    )
    day_dir = snap_log_root / day
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / 'manifests.jsonl').write_text(
        manifest.to_jsonl() + '\n'
    )
    return manifest_id


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _ProbeCoord(_FakeCoord):
    """Non-singleton coord that records the cache_dir its
    embedding service was pointed at by the time
    process_user_input runs."""

    def __init__(self, snapshot_root: Path,
                 *, fresh_request_id: str = 'replay_rid_xxxxxxxxxxxxxxxx') -> None:
        super().__init__(EmbeddingCache(
            cache_dir=str(snapshot_root / '_pretend_global_cache_dir'),
        ))
        self._snapshot_root = snapshot_root
        self._fresh_rid = fresh_request_id
        self.attached_scope: Optional[str] = None
        self.routing_manager = None
        self.captured_cache_dir: Optional[Path] = None

    async def attach_state(self, scope: str) -> None:
        self.attached_scope = scope

    async def process_user_input(self, query: str):
        # Record where the embedding cache is pointing now —
        # the override should have happened by this point.
        self.captured_cache_dir = (
            self.memory_system.embedding_service.service.cache.cache_dir
        )
        # Emit one trace + plan into the replay scope so the
        # executor's diff has a paired record.
        _seed_plan_and_trace(
            self._snapshot_root, scope=self.attached_scope,
            plan_id='replay_plan_xxxxxxxxxxx',
            request_id=self._fresh_rid,
            query=query,
        )

    async def stop(self) -> None:
        pass


class TestExecutorWiring:
    def test_executor_overrides_cache_dir_when_manifest_has_cache_entry(
        self, tmp_path: Path,
    ) -> None:
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        cache_payload = _make_cache_payload({
            'pinned_q': {'embedding': [1.0],
                         'timestamp': '2026-05-06T00:00:00'},
        })
        manifest_id = _seed_manifest_with_cache_entry(
            snapshot_root, scope=ORIG_SCOPE,
            request_id=ORIG_REQ, day=TODAY,
            cache_payload=cache_payload,
        )
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID,
            request_id=ORIG_REQ,
            manifest_id=manifest_id,
            query='replay me',
        )

        coord_holder: List[_ProbeCoord] = []

        def factory():
            c = _ProbeCoord(snapshot_root)
            coord_holder.append(c)
            return c

        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=factory,
        )
        result = _run(ex.replay(ORIG_PID, keep_replay_data=True))

        assert not result.error, (
            f'replay failed: {result.error[:300] if result.error else "none"}'
        )
        coord = coord_holder[0]
        assert coord.captured_cache_dir is not None
        # The override should have pointed inside the replay scope
        # at <replay_scope>/cache/embedding.
        expected = (
            snapshot_root / result.replay_scope
            / REPLAY_EMBEDDING_CACHE_RELDIR
        )
        assert coord.captured_cache_dir.resolve() == expected.resolve()

    def test_executor_does_NOT_override_when_no_cache_entry(
        self, tmp_path: Path,
    ) -> None:
        # Manifest exists but has NO cache entry → coord keeps its
        # original cache (no redirect, 4.4 fallback behaviour).
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        # Manifest WITHOUT a cache entry — only memory/brain_memory.db
        # for shape parity.
        snap_log_root = snapshot_root / ORIG_SCOPE / 'memory_snapshots'
        manifest_id = make_manifest_id()
        blob_root = blob_root_for(
            snap_log_root, day=TODAY, manifest_id=manifest_id,
        )
        blob_root.mkdir(parents=True)
        (blob_root / 'memory').mkdir(parents=True)
        bm_payload = b'just bytes'
        (blob_root / 'memory' / 'brain_memory.db').write_bytes(bm_payload)
        manifest = MemorySnapshotManifest(
            manifest_id=manifest_id, schema_version=1,
            request_id=ORIG_REQ, scope=ORIG_SCOPE, captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='copied',
                size_bytes=len(bm_payload),
                sha256=_sha256_bytes(bm_payload),
                blob_path='memory/brain_memory.db',
            )],
        )
        day_dir = snap_log_root / TODAY
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / 'manifests.jsonl').write_text(
            manifest.to_jsonl() + '\n'
        )
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
            manifest_id=manifest_id,
            query='no cache entry',
        )

        coord_holder: List[_ProbeCoord] = []

        def factory():
            c = _ProbeCoord(snapshot_root)
            coord_holder.append(c)
            return c

        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=factory,
        )
        result = _run(ex.replay(ORIG_PID, keep_replay_data=True))
        assert not result.error
        coord = coord_holder[0]
        # No override: cache_dir is the original one we constructed
        # on the probe coord, NOT the replay scope's cache dir.
        original_cache_dir = (
            snapshot_root / '_pretend_global_cache_dir'
        ).resolve()
        assert coord.captured_cache_dir.resolve() == original_cache_dir

    def test_executor_overrides_for_missing_cache_entry_too(
        self, tmp_path: Path,
    ) -> None:
        # Manifest declares the cache 'missing'. Replay must
        # reproduce missing — the override should still fire so
        # the coord doesn't accidentally read live cache content.
        snapshot_root = tmp_path / 'data'
        snapshot_root.mkdir()
        snap_log_root = snapshot_root / ORIG_SCOPE / 'memory_snapshots'
        manifest_id = make_manifest_id()
        blob_root = blob_root_for(
            snap_log_root, day=TODAY, manifest_id=manifest_id,
        )
        blob_root.mkdir(parents=True)
        manifest = MemorySnapshotManifest(
            manifest_id=manifest_id, schema_version=1,
            request_id=ORIG_REQ, scope=ORIG_SCOPE, captured_at=1.0,
            entries=[MemorySnapshotEntry(
                relative_path=CACHE_RELPATH,
                status='missing',
                size_bytes=0,
                sha256=None,
                blob_path=None,
            )],
        )
        day_dir = snap_log_root / TODAY
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / 'manifests.jsonl').write_text(
            manifest.to_jsonl() + '\n'
        )
        _seed_plan_and_trace(
            snapshot_root, scope=ORIG_SCOPE,
            plan_id=ORIG_PID, request_id=ORIG_REQ,
            manifest_id=manifest_id,
            query='missing cache',
        )

        coord_holder: List[_ProbeCoord] = []

        def factory():
            c = _ProbeCoord(snapshot_root)
            coord_holder.append(c)
            return c

        ex = ReplayDryRunExecutor(
            snapshot_root=snapshot_root,
            coordinator_factory=factory,
        )
        result = _run(ex.replay(ORIG_PID, keep_replay_data=True))
        assert not result.error
        coord = coord_holder[0]
        expected = (
            snapshot_root / result.replay_scope
            / REPLAY_EMBEDDING_CACHE_RELDIR
        )
        assert coord.captured_cache_dir.resolve() == expected.resolve()
        # And the cache file isn't there (missing entry).
        cache_file = expected / 'embeddings.json'
        assert not cache_file.exists()
