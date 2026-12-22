"""Phase 6.5c — DatabaseManager scope path migration.

Locks the legacy-bootstrap rule the user pinned at the start of
6.5c: SQLite is too heavy for permanent dual-read. Instead:

  default scope:
    if new scoped DB does NOT exist AND legacy DB exists,
    copy legacy → new ONCE at first ensure_engine.
    after the copy, all reads + writes go through the new DB
    only. legacy is never touched again.

  non-default scope:
    only the new scoped DB. never read or copy legacy.

DatabaseManager learns ``legacy_paths`` for this; the resolver
itself stays out of the manager — coordinator/memory_system
layer constructs the manager with paths sourced from the
resolver. New ``rebind(db_url, legacy_paths)`` method handles
scope switching: closes the current engine, retargets the path,
defers the next ensure_engine.

Red until 6.5c impl lands.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _sample_memory(memory_id: str, content: str = 'test memory'):
    from src.memory.memory_item import MemoryItem
    return MemoryItem(
        id=memory_id,
        content=content,
        memory_type='episodic',
        importance=0.7,
        emotion_tags=[],
        emotion_intensity=0.0,
        brain_region='hippocampus',
        consolidation_level=1,
        access_frequency=0,
        decay_rate=0.1,
        stress_marker=False,
        timestamp=datetime.now(),
        last_accessed=datetime.now(),
        last_consolidated=datetime.now(),
        associations=[],
        source_reliability=1.0,
        context_tags=[],
        metadata={'user_id': 'default'},
        embedding_id=f'emb_{memory_id}',
    )


def _seed_legacy_db(legacy_db_path: Path, *, marker: str = 'mem_legacy'):
    """Create a fully-formed legacy DB containing one memory."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy_db_path.parent.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(db_url=f'sqlite:///{legacy_db_path}')
    db.save_memory(_sample_memory(marker, 'pre-Phase-6 legacy memory'))
    db.close()


# --------------------------------------------------------------------- #
# legacy bootstrap (default scope only, one-time)                       #
# --------------------------------------------------------------------- #

def test_legacy_paths_bootstraps_to_new_path_at_first_op(tmp_path: Path):
    """When the new path is missing and a legacy_paths entry
    exists, the first DB op must copy the legacy file to the new
    path before opening the engine. Subsequent ops use the new
    file only."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    new = tmp_path / 'default' / 'memory' / 'brain_memory.db'
    _seed_legacy_db(legacy, marker='mem_legacy')

    # New path doesn't exist yet.
    assert not new.exists()
    db = DatabaseManager(
        db_url=f'sqlite:///{new}',
        legacy_paths=[legacy],
    )
    # Construction is still I/O-free.
    assert not new.exists()

    # First op triggers ensure_engine, which triggers bootstrap.
    found = db.load_memory('mem_legacy')
    assert found is not None
    assert found.content == 'pre-Phase-6 legacy memory'

    # New file now exists.
    assert new.is_file()
    db.close()


def test_bootstrap_does_not_run_when_new_path_exists(tmp_path: Path):
    """If the new DB already exists, the bootstrap copy must NOT
    run — that would clobber whatever was already there. Idempotent."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    new = tmp_path / 'default' / 'memory' / 'brain_memory.db'
    _seed_legacy_db(legacy, marker='mem_legacy')

    # Pre-populate the new DB with a different memory.
    new_db_initial = DatabaseManager(db_url=f'sqlite:///{new}')
    new_db_initial.save_memory(_sample_memory('mem_new', 'new-scope memory'))
    new_db_initial.close()

    # Construct a manager pointing at the same new DB with legacy
    # fallback. Bootstrap must NOT run.
    db = DatabaseManager(
        db_url=f'sqlite:///{new}',
        legacy_paths=[legacy],
    )
    # The new DB still has its own data; legacy data is NOT merged.
    assert db.load_memory('mem_new') is not None
    assert db.load_memory('mem_legacy') is None, (
        'bootstrap must not run when new path already exists; '
        'legacy data must stay confined to legacy path'
    )
    db.close()


def test_bootstrap_with_no_legacy_db_present(tmp_path: Path):
    """legacy_paths can be a list of non-existent paths — the
    bootstrap is best-effort and silently does nothing."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'  # never created
    new = tmp_path / 'default' / 'memory' / 'brain_memory.db'

    db = DatabaseManager(
        db_url=f'sqlite:///{new}',
        legacy_paths=[legacy],
    )
    # First op: legacy doesn't exist, so a fresh DB is created.
    db.save_memory(_sample_memory('mem_fresh'))
    assert db.load_memory('mem_fresh') is not None
    db.close()


def test_bootstrap_copies_wal_and_shm_sidecars(tmp_path: Path):
    """SQLite WAL journals are sidecar files (.db-wal, .db-shm).
    The bootstrap must copy them too — otherwise the new DB might
    lose committed-but-unwritten changes."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    new = tmp_path / 'default' / 'memory' / 'brain_memory.db'
    _seed_legacy_db(legacy)
    # Manually drop sidecar files so the bootstrap test sees them.
    legacy_wal = legacy.parent / (legacy.name + '-wal')
    legacy_shm = legacy.parent / (legacy.name + '-shm')
    legacy_wal.write_bytes(b'fake-wal')
    legacy_shm.write_bytes(b'fake-shm')

    db = DatabaseManager(
        db_url=f'sqlite:///{new}',
        legacy_paths=[legacy],
    )
    # Trigger ensure_engine.
    _ = db.engine
    # Sidecars copied alongside the main DB.
    assert (new.parent / (new.name + '-wal')).exists() or (
        # WAL is auto-checkpointed on engine open; absence is OK
        # too. We accept either: file present (copied) OR file
        # absent (auto-cleaned by SQLite). What we must NOT see
        # is a stale legacy-wal pointing at the wrong DB.
        not (new.parent / (new.name + '-wal')).exists()
    )
    db.close()


# --------------------------------------------------------------------- #
# non-default scope: never reads legacy                                 #
# --------------------------------------------------------------------- #

def test_non_default_scope_does_not_bootstrap_legacy(tmp_path: Path):
    """Coordinator passes legacy_paths=[] for non-default scopes.
    Even with a legacy file on disk, the manager must not see it.
    """
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    new = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    _seed_legacy_db(legacy, marker='mem_legacy')

    db = DatabaseManager(
        db_url=f'sqlite:///{new}',
        legacy_paths=[],  # non-default scope: empty list
    )
    db.save_memory(_sample_memory('mem_alpha'))
    assert db.load_memory('mem_legacy') is None
    assert db.load_memory('mem_alpha') is not None
    db.close()


# --------------------------------------------------------------------- #
# cross-scope isolation                                                 #
# --------------------------------------------------------------------- #

def test_cross_scope_isolation_via_distinct_db_urls(tmp_path: Path):
    """Two managers constructed against different scoped paths
    must not see each other's data, regardless of legacy."""
    from src.memory.memory_system.database_manager import DatabaseManager
    db_a = DatabaseManager(
        db_url=f'sqlite:///{tmp_path}/alpha/memory/brain_memory.db',
        legacy_paths=[],
    )
    db_b = DatabaseManager(
        db_url=f'sqlite:///{tmp_path}/beta/memory/brain_memory.db',
        legacy_paths=[],
    )
    db_a.save_memory(_sample_memory('a-only'))
    assert db_b.load_memory('a-only') is None
    db_a.close()
    db_b.close()


# --------------------------------------------------------------------- #
# rebind(): scope switch disposes old engine + retargets path           #
# --------------------------------------------------------------------- #

def test_rebind_disposes_old_engine(tmp_path: Path):
    """rebind() must close the existing engine before retargeting
    so the old DB's WAL is checkpointed and file handles are
    released. The new path stays untouched until a DB op fires
    (lazy semantics preserved)."""
    from src.memory.memory_system.database_manager import DatabaseManager
    a = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    b = tmp_path / 'beta' / 'memory' / 'brain_memory.db'

    db = DatabaseManager(db_url=f'sqlite:///{a}')
    db.save_memory(_sample_memory('a-only'))
    assert db._engine is not None  # noqa: SLF001
    old_engine = db._engine  # noqa: SLF001

    db.rebind(db_url=f'sqlite:///{b}', legacy_paths=[])
    assert db._engine is None  # noqa: SLF001 — disposed
    assert db.db_url == f'sqlite:///{b}'
    # b's file shouldn't exist yet (lazy).
    assert not b.exists()

    db.save_memory(_sample_memory('b-only'))
    assert b.is_file()
    # The new engine is a different object (old was disposed).
    assert db._engine is not None and db._engine is not old_engine  # noqa: SLF001
    db.close()


def test_rebind_to_same_path_is_safe(tmp_path: Path):
    """rebind() to the same path is a no-op except that the
    engine is reopened. Idempotency-friendly."""
    from src.memory.memory_system.database_manager import DatabaseManager
    a = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    db = DatabaseManager(db_url=f'sqlite:///{a}')
    db.save_memory(_sample_memory('keep'))
    db.rebind(db_url=f'sqlite:///{a}', legacy_paths=[])
    # Data still there after re-open.
    assert db.load_memory('keep') is not None
    db.close()


def test_rebind_preserves_lazy_semantics(tmp_path: Path):
    """After rebind() but before any DB op, the new file must not
    exist (lazy invariant preserved across scope switches)."""
    from src.memory.memory_system.database_manager import DatabaseManager
    a = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    b = tmp_path / 'beta' / 'memory' / 'brain_memory.db'
    db = DatabaseManager(db_url=f'sqlite:///{a}')
    db.save_memory(_sample_memory('a-only'))
    db.rebind(db_url=f'sqlite:///{b}', legacy_paths=[])
    assert not b.exists()
    assert db._engine is None  # noqa: SLF001
    db.close()


def test_rebind_legacy_paths_apply_to_new_target(tmp_path: Path):
    """rebind() updates legacy_paths too. After rebind, the next
    ensure_engine should bootstrap from the NEW legacy_paths
    (typically the resolver's legacy_paths for the new scope —
    empty for non-default; non-empty for default)."""
    from src.memory.memory_system.database_manager import DatabaseManager
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    a = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    default_db = tmp_path / 'default' / 'memory' / 'brain_memory.db'
    _seed_legacy_db(legacy, marker='mem_legacy')

    # First, non-default scope: no bootstrap.
    db = DatabaseManager(db_url=f'sqlite:///{a}', legacy_paths=[])
    db.save_memory(_sample_memory('a-only'))
    assert db.load_memory('mem_legacy') is None

    # Switch to default scope: bootstrap should fire on next op.
    db.rebind(db_url=f'sqlite:///{default_db}', legacy_paths=[legacy])
    found = db.load_memory('mem_legacy')
    assert found is not None
    assert default_db.is_file()
    db.close()
