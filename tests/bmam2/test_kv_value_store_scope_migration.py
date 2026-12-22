"""Phase 6.5e.5 — KV ValueStore SQLite scope migration.

Mirrors 6.5e.5 short-term flow:

  new layout       data/<scope>/kv/kv_value_store.db
                   + .db-wal / .db-shm sidecars (when present)
  legacy default   data/memory/kv_value_store.db (+ sidecars)

Default scope: one-time bootstrap on first persistence op.
Non-default scopes ignore legacy.

Phase 1.2.D2 already made KV ValueStore lazy; 6.5e.5 only adds
the legacy bootstrap inside ``_ensure_loaded``.

Red until 6.5e.5 impl wires the bootstrap.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_kv_db(legacy_path: Path):
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(legacy_path)
    conn.execute('''
        CREATE TABLE memory_values (
            memory_id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            details TEXT,
            source_reliability REAL DEFAULT 1.0,
            importance REAL DEFAULT 0.5,
            emotion_intensity REAL DEFAULT 0.0,
            created_at TEXT,
            last_accessed TEXT,
            access_count INTEGER DEFAULT 0
        )
    ''')
    conn.execute(
        'INSERT INTO memory_values VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        ('mem_legacy', 'pre-Phase-6 kv content',
         json.dumps({'tag': 'legacy'}),
         1.0, 0.7, 0.0,
         '2026-01-01T00:00:00', '2026-01-01T00:00:00', 0),
    )
    conn.commit()
    conn.close()


def _make_store(db_path: Path, *, legacy_paths=None):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(db_path))
    store.rebind(db_path=str(db_path), legacy_paths=legacy_paths or [])
    return store


# --------------------------------------------------------------------- #
# resolver                                                              #
# --------------------------------------------------------------------- #

def test_resolver_kv_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.store_root('kv') == tmp_path / 'alpha' / 'kv'


def test_resolver_default_legacy_path_for_kv(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('kv', 'kv_value_store.db')
    assert tmp_path / 'memory' / 'kv_value_store.db' in legacy


def test_resolver_non_default_no_kv_legacy(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.legacy_paths('kv', 'kv_value_store.db') == []


# --------------------------------------------------------------------- #
# scoped path layout + isolation                                        #
# --------------------------------------------------------------------- #

def test_writes_to_scoped_path(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    db_path = resolver.path_for('kv', 'kv_value_store.db')
    store = _make_store(db_path, legacy_paths=[])
    store.store_value('m1', 'content', importance=0.5)
    assert db_path.is_file()
    store.close()


def test_cross_scope_isolation(tmp_path: Path):
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'kv', 'kv_value_store.db',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'kv', 'kv_value_store.db',
    )
    store_a = _make_store(a, legacy_paths=[])
    store_a.store_value('m_alpha', 'alpha-only', importance=0.5)
    store_a.close()

    store_b = _make_store(b, legacy_paths=[])
    assert store_b.retrieve_value('m_alpha') is None
    store_b.store_value('m_beta', 'beta-only', importance=0.5)
    assert store_b.retrieve_value('m_beta') is not None
    store_b.close()


# --------------------------------------------------------------------- #
# bootstrap                                                             #
# --------------------------------------------------------------------- #

def test_default_scope_bootstraps_legacy_at_first_op(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'kv_value_store.db'
    new_path = tmp_path / 'default' / 'kv' / 'kv_value_store.db'
    _seed_legacy_kv_db(legacy)

    assert not new_path.exists()
    store = _make_store(new_path, legacy_paths=[legacy])
    # Lazy: no file yet.
    assert not new_path.exists()
    # First op fires bootstrap.
    store.store_value('m_post', 'after bootstrap', importance=0.5)
    assert new_path.is_file()
    assert store.retrieve_value('mem_legacy') is not None
    store.close()


def test_bootstrap_does_not_run_when_scoped_exists(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'kv_value_store.db'
    new_path = tmp_path / 'default' / 'kv' / 'kv_value_store.db'
    _seed_legacy_kv_db(legacy)

    # Pre-populate scoped DB.
    fresh = _make_store(new_path, legacy_paths=[])
    fresh.store_value('m_scoped', 'scoped-only', importance=0.5)
    fresh.close()

    store = _make_store(new_path, legacy_paths=[legacy])
    store.store_value('m_post', 'after', importance=0.5)
    assert store.retrieve_value('m_scoped') is not None
    assert store.retrieve_value('mem_legacy') is None, (
        'bootstrap must not run when scoped DB already exists'
    )
    store.close()


def test_non_default_scope_does_not_bootstrap_legacy(tmp_path: Path):
    legacy = tmp_path / 'memory' / 'kv_value_store.db'
    new_path = tmp_path / 'alice' / 'kv' / 'kv_value_store.db'
    _seed_legacy_kv_db(legacy)

    store = _make_store(new_path, legacy_paths=[])
    store.store_value('m_alice', 'alice-only', importance=0.5)
    assert store.retrieve_value('mem_legacy') is None
    assert store.retrieve_value('m_alice') is not None
    store.close()


# --------------------------------------------------------------------- #
# coordinator integration                                               #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_attach_state_rebinds_kv_value_store_to_scope(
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

    expected = tmp_path / 'alpha' / 'kv' / 'kv_value_store.db'
    actual = Path(coord.kv_memory_store.value_store.db_path)
    assert actual == expected, (
        f'expected kv_memory_store.value_store rebound to {expected}; '
        f'got {actual}'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_kv_db(tmp_path, monkeypatch):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy = tmp_path / 'memory' / 'kv_value_store.db'
    _seed_legacy_kv_db(legacy)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    vs = coord.kv_memory_store.value_store
    vs.store_value('m_post', 'post', importance=0.5)
    new_path = tmp_path / 'default' / 'kv' / 'kv_value_store.db'
    assert new_path.is_file()
    assert vs.retrieve_value('mem_legacy') is not None
    await coord.stop()
