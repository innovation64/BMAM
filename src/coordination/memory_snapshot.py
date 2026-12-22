"""BMAM-2 Phase 4.4-a — ``MemorySnapshotManifest`` schema + log.

Pure-data schema + per-scope per-day JSONL log mirroring
``RoutePlanLog`` (Phase 4.1). 4.4-a is schema-only: no
coordinator hook, no actual file copying — those land in
4.4-b/4.4-c.

Locked vocabulary (per
``docs/bmam-2/04-memory-state-pinning.md``):

  - Each entry has one of two ``status`` values:
      * ``'copied'``  — source file existed at capture time;
                        ``sha256``, ``blob_path`` are
                        populated; ``size_bytes >= 0``.
      * ``'missing'`` — source file did not exist at capture
                        time; ``sha256`` and ``blob_path``
                        MUST be ``None``; ``size_bytes == 0``.
                        Replay must reproduce the missing
                        state, NOT silently fall back to a
                        live file.
  - Path layout::

        manifest log : <root>/<YYYY-MM-DD>/manifests.jsonl
        blob root    : <root>/<YYYY-MM-DD>/blobs/<manifest_id>/
        blob path    : <blob_root>/<entry.relative_path>

    where ``<root>`` is the per-scope memory_snapshots dir
    (``ScopePathResolver.store_root('memory_snapshots')``).

  - Manifests are **frozen** post-construction. A historical
    manifest must not be edited in place.

This module integrates with the Phase 4.1
``SchedulerPlan.manifest_id: Optional[str]`` field — set by the
4.4-b capture hook, consumed by the 4.4-c replay-executor
bootstrap. 4.4-a only touches the schema.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def _monotonic_now() -> float:
    return time.monotonic()


logger = logging.getLogger(__name__)


MANIFEST_SCHEMA_VERSION = 1


_VALID_STATUSES = frozenset({'copied', 'missing'})


_DAY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


# --------------------------------------------------------------------- #
# Phase 4.4-b: pinned-store list (locked v1)                            #
# --------------------------------------------------------------------- #
#
# Per docs/bmam-2/04-memory-state-pinning.md §1. Adding entries here is
# additive and load-bearing; removing is a behaviour change for the
# replay gate. WAL/SHM are pinned alongside their .db files even
# though the SQLite backup API produces self-contained snapshots —
# replay can choose to restore them or not, but the manifest is the
# complete record of what existed at capture time.
PINNED_RELATIVE_PATHS: Tuple[str, ...] = (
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
)

# Glob patterns expanded at capture time (e.g. FAISS sidecars whose
# names depend on the index that produced them).
PINNED_GLOBS: Tuple[str, ...] = (
    'vector/*_mappings.json',
)


# Hash buffer for streamed sha256.
_HASH_CHUNK = 1 << 20


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        default=str,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def make_manifest_id() -> str:
    """Per-manifest opaque identifier (uuid4 hex, 32 lowercase
    hex chars). Stable format: anything else breaks the
    ``blob_root_for`` validator and the
    ``ScopePathResolver`` allowlist."""
    return uuid.uuid4().hex


def blob_root_for(
    root: Path, *, day: str, manifest_id: str,
) -> Path:
    """Return ``<root>/<day>/blobs/<manifest_id>``.

    Validates ``day`` against ``YYYY-MM-DD`` and ``manifest_id``
    against the uuid-hex allowlist before composing the path,
    so callers can't sneak path-traversal tokens through.
    """
    if not isinstance(day, str) or not _DAY_RE.match(day):
        raise ValueError(
            f'day must be YYYY-MM-DD, got {day!r}'
        )
    if not isinstance(manifest_id, str) or not manifest_id:
        raise ValueError(
            f'manifest_id must be a non-empty string, got {manifest_id!r}'
        )
    if not re.match(r'^[0-9a-f]{32}$', manifest_id):
        raise ValueError(
            f'manifest_id must be 32-char lowercase hex, got {manifest_id!r}'
        )
    return Path(root) / day / 'blobs' / manifest_id


def _validate_relative_path(rel: str) -> None:
    if not isinstance(rel, str) or not rel:
        raise ValueError(
            f'relative_path must be non-empty str, got {rel!r}'
        )
    if rel.startswith('/') or rel.startswith('\\'):
        raise ValueError(
            f'relative_path must not be absolute: {rel!r}'
        )
    parts = rel.replace('\\', '/').split('/')
    if any(p in ('..', '.') for p in parts):
        raise ValueError(
            f'relative_path must not contain traversal tokens: {rel!r}'
        )


def _validate_sha256(s: str) -> None:
    if not isinstance(s, str) or not re.match(r'^[0-9a-f]{64}$', s):
        raise ValueError(
            f'sha256 must be 64-char lowercase hex, got {s!r}'
        )


# --------------------------------------------------------------------- #
# MemorySnapshotEntry                                                   #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class MemorySnapshotEntry:
    """One file's record inside a manifest.

    Invariants enforced in ``__post_init__``:

      - ``status`` is in ``{'copied', 'missing'}``.
      - ``copied`` requires ``sha256`` (64 hex), ``blob_path``,
        and ``size_bytes >= 0``.
      - ``missing`` requires ``sha256 is None``,
        ``blob_path is None``, and ``size_bytes == 0``.
      - ``relative_path`` cannot be absolute or contain ``..``.
    """
    relative_path: str
    status: str
    size_bytes: int
    sha256: Optional[str]
    blob_path: Optional[str]

    def __post_init__(self) -> None:
        _validate_relative_path(self.relative_path)
        if self.status not in _VALID_STATUSES:
            raise ValueError(
                f'status must be one of {sorted(_VALID_STATUSES)}, '
                f'got {self.status!r}'
            )
        if self.status == 'missing':
            if self.sha256 is not None:
                raise ValueError(
                    f'missing entry must have sha256=None, '
                    f'got {self.sha256!r}'
                )
            if self.blob_path is not None:
                raise ValueError(
                    f'missing entry must have blob_path=None, '
                    f'got {self.blob_path!r}'
                )
            if self.size_bytes != 0:
                raise ValueError(
                    f'missing entry must have size_bytes=0, '
                    f'got {self.size_bytes!r}'
                )
        else:  # copied
            if self.sha256 is None:
                raise ValueError(
                    'copied entry must have sha256 set'
                )
            _validate_sha256(self.sha256)
            if self.blob_path is None:
                raise ValueError(
                    'copied entry must have blob_path set'
                )
            _validate_relative_path(self.blob_path)
            if not isinstance(self.size_bytes, int) or self.size_bytes < 0:
                raise ValueError(
                    f'copied entry size_bytes must be int >= 0, '
                    f'got {self.size_bytes!r}'
                )

    # ----- serialisation -----

    def to_dict(self) -> Dict[str, Any]:
        return {
            'blob_path':     self.blob_path,
            'relative_path': self.relative_path,
            'sha256':        self.sha256,
            'size_bytes':    self.size_bytes,
            'status':        self.status,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'MemorySnapshotEntry':
        return cls(
            relative_path=d['relative_path'],
            status=d['status'],
            size_bytes=int(d.get('size_bytes', 0)),
            sha256=d.get('sha256'),
            blob_path=d.get('blob_path'),
        )


# --------------------------------------------------------------------- #
# MemorySnapshotManifest                                                #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class MemorySnapshotManifest:
    """One manifest per request — captured at request-receive
    time and consumed by the replay executor.

    Frozen — once written, the historical record is locked.
    """
    manifest_id: str
    schema_version: int
    request_id: str
    scope: str
    captured_at: float
    entries: List[MemorySnapshotEntry]

    # ----- serialisation -----

    def to_dict(self) -> Dict[str, Any]:
        return {
            'captured_at':    self.captured_at,
            'entries':        [e.to_dict() for e in self.entries],
            'manifest_id':    self.manifest_id,
            'request_id':     self.request_id,
            'schema_version': self.schema_version,
            'scope':          self.scope,
        }

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'MemorySnapshotManifest':
        entries = [
            MemorySnapshotEntry.from_dict(e)
            for e in (d.get('entries') or [])
        ]
        return cls(
            manifest_id=str(d['manifest_id']),
            schema_version=int(d.get('schema_version', MANIFEST_SCHEMA_VERSION)),
            request_id=str(d['request_id']),
            scope=str(d['scope']),
            captured_at=float(d['captured_at']),
            entries=entries,
        )


# --------------------------------------------------------------------- #
# MemorySnapshotManifestLog                                             #
# --------------------------------------------------------------------- #

class MemorySnapshotManifestLog:
    """Per-scope per-day append-only JSONL log mirroring
    ``RoutePlanLog``.

    Layout::

        <root>/<YYYY-MM-DD>/manifests.jsonl

    ``root`` is the per-scope memory_snapshots dir the caller
    obtains from ``ScopePathResolver.store_root('memory_snapshots')``.
    The ``scope`` parameter is metadata used inside individual
    manifest records but does not affect the on-disk path —
    caller-side resolver owns the namespace boundary.
    """

    def __init__(
        self,
        root: Path,
        *,
        scope: str,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._root = Path(root)
        self._scope = scope
        self._clock = clock or _utc_now
        self._fp = None
        self._current_day: Optional[str] = None
        self._closed = False

    # ----- properties -----

    @property
    def root(self) -> Path:
        return self._root

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def is_open(self) -> bool:
        return not self._closed

    # ----- path resolution -----

    def _today(self) -> str:
        return self._clock().strftime('%Y-%m-%d')

    def current_path(self) -> Path:
        return self._root / self._today() / 'manifests.jsonl'

    def _ensure_handle_for_today(self) -> None:
        if self._closed:
            raise RuntimeError(
                f'append after close: scope={self._scope!r}'
            )
        today = self._today()
        if self._fp is not None and self._current_day == today:
            return
        if self._fp is not None:
            try:
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None
        path = self._root / today / 'manifests.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, manifest: MemorySnapshotManifest) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(manifest.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'memory_snapshot: flush failed: {e}')

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._fp is not None:
                try:
                    self._fp.flush()
                finally:
                    self._fp.close()
        finally:
            self._fp = None
            self._closed = True

    # ----- read -----

    def _read_root(
        self, root: Path,
    ) -> List[MemorySnapshotManifest]:
        if not root.exists():
            return []
        manifests: List[MemorySnapshotManifest] = []
        for day_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            f = day_dir / 'manifests.jsonl'
            if not f.is_file():
                continue
            with f.open('r', encoding='utf-8') as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            f'memory_snapshot: skipping malformed '
                            f'line in {f}: {e}'
                        )
                        continue
                    manifests.append(
                        MemorySnapshotManifest.from_dict(d)
                    )
        return manifests

    def read_all(self) -> List[MemorySnapshotManifest]:
        return self._read_root(self._root)


# --------------------------------------------------------------------- #
# Phase 4.4-b: capture                                                  #
# --------------------------------------------------------------------- #

SqliteBackup = Callable[[Path, Path], None]


def _default_sqlite_backup(src: Path, dst: Path) -> None:
    """Use sqlite3 backup API to capture src into dst.

    Opens the source as a regular sqlite3 connection (not URI mode)
    and the destination as a fresh file. ``connection.backup`` works
    even with active writers on the source — it takes a consistent
    snapshot at call time and merges WAL into the destination's
    main file. The result is a self-contained .db file.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src))
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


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


def _is_sqlite_db(relpath: str) -> bool:
    """Is this relpath the main .db file of a SQLite store?

    Locked rule: ``foo.db`` → SQLite (use backup API).
    ``foo.db-wal`` / ``foo.db-shm`` → plain copy (they are
    SQLite's transient working files; the backup API merges them
    into the .db output but we preserve them as informational).
    """
    return relpath.endswith('.db')


def _copy_one(
    *,
    src: Path,
    dst: Path,
    is_db: bool,
    sqlite_backup: SqliteBackup,
) -> None:
    """Dispatch one file copy to either backup helper or shutil."""
    if is_db:
        sqlite_backup(src, dst)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


# --------------------------------------------------------------------- #
# Phase 4.4-c: load + materialize for replay bootstrap                  #
# --------------------------------------------------------------------- #

def load_manifest_by_id(
    snapshot_log_root: Path,
    manifest_id: str,
) -> Optional[Tuple['MemorySnapshotManifest', Path]]:
    """Locate one manifest by id under
    ``<snapshot_log_root>/<YYYY-MM-DD>/manifests.jsonl``.

    Returns ``(manifest, blob_root)`` on success, ``None`` if no
    manifest with that id exists. ``blob_root`` is the directory
    the manifest's ``copied`` entries' ``blob_path`` are relative
    to: ``<snapshot_log_root>/<day>/blobs/<manifest_id>``.

    The day is recovered from the directory layout, NOT from the
    manifest record (the record's ``captured_at`` is unix-time,
    not a YYYY-MM-DD string). That's why we walk day-dirs instead
    of computing a path directly from the manifest.
    """
    snapshot_log_root = Path(snapshot_log_root)
    if not snapshot_log_root.exists():
        return None
    for day_dir in sorted(p for p in snapshot_log_root.iterdir() if p.is_dir()):
        f = day_dir / 'manifests.jsonl'
        if not f.is_file():
            continue
        with f.open('r', encoding='utf-8') as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get('manifest_id') == manifest_id:
                    manifest = MemorySnapshotManifest.from_dict(d)
                    blob_root = day_dir / 'blobs' / manifest_id
                    return (manifest, blob_root)
    return None


def materialize_snapshot_manifest(
    manifest: 'MemorySnapshotManifest',
    *,
    blob_root: Path,
    replay_scope_root: Path,
    verify_sha256: bool = True,
) -> List[str]:
    """Bootstrap a replay scope from a manifest's recorded state.

    For each entry:
      - ``status='copied'``: read the blob at
        ``<blob_root>/<entry.blob_path>``, verify its sha256
        matches ``entry.sha256``, then copy into the replay
        scope at ``<replay_scope_root>/<entry.relative_path>``.
        Raises ``RuntimeError`` on sha256 mismatch (corrupt blob)
        or ``FileNotFoundError`` if the blob is absent on disk.
      - ``status='missing'``: ensure NO file exists at
        ``<replay_scope_root>/<entry.relative_path>``. The
        contract is "reproduce the missing state", not "fall
        through to whatever happens to be there". Pre-existing
        files at that relpath are deleted.

    Returns the list of relative_paths processed. Writes only
    under ``replay_scope_root``; never touches ``blob_root`` or
    any other directory.
    """
    blob_root = Path(blob_root)
    replay_scope_root = Path(replay_scope_root)
    processed: List[str] = []
    for entry in manifest.entries:
        target = replay_scope_root / entry.relative_path
        if entry.status == 'copied':
            assert entry.blob_path is not None
            assert entry.sha256 is not None
            blob = blob_root / entry.blob_path
            if not blob.is_file():
                raise FileNotFoundError(
                    f'manifest blob missing on disk: {blob} '
                    f'(manifest_id={manifest.manifest_id!r}, '
                    f'relpath={entry.relative_path!r})'
                )
            if verify_sha256:
                size, digest = _hash_file(blob)
                if size != entry.size_bytes or digest != entry.sha256:
                    raise RuntimeError(
                        f'corrupt blob: sha256 mismatch on '
                        f'{entry.relative_path!r} '
                        f'(manifest_id={manifest.manifest_id!r}); '
                        f'expected size={entry.size_bytes} '
                        f'sha256={entry.sha256}, '
                        f'got size={size} sha256={digest}'
                    )
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(blob, target)
        elif entry.status == 'missing':
            # Ensure absent — replay must reproduce the missing
            # state, not fall back to any pre-existing file.
            if target.exists():
                if target.is_file() or target.is_symlink():
                    target.unlink()
                else:
                    shutil.rmtree(target)
        processed.append(entry.relative_path)
    return processed


# --------------------------------------------------------------------- #
# Phase 4.4-b: capture                                                  #
# --------------------------------------------------------------------- #


# Phase 4.5-b: locked relpath of the embedding-cache entry inside
# the manifest. The cache lives at the data root, not under the
# per-scope subtree, so this relpath is a synthetic location used
# by the executor's bootstrap (4.5-c) to materialize blobs into
# the replay scope's own ``cache/embedding/`` directory.
EMBEDDING_CACHE_MANIFEST_RELPATH: str = 'cache/embedding/embeddings.json'


def _maybe_capture_embedding_cache(
    *,
    blob_root: Path,
    config: 'EmbeddingCachePinConfigT',
    monotonic: Callable[[], float],
) -> Optional[MemorySnapshotEntry]:
    """Optionally produce one MemorySnapshotEntry for the live
    embedding cache, per Phase 4.5-b.

    Returns None when:
      - the env gate is off (config.enabled is False), OR
      - the source file is over the size cap (warning logged), OR
      - the copy took longer than the latency cap (warning logged,
        partial blob deleted).

    Returns a 'missing' entry when the source file does not exist
    at capture time — replay must reproduce the missing state,
    NOT fall back to live cache content.

    Returns a 'copied' entry on the happy path.
    """
    if not config.enabled:
        return None

    src = config.live_cache_path
    if not src.is_file():
        return MemorySnapshotEntry(
            relative_path=EMBEDDING_CACHE_MANIFEST_RELPATH,
            status='missing',
            size_bytes=0,
            sha256=None,
            blob_path=None,
        )

    # Size cap: pre-stat is free.
    try:
        stat_size = src.stat().st_size
    except Exception as e:  # noqa: BLE001
        logger.warning(
            f'embedding_cache: stat failed for {src}: {e}; '
            f'skipping cache pin for this request'
        )
        return None
    if stat_size > config.size_cap_bytes:
        logger.warning(
            f'embedding_cache: size {stat_size} bytes exceeds cap '
            f'{config.size_cap_bytes} bytes — skipping cache pin '
            f'for this request'
        )
        return None

    # Copy + time. Latency cap is post-copy: if too slow, discard
    # the blob so the manifest doesn't reference a stale entry.
    rel = EMBEDDING_CACHE_MANIFEST_RELPATH
    dst = blob_root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    t0 = monotonic()
    try:
        shutil.copy2(src, dst)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            f'embedding_cache: copy {src} → {dst} failed: {e}; '
            f'skipping cache pin for this request'
        )
        # Best-effort cleanup of any partial blob.
        try:
            if dst.exists():
                dst.unlink()
        except Exception:  # noqa: BLE001
            pass
        return None
    elapsed_ms = (monotonic() - t0) * 1000.0
    if elapsed_ms > config.latency_cap_ms:
        logger.warning(
            f'embedding_cache: copy latency {elapsed_ms:.0f} ms '
            f'exceeds cap {config.latency_cap_ms} ms — discarding '
            f'cache pin for this request'
        )
        try:
            dst.unlink()
        except Exception:  # noqa: BLE001
            pass
        return None

    size, digest = _hash_file(dst)
    return MemorySnapshotEntry(
        relative_path=rel,
        status='copied',
        size_bytes=size,
        sha256=digest,
        blob_path=rel,
    )


# Forward type-only reference so the helper above can name the
# config dataclass without importing it at module-import time
# (which would import paths.py, which imports... avoiding a cycle).
EmbeddingCachePinConfigT = Any


def capture_memory_snapshot(
    *,
    scope_paths: Any,                       # ScopePathResolver — soft import
    manifest_log: MemorySnapshotManifestLog,
    request_id: str,
    sqlite_backup: SqliteBackup = _default_sqlite_backup,
    clock: Optional[Callable[[], datetime]] = None,
    embedding_pin_config: Optional['EmbeddingCachePinConfigT'] = None,
    cache_capture_monotonic: Optional[Callable[[], float]] = None,
) -> Optional[MemorySnapshotManifest]:
    """Capture the v1 pinned-store files into the manifest log.

    Returns the manifest on success, ``None`` on any failure.
    The function is **passive** — it never raises — so a capture
    bug cannot break the production request hot path.

    Outcomes per file:
      - source exists, copy succeeds → entry status='copied'
      - source absent at capture time → entry status='missing'
      - source exists but copy raises → whole capture aborts;
        manifest is discarded; returns None. Replay falls back to
        current data (manifest_id=None). This avoids a corrupt-
        but-marked-missing entry that would silently lie to
        replay.

    The returned manifest is APPENDED to ``manifest_log`` before
    return, so callers only need to grab ``.manifest_id`` and
    stamp it onto the plan.
    """
    try:
        clock = clock or _utc_now
        captured_at = clock().timestamp()
        scope = scope_paths.scope_id
        scope_root = scope_paths.scope_root
        manifest_id = make_manifest_id()
        day = clock().strftime('%Y-%m-%d')
        blob_root = blob_root_for(
            manifest_log.root, day=day, manifest_id=manifest_id,
        )

        # Resolve full file list: locked relpaths + glob expansion.
        relpaths: List[str] = list(PINNED_RELATIVE_PATHS)
        for pattern in PINNED_GLOBS:
            # pattern is "<store>/<glob>"; expand under scope_root.
            for matched in sorted(scope_root.glob(pattern)):
                if not matched.is_file():
                    continue
                relpaths.append(
                    matched.relative_to(scope_root).as_posix()
                )

        # Drop duplicates from glob overlap with locked list.
        relpaths = list(dict.fromkeys(relpaths))

        entries: List[MemorySnapshotEntry] = []
        for rel in relpaths:
            src = scope_root / rel
            if not src.is_file():
                entries.append(MemorySnapshotEntry(
                    relative_path=rel,
                    status='missing',
                    size_bytes=0,
                    sha256=None,
                    blob_path=None,
                ))
                continue
            dst = blob_root / rel
            _copy_one(
                src=src, dst=dst,
                is_db=_is_sqlite_db(rel),
                sqlite_backup=sqlite_backup,
            )
            size, digest = _hash_file(dst)
            entries.append(MemorySnapshotEntry(
                relative_path=rel,
                status='copied',
                size_bytes=size,
                sha256=digest,
                blob_path=rel,
            ))

        # Phase 4.5-b: optionally pin the live embedding cache.
        # Resolve the pin config lazily so module import doesn't
        # depend on ``embedding_cache_pin`` being importable
        # earlier than this call site (avoids any future cycle).
        if embedding_pin_config is None:
            from .embedding_cache_pin import (
                load_embedding_cache_pin_config,
            )
            embedding_pin_config = load_embedding_cache_pin_config()
        cache_clock: Callable[[], float] = (
            cache_capture_monotonic
            if cache_capture_monotonic is not None
            else _monotonic_now
        )
        cache_entry = _maybe_capture_embedding_cache(
            blob_root=blob_root,
            config=embedding_pin_config,
            monotonic=cache_clock,
        )
        if cache_entry is not None:
            entries.append(cache_entry)

        manifest = MemorySnapshotManifest(
            manifest_id=manifest_id,
            schema_version=MANIFEST_SCHEMA_VERSION,
            request_id=request_id,
            scope=scope,
            captured_at=captured_at,
            entries=entries,
        )
        manifest_log.append(manifest)
        # Flush so the manifest is visible to a fresh ``read_all``
        # immediately after capture returns. Without this, the
        # write sits in the file buffer until the next flush /
        # close — which in production is fine but breaks any
        # caller that reads back through a separate handle.
        manifest_log.flush()
        return manifest
    except Exception as e:  # noqa: BLE001
        logger.warning(
            f'memory_snapshot: capture failed for request_id={request_id!r}: '
            f'{e}; manifest_id will be None on the plan'
        )
        # Best-effort cleanup: drop any half-written blob root so
        # disk doesn't accumulate orphans on repeated failures.
        try:
            blob_root  # noqa: F823 — may be unbound if failure was early
        except NameError:
            blob_root = None
        if blob_root is not None and blob_root.exists():
            try:
                shutil.rmtree(blob_root)
            except Exception:  # noqa: BLE001
                pass
        return None
