"""ScopePathResolver contract tests (Phase 6.1 / 6.2 API).

Locks the four invariants the user explicitly named:

  1. same logical store + different scope → different absolute path
  2. default scope resolves under data/<root>/default/...
  3. path-traversal scope values are rejected (e.g. "../x")
  4. resolver does NOT return legacy global paths
     (i.e. data/<store>/ root) as write targets

Plus the load-bearing one the user pinned for 6.1:
  - ScopeNotAttachedError is importable and is the right shape

API (locked for 6.2 in user-revised form):

  ScopeNotAttachedError(RuntimeError)
  ScopePathResolver(root: Path, scope: str)
    .scope_id  -> str (canonical; '_default'/'_default/_default/latest' → 'default')
    .is_default_scope -> bool
    .store_root(store) -> Path  (data/<scope>/<store>)
    .path_for(store, *parts) -> Path
    .legacy_paths(store, *parts) -> list[Path]   ([] for non-default)

Red until commit 6.2 lands src/coordination/scope_paths.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.coordination.scope_paths import (
    ScopeNotAttachedError,
    ScopePathResolver,
)


# ---------- scope value space (Q2) ----------

def test_scope_must_be_non_empty(tmp_path: Path):
    for bad in ('', ' ', '\t', '\n'):
        with pytest.raises(ValueError):
            ScopePathResolver(tmp_path, scope=bad)


def test_scope_pattern_rejects_path_traversal(tmp_path: Path):
    """A scope that escapes its root via '..' or '/' must be rejected
    at construction. Load-bearing security guard for namespace
    isolation: if scope can be '../x' the entire isolation
    boundary collapses.
    """
    for bad in ('..', '../x', '../../etc', 'a/b', 'a\\b', './x', '/abs'):
        with pytest.raises(ValueError):
            ScopePathResolver(tmp_path, scope=bad)


def test_scope_pattern_rejects_other_dangerous_characters(tmp_path: Path):
    for bad in ('a b', 'a\x00b', 'a\nb', 'a:b', 'a*b'):
        with pytest.raises(ValueError):
            ScopePathResolver(tmp_path, scope=bad)


def test_scope_pattern_accepts_safe_characters(tmp_path: Path):
    """Per Q2: ^[a-zA-Z0-9._-]{1,64}$ is the allowlist."""
    for ok in ('default', 'user_42', 'A.B-C', 'x'):
        resolver = ScopePathResolver(tmp_path, scope=ok)
        assert resolver.scope_id == ok


def test_scope_length_capped_at_64(tmp_path: Path):
    ok = 'a' * 64
    bad = 'a' * 65
    ScopePathResolver(tmp_path, scope=ok)  # must not raise
    with pytest.raises(ValueError):
        ScopePathResolver(tmp_path, scope=bad)


# ---------- default-scope canonicalisation ----------

@pytest.mark.parametrize('raw', [
    'default', '_default', '_default/_default/latest',
])
def test_default_scope_aliases_canonicalise_to_default(tmp_path: Path, raw: str):
    """Phase 1 lifecycle uses internal ids like
    '_default/_default/latest' for the legacy default scope. The
    resolver must not produce a three-level data/_default/_default/...
    path — those are canonicalised to 'default'.
    """
    resolver = ScopePathResolver(tmp_path, scope=raw)
    assert resolver.scope_id == 'default'
    assert resolver.is_default_scope is True


def test_non_default_scope_id_is_unchanged(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    assert resolver.scope_id == 'alpha'
    assert resolver.is_default_scope is False


# ---------- root layout (L1) ----------

def test_default_scope_store_root_under_data_default(tmp_path: Path):
    """data/<root>/default/<store>/."""
    resolver = ScopePathResolver(tmp_path, scope='default')
    assert resolver.store_root('events') == tmp_path / 'default' / 'events'


def test_non_default_scope_store_root_under_data_scope(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    assert resolver.store_root('events') == tmp_path / 'alice' / 'events'


def test_path_for_under_store_root(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    assert (
        resolver.path_for('events', 'events.jsonl')
        == tmp_path / 'alice' / 'events' / 'events.jsonl'
    )


def test_path_for_supports_nested_parts(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    assert (
        resolver.path_for('traces', '2026-05-01', 'traces.jsonl')
        == tmp_path / 'alice' / 'traces' / '2026-05-01' / 'traces.jsonl'
    )


# ---------- per-store paths differ across scopes ----------

@pytest.mark.parametrize('store', [
    'events', 'traces', 'signals', 'memory',
    'cache', 'state', 'applications',
])
def test_same_store_different_scope_different_path(tmp_path: Path, store: str):
    a = ScopePathResolver(tmp_path, scope='alpha')
    b = ScopePathResolver(tmp_path, scope='beta')
    assert a.store_root(store) != b.store_root(store)


# ---------- path part validation ----------

def test_path_for_rejects_traversal_parts(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    for bad in ('..', '.', '', 'a/b', 'a\\b', '/abs'):
        with pytest.raises(ValueError):
            resolver.path_for('events', bad)


def test_path_for_rejects_traversal_in_store_name(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    for bad in ('..', '.', '', 'a/b', '/abs'):
        with pytest.raises(ValueError):
            resolver.path_for(bad, 'x.jsonl')


def test_store_root_rejects_traversal(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='alice')
    for bad in ('..', '.', '', 'a/b'):
        with pytest.raises(ValueError):
            resolver.store_root(bad)


# ---------- L1: scope-first, never legacy data/<store>/ root ----------

@pytest.mark.parametrize('store', [
    'events', 'traces', 'signals', 'memory',
    'cache', 'state', 'applications',
])
def test_resolver_does_not_emit_legacy_global_paths(tmp_path: Path, store: str):
    """A non-default resolver must never produce a path that sits
    under data/<store>/ at the root. This is what would happen if
    the implementation accidentally fell back to the Phase-2/3
    layout (the bug the resolver exists to prevent).
    """
    resolver = ScopePathResolver(tmp_path, scope='alice')
    forbidden_root = tmp_path / store
    path = resolver.store_root(store)
    parents = set(path.parents)
    assert forbidden_root not in parents, (
        f'{store} resolved under legacy root {forbidden_root}: {path}'
    )


# ---------- legacy_paths() shape ----------

def test_default_scope_legacy_paths_non_empty_for_known_stores(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('events', 'events.jsonl')
    assert isinstance(legacy, list)
    assert len(legacy) >= 1


def test_non_default_scope_legacy_paths_always_empty(tmp_path: Path):
    """Per L4: only the default scope is back-compat. Other scopes
    are new from day one — no legacy paths to migrate from.
    """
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


def test_default_legacy_path_for_events_matches_phase_2_layout(tmp_path: Path):
    """Phase 2 wrote events to data/events/<scope>/events.jsonl. The
    legacy paths for the default scope must reproduce that exact
    location so a read-both consumer in 6.4/6.5 can discover
    pre-Phase-6 files.
    """
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('events', 'events.jsonl')
    assert tmp_path / 'events' / 'default' / 'events.jsonl' in legacy


def test_default_legacy_path_for_traces_matches_phase_3_1_layout(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('traces', '2026-05-01', 'traces.jsonl')
    assert (
        tmp_path / 'traces' / 'default' / '2026-05-01' / 'traces.jsonl'
        in legacy
    )


def test_default_legacy_path_for_signals_matches_phase_3_2_layout(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    legacy = resolver.legacy_paths('signals', '2026-05-01', 'signals.jsonl')
    assert (
        tmp_path / 'signals' / 'default' / '2026-05-01' / 'signals.jsonl'
        in legacy
    )


def test_default_new_and_legacy_event_paths_differ(tmp_path: Path):
    """The new write path and the legacy read path for the events
    log must not collapse to the same path. If they did, every
    write would immediately become a 'legacy' read and the
    migration story would be broken.
    """
    resolver = ScopePathResolver(tmp_path, scope='default')
    new = resolver.path_for('events', 'events.jsonl')
    legacy = resolver.legacy_paths('events', 'events.jsonl')
    assert legacy and new not in legacy


# ---------- legacy_paths input validation ----------

def test_legacy_paths_rejects_traversal_parts(tmp_path: Path):
    resolver = ScopePathResolver(tmp_path, scope='default')
    for bad in ('..', '.', '', 'a/b'):
        with pytest.raises(ValueError):
            resolver.legacy_paths('events', bad)


# ---------- ScopeNotAttachedError shape (load-bearing) ----------

def test_scope_not_attached_error_subclasses_runtime_error():
    """Pinned in 6.1 per user request — the error class must exist
    before any wiring is written. The user explicitly chose
    RuntimeError as the base (not LifecycleStateError) so
    catch-all `except RuntimeError` still works for legacy code.
    """
    err = ScopeNotAttachedError('no scope attached')
    assert isinstance(err, RuntimeError)
    assert 'no scope attached' in str(err)


def test_scope_not_attached_error_is_raisable():
    with pytest.raises(ScopeNotAttachedError):
        raise ScopeNotAttachedError('test')
