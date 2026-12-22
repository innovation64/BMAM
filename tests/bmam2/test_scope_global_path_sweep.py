"""Phase 6.5e.6 — global-path sweep: close-out gate for Phase 6.

Two tests:

  1. **Static source sweep** — scans ``src/`` for legacy
     storage-file names and asserts each one only appears in a
     known allowlist of files (the BMAMPaths constants module,
     ScopePathResolver legacy mappings, the owner class itself,
     plus a handful of archive/migration utilities). A new file
     in ``src/`` that adds one of these names causes the sweep
     to fail — the developer must decide whether to extend the
     allowlist (legitimate owner) or route through
     ScopePathResolver instead.

  2. **Dynamic attach smoke** — opens a coordinator under a
     non-default scope, exercises a handful of write paths,
     stops, and asserts:
       - new files exist under ``data/<scope>/...``
       - no NEW writes appeared at the legacy global locations
         (``data/memory/<...>``, ``data/state/<...>``,
         ``data/<top-level files>``).

The static sweep catches direct path leaks. The dynamic smoke
catches wiring mistakes that pass the static sweep but route
files to the wrong place at runtime.

Per the user's framing: this is the close-out gate, not a
giant brittle scanner. The allowlist is intentionally explicit
so anyone tripping it is forced to think about scope-isolation
intent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Set

import pytest


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

# Repo root: BMAM/ — `src/` lives directly under it.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / 'src'


def _files_referencing(name: str) -> Set[Path]:
    """Return the set of .py files under ``src/`` that mention
    ``name`` (literal substring match, no regex)."""
    found: Set[Path] = set()
    for path in SRC_ROOT.rglob('*.py'):
        try:
            text = path.read_text(encoding='utf-8', errors='ignore')
        except Exception:  # noqa: BLE001
            continue
        if name in text:
            found.add(path.relative_to(REPO_ROOT))
    return found


# --------------------------------------------------------------------- #
# Static source sweep                                                   #
# --------------------------------------------------------------------- #

# Map of protected filename → set of allowlisted source files.
# A protected filename appearing OUTSIDE this allowlist signals a
# new code path that bypasses ScopePathResolver. Update this
# allowlist deliberately when migrating a new owner class.
PROTECTED_FILENAMES: Dict[str, Set[str]] = {
    # Phase 6.5c — DatabaseManager (brain_memory.db)
    'brain_memory.db': {
        'src/coordination/hard_delete.py',  # deletes from the store under scope_root, never the default path
        'src/coordination/interaction_recall.py',  # docstring only
        'src/api/routes/memories.py',  # endpoint description only
        'src/api/errors.py',  # docstring only
        'src/utils/paths.py',                   # BMAMPaths constants
        'src/coordination/scope_paths.py',      # legacy mapping (via 'memory' relative)
        'src/coordination/brain_coordinator_refactored.py',  # passes resolver path
        'src/coordination/memory_snapshot.py',  # Phase 4.4-b: pinned-store list
        'src/memory/memory_system/database_manager.py',  # owner (fallback default)
        'src/memory/memory_archive.py',         # archive/restore utility
    },
    # Phase 6.5e.3 — TemporalLobe SQLite
    'temporal_lobe.db': {
        'src/coordination/hard_delete.py',  # deletes from the store under scope_root, never the default path
        'src/utils/paths.py',
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
        'src/coordination/memory_snapshot.py',  # Phase 4.4-b: pinned-store list
        'src/agents/brain_regions/temporal_lobe_agent/storage.py',  # owner
        'src/memory/memory_archive.py',
        'src/memory/brain_region_swapper.py',
        'src/memory/memory_version_manager.py',
    },
    # Phase 6.5e.5 — ShortTermMemory SQLite
    'working_memory.db': {
        'src/utils/paths.py',
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
        'src/coordination/memory_snapshot.py',  # Phase 4.4-b: pinned-store list
        'src/agents/core/short_term_memory.py',  # owner
    },
    # Phase 6.5e.5 — KV ValueStore SQLite
    'kv_value_store.db': {
        'src/coordination/hard_delete.py',  # deletes from the store under scope_root, never the default path
        'src/memory/media.py',  # reads the scope's own store to see which pictures are still used
        'src/utils/paths.py',
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
        'src/coordination/memory_snapshot.py',  # Phase 4.4-b: pinned-store list
        'src/memory/key_value_stores.py',  # owner
        'src/coordination/scope_archive.py',  # 2026-10-13: counts rows in a staged copy of a scope
    },
    # Phase 6.5d — FAISS index
    'memory_vectors.index': {
        'src/utils/paths.py',
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
    },
    # Phase 6.5e.1 — SoulState value_profiles
    'value_profiles.json': {
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
    },
    # Phase 6.5e.1 — UserPortraitManager
    'user_portraits.json': {
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
        'src/agents/core/user_portrait_manager.py',  # owner (fallback default)
    },
    # Phase 6.5e.1 — SoulState insights log
    'insights.log': {
        'src/coordination/scope_paths.py',
        'src/coordination/brain_coordinator_refactored.py',
        'src/coordination/soul_state.py',  # owner (fallback default)
    },
    # Phase 6.5a — StoryArc
    'story_arc_state.json': {
        'src/utils/paths.py',
        'src/memory/story_arc.py',  # owner (filename derived from data_dir)
    },
    # Phase 6.5a — ConsolidatedFactStore
    'consolidated_facts.json': {
        'src/memory/consolidated_fact_store.py',  # owner
    },
    # Phase 6.5a — ConfidenceCalibrator
    'calibration_state.json': {
        'src/utils/paths.py',
        'src/coordination/confidence_calibrator.py',  # owner
    },
    # Phase 6.5a — RoutingManager weights
    'routing_weights.json': {
        'src/coordination/routing_manager.py',  # owner
    },
    # Phase 6.5a — brain-region state JSONs
    'hippocampus_state.json': {
        'src/coordination/hard_delete.py',  # deletes from the store under scope_root, never the default path
        'src/coordination/interaction_recall.py',  # docstring only
        'src/api/routes/memories.py',  # endpoint description only
        'src/utils/paths.py',
        'src/agents/brain_regions/hippocampus_agent/core.py',  # owner
        'src/memory/memory_version_manager.py',
    },
    'amygdala_state.json': {
        'src/utils/paths.py',
        'src/agents/brain_regions/amygdala_agent.py',  # owner
        'src/memory/memory_version_manager.py',
    },
    'prefrontal_state.json': {
        'src/utils/paths.py',
        'src/agents/brain_regions/prefrontal_agent/prefrontal_agent.py',  # owner
        'src/memory/memory_version_manager.py',
    },
    'basal_ganglia_state.json': {
        'src/utils/paths.py',
        'src/agents/brain_regions/basal_ganglia_agent.py',  # owner
        'src/memory/memory_version_manager.py',
    },
}


@pytest.mark.parametrize('filename,allowlist', sorted(PROTECTED_FILENAMES.items()))
def test_protected_filename_only_in_allowlisted_files(
    filename: str, allowlist: Set[str],
) -> None:
    """For each protected legacy storage-file name, the set of
    files in ``src/`` that mention it must be a subset of the
    allowlist. A NEW reference outside the allowlist means
    someone added a code path that bypasses ScopePathResolver.

    To resolve a failure: either route the new code through
    ``coord.scope_paths`` / ``ScopePathResolver`` (the right
    answer 95% of the time), OR add the file to the allowlist
    above with a comment justifying why it owns the filename.
    """
    found = {str(p) for p in _files_referencing(filename)}
    extras = found - allowlist
    assert not extras, (
        f"unexpected reference(s) to {filename!r} outside Phase 6 "
        f"allowlist:\n"
        + "\n".join(f"  - {p}" for p in sorted(extras))
        + f"\n\nallowlist: {sorted(allowlist)}\n"
        f"add the file to PROTECTED_FILENAMES[{filename!r}] in "
        f"tests/bmam2/test_scope_global_path_sweep.py if it is a "
        f"legitimate owner; otherwise route through "
        f"ScopePathResolver."
    )


# --------------------------------------------------------------------- #
# Dynamic attach smoke                                                  #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_non_default_scope_writes_only_under_scope_root(
    tmp_path: Path, monkeypatch,
) -> None:
    """End-to-end check: attach a non-default scope, do a few
    representative writes via the coordinator, stop. Assert:

      - new files exist under ``data/<scope>/`` (i.e. scope
        boundary actually held)
      - the legacy global locations (``data/memory/``,
        ``data/state/``, top-level ``data/<file>.json``) are
        either absent or untouched.

    Non-default scope is used so the test trips on any code path
    that still writes to a legacy global location instead of
    the resolver-derived scoped path.
    """
    from src.utils import paths as _paths_mod
    monkeypatch.setattr(_paths_mod.BMAMPaths, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(
        _paths_mod.BMAMPaths, 'STATE_DIR', tmp_path / '__legacy_state',
    )

    # Snapshot the directory state BEFORE coord boot so we can
    # compare what new files appeared and where.
    def _all_files_under(root: Path) -> Set[Path]:
        if not root.exists():
            return set()
        return {p for p in root.rglob('*') if p.is_file()}

    before = _all_files_under(tmp_path)

    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    # Switch to a non-default scope so legacy bootstraps stay off.
    await coord.stop()
    await coord.attach_state('sweep_alice')

    # Representative writes:
    # - SoulState value profile
    coord.soul_state.add_user_preference('coffee', 'like', 0.6)
    # - SoulState insight (writes the log file)
    coord.soul_state.record_insight(
        trigger_type='reflection',
        trigger_reason='sweep test',
        conclusion='alice prefers coffee',
        confidence=0.6,
    )
    # - User portrait
    from src.agents.core.user_portrait_manager import (
        get_user_portrait_manager,
    )
    portrait_mgr = get_user_portrait_manager()
    portrait_mgr.update_preference('alice', 'likes', 'museums')
    # - ShortTermMemory query cache
    coord.short_term_memory._save_to_cache(
        'sweep_h1', 'q', {'k': 'v'}, 0.5, 'exact',
    )
    # - Brain-region (hippocampus) save
    coord.hippocampus.save_state(coord.scope_paths)

    await coord.stop()

    after = _all_files_under(tmp_path)
    new_files = after - before

    scope_root = tmp_path / 'sweep_alice'
    leaks = []
    for path in new_files:
        try:
            path.relative_to(scope_root)
        except ValueError:
            # File is OUTSIDE the scope root. Some are still
            # acceptable if they live under data/default/ (the
            # initial attach_state('default') from initialize()
            # creates that subtree before we switch to alice).
            try:
                path.relative_to(tmp_path / 'default')
                continue  # default-scope artifact, fine
            except ValueError:
                pass
            leaks.append(path)

    assert not leaks, (
        f"non-default scope writes leaked outside data/sweep_alice/:\n"
        + "\n".join(f"  - {p.relative_to(tmp_path)}" for p in sorted(leaks))
        + "\n\nthese paths bypass ScopePathResolver — fix the wiring."
    )

    # Sanity: at least SOMETHING new should be under sweep_alice/.
    scope_files = [p for p in new_files if scope_root in p.parents]
    assert scope_files, (
        f"no files appeared under data/sweep_alice/ — the test did "
        f"not actually exercise scope-bound writes. Check that the "
        f"representative writes above are firing."
    )
