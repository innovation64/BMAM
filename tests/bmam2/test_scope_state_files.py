"""Phase 6.5a — JSON state stores migrated to scope-first paths.

Locks the contract for the four JSON-backed stores migrated in
6.5a (StoryArc, ConsolidatedFactStore, ConfidenceCalibrator,
RoutingManager weights). MemoryVersionManager has its own file
(test_memory_version_manager_scoped_paths.py).

Each store must:

  - write to ``data/<scope>/state/<file>.json`` only
  - default scope reads both new layout and legacy
    ``data/state/<file>.json``
  - non-default scope ignores legacy entirely
  - cross-scope isolation: A's writes invisible from B

The migrated owner classes accept either a constructor path
argument or expose a ``load_state(resolver)`` / ``save_state(resolver)``
adapter (see Phase 6.5a audit §Per-store details). Tests below
exercise whichever shape the implementation chose; if the API
shape changes, this file is the authoritative test.

Red until commit 6.5a (impl) lands.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# StoryArcManager                                                       #
# --------------------------------------------------------------------- #

def test_story_arc_manager_writes_to_scoped_path(tmp_path: Path):
    from src.memory.story_arc import StoryArcManager
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    state_dir = resolver.store_root('state')
    state_dir.mkdir(parents=True, exist_ok=True)
    mgr = StoryArcManager(data_dir=state_dir)
    # Trigger a save by calling the public save method (or its
    # private _save_state wrapper — implementation chooses).
    if hasattr(mgr, 'save_state'):
        mgr.save_state(state_dir / 'story_arc_state.json')
    else:
        mgr._save_state()  # type: ignore[attr-defined]
    expected = state_dir / 'story_arc_state.json'
    assert expected.is_file(), (
        f'StoryArcManager must write to {expected}; got files: '
        f'{list(state_dir.iterdir())}'
    )


def test_story_arc_manager_cross_scope_isolation(tmp_path: Path):
    from src.memory.story_arc import StoryArcManager
    a = ScopePathResolver(tmp_path, scope='alpha').store_root('state')
    b = ScopePathResolver(tmp_path, scope='beta').store_root('state')
    a.mkdir(parents=True, exist_ok=True)
    b.mkdir(parents=True, exist_ok=True)
    mgr_a = StoryArcManager(data_dir=a)
    # Force a write in scope A.
    if hasattr(mgr_a, 'save_state'):
        mgr_a.save_state(a / 'story_arc_state.json')
    else:
        mgr_a._save_state()  # type: ignore[attr-defined]
    # Scope B must not see A's file.
    assert not (b / 'story_arc_state.json').exists(), (
        'StoryArc state from scope alpha must not appear in scope beta'
    )


# --------------------------------------------------------------------- #
# ConsolidatedFactStore                                                 #
# --------------------------------------------------------------------- #

def test_consolidated_fact_store_writes_to_scoped_path(tmp_path: Path):
    from src.memory.consolidated_fact_store import ConsolidatedFactStore
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    state_dir = resolver.store_root('state')
    state_dir.mkdir(parents=True, exist_ok=True)
    store = ConsolidatedFactStore(data_dir=state_dir)
    # Inject a fact and persist.
    if hasattr(store, 'extract_and_accumulate'):
        store.extract_and_accumulate('Caroline likes museums', ['Caroline'])
    store.save()
    expected = state_dir / 'consolidated_facts.json'
    assert expected.is_file()


def test_consolidated_fact_store_cross_scope_isolation(tmp_path: Path):
    from src.memory.consolidated_fact_store import ConsolidatedFactStore
    a = ScopePathResolver(tmp_path, scope='alpha').store_root('state')
    b = ScopePathResolver(tmp_path, scope='beta').store_root('state')
    a.mkdir(parents=True, exist_ok=True)
    b.mkdir(parents=True, exist_ok=True)
    store_a = ConsolidatedFactStore(data_dir=a)
    if hasattr(store_a, 'extract_and_accumulate'):
        store_a.extract_and_accumulate('alpha fact', ['EntityA'])
    store_a.save()
    assert not (b / 'consolidated_facts.json').exists()


# --------------------------------------------------------------------- #
# ConfidenceCalibrator                                                  #
# --------------------------------------------------------------------- #

def test_confidence_calibrator_writes_to_scoped_path(tmp_path: Path):
    from src.coordination.confidence_calibrator import ConfidenceCalibrator
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    state_dir = resolver.store_root('state')
    state_dir.mkdir(parents=True, exist_ok=True)
    cal = ConfidenceCalibrator(data_dir=str(state_dir))
    cal.save_calibration()
    expected = state_dir / 'calibration_state.json'
    assert expected.is_file()


def test_confidence_calibrator_cross_scope_isolation(tmp_path: Path):
    from src.coordination.confidence_calibrator import ConfidenceCalibrator
    a = ScopePathResolver(tmp_path, scope='alpha').store_root('state')
    b = ScopePathResolver(tmp_path, scope='beta').store_root('state')
    a.mkdir(parents=True, exist_ok=True)
    b.mkdir(parents=True, exist_ok=True)
    cal_a = ConfidenceCalibrator(data_dir=str(a))
    cal_a.save_calibration()
    assert not (b / 'calibration_state.json').exists()


# --------------------------------------------------------------------- #
# RoutingManager weights                                                #
# --------------------------------------------------------------------- #

def _make_routing_manager():
    """RoutingManager has heavy DI requirements; provide minimal
    stubs for the constructor so the test stays focused on the
    weight persistence path."""
    from src.coordination.routing_manager import RoutingManager
    return RoutingManager(
        memory_signal_config={},
        pattern_getter_fn=lambda: {},
        phrases_checker_fn=lambda *a, **kw: False,
        task_type_keywords_fn=lambda: {},
        kg_patterns_fn=lambda: [],
    )


def test_routing_manager_save_weights_to_resolver_path(tmp_path: Path):
    """6.5a contract: RoutingManager grows a save_weights(resolver)
    adapter that writes routing_weights.json under
    data/<scope>/state/.
    """
    rm = _make_routing_manager()
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    rm.save_weights(resolver)
    expected = tmp_path / 'alpha' / 'state' / 'routing_weights.json'
    assert expected.is_file()


def test_routing_manager_load_weights_round_trip(tmp_path: Path):
    rm = _make_routing_manager()
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    # Mutate one weight + persist.
    rm.strategy_weights['semantic_search'] = 1.7
    rm.save_weights(resolver)
    # Build a fresh manager, load, check the weight survived.
    rm2 = _make_routing_manager()
    rm2.load_weights(resolver)
    assert rm2.strategy_weights.get('semantic_search') == 1.7


def test_routing_manager_default_scope_reads_legacy_weights(tmp_path: Path):
    """Per L4: default-scope reads both new layout AND legacy
    data/state/routing_weights.json (the path RoutingManager has
    used historically). On-disk schema uses 'weights' /
    'performance' / 'type_weights' keys per the existing
    _save_persisted_weights serialiser.
    """
    legacy_dir = tmp_path / 'state'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / 'routing_weights.json'
    legacy_file.write_text(json.dumps({
        'weights': {'legacy_marker': 2.5},
        'performance': {},
        'type_weights': {},
    }))
    rm = _make_routing_manager()
    resolver = ScopePathResolver(tmp_path, scope='default')
    rm.load_weights(resolver)
    assert rm.strategy_weights.get('legacy_marker') == 2.5


def test_routing_manager_non_default_scope_ignores_legacy(tmp_path: Path):
    legacy_dir = tmp_path / 'state'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / 'routing_weights.json').write_text(json.dumps({
        'weights': {'legacy_marker': 99.0},
        'performance': {},
        'type_weights': {},
    }))
    rm = _make_routing_manager()
    resolver = ScopePathResolver(tmp_path, scope='alice')
    rm.load_weights(resolver)
    assert rm.strategy_weights.get('legacy_marker') is None, (
        'non-default scope must not pick up legacy global weights'
    )


# --------------------------------------------------------------------- #
# Default-scope read fallback for the constructor-arg stores            #
# --------------------------------------------------------------------- #

def test_consolidated_fact_store_default_scope_reads_legacy(tmp_path: Path):
    """If an existing pre-Phase-6 file lives at
    data/state/consolidated_facts.json, the default-scope store
    must surface its contents on load. On-disk schema is
    {entity: [ConsolidatedFact-dict, ...]}.
    """
    from src.memory.consolidated_fact_store import ConsolidatedFactStore
    legacy = tmp_path / 'state'
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / 'consolidated_facts.json').write_text(json.dumps({
        'caroline': [
            {
                'entity': 'caroline',
                'fact_text': 'painted a bridge',
                'category': 'activity',
                'confidence': 0.9,
                'source_count': 2,
                'first_seen': '2026-05-01T00:00:00',
                'last_updated': '2026-05-01T00:00:00',
            },
        ],
    }))
    resolver = ScopePathResolver(tmp_path, scope='default')
    store = ConsolidatedFactStore(
        data_dir=resolver.store_root('state'),
        legacy_paths=resolver.legacy_paths('state', 'consolidated_facts.json'),
    )
    facts = store.get_entity_facts('caroline')
    assert facts and any('painted a bridge' in str(f) for f in facts)


def test_confidence_calibrator_default_scope_reads_legacy(tmp_path: Path):
    from src.coordination.confidence_calibrator import ConfidenceCalibrator
    legacy = tmp_path / 'state'
    legacy.mkdir(parents=True, exist_ok=True)
    # On-disk schema: {'regions': {<region_name>: <RegionCalibrationState.to_dict()>}}
    (legacy / 'calibration_state.json').write_text(json.dumps({
        'regions': {
            'hippocampus': {
                'calibration_factor': 1.42,
                'success_count': 0,
                'failure_count': 0,
                'total_queries': 0,
                'avg_raw_score': 0.5,
                'last_updated': '',
            },
        }
    }))
    resolver = ScopePathResolver(tmp_path, scope='default')
    cal = ConfidenceCalibrator(
        data_dir=str(resolver.store_root('state')),
        legacy_paths=resolver.legacy_paths('state', 'calibration_state.json'),
    )
    factor = cal.region_states['hippocampus'].calibration_factor
    assert factor == pytest.approx(1.42)
