"""Phase 1.2.B — FAISSVectorDatabase lazy load.

Locks the contract that FAISSVectorDatabase construction is
I/O-free with respect to ``faiss.read_index`` and the
embedding-cost-equivalent of allocating/loading the FAISS index
itself. Until 1.2.B lands, ``__init__`` calls ``load_index()``
eagerly — for a populated production index that can be 100MB+
of disk read on every coordinator construction.

Phase 1.2.B mirrors 1.2.A's DatabaseManager pattern:

  - ``__init__`` stores config (dimension, index_path) and
    creates cheap data structures (mapping dicts, lock).
  - The FAISS index itself is created/read lazily by
    ``_ensure_loaded()`` on first vector op (add/search/etc).
  - ``index`` property transparently calls ``_ensure_loaded``
    so legacy callers (``db.index.ntotal``,
    ``db.index.add(...)``) keep working.
  - ``close()`` / ``dispose()`` releases the index and resets
    to the lazy state. Idempotent.
  - ``rebind(index_path, legacy_paths=...)`` swaps the path
    target without loading anything (full path migration is
    Phase 6.5d).

Out of scope for 1.2.B:
  - data/<scope>/vector/ path layout (that's 6.5d)
  - retrieval semantics (no behaviour changes)
  - DatabaseManager / TemporalLobe / KV / persona

Red until 1.2.B impl lands.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _new_db(tmp_path: Path, *, dimension: int = 16):
    """Construct a FAISS DB pointed at tmp_path with a small
    dimension so tests stay fast."""
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    index_path = tmp_path / 'vec.index'
    return FAISSVectorDatabase(dimension=dimension, index_path=str(index_path)), index_path


def _vec(dimension: int = 16, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(dimension).astype(np.float32)


# --------------------------------------------------------------------- #
# Construction is I/O-free                                              #
# --------------------------------------------------------------------- #

def test_construction_does_not_create_index_object(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    assert db._index is None  # noqa: SLF001
    assert db._loaded is False  # noqa: SLF001


def test_construction_does_not_create_index_file(tmp_path: Path):
    """No file at index_path after construction. Phase 1.2.B says
    the manager is allowed to mkdir its parent (cheap, idempotent)
    but must not write the index file itself."""
    db, index_path = _new_db(tmp_path)
    assert not index_path.exists(), (
        f'__init__ must not create the index file; found {index_path}'
    )


def test_construction_does_not_call_faiss_read_index(tmp_path: Path, monkeypatch):
    """Pre-seed an index file so that an eager load WOULD see it.
    Then track that ``faiss.read_index`` was not called during
    ``__init__``.
    """
    import faiss
    # Seed an index at the same path we'll construct against.
    seed_path = tmp_path / 'vec.index'
    faiss.write_index(faiss.IndexFlatIP(16), str(seed_path))
    assert seed_path.exists()

    calls = []
    real_read = faiss.read_index

    def _spy(path, *a, **kw):
        calls.append(path)
        return real_read(path, *a, **kw)

    monkeypatch.setattr(faiss, 'read_index', _spy)

    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    FAISSVectorDatabase(dimension=16, index_path=str(seed_path))
    assert calls == [], (
        f'FAISSVectorDatabase __init__ called faiss.read_index; '
        f'must defer until first vector op. calls={calls}'
    )


def test_construction_creates_lock_and_empty_mappings(tmp_path: Path):
    """Lock and mapping dicts stay eager — they are Python
    primitives with no I/O cost, and external callers may grab
    them before any vector op."""
    db, _ = _new_db(tmp_path)
    assert db.lock is not None
    assert db.id_mapping == {}
    assert db.reverse_mapping == {}
    assert db.user_id_mapping == {}


# --------------------------------------------------------------------- #
# First op triggers load                                                #
# --------------------------------------------------------------------- #

def test_first_add_vector_triggers_load(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    assert db._index is None  # noqa: SLF001
    db.add_vector('mem_1', _vec())
    assert db._index is not None  # noqa: SLF001
    assert db._loaded is True  # noqa: SLF001


def test_first_search_triggers_load(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    # Empty search returns no results, but must still load.
    db.search(_vec(), k=1)
    assert db._loaded is True  # noqa: SLF001


def test_index_property_triggers_load(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    assert db._index is None  # noqa: SLF001
    _ = db.index
    assert db._index is not None  # noqa: SLF001


def test_first_op_reads_existing_index(tmp_path: Path):
    """If an index file exists at index_path, the first op must
    pick up its vectors (load semantics preserved)."""
    import faiss
    # Pre-populate an index with one vector.
    seed_db_path = tmp_path / 'vec.index'
    seed_db_path.parent.mkdir(parents=True, exist_ok=True)
    seed_index = faiss.IndexFlatIP(16)
    v = _vec().reshape(1, -1)
    v = v / np.linalg.norm(v)
    seed_index.add(v.astype(np.float32))
    faiss.write_index(seed_index, str(seed_db_path))
    # Also seed mappings sidecar.
    import json
    sidecar = tmp_path / 'vec_mappings.json'
    sidecar.write_text(json.dumps({
        'id_mapping': {'0': 'pre_seeded'},
        'reverse_mapping': {'pre_seeded': 0},
        'user_id_mapping': {'pre_seeded': 'default'},
    }))

    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    db = FAISSVectorDatabase(dimension=16, index_path=str(seed_db_path))
    # No load yet.
    assert db._index is None  # noqa: SLF001
    # First op triggers — vectors visible.
    db.search(_vec(), k=1)
    assert db._loaded is True  # noqa: SLF001
    assert 'pre_seeded' in db.reverse_mapping


# --------------------------------------------------------------------- #
# close()/dispose() releases the index                                  #
# --------------------------------------------------------------------- #

def test_close_releases_index(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    db.add_vector('mem_1', _vec())
    assert db._loaded is True  # noqa: SLF001
    db.close()
    assert db._loaded is False  # noqa: SLF001
    assert db._index is None  # noqa: SLF001


def test_close_clears_mappings(tmp_path: Path):
    """close() also drops the in-memory mappings — a scope switch
    via rebind should not surface the previous scope's memory IDs.
    """
    db, _ = _new_db(tmp_path)
    db.add_vector('mem_1', _vec())
    assert 'mem_1' in db.reverse_mapping
    db.close()
    assert db.reverse_mapping == {}
    assert db.id_mapping == {}
    assert db.user_id_mapping == {}


def test_close_is_idempotent(tmp_path: Path):
    db, _ = _new_db(tmp_path)
    db.close()
    db.close()
    db.close()


def test_close_before_any_op_is_safe(tmp_path: Path):
    """A coordinator that constructs the DB but never issues a
    vector op should still be able to call close() cleanly."""
    db, _ = _new_db(tmp_path)
    assert db._loaded is False  # noqa: SLF001
    db.close()  # must not raise


def test_dispose_alias_works(tmp_path: Path):
    """dispose() == close() for SQLAlchemy-style call sites."""
    db, _ = _new_db(tmp_path)
    db.add_vector('mem_1', _vec())
    db.dispose()
    assert db._loaded is False  # noqa: SLF001


def test_post_close_op_re_opens_lazily(tmp_path: Path):
    """After close(), the next vector op should transparently
    re-load (or re-create) the index."""
    db, _ = _new_db(tmp_path)
    db.add_vector('mem_pre', _vec(seed=1))
    db.save_index()
    db.close()
    assert db._index is None  # noqa: SLF001
    # Next op should reopen + see the persisted vector.
    results = db.search(_vec(seed=1), k=1)
    assert db._loaded is True  # noqa: SLF001
    assert results, 'persisted vector must be visible after close+reopen'


# --------------------------------------------------------------------- #
# rebind() retargets without loading                                    #
# --------------------------------------------------------------------- #

def test_rebind_disposes_old_index(tmp_path: Path):
    """rebind() must release the current index before pointing at
    the new path. Lazy semantics preserved on the new target."""
    a = tmp_path / 'a.index'
    b = tmp_path / 'b.index'
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    db = FAISSVectorDatabase(dimension=16, index_path=str(a))
    db.add_vector('mem_a', _vec(seed=1))
    db.save_index()
    assert db._index is not None  # noqa: SLF001

    db.rebind(index_path=str(b))
    assert db._index is None  # noqa: SLF001
    assert db._loaded is False  # noqa: SLF001
    # The new path's file does NOT exist — lazy until next op.
    assert not b.exists()


def test_rebind_clears_mappings_from_old_scope(tmp_path: Path):
    a = tmp_path / 'a.index'
    b = tmp_path / 'b.index'
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    db = FAISSVectorDatabase(dimension=16, index_path=str(a))
    db.add_vector('mem_a_only', _vec())
    db.rebind(index_path=str(b))
    # Old scope's mapping must be gone — otherwise B would
    # inherit A's memory IDs at the next ensure_loaded.
    assert 'mem_a_only' not in db.reverse_mapping


def test_rebind_updates_index_path(tmp_path: Path):
    a = tmp_path / 'a.index'
    b = tmp_path / 'b.index'
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    db = FAISSVectorDatabase(dimension=16, index_path=str(a))
    db.rebind(index_path=str(b))
    assert db.index_path == str(b)


def test_rebind_legacy_paths_stored_for_phase_6_5d(tmp_path: Path):
    """1.2.B accepts ``legacy_paths`` kwarg on rebind but does NOT
    bootstrap. Phase 6.5d wires the bootstrap. For now we only
    assert the kwarg is plumbed without raising."""
    a = tmp_path / 'a.index'
    b = tmp_path / 'b.index'
    legacy = tmp_path / 'legacy.index'
    from src.memory.memory_system.vector_database import FAISSVectorDatabase
    db = FAISSVectorDatabase(dimension=16, index_path=str(a))
    db.rebind(index_path=str(b), legacy_paths=[legacy])
    # Stored as an attribute on the manager — Phase 6.5d will
    # consume it on _ensure_loaded.
    assert hasattr(db, '_legacy_paths')
    assert legacy in db._legacy_paths  # noqa: SLF001


# --------------------------------------------------------------------- #
# Legacy attribute API still works                                      #
# --------------------------------------------------------------------- #

def test_index_attribute_returns_faiss_index(tmp_path: Path):
    """Existing call sites that reach for ``db.index.ntotal`` /
    ``db.index.add(...)`` must continue to work. Property
    transparently calls _ensure_loaded."""
    db, _ = _new_db(tmp_path)
    assert db.index.ntotal == 0  # property triggers load


def test_round_trip_through_lazy_init(tmp_path: Path):
    """Add + save + close + reopen + search round-trip."""
    db, _ = _new_db(tmp_path)
    v = _vec(seed=42)
    db.add_vector('round_trip', v)
    db.save_index()
    db.close()
    # Reopen lazily.
    results = db.search(v, k=1)
    assert results
    # Results should mention the round_trip ID.
    flat = str(results)
    assert 'round_trip' in flat
