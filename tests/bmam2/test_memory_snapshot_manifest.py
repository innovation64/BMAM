"""Phase 4.4-a — MemorySnapshotManifest schema + log contract tests.

Pure-data tests against a frozen ``MemorySnapshotManifest``
dataclass and a per-scope per-day JSONL log mirroring
``RoutePlanLog``. No coordinator hook, no actual file
snapshotting — those land in 4.4-b/4.4-c.

Locked vocabulary (per
``docs/bmam-2/04-memory-state-pinning.md`` §1, §3, §4):

  - Each ``MemorySnapshotEntry`` carries one of two ``status``
    values:
      * ``'copied'``  — the source file existed at capture time;
                        the manifest records ``sha256`` +
                        ``blob_path`` + ``size_bytes`` (>= 0).
      * ``'missing'`` — the source file did NOT exist at
                        capture time; the entry has no
                        ``sha256`` / ``blob_path`` and
                        ``size_bytes == 0``. Replay must
                        reproduce the missing state, NOT
                        silently fall back to the live file.

  - Path layout:
      manifest log : ``<root>/<YYYY-MM-DD>/manifests.jsonl``
      blob root    : ``<root>/<YYYY-MM-DD>/blobs/<manifest_id>/``
      blob path    : ``<blob_root>/<entry.relative_path>``
    where ``<root>`` is the per-scope memory_snapshots dir
    obtained from ``ScopePathResolver.store_root('memory_snapshots')``.

  - The manifest is **frozen** post-construction: a manifest
    record on disk is the historical truth at capture time and
    must not be edited in place. Frozen dataclass enforces that
    at the Python level.

  - ``SchedulerPlan`` gains one new optional field in this
    phase: ``manifest_id: Optional[str] = None``. Pre-4.4 plans
    on disk (and the existing test fixtures) keep
    ``manifest_id = None`` automatically — back-compat is free.

The implementation file ``src/coordination/memory_snapshot.py``
does not exist when this test file is written. Imports below
are RED until 4.4-a lands.
"""

from __future__ import annotations

import json
import re
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

# Red imports — module doesn't exist yet.
from src.coordination.memory_snapshot import (  # noqa: E402
    MANIFEST_SCHEMA_VERSION,
    MemorySnapshotEntry,
    MemorySnapshotManifest,
    MemorySnapshotManifestLog,
    blob_root_for,
    make_manifest_id,
)
from src.coordination.route_plan import (  # plan integration test
    SchedulerPlan,
    make_plan,
    make_plan_id,
)


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

class _FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


_FIXED_DAY = datetime(2026, 5, 5, 12, 0, 0, tzinfo=timezone.utc)


def _copied(
    *,
    relative_path: str,
    blob_path: str,
    sha256: str = 'a' * 64,
    size_bytes: int = 1024,
) -> MemorySnapshotEntry:
    return MemorySnapshotEntry(
        relative_path=relative_path,
        status='copied',
        size_bytes=size_bytes,
        sha256=sha256,
        blob_path=blob_path,
    )


def _missing(*, relative_path: str) -> MemorySnapshotEntry:
    return MemorySnapshotEntry(
        relative_path=relative_path,
        status='missing',
        size_bytes=0,
        sha256=None,
        blob_path=None,
    )


def _example_manifest(
    *,
    manifest_id: str = 'man_test_0001' + '0' * 19,
    request_id: str = 'req_test_001',
    scope: str = 'default',
    captured_at: float = 1.0,
    entries: List[MemorySnapshotEntry] = None,
) -> MemorySnapshotManifest:
    if entries is None:
        entries = [
            _copied(
                relative_path='memory/brain_memory.db',
                blob_path='memory/brain_memory.db',
                sha256='b' * 64,
                size_bytes=2048,
            ),
            _missing(relative_path='vector/faiss.index'),
        ]
    return MemorySnapshotManifest(
        manifest_id=manifest_id,
        schema_version=MANIFEST_SCHEMA_VERSION,
        request_id=request_id,
        scope=scope,
        captured_at=captured_at,
        entries=entries,
    )


# --------------------------------------------------------------------- #
# 1. MemorySnapshotEntry shape                                          #
# --------------------------------------------------------------------- #

class TestEntryShape:
    def test_locked_fields_present(self) -> None:
        e = _copied(
            relative_path='memory/brain_memory.db',
            blob_path='memory/brain_memory.db',
        )
        for k in ('relative_path', 'status', 'size_bytes',
                  'sha256', 'blob_path'):
            assert hasattr(e, k), f'entry missing field {k!r}'

    def test_entry_is_frozen(self) -> None:
        e = _copied(
            relative_path='memory/brain_memory.db',
            blob_path='memory/brain_memory.db',
        )
        with pytest.raises(FrozenInstanceError):
            e.status = 'missing'  # type: ignore[misc]

    def test_status_vocabulary_locked(self) -> None:
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='present',  # legacy doc-draft term — not allowed
                size_bytes=0,
                sha256=None,
                blob_path=None,
            )
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='deleted',
                size_bytes=0,
                sha256=None,
                blob_path=None,
            )

    def test_copied_requires_sha256_and_blob_path(self) -> None:
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='copied',
                size_bytes=10,
                sha256=None,                  # ← missing
                blob_path='memory/brain_memory.db',
            )
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='copied',
                size_bytes=10,
                sha256='c' * 64,
                blob_path=None,               # ← missing
            )

    def test_missing_must_have_no_sha256_or_blob_path(self) -> None:
        # missing + sha256 — invalid
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='missing',
                size_bytes=0,
                sha256='c' * 64,
                blob_path=None,
            )
        # missing + blob_path — invalid
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='missing',
                size_bytes=0,
                sha256=None,
                blob_path='memory/brain_memory.db',
            )

    def test_missing_size_must_be_zero(self) -> None:
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='memory/brain_memory.db',
                status='missing',
                size_bytes=10,
                sha256=None,
                blob_path=None,
            )

    def test_copied_size_bytes_non_negative(self) -> None:
        # 0-byte file is legal (empty source); negative is not.
        MemorySnapshotEntry(
            relative_path='vector/empty.idx',
            status='copied',
            size_bytes=0,
            sha256='e' * 64,
            blob_path='vector/empty.idx',
        )
        with pytest.raises(ValueError):
            MemorySnapshotEntry(
                relative_path='vector/empty.idx',
                status='copied',
                size_bytes=-1,
                sha256='e' * 64,
                blob_path='vector/empty.idx',
            )

    def test_relative_path_rejects_absolute_and_traversal(self) -> None:
        # Absolute paths blow up byte-disjoint scope isolation.
        with pytest.raises(ValueError):
            _missing(relative_path='/etc/passwd')
        with pytest.raises(ValueError):
            _missing(relative_path='../etc/passwd')
        # Empty is also nonsense.
        with pytest.raises(ValueError):
            _missing(relative_path='')


# --------------------------------------------------------------------- #
# 2. MemorySnapshotManifest shape                                       #
# --------------------------------------------------------------------- #

class TestManifestShape:
    def test_locked_top_level_fields(self) -> None:
        m = _example_manifest()
        for k in ('manifest_id', 'schema_version', 'request_id',
                  'scope', 'captured_at', 'entries'):
            assert hasattr(m, k), f'manifest missing field {k!r}'
        assert m.schema_version == MANIFEST_SCHEMA_VERSION

    def test_manifest_is_frozen(self) -> None:
        m = _example_manifest()
        with pytest.raises(FrozenInstanceError):
            m.scope = 'other'  # type: ignore[misc]

    def test_make_manifest_id_format_is_stable(self) -> None:
        # uuid4 hex — exactly 32 lower-case hex chars, no dashes.
        for _ in range(8):
            mid = make_manifest_id()
            assert isinstance(mid, str)
            assert re.match(r'^[0-9a-f]{32}$', mid), (
                f'manifest_id must be 32-char lowercase hex, '
                f'got {mid!r}'
            )

    def test_make_manifest_id_is_unique_per_call(self) -> None:
        ids = {make_manifest_id() for _ in range(64)}
        assert len(ids) == 64

    def test_to_dict_includes_all_fields(self) -> None:
        m = _example_manifest()
        d = m.to_dict()
        for k in ('manifest_id', 'schema_version', 'request_id',
                  'scope', 'captured_at', 'entries'):
            assert k in d, f'to_dict missing key {k!r}'
        assert isinstance(d['entries'], list)
        e = d['entries'][0]
        for k in ('relative_path', 'status', 'size_bytes',
                  'sha256', 'blob_path'):
            assert k in e, f'entry dict missing key {k!r}'

    def test_round_trip_through_jsonl(self) -> None:
        m = _example_manifest()
        line = m.to_jsonl()
        decoded = json.loads(line)
        m2 = MemorySnapshotManifest.from_dict(decoded)
        assert m2 == m

    def test_to_jsonl_is_canonical(self) -> None:
        # sort_keys + no whitespace — same as RoutePlanLog
        # so disk content is byte-stable across runs.
        m = _example_manifest()
        line = m.to_jsonl()
        assert '\n' not in line
        # canonical JSON: keys sorted at top level
        parsed = json.loads(line)
        keys = list(parsed.keys())
        assert keys == sorted(keys)


# --------------------------------------------------------------------- #
# 3. blob_root_for path layout                                          #
# --------------------------------------------------------------------- #

class TestBlobRootPath:
    def test_blob_root_layout(self, tmp_path: Path) -> None:
        # <root>/<YYYY-MM-DD>/blobs/<manifest_id>/
        root = tmp_path / 'memory_snapshots'
        mid = '0' * 32
        path = blob_root_for(root, day='2026-05-05', manifest_id=mid)
        expected = root / '2026-05-05' / 'blobs' / mid
        assert path == expected

    def test_blob_root_validates_day_format(self, tmp_path: Path) -> None:
        # day must be YYYY-MM-DD; reject obvious junk to stop
        # callers from feeding e.g. '2026/05/05' that would
        # implode the path layout.
        root = tmp_path / 'memory_snapshots'
        with pytest.raises(ValueError):
            blob_root_for(root, day='2026/05/05',
                          manifest_id='0' * 32)
        with pytest.raises(ValueError):
            blob_root_for(root, day='not-a-date',
                          manifest_id='0' * 32)

    def test_blob_root_validates_manifest_id(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        with pytest.raises(ValueError):
            blob_root_for(root, day='2026-05-05',
                          manifest_id='bad/path')
        with pytest.raises(ValueError):
            blob_root_for(root, day='2026-05-05',
                          manifest_id='')


# --------------------------------------------------------------------- #
# 4. MemorySnapshotManifestLog                                          #
# --------------------------------------------------------------------- #

class TestManifestLog:
    def test_current_path_layout(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        log = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        assert log.current_path() == (
            root / '2026-05-05' / 'manifests.jsonl'
        )

    def test_append_flush_close_cycle(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        log = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        m = _example_manifest()
        log.append(m)
        log.flush()
        log.close()

        assert not log.is_open
        path = root / '2026-05-05' / 'manifests.jsonl'
        assert path.is_file()
        lines = path.read_text(encoding='utf-8').splitlines()
        assert len(lines) == 1
        decoded = json.loads(lines[0])
        m2 = MemorySnapshotManifest.from_dict(decoded)
        assert m2 == m

    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        log = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        log.close()  # must not raise

    def test_append_after_close_raises(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        log = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        with pytest.raises(RuntimeError):
            log.append(_example_manifest())

    def test_read_all_returns_appended_records(self, tmp_path: Path) -> None:
        root = tmp_path / 'memory_snapshots'
        log = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        m1 = _example_manifest(manifest_id='1' * 32, request_id='r1')
        m2 = _example_manifest(manifest_id='2' * 32, request_id='r2')
        log.append(m1)
        log.append(m2)
        log.flush()
        log.close()

        # Fresh log instance reads from disk.
        log2 = MemorySnapshotManifestLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        records = log2.read_all()
        assert len(records) == 2
        assert records[0].manifest_id == m1.manifest_id
        assert records[1].manifest_id == m2.manifest_id

    def test_malformed_line_skipped_with_warning(
        self, tmp_path: Path
    ) -> None:
        # Same defensive-read contract as RoutePlanLog: a corrupt
        # line shouldn't poison reads of the rest. Pin it here
        # so the implementation cannot drift.
        root = tmp_path / 'memory_snapshots' / '2026-05-05'
        root.mkdir(parents=True)
        f = root / 'manifests.jsonl'
        m = _example_manifest()
        f.write_text(
            m.to_jsonl() + '\n' + 'not-json-at-all\n',
            encoding='utf-8',
        )
        log = MemorySnapshotManifestLog(
            root.parent, scope='default',
            clock=_FakeClock(_FIXED_DAY),
        )
        records = log.read_all()
        assert len(records) == 1
        assert records[0].manifest_id == m.manifest_id


# --------------------------------------------------------------------- #
# 5. SchedulerPlan.manifest_id                                          #
# --------------------------------------------------------------------- #

class TestSchedulerPlanManifestId:
    def test_manifest_id_defaults_none(self) -> None:
        plan = make_plan(
            request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
        )
        assert plan.manifest_id is None

    def test_manifest_id_is_assignable_via_factory(self) -> None:
        mid = make_manifest_id()
        plan = make_plan(
            request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
            manifest_id=mid,
        )
        assert plan.manifest_id == mid

    def test_to_dict_omits_manifest_id_when_none(self) -> None:
        plan = make_plan(
            request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
        )
        d = plan.to_dict()
        # Mirrors the metadata pattern: optional+None → key absent.
        # Pre-4.4 records never had this key, so "key absent" is
        # the back-compat-safe shape.
        assert 'manifest_id' not in d, (
            f'plan.to_dict must omit manifest_id when None, '
            f'got keys={sorted(d.keys())}'
        )

    def test_to_dict_includes_manifest_id_when_set(self) -> None:
        mid = make_manifest_id()
        plan = make_plan(
            request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
            manifest_id=mid,
        )
        d = plan.to_dict()
        assert d.get('manifest_id') == mid

    def test_round_trip_preserves_manifest_id(self) -> None:
        mid = make_manifest_id()
        plan = make_plan(
            request_id='r1', scope='default',
            started_at=1.0, ended_at=2.0,
            manifest_id=mid,
        )
        line = plan.to_jsonl()
        decoded = json.loads(line)
        plan2 = SchedulerPlan.from_dict(decoded)
        assert plan2.manifest_id == mid

    def test_legacy_record_without_manifest_id_loads_with_none(self) -> None:
        """Pre-4.4 plans on disk simply don't carry the key.
        ``from_dict`` must default the field to None."""
        legacy = {
            'plan_id':         'p_legacy',
            'schema_version':  1,
            'request_id':      'r_legacy',
            'scope':           'default',
            'started_at':      1.0,
            'ended_at':        2.0,
            'query_features':  {},
            'route_decision':  {},
            'learnable_route': {},
            'capability_decision': {},
            'agent_dispatch':  [],
            'llm_call_summary': [],
            'random_state':    {},
            'policy_version':  'route_policy_v2',
        }
        plan = SchedulerPlan.from_dict(legacy)
        assert plan.manifest_id is None
