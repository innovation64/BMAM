"""Phase 6.5e.3 — coordinator wires TemporalLobe rebind on scope switch.

Asserts that ``attach_state(scope)`` retargets
``coord.temporal_lobe`` to ``data/<scope>/temporal/temporal_lobe.db``
via ``rebind()``, mirroring 6.5c (DB) and 6.5d (FAISS).

Default scope: legacy data/memory/temporal_lobe.db is bootstrapped
once. Non-default: never reads legacy.

Red until 6.5e.3 impl wires the coordinator hook.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def _seed_legacy_temporal_db(legacy_path: Path):
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(legacy_path)
    conn.execute("""
        CREATE TABLE semantic_memories (
            id TEXT PRIMARY KEY, content TEXT, memory_subtype TEXT,
            timestamp TEXT, entities TEXT, relations TEXT,
            importance REAL, event_time TEXT, embedding BLOB,
            memory_type TEXT, consolidation_level REAL,
            access_count INTEGER, metadata TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE knowledge_graph (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT, predicate TEXT, object TEXT,
            confidence REAL, timestamp TEXT
        )
    """)
    conn.execute(
        """INSERT INTO semantic_memories
           (id, content, memory_subtype, timestamp, importance,
            consolidation_level, access_count)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        ('mem_pre6', 'pre-Phase-6 temporal memory', 'semantic',
         '2026-01-01T00:00:00', 0.7, 0.0, 0),
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_attach_state_rebinds_temporal_lobe_to_scope(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()

    await coord.stop()
    await coord.attach_state('alpha')

    expected = tmp_path / 'alpha' / 'temporal' / 'temporal_lobe.db'
    assert Path(coord.temporal_lobe.db_path) == expected, (
        f'expected temporal_lobe rebound to {expected}; '
        f'got {coord.temporal_lobe.db_path}'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_scope_switch_resets_temporal_lobe_lazy_state(
    tmp_path, monkeypatch,
):
    """After scope switch, ``_persistence_loaded`` must be False
    so the next op against the new scope's DB triggers a fresh
    schema/load — not a stale view from the prior scope."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    tl = coord.temporal_lobe

    # Force load via a persistence op.
    await tl.store_memory('warm-up', importance=0.5)
    assert tl._persistence_loaded is True  # noqa: SLF001

    await coord.stop()
    await coord.attach_state('beta')

    # After rebind, persistence is lazy again on the new scope.
    assert tl._persistence_loaded is False  # noqa: SLF001
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_temporal_db_at_attach(
    tmp_path, monkeypatch,
):
    """If a pre-Phase-6 temporal_lobe.db sits at data/memory/,
    default-scope attach must bootstrap it into
    data/default/temporal/."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    tl = coord.temporal_lobe

    # Trigger bootstrap via a persistence op.
    await tl.store_memory('post-bootstrap', importance=0.5)
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'
    assert new_path.is_file()
    contents = [m.content for m in tl.memories]
    assert 'pre-Phase-6 temporal memory' in contents
    await coord.stop()


@pytest.mark.asyncio
async def test_non_default_scope_does_not_see_legacy_temporal(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alice')
    tl = coord.temporal_lobe

    await tl.store_memory('alice-only', importance=0.5)
    contents = [m.content for m in tl.memories]
    assert 'pre-Phase-6 temporal memory' not in contents
    assert 'alice-only' in contents
    await coord.stop()
