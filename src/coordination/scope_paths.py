"""BMAM-2 Phase 6.2 — `ScopePathResolver` namespace boundary.

Contract: ``docs/bmam-2/06-namespace-isolation.md``.

Phase 6.2 scope:
  - ScopePathResolver dataclass
  - ScopeNotAttachedError
  - scope id validation (allowlist + path-traversal guard)
  - default-scope canonicalisation (e.g.
    ``_default/_default/latest`` → ``default``)
  - legacy_paths(store, *parts) shape for the default scope

Phase 6.2 explicitly does NOT:
  - integrate with BrainInspiredCoordinator.attach_state
    (that lands in 6.3)
  - migrate any existing storage class to use the resolver
    (6.4 / 6.5)
  - touch _attach_scope_state or in-memory cache invalidation
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List


# --------------------------------------------------------------------- #
# Errors                                                                #
# --------------------------------------------------------------------- #

class ScopeNotAttachedError(RuntimeError):
    """Raised when a scoped resource is requested before
    ``attach_state(scope)`` has been called.

    Phase 6 replaces seven silent ``or 'default'`` fallbacks with
    raising this — missing-scope is loud, not silent. Subclassing
    ``RuntimeError`` keeps catch-all blocks in legacy code working.
    """


# --------------------------------------------------------------------- #
# Scope id validation                                                   #
# --------------------------------------------------------------------- #

# Allowlist per docs/bmam-2/06-namespace-isolation.md §Q2.
SCOPE_ID_PATTERN = re.compile(r'^[a-zA-Z0-9._-]{1,64}$')

# Phase 1 lifecycle uses internal scope identifiers like
# ``_default/_default/latest``. Map all known forms of "the legacy
# default scope" to the canonical 'default' id so they don't
# produce a three-level data/_default/_default/latest/... path.
_DEFAULT_ALIASES = frozenset({
    'default',
    '_default',
    '_default/_default/latest',
})


def canonicalize_scope(scope: str) -> str:
    """Map known legacy-default forms to ``'default'``; otherwise
    return the input unchanged.
    """
    if not isinstance(scope, str):
        raise ValueError(f'scope must be str, got {type(scope).__name__}')
    if scope in _DEFAULT_ALIASES:
        return 'default'
    return scope


def validate_scope_id(scope_id: str) -> None:
    """Validate the canonical scope id. Raises ``ValueError`` if
    it violates the allowlist or contains a path-traversal token.
    """
    if not isinstance(scope_id, str):
        raise ValueError(
            f'scope_id must be str, got {type(scope_id).__name__}'
        )
    if not scope_id or not scope_id.strip():
        raise ValueError('scope_id must be non-empty')
    if scope_id != scope_id.strip():
        raise ValueError(
            f'scope_id must not have leading/trailing whitespace: {scope_id!r}'
        )
    if scope_id in {'.', '..'}:
        raise ValueError(
            f'scope_id must not be a path-relative token: {scope_id!r}'
        )
    if scope_id.startswith('/') or scope_id.startswith('\\'):
        raise ValueError(
            f'scope_id must not be an absolute path: {scope_id!r}'
        )
    if '/' in scope_id or '\\' in scope_id:
        raise ValueError(
            f'scope_id must not contain path separators: {scope_id!r}'
        )
    if not SCOPE_ID_PATTERN.match(scope_id):
        raise ValueError(
            f'scope_id {scope_id!r} fails allowlist '
            f'^[a-zA-Z0-9._-]{{1,64}}$'
        )


def _validate_path_part(part: str) -> None:
    """Validate one segment passed into ``path_for`` /
    ``legacy_paths``.

    Rejects empty segments, ``..``, absolute paths, or anything
    containing a path separator. The resolver is not a
    pseudo-shell; nesting is expressed by passing multiple parts.
    """
    if not isinstance(part, str):
        raise ValueError(
            f'path part must be str, got {type(part).__name__}'
        )
    if not part:
        raise ValueError('path part must not be empty')
    if part in {'.', '..'}:
        raise ValueError(f'path part {part!r} is not allowed')
    if part.startswith('/') or part.startswith('\\'):
        raise ValueError(
            f'path part {part!r} must not be an absolute path'
        )
    if '/' in part or '\\' in part:
        raise ValueError(
            f'path part {part!r} must not contain a path separator'
        )


# --------------------------------------------------------------------- #
# Default-scope legacy paths (L4)                                       #
# --------------------------------------------------------------------- #
#
# Map of `store` → tuple of relative parts under `root` describing
# the Phase-2/3 historical layout for the default scope.
#
# Phase 2/3 used `data/<store>/<scope>/...` for events/traces/
# signals (per-scope inside a per-store root) but stored memory,
# state, and caches as global singletons under `data/<store>/...`.
# Both shapes are reproduced here so a 6.4/6.5 storage migration
# can find legacy files no matter which generation they came from.

_LEGACY_DEFAULT_RELATIVES = {
    # per-scope under <store>/default/...
    'events':       ('events', 'default'),
    'traces':       ('traces', 'default'),
    'signals':      ('signals', 'default'),
    'applications': ('plasticity_applications', 'default'),
    # global (no scope segment) — these were never per-scope
    # before Phase 6, so the legacy "default" location is the
    # whole-process file.
    'memory':       ('memory',),
    'state':        ('state',),
    'cache':        ('cache',),
    # Phase 6.5a: MemoryVersionManager owned `current/` and
    # `checkpoints/` at the data-dir root pre-Phase-6.
    'current':      ('current',),
    'checkpoints':  ('checkpoints',),
    # Phase 6.5d: FAISS index files lived directly under
    # data/memory/ (memory_vectors.index + sidecar JSON). The
    # new scoped layout lives under data/<scope>/vector/, so
    # callers asking ``legacy_paths('vector', <filename>)``
    # need to be redirected to the legacy data/memory/<filename>
    # location.
    'vector':       ('memory',),
    # Phase 6.5e.1: identity files (user_portraits.json,
    # insights.log, value_profiles.json) lived directly at
    # the data dir root pre-Phase-6, so legacy_paths('identity',
    # 'user_portraits.json') resolves to data/user_portraits.json.
    'identity':     (),
    # Phase 6.5e.3: TemporalLobe SQLite lived at
    # data/memory/temporal_lobe.db pre-Phase-6. The new scoped
    # layout lives under data/<scope>/temporal/, so callers
    # asking ``legacy_paths('temporal', 'temporal_lobe.db')``
    # are redirected to the legacy data/memory/temporal_lobe.db.
    'temporal':     ('memory',),
    # Phase 6.5e.5: working memory (ShortTermMemoryAgent) and
    # KV value-store SQLite both lived under data/memory/
    # pre-Phase-6 (working_memory.db and kv_value_store.db).
    # The new scoped layouts live under data/<scope>/working/
    # and data/<scope>/kv/ respectively.
    'working':      ('memory',),
    'kv':           ('memory',),
}


# --------------------------------------------------------------------- #
# Resolver                                                              #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class ScopePathResolver:
    """Single chokepoint for scoped storage paths.

    Layout (Phase 6 §L1)::

        data/<scope>/<store>/...

    Construction validates the (canonicalised) scope id. After
    construction:

      - ``scope_id`` returns the canonical string id
        (``_default``, ``_default/_default/latest``, and
        ``default`` all canonicalise to ``'default'``).
      - ``store_root(store)`` returns ``<root>/<scope>/<store>``.
      - ``path_for(store, *parts)`` returns
        ``<root>/<scope>/<store>/<parts...>``.
      - ``legacy_paths(store, *parts)`` returns the Phase-2/3
        historical paths for the default scope; ``[]`` for any
        non-default scope.

    Frozen: once a resolver exists its scope is fixed. Switching
    scopes means constructing a new resolver.
    """
    root: Path
    scope: str

    def __post_init__(self) -> None:
        # Normalise root.
        object.__setattr__(self, 'root', Path(self.root))
        # Canonicalise + validate the scope id once.
        canonical = canonicalize_scope(self.scope)
        validate_scope_id(canonical)
        object.__setattr__(self, '_scope_id', canonical)

    # ----- canonical id -----

    @property
    def scope_id(self) -> str:
        return self._scope_id  # type: ignore[attr-defined]

    @property
    def is_default_scope(self) -> bool:
        return self.scope_id == 'default'

    @property
    def scope_root(self) -> Path:
        """The per-scope root directory: ``<root>/<scope_id>``.

        Phase 6.5a: callers like MemoryVersionManager that own
        more than one ``<store>/`` subtree (current/, checkpoints/)
        take ``scope_root`` as their data_dir so they can compose
        their own subdirectory names without going through
        ``store_root(<each>)``.
        """
        return self.root / self.scope_id

    # ----- path resolution -----

    def store_root(self, store: str) -> Path:
        """Return ``<root>/<scope>/<store>``."""
        _validate_path_part(store)
        return self.root / self.scope_id / store

    def path_for(self, store: str, *parts: str) -> Path:
        """Return ``<root>/<scope>/<store>/<parts...>``."""
        _validate_path_part(store)
        for p in parts:
            _validate_path_part(p)
        path = self.root / self.scope_id / store
        for p in parts:
            path = path / p
        return path

    # ----- legacy paths (default scope only) -----

    def legacy_paths(self, store: str, *parts: str) -> List[Path]:
        """Return Phase-2/3 legacy paths to ALSO consult on read,
        for the default scope only. Non-default scopes return ``[]``.
        """
        _validate_path_part(store)
        for p in parts:
            _validate_path_part(p)
        if not self.is_default_scope:
            return []
        rel = _LEGACY_DEFAULT_RELATIVES.get(store)
        if rel is None:
            return []
        path = self.root
        for r in rel:
            path = path / r
        for p in parts:
            path = path / p
        return [path]
