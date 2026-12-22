"""Phase 6.5d — FAISS default-scope legacy bootstrap.

Mirrors 6.5c's DatabaseManager bootstrap rule for FAISS:

  default scope:
    if data/default/vector/faiss.index does NOT exist
    AND data/memory/memory_vectors.index exists,
    copy legacy index + sidecar to scoped path ONCE
    on first vector op.

  non-default:
    never copies. fresh scoped index always.

  idempotent:
    if scoped index already exists (any reason), bootstrap is
    skipped — legacy data never clobbers newer scoped data.

Red until 6.5d impl wires the bootstrap inside _ensure_loaded.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from src.coordination.scope_paths import ScopePathResolver


def _vec(dimension: int = 16, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(dimension).astype(np.float32)


def _seed_legacy_faiss(legacy_index_path: Path, *, marker: str = 'vec_legacy'):
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy_index_path.parent.mkdir(parents=True, exist_ok=True)
    db = FAISSVectorDatabase(dimension=16, index_path=str(legacy_index_path))
    db.add_vector(marker, _vec(seed=1))
    db.save_index()
    db.close()


# --------------------------------------------------------------------- #
# bootstrap fires when scoped path missing + legacy present             #
# --------------------------------------------------------------------- #

def test_bootstrap_copies_legacy_to_scoped_on_first_op(tmp_path: Path):
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'
    _seed_legacy_faiss(legacy)

    assert not new_path.exists()
    db = FAISSVectorDatabase(
        dimension=16, index_path=str(new_path),
        legacy_paths=[legacy],
    )
    # Construction stays I/O-free (1.2.B contract preserved).
    assert not new_path.exists()
    assert db._index is None  # noqa: SLF001

    # First op fires the bootstrap.
    db.search(_vec(seed=1), k=1)
    assert new_path.is_file()
    # Legacy memory_id should be visible in mappings.
    assert 'vec_legacy' in db.reverse_mapping
    db.close()


def test_bootstrap_copies_sidecar_too(tmp_path: Path):
    """The mappings sidecar must travel with the index — without
    it the FAISS file has vectors but no memory_id mapping."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'
    _seed_legacy_faiss(legacy)
    legacy_sidecar = legacy.parent / 'memory_vectors_mappings.json'
    assert legacy_sidecar.is_file()

    db = FAISSVectorDatabase(
        dimension=16, index_path=str(new_path),
        legacy_paths=[legacy],
    )
    db.search(_vec(seed=1), k=1)
    new_sidecar = new_path.parent / 'faiss_mappings.json'
    assert new_sidecar.is_file(), (
        f'expected sidecar to be copied to {new_sidecar}; '
        f'directory: {list(new_path.parent.iterdir())}'
    )
    db.close()


# --------------------------------------------------------------------- #
# idempotent: bootstrap does not run when scoped exists                 #
# --------------------------------------------------------------------- #

def test_bootstrap_does_not_run_when_scoped_exists(tmp_path: Path):
    """If the scoped index already exists (any reason — fresh
    write, prior boot), bootstrap must NOT fire — clobbering
    newer data with legacy state would be a data-loss event.
    """
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'
    _seed_legacy_faiss(legacy, marker='vec_legacy')

    # Pre-populate the scoped path with different content.
    fresh = FAISSVectorDatabase(dimension=16, index_path=str(new_path))
    fresh.add_vector('vec_scoped_only', _vec(seed=2))
    fresh.save_index()
    fresh.close()

    db = FAISSVectorDatabase(
        dimension=16, index_path=str(new_path),
        legacy_paths=[legacy],
    )
    db.search(_vec(seed=1), k=1)
    # scoped data preserved; legacy data NOT merged in.
    assert 'vec_scoped_only' in db.reverse_mapping
    assert 'vec_legacy' not in db.reverse_mapping, (
        'bootstrap must not run when scoped path already exists'
    )
    db.close()


# --------------------------------------------------------------------- #
# bootstrap with no legacy file present                                 #
# --------------------------------------------------------------------- #

def test_bootstrap_no_legacy_present_starts_fresh(tmp_path: Path):
    """legacy_paths can list non-existent paths — bootstrap is
    best-effort and silently produces a fresh empty index."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'  # doesn't exist
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'

    db = FAISSVectorDatabase(
        dimension=16, index_path=str(new_path),
        legacy_paths=[legacy],
    )
    db.add_vector('vec_fresh', _vec(seed=3))
    db.save_index()
    assert 'vec_fresh' in db.reverse_mapping
    db.close()


# --------------------------------------------------------------------- #
# non-default scope: never reads legacy                                 #
# --------------------------------------------------------------------- #

def test_non_default_scope_does_not_bootstrap_legacy(tmp_path: Path):
    """A non-default scope's resolver returns ``[]`` for
    ``legacy_paths('vector', ...)``. Even if a legacy index is
    on disk, the manager never sees it."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    new_path = tmp_path / 'alice' / 'vector' / 'faiss.index'
    _seed_legacy_faiss(legacy, marker='vec_legacy')

    db = FAISSVectorDatabase(
        dimension=16, index_path=str(new_path),
        legacy_paths=[],  # non-default: empty list
    )
    db.add_vector('vec_alice', _vec(seed=4))
    db.save_index()
    # Legacy invisible.
    assert 'vec_legacy' not in db.reverse_mapping
    assert 'vec_alice' in db.reverse_mapping
    db.close()
