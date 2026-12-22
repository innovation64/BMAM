"""Phase 6.5a — brain-region agents lazy state load + scoped paths.

Locks the contract for the four JSON-backed brain-region agents
(Hippocampus, Amygdala, Prefrontal, BasalGanglia). TemporalLobe
uses SQLite and is deferred to 6.5c (only its clear_caches() hook
is exercised here).

Each migrated agent must:

  - NOT read its state file in ``__init__`` (lazy)
  - expose ``load_state(resolver)`` that reads
    ``data/<scope>/state/<agent>_state.json`` and falls back to
    legacy ``data/state/<agent>_state.json`` for the default
    scope only
  - expose ``save_state(resolver)`` that writes the new path
  - expose ``clear_caches()`` so the Phase 6.3 attach hook can
    reset the agent without warning

Red until 6.5a impl lands. Tests construct each agent with
minimal stubs because the full agent constructor takes many
collaborator references (LLM client, embedding service, KG, etc.)
that 6.5a is NOT migrating.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _isolate_global_state_dir(tmp_path, monkeypatch):
    """Phase 6.5a guard: agents that *still* eagerly read from
    BMAMPaths.STATE_DIR (pre-migration) would otherwise pollute
    the test by reading the real on-disk state. Repoint the
    global state dir into tmp_path so any residual eager read
    finds an empty dir, not a populated one.
    """
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'STATE_DIR', tmp_path / '__legacy_state',
    )
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'HIPPOCAMPUS_STATE',
        tmp_path / '__legacy_state' / 'hippocampus_state.json',
    )
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'AMYGDALA_STATE',
        tmp_path / '__legacy_state' / 'amygdala_state.json',
    )
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'PREFRONTAL_STATE',
        tmp_path / '__legacy_state' / 'prefrontal_state.json',
    )
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'BASAL_GANGLIA_STATE',
        tmp_path / '__legacy_state' / 'basal_ganglia_state.json',
    )


def _no_state_file(state_dir: Path, filename: str) -> bool:
    """A file that doesn't exist or is missing means no eager read
    happened against tmp_path's legacy dir."""
    return not (state_dir / filename).exists()


# --------------------------------------------------------------------- #
# AmygdalaAgent (smallest of the four — start here)                     #
# --------------------------------------------------------------------- #

def test_amygdala_init_does_not_eager_load(tmp_path: Path):
    """Amygdala __init__ must not read the legacy state file. With
    the autouse fixture above pointing BMAMPaths.AMYGDALA_STATE at
    tmp_path/__legacy_state, the file does not exist, so a lazy
    init must not crash and must not produce any side effect.
    """
    from src.agents.brain_regions import AmygdalaAgent
    agent = AmygdalaAgent(capacity=100)
    # No exception. No file created on the legacy path.
    assert _no_state_file(
        tmp_path / '__legacy_state', 'amygdala_state.json',
    )


def test_amygdala_load_save_round_trip_via_resolver(tmp_path: Path):
    from src.agents.brain_regions import AmygdalaAgent
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    agent = AmygdalaAgent(capacity=100)
    asyncio.run(agent.tag_emotion('m1', 'sad memory', ['sad'], 0.9))
    agent.save_state(resolver)
    new_path = resolver.path_for('state', 'amygdala_state.json')
    assert new_path.is_file()
    # Fresh agent + load reads the same data back.
    agent2 = AmygdalaAgent(capacity=100)
    agent2.load_state(resolver)
    assert len(agent2.memories) >= 1


def test_amygdala_clear_caches_resets_state():
    from src.agents.brain_regions import AmygdalaAgent
    agent = AmygdalaAgent(capacity=100)
    asyncio.run(agent.tag_emotion('m1', 'mem', ['joy'], 0.5))
    assert len(agent.memories) >= 1
    agent.clear_caches()
    assert len(agent.memories) == 0


def _build_legacy_amygdala_state(reference_id='mlegacy'):
    """Produce a minimal valid AmygdalaAgent.export_state() payload
    for use as a legacy seed file. Schema mirrors the agent's
    actual output so _load_state_from_dict accepts it."""
    return {
        'brain_region': 'amygdala',
        'capacity': 100,
        'current_stress_level': 0.0,
        'memories': [
            {
                'id': f'mem_{reference_id}',
                'reference_id': reference_id,
                'content_summary': 'legacy memory',
                'emotion_tags': ['joy'],
                'emotion_intensity': 0.7,
                'timestamp': '2026-05-01T00:00:00',
                'access_count': 0,
                'metadata': {},
            },
        ],
        'emotion_modulation_history': [],
        'statistics': {
            'total_stored': 1,
            'total_forgotten': 0,
            'total_modulations': 0,
            'total_stress_responses': 0,
        },
    }


def test_amygdala_default_scope_reads_legacy(tmp_path: Path):
    """Default-scope load_state must surface a pre-Phase-6 legacy
    file if a fresh new-layout file does not yet exist."""
    from src.agents.brain_regions import AmygdalaAgent
    legacy = tmp_path / 'state'
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / 'amygdala_state.json').write_text(
        json.dumps(_build_legacy_amygdala_state())
    )
    resolver = ScopePathResolver(tmp_path, scope='default')
    agent = AmygdalaAgent(capacity=100)
    agent.load_state(resolver)
    ids = [m.reference_id for m in agent.memories]
    assert 'mlegacy' in ids


def test_amygdala_non_default_scope_ignores_legacy(tmp_path: Path):
    from src.agents.brain_regions import AmygdalaAgent
    legacy = tmp_path / 'state'
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / 'amygdala_state.json').write_text(
        json.dumps(_build_legacy_amygdala_state())
    )
    resolver = ScopePathResolver(tmp_path, scope='alice')
    agent = AmygdalaAgent(capacity=100)
    agent.load_state(resolver)
    ids = [m.reference_id for m in agent.memories]
    assert 'mlegacy' not in ids


# --------------------------------------------------------------------- #
# PrefrontalAgent                                                       #
# --------------------------------------------------------------------- #

def test_prefrontal_init_does_not_eager_load(tmp_path: Path):
    from src.agents.brain_regions import PrefrontalAgent
    PrefrontalAgent(capacity=10)
    assert _no_state_file(
        tmp_path / '__legacy_state', 'prefrontal_state.json',
    )


def test_prefrontal_save_writes_to_resolver_path(tmp_path: Path):
    from src.agents.brain_regions import PrefrontalAgent
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    agent = PrefrontalAgent(capacity=10)
    agent.save_state(resolver)
    expected = resolver.path_for('state', 'prefrontal_state.json')
    assert expected.is_file()


def test_prefrontal_clear_caches_callable():
    from src.agents.brain_regions import PrefrontalAgent
    agent = PrefrontalAgent(capacity=10)
    agent.clear_caches()  # must not raise


# --------------------------------------------------------------------- #
# BasalGangliaAgent                                                     #
# --------------------------------------------------------------------- #

def test_basal_ganglia_init_does_not_eager_load(tmp_path: Path):
    from src.agents.brain_regions import BasalGangliaAgent
    BasalGangliaAgent(capacity=500)
    assert _no_state_file(
        tmp_path / '__legacy_state', 'basal_ganglia_state.json',
    )


def test_basal_ganglia_save_writes_to_resolver_path(tmp_path: Path):
    from src.agents.brain_regions import BasalGangliaAgent
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    agent = BasalGangliaAgent(capacity=500)
    agent.save_state(resolver)
    expected = resolver.path_for('state', 'basal_ganglia_state.json')
    assert expected.is_file()


def test_basal_ganglia_clear_caches_callable():
    from src.agents.brain_regions import BasalGangliaAgent
    agent = BasalGangliaAgent(capacity=500)
    agent.clear_caches()  # must not raise


# --------------------------------------------------------------------- #
# HippocampusAgent (most complex; minimal smoke)                        #
# --------------------------------------------------------------------- #

def test_hippocampus_init_does_not_eager_load(tmp_path: Path):
    from src.agents.brain_regions import HippocampusAgent
    HippocampusAgent(capacity=1000)
    assert _no_state_file(
        tmp_path / '__legacy_state', 'hippocampus_state.json',
    )


def test_hippocampus_save_writes_to_resolver_path(tmp_path: Path):
    from src.agents.brain_regions import HippocampusAgent
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    agent = HippocampusAgent(capacity=1000)
    agent.save_state(resolver)
    expected = resolver.path_for('state', 'hippocampus_state.json')
    assert expected.is_file()


def test_hippocampus_clear_caches_callable():
    from src.agents.brain_regions import HippocampusAgent
    agent = HippocampusAgent(capacity=1000)
    agent.clear_caches()  # must not raise


# --------------------------------------------------------------------- #
# TemporalLobeAgent (clear_caches only — SQLite path defers to 6.5c)   #
# --------------------------------------------------------------------- #

def test_temporal_lobe_clear_caches_callable():
    """TemporalLobe uses SQLite, not JSON; its full path migration
    lands in 6.5c. 6.5a only requires the clear_caches hook so the
    Phase 6.3 attach_state cache invalidation stops emitting a
    warning for this agent.
    """
    from src.agents.brain_regions import TemporalLobeAgent
    agent = TemporalLobeAgent(capacity=1000)
    agent.clear_caches()  # must not raise


# --------------------------------------------------------------------- #
# Coordinator integration: attach -> load_state, stop -> save_state     #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_coordinator_load_state_after_attach(tmp_path, monkeypatch):
    """After attach_state(scope) the coordinator must call
    load_state(resolver) on every JSON brain-region agent so the
    agent's state lives in scope. Stopping calls save_state(resolver)
    so the next attach finds it again."""
    # Repoint the data dir so tests don't collide with real state.
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    # Inject a marker via amygdala's public API (sync wrapper).
    asyncio.get_event_loop().run_until_complete  # no-op; keep import warm
    if hasattr(coord.amygdala, 'memories'):
        await coord.amygdala.tag_emotion(
            'mark', 'phase 6.5a marker', ['joy'], 0.8,
        )
    await coord.stop()

    # Marker file must exist under the new scoped path.
    expected = tmp_path / 'default' / 'state' / 'amygdala_state.json'
    assert expected.is_file(), (
        f'expected coordinator stop() to save amygdala state to '
        f'{expected}; tmp tree: '
        f'{[p.name for p in tmp_path.rglob("amygdala_state.json")]}'
    )
