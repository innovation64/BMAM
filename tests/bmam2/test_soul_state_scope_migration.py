"""Phase 6.5e.1 — SoulState scope migration.

SoulState is a process-wide singleton that holds value_profiles
(persisted to disk) and an insights log (append-only). Phase 6.5e.1
adds a ``rebind_identity_paths`` method that:

  1. clears in-memory value_profiles + insight cache (so a
     scope switch can't leak prior-scope identity state)
  2. updates the insights_log_path + value_profiles_path
  3. reloads value_profiles from the new path (or legacy
     fallback for default scope)

Coordinator wiring is exercised in
``test_identity_state_scoped_paths.py`` (integration); this file
is unit-level on the SoulState class.

Layout:
  new       data/<scope>/identity/insights.log
            data/<scope>/identity/value_profiles.json
  legacy    data/insights.log + data/value_profiles.json (default
            only; insights.log has no read-fallback because it is
            append-only and merging logs across boots would
            re-emit history into the wrong scope)

Red until 6.5e.1 impl lands.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_value_profiles(legacy_path: Path):
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({
        'user_profile': {
            'identity_name': 'Legacy Alice',
            'identity_description': 'Pre-Phase-6 user',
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


# --------------------------------------------------------------------- #
# rebind_identity_paths: clears + sets + reloads                        #
# --------------------------------------------------------------------- #

def test_rebind_clears_in_memory_profiles(tmp_path: Path):
    """A scope switch must not leak the previous scope's
    user_profile preferences. After ``rebind_identity_paths``,
    in-memory state should reflect the NEW path's contents only.
    """
    from src.coordination.soul_state import SoulState
    soul = SoulState()
    # Pollute the user_profile with a marker.
    soul.user_profile.add_preference('alpha-only', 'like', 0.5)
    assert 'like:alpha-only' in soul.user_profile.preferences

    # Rebind to a fresh empty path. The previous preference must
    # NOT survive the switch.
    new_vp = tmp_path / 'beta' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'beta' / 'identity' / 'insights.log'
    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=[],
    )
    assert 'like:alpha-only' not in soul.user_profile.preferences


def test_rebind_loads_from_new_path_when_present(tmp_path: Path):
    from src.coordination.soul_state import SoulState
    soul = SoulState()
    new_vp = tmp_path / 'alpha' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'alpha' / 'identity' / 'insights.log'
    new_vp.parent.mkdir(parents=True, exist_ok=True)
    _seed_legacy_value_profiles(new_vp)

    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=[],
    )
    assert soul.user_profile.identity_name == 'Legacy Alice'
    assert 'like:legacy_marker' in soul.user_profile.preferences


def test_rebind_default_scope_reads_legacy_value_profiles(tmp_path: Path):
    """When new path doesn't exist but a legacy path does,
    rebind_identity_paths should load from the legacy file."""
    from src.coordination.soul_state import SoulState
    soul = SoulState()
    legacy_vp = tmp_path / 'value_profiles.json'
    new_vp = tmp_path / 'default' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'default' / 'identity' / 'insights.log'
    _seed_legacy_value_profiles(legacy_vp)

    resolver = ScopePathResolver(tmp_path, scope='default')
    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=resolver.legacy_paths(
            'identity', 'value_profiles.json',
        ),
    )
    assert soul.user_profile.identity_name == 'Legacy Alice'


def test_rebind_non_default_ignores_legacy(tmp_path: Path):
    from src.coordination.soul_state import SoulState
    soul = SoulState()
    legacy_vp = tmp_path / 'value_profiles.json'
    new_vp = tmp_path / 'alice' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'alice' / 'identity' / 'insights.log'
    _seed_legacy_value_profiles(legacy_vp)

    resolver = ScopePathResolver(tmp_path, scope='alice')
    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=resolver.legacy_paths(
            'identity', 'value_profiles.json',
        ),
    )
    assert soul.user_profile.identity_name != 'Legacy Alice'


# --------------------------------------------------------------------- #
# write paths after rebind                                              #
# --------------------------------------------------------------------- #

def test_value_profile_writes_go_to_new_path_after_rebind(tmp_path: Path):
    from src.coordination.soul_state import SoulState
    soul = SoulState()
    new_vp = tmp_path / 'alpha' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'alpha' / 'identity' / 'insights.log'
    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=[],
    )
    soul.add_user_preference('coffee', 'like', 0.5)
    assert new_vp.is_file()
    payload = json.loads(new_vp.read_text())
    prefs = payload.get('user_profile', {}).get('preferences', {})
    assert any('coffee' in str(k) for k in prefs.keys())


def test_insights_log_writes_to_new_path_after_rebind(tmp_path: Path):
    from src.coordination.soul_state import SoulState, Insight
    soul = SoulState()
    new_vp = tmp_path / 'alpha' / 'identity' / 'value_profiles.json'
    new_log = tmp_path / 'alpha' / 'identity' / 'insights.log'
    soul.rebind_identity_paths(
        insights_log_path=new_log,
        value_profiles_path=new_vp,
        legacy_value_profile_paths=[],
    )
    soul.record_insight(
        trigger_type='reflection',
        trigger_reason='test',
        conclusion='alpha cares about coffee',
        confidence=0.5,
    )
    assert new_log.is_file()
    text = new_log.read_text()
    assert 'alpha cares about coffee' in text
