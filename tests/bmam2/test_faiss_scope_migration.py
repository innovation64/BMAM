"""Phase 6.5d — FAISSVectorDatabase scope path migration.

Locks the scoped layout the user pinned at the start of 6.5d:

  new layout       data/<scope>/vector/faiss.index
                   data/<scope>/vector/faiss_mappings.json (sidecar)
  legacy default   data/memory/memory_vectors.index
                   data/memory/memory_vectors_mappings.json

Default scope behaviour is one-time bootstrap copy (NOT permanent
dual-read; SQLite's pattern from 6.5c applies here too).
Non-default scopes only see their own scoped path.

Phase 1.2.B already made FAISSVectorDatabase lazy with respect
to ``faiss.read_index``, so 6.5d only adds the legacy bootstrap
inside ``_ensure_loaded`` — the rebind plumbing was already in
place.

Red until 6.5d impl wires the bootstrap.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _vec(dimension: int = 16, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(dimension).astype(np.float32)


def _seed_legacy_faiss(legacy_index_path: Path, *, marker: str = 'vec_legacy'):
    """Pre-populate a legacy index + sidecar at the given path.
    Used by tests that simulate a pre-Phase-6 layout on disk
    before constructing a 6.5d-aware FAISSVectorDatabase."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy_index_path.parent.mkdir(parents=True, exist_ok=True)
    db = FAISSVectorDatabase(dimension=16, index_path=str(legacy_index_path))
    db.add_vector(marker, _vec(seed=1))
    db.save_index()
    db.close()


# --------------------------------------------------------------------- #
# resolver: 'vector' store + legacy mapping                             #
# --------------------------------------------------------------------- #

def test_resolver_publishes_vector_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.store_root('vector') == tmp_path / 'alpha' / 'vector'


def test_resolver_publishes_legacy_vector_path_for_default(tmp_path: Path):
    """Per the new resolver entry, default-scope
    ``legacy_paths('vector', 'memory_vectors.index')`` returns
    the historical ``data/memory/memory_vectors.index`` location.
    """
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('vector', 'memory_vectors.index')
    assert tmp_path / 'memory' / 'memory_vectors.index' in legacy


def test_resolver_non_default_has_no_legacy_vector_paths(tmp_path: Path):
    for scope in ('alpha', 'user_42'):
        resolver = ScopePathResolver(tmp_path, scope=scope)
        assert resolver.legacy_paths('vector', 'memory_vectors.index') == []


# --------------------------------------------------------------------- #
# scoped path layout                                                    #
# --------------------------------------------------------------------- #

def test_writes_to_scoped_path(tmp_path: Path):
    """Vector DB constructed against ``resolver.path_for('vector',
    'faiss.index')`` writes index + sidecar under
    data/<scope>/vector/."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    index_path = resolver.path_for('vector', 'faiss.index')
    db = FAISSVectorDatabase(dimension=16, index_path=str(index_path))
    db.add_vector('vec_a', _vec(seed=2))
    db.save_index()
    assert index_path.is_file()
    sidecar = index_path.parent / 'faiss_mappings.json'
    assert sidecar.is_file()
    db.close()


def test_cross_scope_isolation(tmp_path: Path):
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    a = ScopePathResolver(tmp_path, scope='alpha').path_for('vector', 'faiss.index')
    b = ScopePathResolver(tmp_path, scope='beta').path_for('vector', 'faiss.index')

    db_a = FAISSVectorDatabase(dimension=16, index_path=str(a))
    db_a.add_vector('vec_alpha', _vec(seed=3))
    db_a.save_index()
    db_a.close()

    db_b = FAISSVectorDatabase(dimension=16, index_path=str(b))
    # Lazy: load on first op.
    assert 'vec_alpha' not in db_b.reverse_mapping
    db_b.add_vector('vec_beta', _vec(seed=4))
    # Even after force-loading B, A's vector is invisible.
    assert 'vec_alpha' not in db_b.reverse_mapping
    db_b.close()


# --------------------------------------------------------------------- #
# rebind() across scopes                                                #
# --------------------------------------------------------------------- #

def test_rebind_to_scoped_path_does_not_load_until_op(tmp_path: Path):
    """Phase 1.2.B's lazy invariant must survive 6.5d. After
    rebind, the new index file should not exist until a vector
    op fires."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    initial = tmp_path / 'tmp.index'
    db = FAISSVectorDatabase(dimension=16, index_path=str(initial))
    db.add_vector('initial', _vec(seed=1))
    db.save_index()

    new_path = tmp_path / 'beta' / 'vector' / 'faiss.index'
    db.rebind(index_path=str(new_path), legacy_paths=[])
    assert not new_path.exists()
    assert db._index is None  # noqa: SLF001
    assert db._loaded is False  # noqa: SLF001

    db.add_vector('beta_only', _vec(seed=5))
    db.save_index()
    assert new_path.is_file()
    # Initial scope's vector is gone (rebind cleared mappings).
    assert 'initial' not in db.reverse_mapping
    db.close()


def test_rebind_with_legacy_paths_for_6_5d(tmp_path: Path):
    """rebind() accepts legacy_paths; consumed by ``_ensure_loaded``
    to bootstrap the scoped path from the legacy file once."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'
    _seed_legacy_faiss(legacy, marker='vec_legacy_via_rebind')

    # Construct against an unrelated path, then rebind to default
    # scope with legacy fallback.
    db = FAISSVectorDatabase(dimension=16, index_path=str(tmp_path / 'tmp.index'))
    db.rebind(index_path=str(new_path), legacy_paths=[legacy])
    # First op fires bootstrap.
    db.search(_vec(seed=1), k=1)
    assert new_path.is_file()
    assert 'vec_legacy_via_rebind' in db.reverse_mapping
    db.close()
