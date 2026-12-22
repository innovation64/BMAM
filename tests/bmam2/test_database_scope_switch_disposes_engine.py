"""Phase 6.5c — coordinator wires DB rebind on scope switch.

Asserts that when ``attach_state(scope)`` runs, the coordinator
retargets ``memory_system.db_manager`` to a scope-derived
``data/<scope>/memory/brain_memory.db`` URL via ``rebind()``.
This is what turns the namespace boundary from "policy" into
"physical layout" for the SQLite store.

Per the user's locked rule (start of 6.5c):
  - default scope reads legacy DB once via bootstrap copy
  - non-default scope ignores legacy entirely
  - permanent dual-read is explicitly NOT done

Heavy stores still skipped here:
  - TemporalLobe SQLite (own DB, deferred to a follow-up)
  - FAISS / KG (already migrated by 6.5a/b or pending separate)

Red until 6.5c impl wires the coordinator hook.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_attach_state_rebinds_db_manager_to_scope(tmp_path, monkeypatch):
    """After attach_state('alpha'), memory_system.db_manager must
    point at data/alpha/memory/brain_memory.db, not the legacy
    global path.
    """
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()  # legacy path → attaches 'default'

    # Switch to alpha scope.
    await coord.stop()
    await coord.attach_state('alpha')

    db = coord.memory_system.db_manager
    expected_path = tmp_path / 'alpha' / 'memory' / 'brain_memory.db'
    assert db.db_url == f'sqlite:///{expected_path}', (
        f'expected db_manager rebound to {expected_path}; got {db.db_url}'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_scope_switch_disposes_old_engine(tmp_path, monkeypatch):
    """Engine on the OLD scope must be disposed before the new
    scope takes over. After attach to a different scope, the
    previous scope's engine reference is gone."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    db = coord.memory_system.db_manager

    # Force engine open by issuing a DB op.
    _ = db.engine
    assert db._engine is not None  # noqa: SLF001

    # Now switch scopes.
    await coord.stop()
    await coord.attach_state('beta')

    # After rebind, the engine is disposed (lazy semantics restored).
    assert db._engine is None, (  # noqa: SLF001
        'scope switch must dispose the previous scope\'s engine'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_db_at_attach(tmp_path, monkeypatch):
    """If a pre-Phase-6 brain_memory.db sits at the legacy
    location, the default-scope attach must bootstrap it into
    data/default/memory/ (one-time copy, not dual-read)."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    # Pre-seed a legacy DB with one row, BEFORE constructing
    # the coordinator. Use a fresh DatabaseManager pointed at
    # the legacy path.
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    legacy.parent.mkdir(parents=True, exist_ok=True)
    from src.memory.memory_system.database_manager import DatabaseManager
    from src.memory.memory_item import MemoryItem
    from datetime import datetime
    seed = DatabaseManager(db_url=f'sqlite:///{legacy}')
    seed.save_memory(MemoryItem(
        id='mem_pre6',
        content='pre-Phase-6 memory',
        memory_type='episodic', importance=0.5,
        emotion_tags=[], emotion_intensity=0.0,
        brain_region='hippocampus', consolidation_level=0,
        access_frequency=0, decay_rate=0.1, stress_marker=False,
        timestamp=datetime.now(), last_accessed=datetime.now(),
        last_consolidated=datetime.now(),
        associations=[], source_reliability=1.0, context_tags=[],
        metadata={'user_id': 'default'}, embedding_id='e1',
    ))
    seed.close()

    # Now construct the coordinator. attach_state('default') runs
    # via initialize().
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    db = coord.memory_system.db_manager

    # First DB op fires the bootstrap → new file appears + legacy
    # row is visible.
    found = db.load_memory('mem_pre6')
    assert found is not None
    assert (tmp_path / 'default' / 'memory' / 'brain_memory.db').is_file()
    await coord.stop()


@pytest.mark.asyncio
async def test_non_default_scope_does_not_see_legacy_db(tmp_path, monkeypatch):
    """Non-default scopes must not surface the legacy global DB.
    (Test mirrors the unit-level case but exercised through the
    coordinator's scope switch path.)"""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    # Seed legacy with one row.
    legacy = tmp_path / 'memory' / 'brain_memory.db'
    legacy.parent.mkdir(parents=True, exist_ok=True)
    from src.memory.memory_system.database_manager import DatabaseManager
    from src.memory.memory_item import MemoryItem
    from datetime import datetime
    seed = DatabaseManager(db_url=f'sqlite:///{legacy}')
    seed.save_memory(MemoryItem(
        id='mem_pre6',
        content='legacy',
        memory_type='episodic', importance=0.5,
        emotion_tags=[], emotion_intensity=0.0,
        brain_region='hippocampus', consolidation_level=0,
        access_frequency=0, decay_rate=0.1, stress_marker=False,
        timestamp=datetime.now(), last_accessed=datetime.now(),
        last_consolidated=datetime.now(),
        associations=[], source_reliability=1.0, context_tags=[],
        metadata={'user_id': 'default'}, embedding_id='e1',
    ))
    seed.close()

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alice')

    db = coord.memory_system.db_manager
    # alice scope: no bootstrap, no legacy visibility.
    assert db.load_memory('mem_pre6') is None
    await coord.stop()
