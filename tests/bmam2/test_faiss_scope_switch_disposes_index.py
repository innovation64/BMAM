"""Phase 6.5d — coordinator wires FAISS rebind on scope switch.

Asserts that ``attach_state(scope)`` retargets
``memory_system.vector_db`` to a scope-derived
``data/<scope>/vector/faiss.index`` URL via ``rebind()``,
mirroring the 6.5c pattern for DatabaseManager.

Default scope: legacy data/memory/memory_vectors.index (and its
sidecar) is bootstrapped into data/default/vector/ once.
Non-default: never reads legacy.

Heavy stores still skipped here:
  - TemporalLobe SQLite (own DB, deferred to 6.5e+)
  - KV memory store / PersonaMemory (6.5e)

Red until 6.5d impl wires the coordinator hook.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest


def _vec(dimension: int = 16, seed: int = 0) -> np.ndarray:
    """Random unit-magnitude embedding of the requested dimension."""
    rng = np.random.default_rng(seed)
    return rng.standard_normal(dimension).astype(np.float32)


def _vec_for(vec_db, seed: int = 0) -> np.ndarray:
    """Build an embedding sized to whatever the running vector_db
    expects (real coordinator uses dim=1536 by default)."""
    return _vec(dimension=vec_db.dimension, seed=seed)


@pytest.mark.asyncio
async def test_attach_state_rebinds_vector_db_to_scope(tmp_path, monkeypatch):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()

    await coord.stop()
    await coord.attach_state('alpha')

    vec = coord.memory_system.vector_db
    expected = tmp_path / 'alpha' / 'vector' / 'faiss.index'
    assert Path(vec.index_path) == expected, (
        f'expected vector_db rebound to {expected}; got {vec.index_path}'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_scope_switch_disposes_old_index(tmp_path, monkeypatch):
    """Engine on the OLD scope must be disposed before the new
    scope takes over. After attach to a different scope, the
    previous scope's _index reference is gone."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    vec = coord.memory_system.vector_db

    # Force load by issuing a vector op.
    vec.add_vector('warm', _vec_for(vec, seed=1))
    assert vec._loaded is True  # noqa: SLF001
    assert vec._index is not None  # noqa: SLF001

    await coord.stop()
    await coord.attach_state('beta')

    # After rebind, the index is disposed (lazy semantics restored).
    assert vec._loaded is False  # noqa: SLF001
    assert vec._index is None  # noqa: SLF001
    # The old scope's mappings are gone.
    assert 'warm' not in vec.reverse_mapping
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_index_at_attach(
    tmp_path, monkeypatch,
):
    """If a pre-Phase-6 memory_vectors.index sits at
    data/memory/, the default-scope attach must bootstrap it
    into data/default/vector/ (one-time copy)."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    # Pre-seed a legacy index BEFORE constructing the coordinator.
    # Use the dimension the running coordinator's vector_db will
    # use (default 1536 for OpenAI embeddings); a mismatched
    # dimension would be discarded by the FAISS load path.
    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    legacy.parent.mkdir(parents=True, exist_ok=True)
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    seed = FAISSVectorDatabase(dimension=1536, index_path=str(legacy))
    seed.add_vector('vec_pre6', _vec(dimension=1536, seed=1))
    seed.save_index()
    seed.close()

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    vec = coord.memory_system.vector_db

    # First vector op fires the bootstrap.
    vec.search(_vec_for(vec, seed=1), k=1)
    new_path = tmp_path / 'default' / 'vector' / 'faiss.index'
    assert new_path.is_file()
    assert 'vec_pre6' in vec.reverse_mapping
    await coord.stop()


@pytest.mark.asyncio
async def test_non_default_scope_does_not_see_legacy_index(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy = tmp_path / 'memory' / 'memory_vectors.index'
    legacy.parent.mkdir(parents=True, exist_ok=True)
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    seed = FAISSVectorDatabase(dimension=1536, index_path=str(legacy))
    seed.add_vector('vec_pre6', _vec(dimension=1536, seed=1))
    seed.save_index()
    seed.close()

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alice')
    vec = coord.memory_system.vector_db

    # alice scope: no bootstrap. Even after a vector op the
    # legacy memory_id is invisible.
    vec.add_vector('vec_alice', _vec_for(vec, seed=2))
    assert 'vec_pre6' not in vec.reverse_mapping
    assert 'vec_alice' in vec.reverse_mapping
    await coord.stop()
