"""Phase 1.2.D1 — ShortTermMemoryAgent lazy SQLite persistence.

Mirrors 1.2.A / 1.2.B / 1.2.C: construction is I/O-free with
respect to the SQLite at ``data/memory/working_memory.db``.
The persistent ``self.db_conn`` is opened on first DB op only;
schema creation and query_cache load both fire then.

Important caveat the user pinned: ShortTermMemory's
``working_memory`` deque is volatile runtime state, NOT loaded
from the DB. ``close()`` must NOT clobber it. Only the
DB-derived ``query_cache`` and the connection itself are
released.

Out of scope for 1.2.D1:
  - data/<scope>/working/working_memory.db layout (6.5e.5)
  - retrieval semantics changes
  - other stores

Red until 1.2.D1 impl lands.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Construction is I/O-free                                              #
# --------------------------------------------------------------------- #

def test_construction_does_not_create_db_file(tmp_path: Path, monkeypatch):
    from src.utils import paths as _paths_mod
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'WORKING_MEMORY_DB', legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    ShortTermMemoryAgent()
    assert not legacy.exists(), (
        f'ShortTermMemoryAgent.__init__ must not create the SQLite '
        f'file; found {legacy}'
    )


def test_construction_does_not_call_sqlite_connect(tmp_path: Path, monkeypatch):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'WORKING_MEMORY_DB',
        tmp_path / 'working_memory_legacy.db',
    )
    calls = []
    real_connect = sqlite3.connect

    def _spy(path, *args, **kwargs):
        calls.append(path)
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', _spy)

    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    ShortTermMemoryAgent()
    assert calls == [], (
        f'ShortTermMemoryAgent.__init__ called sqlite3.connect; lazy '
        f'refactor must defer all DB I/O. calls={calls}'
    )


def test_construction_persistence_loaded_flag_false(tmp_path: Path, monkeypatch):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'WORKING_MEMORY_DB',
        tmp_path / 'working_memory_legacy.db',
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    assert agent._persistence_loaded is False  # noqa: SLF001
    assert agent.db_conn is None


# --------------------------------------------------------------------- #
# First DB op triggers load                                             #
# --------------------------------------------------------------------- #

def test_first_save_to_cache_creates_schema_and_db_file(
    tmp_path: Path, monkeypatch,
):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    assert not legacy.exists()
    agent._save_to_cache(
        query_hash='h1', query='q', result={'k': 'v'},
        confidence=0.9, match_type='exact',
    )
    assert legacy.is_file()
    assert agent._persistence_loaded is True  # noqa: SLF001
    assert agent.db_conn is not None


# --------------------------------------------------------------------- #
# close()/dispose() releases connection but keeps volatile state        #
# --------------------------------------------------------------------- #

def test_close_releases_connection(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent._save_to_cache('h1', 'q', {'k': 'v'}, 0.9, 'exact')
    assert agent.db_conn is not None
    agent.close()
    assert agent._persistence_loaded is False  # noqa: SLF001
    assert agent.db_conn is None


def test_close_does_not_clobber_working_memory(tmp_path: Path, monkeypatch):
    """working_memory is a volatile deque, NOT DB-derived. close()
    must NOT wipe it — that's runtime state the agent owns
    independent of persistence."""
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    # Pollute working_memory with a marker.
    agent.working_memory.append({'id': 'm1', 'content': 'volatile-marker'})
    assert len(agent.working_memory) == 1
    agent.close()
    assert len(agent.working_memory) == 1, (
        'close() must not wipe working_memory; that is volatile '
        'runtime state, not DB-derived'
    )


def test_close_clears_query_cache(tmp_path: Path, monkeypatch):
    """query_cache IS DB-derived — clear it on close so a
    subsequent rebind to a different scope doesn't surface
    prior-scope cache entries."""
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    # _save_to_cache writes to DB but does not update the
    # in-memory dict (the dict is populated either by load on
    # startup, or by the calling method that just decided to
    # cache the result). For the close() assertion we populate
    # the in-memory dict directly.
    agent.query_cache['h1'] = {'items': [], 'confidence': 0.5}
    agent._save_to_cache('h1', 'q', {'k': 'v'}, 0.9, 'exact')
    assert 'h1' in agent.query_cache
    agent.close()
    assert 'h1' not in agent.query_cache


def test_close_is_idempotent(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent.close()
    agent.close()
    agent.close()


def test_close_before_any_op_is_safe(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    assert agent._persistence_loaded is False  # noqa: SLF001
    agent.close()  # must not raise


def test_dispose_alias_works(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent.dispose()  # must not raise (alias for close)


# --------------------------------------------------------------------- #
# Post-close op reopens lazily                                          #
# --------------------------------------------------------------------- #

def test_post_close_op_reopens_lazily(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'working_memory_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent._save_to_cache('h1', 'q1', {'k': 'v1'}, 0.9, 'exact')
    agent.close()
    assert agent.db_conn is None
    agent._save_to_cache('h2', 'q2', {'k': 'v2'}, 0.9, 'exact')
    assert agent.db_conn is not None
    assert agent._persistence_loaded is True  # noqa: SLF001


# --------------------------------------------------------------------- #
# rebind() retargets without loading                                    #
# --------------------------------------------------------------------- #

def test_rebind_disposes_old_db_and_delays_load(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'a.db'
    target = tmp_path / 'b.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent._save_to_cache('h1', 'q', {'k': 'v'}, 0.9, 'exact')
    assert legacy.is_file()

    agent.rebind(persist_path=str(target), legacy_paths=[])
    assert agent._persistence_loaded is False  # noqa: SLF001
    assert agent.db_conn is None
    assert not target.exists()
    assert agent.persist_path == str(target)


def test_rebind_legacy_paths_stored_for_phase_6_5e_5(tmp_path: Path, monkeypatch):
    """1.2.D1 plumbs ``legacy_paths`` on rebind so 6.5e.5 can wire
    the bootstrap copy without changing the API again."""
    legacy = tmp_path / 'a.db'
    target = tmp_path / 'b.db'
    legacy_seed = tmp_path / 'pre6.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'WORKING_MEMORY_DB',
        legacy,
    )
    from src.agents.core.short_term_memory import ShortTermMemoryAgent
    agent = ShortTermMemoryAgent()
    agent.rebind(persist_path=str(target), legacy_paths=[legacy_seed])
    assert hasattr(agent, '_legacy_db_paths')
    assert legacy_seed in agent._legacy_db_paths  # noqa: SLF001
