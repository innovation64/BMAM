"""Default-scope legacy back-compat tests (Phase 6.1 / 6.2 API).

Locks L4 from docs/bmam-2/06-namespace-isolation.md:

  read order:    data/default/<store>/...      ← new (preferred)
                 data/<store>/<scope=default>/ ← legacy (fallback)

  write target:  data/default/<store>/...      ← new (always)

  non-default scopes:  no legacy fallback at all.

API shape (locked in 6.2):
  resolver.legacy_paths(store: str, *parts: str) -> list[Path]

Returns the Phase-2/3 historical paths the default scope should
ALSO consult on read. Empty list for any non-default scope.

The actual "read both, write new" wiring on Phase-2/3 storage
classes lands in commits 6.4/6.5; 6.1/6.2 only assert the
contract the resolver publishes so storage classes can implement
the read-both behaviour deterministically.

Red until commit 6.2 lands src/coordination/scope_paths.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# ---------- legacy_paths() shape ----------

def test_default_scope_legacy_paths_for_events_non_empty(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('events', 'events.jsonl')
    assert isinstance(legacy, list)
    assert len(legacy) >= 1


def test_non_default_scope_has_no_legacy_paths(tmp_path: Path):
    """Per L4: only the default scope is back-compat."""
    for scope in ('alpha', 'user_42', 'session.beta'):
        resolver = ScopePathResolver(tmp_path, scope=scope)
        for store in (
            'events', 'traces', 'signals', 'memory',
            'state', 'cache', 'applications',
        ):
            assert resolver.legacy_paths(store) == [], (
                f'scope {scope!r} must not have legacy paths for {store!r}; '
                f'got {resolver.legacy_paths(store)}'
            )


# ---------- legacy paths match the Phase-2/3 historical layout ----------

@pytest.mark.parametrize('store,parts,expected_relative', [
    # Phase 2.1 events log: data/events/default/events.jsonl
    ('events',  ('events.jsonl',),
     ('events', 'default', 'events.jsonl')),
    # Phase 3.1 traces log: data/traces/default/<date>/traces.jsonl
    ('traces',  ('2026-05-01', 'traces.jsonl'),
     ('traces', 'default', '2026-05-01', 'traces.jsonl')),
    # Phase 3.2 signals log: data/signals/default/<date>/signals.jsonl
    ('signals', ('2026-05-01', 'signals.jsonl'),
     ('signals', 'default', '2026-05-01', 'signals.jsonl')),
    # Memory DB / state / caches were never per-scope in Phase 2/3.
    # Their legacy locations are global, NOT under `default`.
    ('memory',  ('brain_memory.db',),
     ('memory', 'brain_memory.db')),
    ('state',   ('hippocampus_state.json',),
     ('state', 'hippocampus_state.json')),
    ('cache',   ('faiss_index',),
     ('cache', 'faiss_index')),
])
def test_default_legacy_paths_match_phase_2_3_locations(
    tmp_path: Path, store: str, parts: tuple, expected_relative: tuple,
):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths(store, *parts)
    expected = tmp_path
    for part in expected_relative:
        expected = expected / part
    assert expected in legacy, (
        f'legacy_paths({store!r}, {parts!r}) does not include {expected}; '
        f'got {legacy}'
    )


# ---------- new vs legacy path divergence (default) ----------

def test_default_new_and_legacy_event_paths_differ(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    new = resolver.path_for('events', 'events.jsonl')
    legacy = resolver.legacy_paths('events', 'events.jsonl')
    assert legacy
    assert new not in legacy
    # And the new layout is under data/default/, not data/events/.
    assert new.is_relative_to(tmp_path / 'default')
    assert all(p.is_relative_to(tmp_path / 'events') for p in legacy), (
        f'legacy events paths must be under data/events/; got {legacy}'
    )


# ---------- non-default scope path safety ----------

def test_non_default_scope_paths_under_scope_root(tmp_path: Path):
    """Non-default scopes must place every store strictly under
    data/<scope>/. There is no 'default' fallback to fall back
    onto — the scope IS the boundary.
    """
    resolver = ScopePathResolver(tmp_path, scope='alice')
    expected_root = tmp_path / 'alice'
    for store in (
        'events', 'traces', 'signals', 'memory',
        'cache', 'state', 'applications',
    ):
        path = resolver.store_root(store)
        assert path.is_relative_to(expected_root), (
            f'{store} = {path} is not under {expected_root}'
        )
