"""Phase 1.2.C / 6.5e.2 — TemporalLobeAgent lazy persistence.

Mirrors the 1.2.A (DatabaseManager) and 1.2.B
(FAISSVectorDatabase) patterns: construction is I/O-free with
respect to the SQLite file at ``data/memory/temporal_lobe.db``.
Schema creation + memory load are deferred until the first
persistence operation.

Out of scope for 1.2.C:
  - data/<scope>/memory/temporal_lobe.db path layout (6.5e.3)
  - retrieval semantics changes
  - DatabaseManager / FAISS / KV / ShortTermMemory work

Red until 1.2.C impl lands.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _new_agent(tmp_path: Path):
    """Construct a TemporalLobeAgent against tmp_path so the test
    never touches the real on-disk DB file."""
    from src.utils import paths as _paths_mod
    # Repoint the legacy default at tmp_path — the lazy refactor
    # in 1.2.C accepts a path arg or reads from BMAMPaths; tests
    # use the legacy default path. (6.5e.3 will move callers to
    # the resolver-derived path; not in 1.2.C's scope.)
    db_path = tmp_path / 'temporal_lobe.db'
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    # Force the path explicitly to the tmp file.
    agent.db_path = db_path
    # Reset lazy-load state so the test sees a clean slate even
    # if __init__ touched the legacy default.
    if hasattr(agent, '_persistence_loaded'):
        agent._persistence_loaded = False
    return agent, db_path


# --------------------------------------------------------------------- #
# Construction is I/O-free                                              #
# --------------------------------------------------------------------- #

def test_construction_does_not_create_db_file(tmp_path: Path, monkeypatch):
    from src.utils import paths as _paths_mod
    # Repoint the legacy default into tmp_path so any residual
    # eager I/O lands here, not at the real on-disk DB.
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'TEMPORAL_LOBE_DB', legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    TemporalLobeAgent(capacity=100)
    assert not legacy.exists(), (
        f'TemporalLobeAgent.__init__ must not create the SQLite file; '
        f'found {legacy}'
    )


def test_construction_does_not_run_schema_init(tmp_path: Path, monkeypatch):
    """Even if __init__ stores the db_path, it must not call
    sqlite3.connect / CREATE TABLE before the first persistence
    op fires.
    """
    from src.utils import paths as _paths_mod
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'TEMPORAL_LOBE_DB', legacy,
    )

    # Spy on sqlite3.connect to count calls during construction.
    calls = []
    real_connect = sqlite3.connect

    def _spy(path, *args, **kwargs):
        calls.append(path)
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', _spy)

    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    TemporalLobeAgent(capacity=100)
    assert calls == [], (
        f'TemporalLobeAgent.__init__ called sqlite3.connect; lazy '
        f'refactor must defer all DB I/O. calls={calls}'
    )


def test_construction_persistence_loaded_flag_false(tmp_path: Path, monkeypatch):
    """The new ``_persistence_loaded`` flag must be False after
    __init__ — proves the lazy contract is observable, not
    implicit."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'TEMPORAL_LOBE_DB',
        tmp_path / 'temporal_lobe_legacy.db',
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    assert agent._persistence_loaded is False  # noqa: SLF001


def test_construction_creates_no_memories_load(tmp_path: Path, monkeypatch):
    """Even with a pre-seeded DB at the legacy location, lazy
    init must NOT load memories at construction time. Memories
    list must be empty until the first persistence op fires.
    """
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    # Pre-seed a populated DB at the legacy default location.
    conn = sqlite3.connect(legacy)
    conn.execute("""
        CREATE TABLE semantic_memories (
            id TEXT PRIMARY KEY, content TEXT, memory_subtype TEXT,
            timestamp TEXT, entities TEXT, relations TEXT,
            importance REAL, event_time TEXT, embedding BLOB,
            memory_type TEXT, consolidation_level REAL,
            access_count INTEGER, metadata TEXT
        )
    """)
    conn.execute(
        "INSERT INTO semantic_memories (id, content) VALUES (?, ?)",
        ('pre_seeded', 'pre-Phase-1.2.C memory'),
    )
    conn.execute("""
        CREATE TABLE knowledge_graph (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT, predicate TEXT, object TEXT,
            confidence REAL, timestamp TEXT
        )
    """)
    conn.commit()
    conn.close()

    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'TEMPORAL_LOBE_DB', legacy)

    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    assert len(agent.memories) == 0, (
        f'lazy init must not load pre-seeded memories at construction; '
        f'got {len(agent.memories)} memories'
    )


# --------------------------------------------------------------------- #
# First op triggers load                                                #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_first_store_memory_triggers_load(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    assert agent._persistence_loaded is False  # noqa: SLF001
    await agent.store_memory('hello world', importance=0.5)
    assert agent._persistence_loaded is True  # noqa: SLF001
    assert legacy.is_file()


# --------------------------------------------------------------------- #
# close()/dispose() releases state                                      #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_close_resets_loaded_flag(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    await agent.store_memory('hello', importance=0.5)
    assert agent._persistence_loaded is True  # noqa: SLF001
    agent.close()
    assert agent._persistence_loaded is False  # noqa: SLF001


def test_close_is_idempotent(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    agent.close()
    agent.close()
    agent.close()


def test_close_before_any_op_is_safe(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    assert agent._persistence_loaded is False  # noqa: SLF001
    agent.close()  # must not raise


def test_dispose_alias_works(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    agent.dispose()  # must not raise (alias for close)


# --------------------------------------------------------------------- #
# post-close op reopens lazily                                          #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_post_close_op_reopens_lazily(tmp_path: Path, monkeypatch):
    legacy = tmp_path / 'temporal_lobe_legacy.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    await agent.store_memory('first', importance=0.5)
    agent.close()
    assert agent._persistence_loaded is False  # noqa: SLF001
    # Re-issue an op — should reopen.
    await agent.store_memory('second', importance=0.5)
    assert agent._persistence_loaded is True  # noqa: SLF001


# --------------------------------------------------------------------- #
# rebind() retargets without loading                                    #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_rebind_disposes_old_db_and_delays_load(
    tmp_path: Path, monkeypatch,
):
    legacy = tmp_path / 'a.db'
    target = tmp_path / 'b.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    await agent.store_memory('mem_a', importance=0.5)
    assert agent._persistence_loaded is True  # noqa: SLF001
    assert legacy.is_file()

    agent.rebind(db_path=target, legacy_paths=[])
    # Lazy state restored — new file does not yet exist.
    assert agent._persistence_loaded is False  # noqa: SLF001
    assert not target.exists()
    assert agent.db_path == target


@pytest.mark.asyncio
async def test_rebind_clears_in_memory_caches(tmp_path: Path, monkeypatch):
    """rebind() must drop the previous DB's in-memory cache so a
    coordinator scope switch cannot leak prior-scope memories."""
    legacy = tmp_path / 'a.db'
    target = tmp_path / 'b.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    await agent.store_memory('mem_a_only', importance=0.5)
    assert any(m.content == 'mem_a_only' for m in agent.memories)

    agent.rebind(db_path=target, legacy_paths=[])
    assert all(m.content != 'mem_a_only' for m in agent.memories)


def test_rebind_legacy_paths_stored_for_phase_6_5e_3(tmp_path: Path, monkeypatch):
    """1.2.C plumbs the ``legacy_paths`` kwarg on rebind so 6.5e.3
    can wire the bootstrap copy without changing the API again."""
    legacy = tmp_path / 'a.db'
    target = tmp_path / 'b.db'
    legacy_seed = tmp_path / 'pre6.db'
    monkeypatch.setattr(
        __import__('src.utils.paths', fromlist=['BMAMPaths']).BMAMPaths,
        'TEMPORAL_LOBE_DB',
        legacy,
    )
    from src.agents.brain_regions.temporal_lobe_agent.temporal_lobe_agent import (
        TemporalLobeAgent,
    )
    agent = TemporalLobeAgent(capacity=100)
    agent.rebind(db_path=target, legacy_paths=[legacy_seed])
    assert hasattr(agent, '_legacy_db_paths')
    assert legacy_seed in agent._legacy_db_paths  # noqa: SLF001
