"""Phase 1.2.A — DatabaseManager lazy engine.

Locks the contract that DatabaseManager construction is I/O-free
with respect to the SQLAlchemy engine. Until 1.2.A lands, the
class eagerly calls ``create_engine`` + ``Base.metadata.create_all``
in ``__init__``, which means:

  - the .db file is created the moment the object exists
  - the path is bound to the engine and cannot be retargeted
  - any test or coordinator that constructs the manager pays a
    full schema creation cost even if no DB op happens

Phase 1.2.A makes the engine lazy: construction stores the URL
only; the first ``get_session()`` / ``save_memory()`` /
``engine`` / ``SessionLocal`` access ensures the engine. The
public API stays unchanged — ``engine`` and ``SessionLocal``
become properties that transparently invoke ``_ensure_engine()``.

Out of scope for 1.2.A: scope path migration (that is 6.5c).
The legacy default path stays the default in this commit.

Red until 1.2.A impl lands.
"""

from __future__ import annotations

from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _new_manager(tmp_path: Path):
    """Construct a DatabaseManager pointed at tmp_path so the test
    never touches the real on-disk DB file."""
    from src.memory.memory_system.database_manager import DatabaseManager
    db_path = tmp_path / 'test_lazy.db'
    return DatabaseManager(db_url=f'sqlite:///{db_path}'), db_path


def _sample_memory(memory_id: str = 'mem_lazy'):
    from src.memory.memory_item import MemoryItem
    from datetime import datetime
    return MemoryItem(
        id=memory_id,
        content='lazy test memory',
        memory_type='episodic',
        importance=0.7,
        emotion_tags=[],
        emotion_intensity=0.0,
        brain_region='hippocampus',
        consolidation_level=1,
        access_frequency=0,
        decay_rate=0.1,
        stress_marker=False,
        timestamp=datetime.now(),
        last_accessed=datetime.now(),
        last_consolidated=datetime.now(),
        associations=[],
        source_reliability=1.0,
        context_tags=[],
        metadata={'user_id': 'default'},
        embedding_id='emb_lazy',
    )


# --------------------------------------------------------------------- #
# Construction is I/O-free                                              #
# --------------------------------------------------------------------- #

def test_construction_does_not_create_db_file(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert not db_path.exists(), (
        f'DatabaseManager __init__ must NOT create the .db file; '
        f'found {db_path}'
    )


def test_construction_does_not_create_engine(tmp_path: Path):
    db, _ = _new_manager(tmp_path)
    # Internal: lazy engine remains None until first DB op.
    assert db._engine is None  # noqa: SLF001
    assert db._SessionLocal is None  # noqa: SLF001


def test_construction_stores_db_url(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert db.db_url == f'sqlite:///{db_path}'


def test_construction_creates_lock(tmp_path: Path):
    """The thread lock is cheap and used by save_memory; it stays
    eager so no callers race to create it."""
    db, _ = _new_manager(tmp_path)
    assert db.lock is not None


# --------------------------------------------------------------------- #
# First DB op triggers engine creation                                  #
# --------------------------------------------------------------------- #

def test_first_save_memory_creates_engine_and_db_file(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert db._engine is None  # noqa: SLF001
    assert db.save_memory(_sample_memory()) is True
    assert db_path.is_file(), 'first save_memory must create the .db file'
    assert db._engine is not None  # noqa: SLF001
    assert db._SessionLocal is not None  # noqa: SLF001


def test_engine_property_creates_engine_lazily(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert db._engine is None  # noqa: SLF001
    _ = db.engine  # property access ensures engine
    assert db._engine is not None  # noqa: SLF001
    assert db_path.is_file()


def test_session_local_property_creates_engine_lazily(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert db._SessionLocal is None  # noqa: SLF001
    _ = db.SessionLocal
    assert db._SessionLocal is not None  # noqa: SLF001
    assert db_path.is_file()


def test_get_session_creates_engine_lazily(tmp_path: Path):
    db, db_path = _new_manager(tmp_path)
    assert db._engine is None  # noqa: SLF001
    session = db.get_session()
    try:
        assert db._engine is not None  # noqa: SLF001
    finally:
        session.close()


# --------------------------------------------------------------------- #
# Round-trip survives lazy init                                         #
# --------------------------------------------------------------------- #

def test_save_then_load_round_trip(tmp_path: Path):
    db, _ = _new_manager(tmp_path)
    mem = _sample_memory(memory_id='mem_roundtrip')
    assert db.save_memory(mem) is True
    loaded = db.load_memory('mem_roundtrip')
    assert loaded is not None
    assert loaded.content == 'lazy test memory'


# --------------------------------------------------------------------- #
# close()/dispose() releases the engine                                 #
# --------------------------------------------------------------------- #

def test_close_releases_engine(tmp_path: Path):
    db, _ = _new_manager(tmp_path)
    db.save_memory(_sample_memory())
    assert db._engine is not None  # noqa: SLF001
    db.close()
    assert db._engine is None  # noqa: SLF001
    assert db._SessionLocal is None  # noqa: SLF001


def test_close_is_idempotent(tmp_path: Path):
    db, _ = _new_manager(tmp_path)
    db.close()
    db.close()
    db.close()


def test_close_without_ever_using_engine_is_safe(tmp_path: Path):
    """A coordinator that wires the manager but never issues a DB
    op should still be able to call close() during stop() without
    raising."""
    db, _ = _new_manager(tmp_path)
    assert db._engine is None  # noqa: SLF001
    db.close()  # must not raise


def test_post_close_save_re_opens_engine(tmp_path: Path):
    """After close(), the next DB op must reconstitute the engine.
    This makes the manager's lifecycle symmetric to attach/stop
    on the coordinator: stop drops the engine; the next attach
    re-opens it transparently."""
    db, _ = _new_manager(tmp_path)
    db.save_memory(_sample_memory(memory_id='mem_pre'))
    db.close()
    assert db._engine is None  # noqa: SLF001
    # Re-open by issuing another op.
    assert db.save_memory(_sample_memory(memory_id='mem_post')) is True
    assert db._engine is not None  # noqa: SLF001
    loaded = db.load_memory('mem_post')
    assert loaded is not None


# --------------------------------------------------------------------- #
# Legacy compatibility — engine/SessionLocal attributes still work      #
# --------------------------------------------------------------------- #

def test_engine_attribute_returns_engine(tmp_path: Path):
    """Existing call sites that reach for ``db.engine`` (e.g. the
    inspect() in _migrate_add_user_id_column) must continue to
    receive the SQLAlchemy Engine after lazy migration."""
    from sqlalchemy.engine import Engine
    db, _ = _new_manager(tmp_path)
    eng = db.engine
    assert isinstance(eng, Engine)


def test_session_local_attribute_returns_sessionmaker(tmp_path: Path):
    from sqlalchemy.orm import sessionmaker
    db, _ = _new_manager(tmp_path)
    sl = db.SessionLocal
    assert isinstance(sl, sessionmaker)


def test_existing_sqlite_directory_is_created(tmp_path: Path):
    """A nested tmp/sub/sub/test.db path must still get its parent
    dir created (the existing behavior in __init__). This is
    cheap and harmless to keep eager since it doesn't open any
    DB file."""
    deep = tmp_path / 'a' / 'b' / 'c' / 'test.db'
    from src.memory.memory_system.database_manager import DatabaseManager
    db = DatabaseManager(db_url=f'sqlite:///{deep}')
    assert deep.parent.is_dir()
    # File still doesn't exist — only the directory.
    assert not deep.exists()
    db.close()
