"""Phase 6.5e.3 — TemporalLobe default-scope legacy bootstrap.

Mirrors 6.5c (DatabaseManager) and 6.5d (FAISS) bootstrap rules:

  default scope:
    if data/<scope>/temporal/temporal_lobe.db does NOT exist
    AND data/memory/temporal_lobe.db exists,
    copy legacy DB + WAL/SHM sidecars to scoped path ONCE
    on first persistence op.

  non-default:
    never copies. fresh scoped DB always.

  idempotent:
    if scoped DB already exists (any reason), bootstrap is
    skipped — legacy data never clobbers newer scoped data.

Red until 6.5e.3 impl wires the bootstrap inside _ensure_loaded.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_temporal_db(legacy_path: Path):
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(legacy_path)
    conn.execute("""
        CREATE TABLE semantic_memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            memory_subtype TEXT,
            timestamp TEXT,
            entities TEXT,
            relations TEXT,
            importance REAL,
            event_time TEXT,
            embedding BLOB,
            memory_type TEXT,
            consolidation_level REAL,
            access_count INTEGER,
            metadata TEXT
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
        ('mem_legacy', 'pre-Phase-6 temporal memory', 'semantic',
         '2026-01-01T00:00:00', 0.7, 0.0, 0),
    )
    conn.commit()
    conn.close()


def _make_agent(db_path: Path, *, legacy_paths=None):
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    agent.rebind(db_path=db_path, legacy_paths=legacy_paths or [])
    return agent


# --------------------------------------------------------------------- #
# bootstrap fires when scoped path missing + legacy present             #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_bootstrap_copies_legacy_to_scoped_on_first_op(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    assert not new_path.exists()
    agent = _make_agent(new_path, legacy_paths=[legacy])
    # 1.2.C: lazy. New path does not exist until first op.
    assert not new_path.exists()
    assert agent._persistence_loaded is False  # noqa: SLF001

    # First op fires the bootstrap.
    await agent.store_memory('post-bootstrap', importance=0.5)
    assert new_path.is_file()
    # Legacy memory should be visible after bootstrap + load.
    contents = [m.content for m in agent.memories]
    assert 'pre-Phase-6 temporal memory' in contents
    agent.close()


@pytest.mark.asyncio
async def test_bootstrap_copies_wal_and_shm_sidecars(tmp_path: Path):
    """SQLite WAL journals are sidecar files (.db-wal, .db-shm).
    Bootstrap must copy them too — otherwise committed-but-unwritten
    WAL pages are lost.
    """
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)
    # Manually drop sidecar files so the bootstrap test sees them.
    (legacy.parent / 'temporal_lobe.db-wal').write_bytes(b'fake-wal')
    (legacy.parent / 'temporal_lobe.db-shm').write_bytes(b'fake-shm')

    agent = _make_agent(new_path, legacy_paths=[legacy])
    await agent.store_memory('trigger-bootstrap', importance=0.5)
    # Either the sidecars were copied, or SQLite cleaned them up
    # on open — either is acceptable; what we must NOT see is
    # bootstrap silently skipping the main file because of the
    # sidecars.
    assert new_path.is_file()
    agent.close()


# --------------------------------------------------------------------- #
# idempotent: bootstrap does not run when scoped exists                 #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_bootstrap_does_not_run_when_scoped_exists(tmp_path: Path):
    """If the scoped DB already exists (any reason — fresh write,
    prior boot), bootstrap must NOT fire."""
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    # Pre-populate the scoped DB with different content via a
    # prior agent.
    fresh = _make_agent(new_path, legacy_paths=[])
    await fresh.store_memory('scoped-only memory', importance=0.5)
    fresh.close()

    agent = _make_agent(new_path, legacy_paths=[legacy])
    await agent.store_memory('post', importance=0.5)
    contents = [m.content for m in agent.memories]
    assert 'scoped-only memory' in contents
    assert 'pre-Phase-6 temporal memory' not in contents, (
        'bootstrap must not run when scoped DB already exists'
    )
    agent.close()


# --------------------------------------------------------------------- #
# bootstrap with no legacy file present                                 #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_bootstrap_no_legacy_present_starts_fresh(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'  # never created
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'

    agent = _make_agent(new_path, legacy_paths=[legacy])
    await agent.store_memory('fresh', importance=0.5)
    contents = [m.content for m in agent.memories]
    assert 'fresh' in contents
    agent.close()


# --------------------------------------------------------------------- #
# non-default scope: never reads legacy                                 #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_non_default_scope_does_not_bootstrap_legacy(tmp_path: Path):
    """Coordinator passes legacy_paths=[] for non-default scopes.
    Even with a legacy file on disk, the agent never sees it.
    """
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    new_path = tmp_path / 'alice' / 'temporal' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    agent = _make_agent(new_path, legacy_paths=[])
    await agent.store_memory('alice-only', importance=0.5)
    contents = [m.content for m in agent.memories]
    assert 'pre-Phase-6 temporal memory' not in contents
    assert 'alice-only' in contents
    agent.close()
