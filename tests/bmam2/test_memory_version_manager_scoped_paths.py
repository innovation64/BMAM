"""Phase 6.5a — MemoryVersionManager scoped paths.

MemoryVersionManager owns two top-level directories:

  data/current/      live state snapshot (auto_save target)
  data/checkpoints/  named checkpoints + their index

Both must move under ``data/<scope>/`` for Phase 6 namespace
isolation. The default scope must additionally read legacy
``data/current/`` and ``data/checkpoints/`` so a coordinator
upgrading from a pre-Phase-6 build still finds its history.

The migrated MemoryVersionManager accepts a `data_dir` argument
that the coordinator wires from ``resolver.root`` (i.e. the
per-scope root). The class itself doesn't need to know about
ScopePathResolver — the coordinator-side wiring does.

Resolver additions exercised here (must be added in 6.5a impl):

  resolver.legacy_paths('current')      -> [<data_dir>/current]
  resolver.legacy_paths('checkpoints')  -> [<data_dir>/checkpoints]

Red until 6.5a impl lands.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


def test_resolver_publishes_legacy_current_path(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('current')
    assert tmp_path / 'current' in legacy, (
        f'default-scope legacy_paths(\"current\") must include '
        f'{tmp_path / "current"}; got {legacy}'
    )


def test_resolver_publishes_legacy_checkpoints_path(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('checkpoints')
    assert tmp_path / 'checkpoints' in legacy


def test_resolver_non_default_has_no_current_legacy(tmp_path: Path):
    for scope in ('alpha', 'user_42'):
        resolver = ScopePathResolver(tmp_path, scope=scope)
        assert resolver.legacy_paths('current') == []
        assert resolver.legacy_paths('checkpoints') == []


def test_version_manager_uses_scope_root(tmp_path: Path):
    """When the coordinator wires MemoryVersionManager with
    data_dir = resolver.root, the manager's ``current_dir`` and
    ``checkpoints_dir`` must land under data/<scope>/."""
    from src.memory.memory_version_manager import MemoryVersionManager
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    mgr = MemoryVersionManager(coordinator=None, data_dir=resolver.scope_root)
    assert mgr.current_dir == tmp_path / 'alpha' / 'current'
    assert mgr.checkpoints_dir == tmp_path / 'alpha' / 'checkpoints'
    # Constructor mkdir's both under the per-scope root.
    assert mgr.current_dir.is_dir()
    assert mgr.checkpoints_dir.is_dir()


def test_version_manager_default_scope_under_default_subtree(tmp_path: Path):
    from src.memory.memory_version_manager import MemoryVersionManager
    resolver = ScopePathResolver(tmp_path, scope='default')
    mgr = MemoryVersionManager(coordinator=None, data_dir=resolver.scope_root)
    assert mgr.current_dir == tmp_path / 'default' / 'current'
    assert mgr.checkpoints_dir == tmp_path / 'default' / 'checkpoints'


def _checkpoint_index_payload(name: str, archive: str = '/tmp/x.tar.gz'):
    """Minimal valid `_load_checkpoints_index` payload."""
    return {
        'version': '1.0.0',
        'checkpoints': [
            {
                'name': name,
                'archive_path': archive,
                'created_at': '2026-05-01T00:00:00',
                'description': 'test',
                'tags': [],
                'memory_count': 0,
                'is_current': False,
            },
        ],
    }


def test_version_manager_cross_scope_isolation(tmp_path: Path):
    """A's checkpoint index must not appear in B's view."""
    from src.memory.memory_version_manager import MemoryVersionManager
    resolver_a = ScopePathResolver(tmp_path, scope='alpha')
    resolver_b = ScopePathResolver(tmp_path, scope='beta')
    mgr_a = MemoryVersionManager(coordinator=None, data_dir=resolver_a.scope_root)
    # Seed an index under A.
    (mgr_a.checkpoints_dir / 'checkpoints.index.json').write_text(
        json.dumps(_checkpoint_index_payload('v1'))
    )
    mgr_b = MemoryVersionManager(coordinator=None, data_dir=resolver_b.scope_root)
    assert mgr_b.checkpoints == [], (
        f'B must not see A\'s checkpoint index; got {mgr_b.checkpoints}'
    )


def test_version_manager_default_reads_legacy_index(tmp_path: Path):
    """Default-scope MemoryVersionManager must surface a pre-Phase-6
    checkpoints index sitting at the legacy
    ``data/checkpoints/checkpoints.index.json`` path. The
    coordinator wires the legacy_checkpoints_dirs argument from
    the resolver's legacy_paths('checkpoints').
    """
    from src.memory.memory_version_manager import MemoryVersionManager
    legacy_ckpt_dir = tmp_path / 'checkpoints'
    legacy_ckpt_dir.mkdir(parents=True, exist_ok=True)
    (legacy_ckpt_dir / 'checkpoints.index.json').write_text(
        json.dumps(_checkpoint_index_payload('pre6'))
    )
    resolver = ScopePathResolver(tmp_path, scope='default')
    mgr = MemoryVersionManager(
        coordinator=None,
        data_dir=resolver.scope_root,
        legacy_checkpoints_dirs=resolver.legacy_paths('checkpoints'),
    )
    names = [c.name for c in mgr.checkpoints]
    assert 'pre6' in names, (
        f'default-scope MemoryVersionManager must read legacy '
        f'checkpoints index; got {names}'
    )


def test_version_manager_non_default_does_not_read_legacy(tmp_path: Path):
    from src.memory.memory_version_manager import MemoryVersionManager
    legacy_ckpt_dir = tmp_path / 'checkpoints'
    legacy_ckpt_dir.mkdir(parents=True, exist_ok=True)
    (legacy_ckpt_dir / 'checkpoints.index.json').write_text(
        json.dumps(_checkpoint_index_payload('pre6'))
    )
    resolver = ScopePathResolver(tmp_path, scope='alice')
    # Non-default scope: legacy_paths('checkpoints') returns [].
    mgr = MemoryVersionManager(
        coordinator=None,
        data_dir=resolver.scope_root,
        legacy_checkpoints_dirs=resolver.legacy_paths('checkpoints'),
    )
    names = [c.name for c in mgr.checkpoints]
    assert 'pre6' not in names
