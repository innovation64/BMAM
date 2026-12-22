"""Phase 6.5e.1 — UserPortraitManager scope path migration.

Locks the rule: scope-isolated user portraits with one-time
default-bootstrap from the legacy ``data/user_portraits.json``
location. Mirrors the 6.5c/d pattern (no permanent dual-read).

Layout:
  new       data/<scope>/identity/user_portraits.json
  legacy    data/user_portraits.json (default scope only)

Red until 6.5e.1 impl lands.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _seed_legacy_portraits(legacy_path: Path, *, user_id: str = 'legacy_user'):
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat()
    legacy_path.write_text(json.dumps({
        user_id: {
            'user_id': user_id,
            'summary': 'pre-Phase-6 portrait',
            'likes': ['hiking'],
            'dislikes': [],
            'habits': [],
            'interests': [],
            'facts': [],
            'skills': [],
            'goals': [],
            'memory_count': 0,
            'confidence': 0.5,
            'created_at': now,
            'updated_at': now,
            'last_accessed': now,
            'version': 1,
            'update_count': 0,
        },
    }))


# --------------------------------------------------------------------- #
# resolver: 'identity' store                                            #
# --------------------------------------------------------------------- #

def test_resolver_identity_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.store_root('identity') == tmp_path / 'alpha' / 'identity'


def test_resolver_default_legacy_path_for_identity(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('identity', 'user_portraits.json')
    assert tmp_path / 'user_portraits.json' in legacy


def test_resolver_non_default_no_identity_legacy(tmp_path: Path):
    for scope in ('alpha', 'user_42'):
        resolver = ScopePathResolver(tmp_path, scope=scope)
        assert resolver.legacy_paths('identity', 'user_portraits.json') == []


# --------------------------------------------------------------------- #
# UserPortraitManager: writes/reads under scoped path                   #
# --------------------------------------------------------------------- #

def test_writes_to_scoped_path(tmp_path: Path):
    from src.agents.core.user_portrait_manager import UserPortraitManager
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    storage = resolver.path_for('identity', 'user_portraits.json')
    mgr = UserPortraitManager(storage_path=storage)
    mgr.update_preference('alice', 'likes', 'coffee')
    assert storage.is_file()


def test_cross_scope_isolation(tmp_path: Path):
    from src.agents.core.user_portrait_manager import UserPortraitManager
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'identity', 'user_portraits.json',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'identity', 'user_portraits.json',
    )
    mgr_a = UserPortraitManager(storage_path=a)
    mgr_a.update_preference('alice', 'likes', 'alpha-only')

    mgr_b = UserPortraitManager(storage_path=b)
    portrait_b = mgr_b.cache.get('alice')
    if portrait_b is not None:
        assert 'alpha-only' not in portrait_b.likes


def test_default_scope_reads_legacy_user_portraits(tmp_path: Path):
    """Default-scope construction with legacy_paths kwarg must
    surface a pre-Phase-6 user_portraits.json file when the new
    scoped path does not yet exist.
    """
    from src.agents.core.user_portrait_manager import UserPortraitManager
    legacy = tmp_path / 'user_portraits.json'
    _seed_legacy_portraits(legacy, user_id='alice_legacy')

    resolver = ScopePathResolver(tmp_path, scope='default')
    storage = resolver.path_for('identity', 'user_portraits.json')
    mgr = UserPortraitManager(
        storage_path=storage,
        legacy_paths=resolver.legacy_paths('identity', 'user_portraits.json'),
    )
    assert 'alice_legacy' in mgr.cache


def test_non_default_scope_ignores_legacy(tmp_path: Path):
    from src.agents.core.user_portrait_manager import UserPortraitManager
    legacy = tmp_path / 'user_portraits.json'
    _seed_legacy_portraits(legacy, user_id='alice_legacy')

    resolver = ScopePathResolver(tmp_path, scope='alice')
    storage = resolver.path_for('identity', 'user_portraits.json')
    mgr = UserPortraitManager(
        storage_path=storage,
        legacy_paths=resolver.legacy_paths('identity', 'user_portraits.json'),
    )
    assert 'alice_legacy' not in mgr.cache


# --------------------------------------------------------------------- #
# rebind() across scopes                                                #
# --------------------------------------------------------------------- #

def test_rebind_clears_cache_and_retargets(tmp_path: Path):
    from src.agents.core.user_portrait_manager import UserPortraitManager
    a = tmp_path / 'alpha' / 'identity' / 'user_portraits.json'
    b = tmp_path / 'beta' / 'identity' / 'user_portraits.json'

    mgr = UserPortraitManager(storage_path=a)
    mgr.update_preference('alice', 'likes', 'alpha-only')

    mgr.rebind(storage_path=b, legacy_paths=[])
    # Cache cleared — alpha's data must not survive into beta.
    assert 'alice' not in mgr.cache
    assert mgr.storage_path == b


def test_rebind_with_legacy_paths_for_default(tmp_path: Path):
    """rebind() consults legacy_paths so a coordinator that
    re-attaches to the default scope picks up legacy portraits
    even after first construction against a non-default scope.
    """
    from src.agents.core.user_portrait_manager import UserPortraitManager
    legacy = tmp_path / 'user_portraits.json'
    new_default = tmp_path / 'default' / 'identity' / 'user_portraits.json'
    _seed_legacy_portraits(legacy, user_id='legacy_via_rebind')

    initial = tmp_path / 'tmp.json'
    mgr = UserPortraitManager(storage_path=initial)
    mgr.rebind(storage_path=new_default, legacy_paths=[legacy])
    assert 'legacy_via_rebind' in mgr.cache
