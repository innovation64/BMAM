"""Phase 6.5e.5 — ShortTermMemoryAgent SQLite scope migration.

Mirrors 6.5c (DB) / 6.5d (FAISS) / 6.5e.3 (TemporalLobe):

  new layout       data/<scope>/working/working_memory.db
                   + .db-wal / .db-shm sidecars (when present)
  legacy default   data/memory/working_memory.db (+ sidecars)

Default scope: one-time bootstrap copy on first persistence op
(not permanent dual-read). Non-default scopes only see their
own scoped path.

Phase 1.2.D1 already made ShortTermMemoryAgent persistence
lazy, so 6.5e.5 only adds the legacy bootstrap inside
``_ensure_loaded`` — the rebind plumbing was already in place.

Red until 6.5e.5 impl wires the bootstrap.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_working_db(legacy_path: Path):
    """Pre-populate a legacy working_memory.db with one cache row."""
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(legacy_path)
    conn.execute('''
        CREATE TABLE query_cache (
            query_hash TEXT PRIMARY KEY,
            query TEXT NOT NULL,
            result TEXT NOT NULL,
            confidence REAL,
            match_type TEXT,
            created_at TEXT,
            last_accessed TEXT,
            access_count INTEGER DEFAULT 1
        )
    ''')
    import json
    conn.execute(
        'INSERT INTO query_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        ('h_legacy', 'legacy_q',
         json.dumps({'items': [], 'confidence': 0.5}),
         0.5, 'exact',
         '2026-01-01T00:00:00', '2026-01-01T00:00:00', 1),
    )
    conn.commit()
    conn.close()


def _make_agent(persist_path: Path, *, legacy_paths=None):
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent.rebind(persist_path=str(persist_path), legacy_paths=legacy_paths or [])
    return agent


# --------------------------------------------------------------------- #
# resolver                                                              #
# --------------------------------------------------------------------- #

def test_resolver_working_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.store_root('working') == tmp_path / 'alpha' / 'working'


def test_resolver_default_legacy_path_for_working(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('working', 'working_memory.db')
    assert tmp_path / 'memory' / 'working_memory.db' in legacy


def test_resolver_non_default_no_working_legacy(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.legacy_paths('working', 'working_memory.db') == []


# --------------------------------------------------------------------- #
# scoped path layout                                                    #
# --------------------------------------------------------------------- #

def test_writes_to_scoped_path(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    db_path = resolver.path_for('working', 'working_memory.db')
    agent = _make_agent(db_path, legacy_paths=[])
    agent._save_to_cache('h1', 'q', {'k': 'v'}, 0.9, 'exact')
    assert db_path.is_file()
    agent.close()


def test_cross_scope_isolation(tmp_path: Path):
    """A's writes go to A's DB only; a fresh agent on B's path
    sees no A entries. We open a NEW agent on each side after
    writes so the lazy ``_load_query_cache`` populates the
    in-memory dict from disk (writes themselves don't touch the
    in-memory dict — that's a save-side optimisation in
    ``_fast_query``)."""
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'working', 'working_memory.db',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'working', 'working_memory.db',
    )
    agent_a = _make_agent(a, legacy_paths=[])
    agent_a._save_to_cache('alpha_only', 'qa', {'k': 'v'}, 0.9, 'exact')
    agent_a.close()

    agent_b = _make_agent(b, legacy_paths=[])
    agent_b._save_to_cache('beta_only', 'qb', {'k': 'v'}, 0.9, 'exact')
    agent_b.close()

    # Fresh reader on B's path: should see beta_only, not alpha_only.
    reader_b = _make_agent(b, legacy_paths=[])
    reader_b._ensure_loaded()
    assert 'alpha_only' not in reader_b.query_cache
    assert 'beta_only' in reader_b.query_cache
    reader_b.close()


# --------------------------------------------------------------------- #
# bootstrap on default scope                                            #
# --------------------------------------------------------------------- #

def test_default_scope_bootstraps_legacy_at_first_op(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'working_memory.db'
    new_path = tmp_path / 'default' / 'working' / 'working_memory.db'
    _seed_legacy_working_db(legacy)

    assert not new_path.exists()
    agent = _make_agent(new_path, legacy_paths=[legacy])
    # 1.2.D1 lazy: file does not exist until first op.
    assert not new_path.exists()

    # First op fires bootstrap + load.
    agent._ensure_loaded()
    assert new_path.is_file()
    # Legacy entry visible in the loaded query_cache.
    assert 'h_legacy' in agent.query_cache
    agent.close()


def test_bootstrap_does_not_run_when_scoped_exists(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'working_memory.db'
    new_path = tmp_path / 'default' / 'working' / 'working_memory.db'
    _seed_legacy_working_db(legacy)

    # Pre-populate scoped DB with different content.
    fresh = _make_agent(new_path, legacy_paths=[])
    fresh._save_to_cache('h_scoped', 'qs', {'k': 'v'}, 0.5, 'exact')
    fresh.close()

    agent = _make_agent(new_path, legacy_paths=[legacy])
    # First op triggers ensure_loaded — legacy bootstrap MUST NOT
    # run because new_path already exists.
    agent._ensure_loaded()
    assert 'h_scoped' in agent.query_cache
    assert 'h_legacy' not in agent.query_cache, (
        'bootstrap must not run when scoped DB already exists'
    )
    agent.close()


def test_non_default_scope_does_not_bootstrap_legacy(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'working_memory.db'
    new_path = tmp_path / 'alice' / 'working' / 'working_memory.db'
    _seed_legacy_working_db(legacy)

    agent = _make_agent(new_path, legacy_paths=[])
    agent._save_to_cache('h_alice', 'qa', {'k': 'v'}, 0.5, 'exact')
    # Fresh reader: legacy invisible, alice's row visible.
    reader = _make_agent(new_path, legacy_paths=[])
    reader._ensure_loaded()
    assert 'h_legacy' not in reader.query_cache
    assert 'h_alice' in reader.query_cache
    agent.close()
    reader.close()


# --------------------------------------------------------------------- #
# coordinator integration                                               #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_attach_state_rebinds_short_term_memory_to_scope(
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

    expected = tmp_path / 'alpha' / 'working' / 'working_memory.db'
    assert Path(coord.short_term_memory.persist_path) == expected, (
        f'expected short_term_memory rebound to {expected}; '
        f'got {coord.short_term_memory.persist_path}'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_short_term_db(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy = tmp_path / 'memory' / 'working_memory.db'
    _seed_legacy_working_db(legacy)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    stm = coord.short_term_memory
    # First op triggers bootstrap + load_query_cache.
    stm._ensure_loaded()
    new_path = tmp_path / 'default' / 'working' / 'working_memory.db'
    assert new_path.is_file()
    assert 'h_legacy' in stm.query_cache
    await coord.stop()
