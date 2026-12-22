"""Phase 1.2.D2 — KV ValueStore lazy SQLite persistence.

Mirrors the 1.2.A / 1.2.B / 1.2.C / 1.2.D1 patterns: when
``use_memory=False`` and a ``db_path`` is provided, construction
is I/O-free with respect to the SQLite file. Schema creation is
deferred to ``_ensure_loaded()`` on first persistence op.

Pure in-memory mode (``use_memory=True``) is untouched — that
path has no scope problem and continues to work as before.

Out of scope for 1.2.D2:
  - data/<scope>/kv/kv_value_store.db layout (6.5e.5)
  - retrieval semantics changes
  - other stores

Red until 1.2.D2 impl lands.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Construction is I/O-free (SQLite mode)                                #
# --------------------------------------------------------------------- #

def test_construction_does_not_create_db_file(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    db_path = tmp_path / 'kv.db'
    ValueStore(db_path=str(db_path))
    assert not db_path.exists(), (
        f'ValueStore(db_path=...) construction must not create the '
        f'SQLite file; found {db_path}'
    )


def test_construction_does_not_call_sqlite_connect(tmp_path: Path, monkeypatch):
    db_path = tmp_path / 'kv.db'
    calls = []
    real_connect = sqlite3.connect

    def _spy(path, *args, **kwargs):
        calls.append(path)
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', _spy)

    from src.memory.key_value_stores import ValueStore
    ValueStore(db_path=str(db_path))
    assert calls == [], (
        f'ValueStore(db_path=...) construction called sqlite3.connect; '
        f'lazy refactor must defer all DB I/O. calls={calls}'
    )


def test_construction_persistence_loaded_flag_false(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(tmp_path / 'kv.db'))
    assert store._persistence_loaded is False  # noqa: SLF001


# --------------------------------------------------------------------- #
# Pure-in-memory mode is unchanged                                      #
# --------------------------------------------------------------------- #

def test_use_memory_mode_does_not_initialise_persistence_state():
    """When ``use_memory=True``, the lazy-flag plumbing should not
    activate at all — the store has no DB to lazy-init."""
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=None, use_memory=True)
    # In-memory mode: no DB to lazy-load. Either the flag is
    # absent, or it stays False forever — both are acceptable.
    assert getattr(store, '_persistence_loaded', False) is False
    assert store.use_memory is True


def test_use_memory_mode_store_value_works():
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=None, use_memory=True)
    store.store_value('m1', 'content', importance=0.5)
    assert 'm1' in store.memory_store


# --------------------------------------------------------------------- #
# First DB op triggers schema creation                                  #
# --------------------------------------------------------------------- #

def test_first_store_value_creates_schema_and_db_file(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    db_path = tmp_path / 'kv.db'
    store = ValueStore(db_path=str(db_path))
    assert not db_path.exists()
    store.store_value('m1', 'lazy memory', importance=0.5)
    assert db_path.is_file()
    assert store._persistence_loaded is True  # noqa: SLF001


def test_round_trip_through_lazy_init(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    db_path = tmp_path / 'kv.db'
    store = ValueStore(db_path=str(db_path))
    store.store_value('m1', 'content_one', importance=0.7)
    # Fresh store against same path picks up the row.
    store2 = ValueStore(db_path=str(db_path))
    fetched = store2.retrieve_value('m1')
    assert fetched is not None
    assert fetched.get('content') == 'content_one'


# --------------------------------------------------------------------- #
# close()/dispose()                                                     #
# --------------------------------------------------------------------- #

def test_close_resets_loaded_flag(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(tmp_path / 'kv.db'))
    store.store_value('m1', 'content', importance=0.5)
    assert store._persistence_loaded is True  # noqa: SLF001
    store.close()
    assert store._persistence_loaded is False  # noqa: SLF001


def test_close_is_idempotent(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(tmp_path / 'kv.db'))
    store.close()
    store.close()
    store.close()


def test_close_before_any_op_is_safe(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(tmp_path / 'kv.db'))
    assert store._persistence_loaded is False  # noqa: SLF001
    store.close()  # must not raise


def test_dispose_alias_works(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=str(tmp_path / 'kv.db'))
    store.dispose()  # must not raise


def test_close_in_memory_mode_is_safe():
    from src.memory.key_value_stores import ValueStore
    store = ValueStore(db_path=None, use_memory=True)
    store.close()  # must not raise


# --------------------------------------------------------------------- #
# Post-close op reopens lazily                                          #
# --------------------------------------------------------------------- #

def test_post_close_op_reopens_lazily(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    db_path = tmp_path / 'kv.db'
    store = ValueStore(db_path=str(db_path))
    store.store_value('m1', 'first', importance=0.5)
    store.close()
    assert store._persistence_loaded is False  # noqa: SLF001
    store.store_value('m2', 'second', importance=0.5)
    assert store._persistence_loaded is True  # noqa: SLF001
    # m1 should still be in the DB after reopen.
    fetched = store.retrieve_value('m1')
    assert fetched is not None


# --------------------------------------------------------------------- #
# rebind() retargets without loading                                    #
# --------------------------------------------------------------------- #

def test_rebind_disposes_old_db_and_delays_load(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    a = tmp_path / 'a.db'
    b = tmp_path / 'b.db'
    store = ValueStore(db_path=str(a))
    store.store_value('m1', 'a-only', importance=0.5)
    assert a.is_file()

    store.rebind(db_path=str(b), legacy_paths=[])
    assert store._persistence_loaded is False  # noqa: SLF001
    assert not b.exists()
    assert store.db_path == str(b)


def test_rebind_legacy_paths_stored_for_phase_6_5e_5(tmp_path: Path):
    from src.memory.key_value_stores import ValueStore
    a = tmp_path / 'a.db'
    b = tmp_path / 'b.db'
    legacy_seed = tmp_path / 'pre6.db'
    store = ValueStore(db_path=str(a))
    store.rebind(db_path=str(b), legacy_paths=[legacy_seed])
    assert hasattr(store, '_legacy_db_paths')
    assert legacy_seed in store._legacy_db_paths  # noqa: SLF001
