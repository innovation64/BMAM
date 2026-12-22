"""Phase 6.5e.1 — coordinator wires identity stores on scope switch.

Asserts that ``attach_state(scope)`` retargets both the
SoulState identity paths and the UserPortraitManager singleton
to the scope-derived ``data/<scope>/identity/`` directory:

  - data/<scope>/identity/user_portraits.json
  - data/<scope>/identity/insights.log
  - data/<scope>/identity/value_profiles.json

Also verifies the in-memory invariant: after attach_state(B),
SoulState's user_profile and UserPortraitManager.cache reflect
B's data only — A's identity state is gone.

Default scope reads legacy ``data/value_profiles.json`` and
``data/user_portraits.json`` once via the resolver's legacy_paths
hook. Insights log is append-only and not read on bootstrap (per
the unit test rationale: merging logs across boots would re-emit
history into the wrong scope).

Red until 6.5e.1 impl wires the coordinator hook.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_attach_state_rebinds_soul_state_to_scoped_paths(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alpha')

    soul = coord.soul_state
    assert soul._value_profiles_path == (  # noqa: SLF001
        tmp_path / 'alpha' / 'identity' / 'value_profiles.json'
    )
    assert soul._insights_log_path == (  # noqa: SLF001
        tmp_path / 'alpha' / 'identity' / 'insights.log'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_attach_state_rebinds_user_portrait_manager_to_scope(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alpha')

    from src.agents.core.user_portrait_manager import get_user_portrait_manager
    mgr = get_user_portrait_manager()
    assert mgr.storage_path == (
        tmp_path / 'alpha' / 'identity' / 'user_portraits.json'
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_scope_switch_clears_soul_state_in_memory(
    tmp_path, monkeypatch,
):
    """After attach_state(B), prior scope's user_profile
    preferences must not be visible. SoulState is a singleton
    so the rebind path has to clear in-memory state."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    soul = coord.soul_state

    # Pollute scope=default with a preference.
    soul.add_user_preference('alpha-only', 'like', 0.5)
    assert any('alpha-only' in str(k) for k in soul.user_profile.preferences)

    await coord.stop()
    await coord.attach_state('beta')
    # beta's identity is fresh; alpha-only must be invisible.
    assert not any(
        'alpha-only' in str(k) for k in coord.soul_state.user_profile.preferences
    )
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_bootstraps_legacy_value_profiles(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    # Pre-seed a legacy value_profiles.json BEFORE coord init.
    legacy_vp = tmp_path / 'value_profiles.json'
    legacy_vp.write_text(json.dumps({
        'user_profile': {
            'identity_name': 'Pre-Phase-6 Alice',
            'identity_description': '',
            'preferences': {'like:legacy_marker': {
                'category': 'like', 'item': 'legacy_marker',
                'confidence': 0.9, 'source_count': 1,
                'first_seen': '2026-01-01T00:00:00',
                'last_updated': '2026-01-01T00:00:00',
            }},
            'short_term_goals': [],
            'long_term_goals': [],
            'taboos': [],
            'style_constraints': {},
            'updated_at': '2026-01-01T00:00:00',
        },
        'system_profile': {
            'identity_name': 'BMAM',
            'identity_description': '',
            'preferences': {},
            'short_term_goals': [],
            'long_term_goals': [],
            'taboos': [],
            'style_constraints': {},
            'updated_at': '2026-01-01T00:00:00',
        },
    }))

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    soul = coord.soul_state
    # Default scope should have surfaced the legacy profile.
    assert soul.user_profile.identity_name == 'Pre-Phase-6 Alice'
    assert 'like:legacy_marker' in soul.user_profile.preferences
    await coord.stop()


@pytest.mark.asyncio
async def test_non_default_scope_does_not_see_legacy_value_profiles(
    tmp_path, monkeypatch,
):
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    legacy_vp = tmp_path / 'value_profiles.json'
    legacy_vp.write_text(json.dumps({
        'user_profile': {
            'identity_name': 'Legacy',
            'identity_description': '',
            'preferences': {},
            'short_term_goals': [],
            'long_term_goals': [],
            'taboos': [],
            'style_constraints': {},
            'updated_at': '2026-01-01T00:00:00',
        },
        'system_profile': {
            'identity_name': 'BMAM',
            'identity_description': '',
            'preferences': {},
            'short_term_goals': [],
            'long_term_goals': [],
            'taboos': [],
            'style_constraints': {},
            'updated_at': '2026-01-01T00:00:00',
        },
    }))

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    await coord.stop()
    await coord.attach_state('alice')
    # alice scope: legacy is invisible.
    assert coord.soul_state.user_profile.identity_name != 'Legacy'
    await coord.stop()


@pytest.mark.asyncio
async def test_default_scope_writes_only_new_layout(tmp_path, monkeypatch):
    """Confirm that subsequent writes after default-scope attach
    land in data/default/identity/, not at data/."""
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    coord.soul_state.add_user_preference('coffee', 'like', 0.6)
    new_vp = tmp_path / 'default' / 'identity' / 'value_profiles.json'
    legacy_vp = tmp_path / 'value_profiles.json'
    assert new_vp.is_file()
    # Legacy file must NOT have been touched by the new write.
    if legacy_vp.exists():
        # If the test environment had a legacy seed, that's fine —
        # we only care that no NEW write went there. Read its
        # content and assert it does NOT contain 'coffee'.
        text = legacy_vp.read_text()
        assert 'coffee' not in text
    await coord.stop()
