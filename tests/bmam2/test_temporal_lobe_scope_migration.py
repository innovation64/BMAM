"""Phase 6.5e.3 — TemporalLobeAgent SQLite scope migration.

Locks the scoped layout the user pinned at the start of 6.5e.3:

  new layout       data/<scope>/temporal/temporal_lobe.db
                   + .db-wal / .db-shm sidecars (when present)
  legacy default   data/memory/temporal_lobe.db (+ sidecars)

Default scope behaviour: one-time bootstrap copy on first
persistence op (NOT permanent dual-read; SQLite's pattern from
6.5c applies here too). Non-default scopes only see their own
scoped path.

Phase 1.2.C already made TemporalLobeAgent persistence lazy, so
6.5e.3 only adds the legacy bootstrap inside ``_ensure_loaded``
— the rebind plumbing was already in place.

Red until 6.5e.3 impl wires the bootstrap.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_temporal_db(legacy_path: Path):
    """Pre-populate a legacy temporal_lobe.db with one memory row.
    Schema mirrors what TemporalLobeAgent._init_database creates.
    """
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
# resolver: 'temporal' store + legacy mapping                           #
# --------------------------------------------------------------------- #

def test_resolver_temporal_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.store_root('temporal') == tmp_path / 'alpha' / 'temporal'


def test_resolver_default_legacy_path_for_temporal(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('temporal', 'temporal_lobe.db')
    assert tmp_path / 'memory' / 'temporal_lobe.db' in legacy


def test_resolver_non_default_no_temporal_legacy(tmp_path: Path):
    for scope in ('alpha', 'user_42'):
        resolver = ScopePathResolver(tmp_path, scope=scope)
        assert resolver.legacy_paths('temporal', 'temporal_lobe.db') == []


# --------------------------------------------------------------------- #
# scoped path layout                                                    #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_writes_to_scoped_path(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    db_path = resolver.path_for('temporal', 'temporal_lobe.db')
    agent = _make_agent(db_path, legacy_paths=[])
    await agent.store_memory('alpha-only', importance=0.5)
    assert db_path.is_file()


@pytest.mark.asyncio
async def test_cross_scope_isolation(tmp_path: Path):
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'temporal', 'temporal_lobe.db',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'temporal', 'temporal_lobe.db',
    )
    agent_a = _make_agent(a, legacy_paths=[])
    await agent_a.store_memory('alpha-only memory', importance=0.5)
    agent_a.close()

    agent_b = _make_agent(b, legacy_paths=[])
    await agent_b.store_memory('beta-only memory', importance=0.5)
    contents = [m.content for m in agent_b.memories]
    assert 'alpha-only memory' not in contents
    assert 'beta-only memory' in contents
    agent_b.close()


# --------------------------------------------------------------------- #
# rebind() retargets without loading                                    #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_rebind_to_scoped_path_does_not_load_until_op(tmp_path: Path):
    """Phase 1.2.C's lazy invariant must survive 6.5e.3."""
    initial = tmp_path / 'tmp.db'
    new_path = tmp_path / 'beta' / 'temporal' / 'temporal_lobe.db'
    agent = _make_agent(initial, legacy_paths=[])
    await agent.store_memory('initial', importance=0.5)

    agent.rebind(db_path=new_path, legacy_paths=[])
    assert not new_path.exists()
    assert agent._persistence_loaded is False  # noqa: SLF001
    assert all(m.content != 'initial' for m in agent.memories)
    agent.close()


@pytest.mark.asyncio
async def test_rebind_with_legacy_paths_for_default(tmp_path: Path):
    """rebind() accepts legacy_paths; consumed by ``_ensure_loaded``
    to bootstrap the scoped path from the legacy file once."""
    legacy = tmp_path / 'memory' / 'temporal_lobe.db'
    new_path = tmp_path / 'default' / 'temporal' / 'temporal_lobe.db'
    _seed_legacy_temporal_db(legacy)

    initial = tmp_path / 'tmp.db'
    agent = _make_agent(initial, legacy_paths=[])
    agent.rebind(db_path=new_path, legacy_paths=[legacy])
    # First op fires bootstrap.
    await agent.store_memory('post-bootstrap', importance=0.5)
    assert new_path.is_file()
    contents = [m.content for m in agent.memories]
    assert 'pre-Phase-6 temporal memory' in contents
    assert 'post-bootstrap' in contents
    agent.close()
