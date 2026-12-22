"""Phase 3.3c gate §3.2 — manual rollback script tests.

Drives ``scripts/bmam2/rollback_plasticity_applications.py`` end-to-end
via subprocess (so the actual CLI surface is what's tested, not an
internal API). Each test seeds a temp ``data/`` tree with hand-built
``applications.jsonl`` and a ``routing_weights.json`` snapshot, runs
the script with explicit arguments, and asserts the side effects.

Locked invariants (per Phase 3.3c gate §3.2):

  - **Default is dry-run.** Without ``--apply`` the weights file
    is byte-identical before and after.
  - **--apply restores the oldest selected record's
    ``before_weight``.** Single-step and multi-step.
  - **Scope isolation.** Rollback under ``scope=default`` does
    not see records under ``scope=alice``.
  - **No matches → no-op + clear stderr message + non-zero exit.**
  - **--apply requires both --scope and --target.** argparse
    refuses without them.

The script must NOT import ``BrainInspiredCoordinator`` or any
heavy module; it operates purely on JSONL files. Tests prove this
by running it in a tmp_path with no coordinator state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional


# Repo root: BMAM/ — scripts/ lives directly under it.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / 'scripts' / 'bmam2' / 'rollback_plasticity_applications.py'


# --------------------------------------------------------------------- #
# Test helpers                                                          #
# --------------------------------------------------------------------- #

def _build_app(
    *,
    application_id: str,
    signal_id: str,
    scope: str = 'default',
    target_kind: str = 'route',
    target_id: str = 'factual',
    before_weight: float,
    after_weight: float,
    base_delta: float = 0.025,
    band: str = 'global',
    consumer: str = 'routing_manager',
    ts: float = 1700000000.0,
) -> dict:
    """Hand-build an application record matching the on-disk JSONL
    shape the script expects. ``applied_delta`` is computed."""
    return {
        'application_id': application_id,
        'applied_delta': after_weight - before_weight,
        'band': band,
        'base_delta': base_delta,
        'before_weight': before_weight,
        'after_weight': after_weight,
        'consumer': consumer,
        'schema_version': 1,
        'scope': scope,
        'signal_id': signal_id,
        'target': {'kind': target_kind, 'id': target_id},
        'ts': ts,
    }


def _seed_applications(
    apps_root: Path, day: str, records: List[dict],
) -> None:
    """Write a list of application dicts to
    ``apps_root/<day>/applications.jsonl``. Records are written in
    list order; the script sorts by ``ts`` so the seeder doesn't
    need to."""
    day_dir = apps_root / day
    day_dir.mkdir(parents=True, exist_ok=True)
    f = day_dir / 'applications.jsonl'
    with f.open('w', encoding='utf-8') as fp:
        for r in records:
            fp.write(json.dumps(r) + '\n')


def _seed_weights(
    path: Path, type_weights: Dict[str, float],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        'weights': {},
        'performance': {},
        'type_weights': type_weights,
    }, indent=2))


def _read_weights(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _run(
    args: List[str], cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True,
        cwd=cwd, timeout=60,
    )


# --------------------------------------------------------------------- #
# 1. Default is dry-run                                                 #
# --------------------------------------------------------------------- #

def test_default_is_dry_run_no_modification(tmp_path: Path):
    """No ``--apply`` flag → script must NOT modify the weights
    file. The dry-run plan still prints to stdout."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.025, ts=1.0,
        ),
        _build_app(
            application_id='a2', signal_id='s2',
            before_weight=1.025, after_weight=1.050, ts=2.0,
        ),
    ])
    weights_before = weights.read_text()

    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 0, (
        f'unexpected exit code {r.returncode}\nstdout={r.stdout}\n'
        f'stderr={r.stderr}'
    )
    # Weights file is byte-identical.
    assert weights.read_text() == weights_before
    # Stdout reflects dry-run + the planned restore.
    assert 'DRY-RUN' in r.stdout
    assert '1.025000' in r.stdout  # restored_weight printed


def test_explicit_dry_run_flag_is_also_no_op(tmp_path: Path):
    """``--dry-run`` is allowed (default behaviour, explicit form).
    Mutually exclusive with ``--apply``."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.050, ts=1.0,
        ),
    ])
    weights_before = weights.read_text()
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--dry-run',
    ])
    assert r.returncode == 0
    assert weights.read_text() == weights_before


def test_apply_and_dry_run_mutually_exclusive(tmp_path: Path):
    """``--apply`` + ``--dry-run`` → argparse error (exit 2)."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.0})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.0, after_weight=1.025, ts=1.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--data-root', str(tmp_path / 'data'),
        '--apply', '--dry-run',
    ])
    assert r.returncode == 2
    assert 'mutually exclusive' in (r.stderr + r.stdout)


# --------------------------------------------------------------------- #
# 2. --apply restores last before_weight                                #
# --------------------------------------------------------------------- #

def test_apply_restores_last_before_weight(tmp_path: Path):
    """Single-step rollback: live weight should become the LAST
    application's before_weight."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.025, ts=1.0,
        ),
        _build_app(
            application_id='a2', signal_id='s2',
            before_weight=1.025, after_weight=1.050, ts=2.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    assert r.returncode == 0, (
        f'unexpected exit {r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}'
    )
    after = _read_weights(weights)
    # Restored to last app's before_weight.
    assert after['type_weights']['factual'] == 1.025
    # Other dicts in the file untouched.
    assert after.get('weights') == {}
    assert after.get('performance') == {}


# --------------------------------------------------------------------- #
# 3. --steps N rolls back N applications                                #
# --------------------------------------------------------------------- #

def test_steps_n_rolls_back_n_applications(tmp_path: Path):
    """``--steps 2`` selects the trailing 2 applications. Restored
    weight = OLDEST of the 2 selected, i.e. the second-newest
    record's ``before_weight``."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    # Sequence: 1.000 → 1.025 → 1.050 → 1.075. live ends at 1.075.
    _seed_weights(weights, {'factual': 1.075})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.025, ts=1.0,
        ),
        _build_app(
            application_id='a2', signal_id='s2',
            before_weight=1.025, after_weight=1.050, ts=2.0,
        ),
        _build_app(
            application_id='a3', signal_id='s3',
            before_weight=1.050, after_weight=1.075, ts=3.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '2',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    assert r.returncode == 0
    # Selected the trailing 2: a2 (before=1.025) + a3 (before=1.050).
    # Oldest of the selection = a2 → restored_weight = 1.025.
    assert _read_weights(weights)['type_weights']['factual'] == 1.025


def test_steps_can_exceed_record_count(tmp_path: Path):
    """``--steps 10`` against only 2 applications → roll back ALL
    of them. Restored weight = the very first record's
    ``before_weight``."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.025, ts=1.0,
        ),
        _build_app(
            application_id='a2', signal_id='s2',
            before_weight=1.025, after_weight=1.050, ts=2.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '10',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    assert r.returncode == 0
    # All 2 selected → oldest = a1 → restored_weight = 1.000.
    assert _read_weights(weights)['type_weights']['factual'] == 1.000


# --------------------------------------------------------------------- #
# 4. Scope isolation                                                    #
# --------------------------------------------------------------------- #

def test_scope_isolation_respected(tmp_path: Path):
    """Records under scope=alice must NOT influence a rollback of
    scope=default. The script reads only data/<scope>/applications/."""
    # default scope: no matching application. alice scope: 1 record
    # with before_weight=0.5 (deliberately distinct so a leak
    # would be visible).
    alice_apps = tmp_path / 'data' / 'alice' / 'applications'
    _seed_applications(alice_apps, '2026-05-04', [
        _build_app(
            application_id='alice_a1', signal_id='alice_s1',
            scope='alice',
            before_weight=0.500, after_weight=0.525, ts=1.0,
        ),
    ])
    default_weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(default_weights, {'factual': 1.05})
    weights_before = default_weights.read_text()
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    # No applications under data/default/applications/ → exit 1,
    # default weights file unchanged.
    assert r.returncode == 1, (
        f'expected exit 1 (no match), got {r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}'
    )
    assert default_weights.read_text() == weights_before
    assert 'Nothing to roll back' in (r.stderr + r.stdout)


def test_target_id_filter_is_strict(tmp_path: Path):
    """Records on ``ROUTE:temporal`` must NOT influence a rollback
    of ``ROUTE:factual``."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        # Same scope, different target id.
        _build_app(
            application_id='a1', signal_id='s1',
            target_id='temporal',
            before_weight=1.000, after_weight=1.025, ts=1.0,
        ),
    ])
    weights_before = weights.read_text()
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    assert r.returncode == 1
    assert weights.read_text() == weights_before


# --------------------------------------------------------------------- #
# 5. Missing applications → no-op + clear message                       #
# --------------------------------------------------------------------- #

def test_no_applications_directory_exits_with_clear_message(
    tmp_path: Path,
):
    """If ``data/<scope>/applications/`` doesn't exist at all,
    exit 1 with a clear message (still doesn't write)."""
    weights = tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    _seed_weights(weights, {'factual': 1.0})
    weights_before = weights.read_text()
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--apply',
    ])
    assert r.returncode == 1
    # File untouched.
    assert weights.read_text() == weights_before
    # Clear stderr message.
    assert 'Nothing to roll back' in (r.stderr + r.stdout)


# --------------------------------------------------------------------- #
# 6. --apply requires --scope and --target                              #
# --------------------------------------------------------------------- #

def test_apply_requires_scope(tmp_path: Path):
    """argparse refuses to run with no ``--scope``, exit 2."""
    r = _run([
        '--target', 'ROUTE:factual',
        '--apply',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 2
    assert '--scope' in (r.stderr + r.stdout)


def test_apply_requires_target(tmp_path: Path):
    """argparse refuses to run with no ``--target``, exit 2."""
    r = _run([
        '--scope', 'default',
        '--apply',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 2
    assert '--target' in (r.stderr + r.stdout)


def test_target_format_is_kind_colon_id(tmp_path: Path):
    """``--target factual`` (no kind) → argparse error."""
    r = _run([
        '--scope', 'default',
        '--target', 'factual',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 2
    assert "must be 'KIND:id'" in (r.stderr + r.stdout)


def test_unsupported_target_kind_rejected(tmp_path: Path):
    """v1 only supports ``ROUTE``. ``MEMORY:foo`` should error."""
    r = _run([
        '--scope', 'default',
        '--target', 'MEMORY:m_001',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 2
    assert 'unsupported' in (r.stderr + r.stdout) or 'ROUTE' in (
        r.stderr + r.stdout
    )


def test_steps_zero_is_rejected(tmp_path: Path):
    """``--steps 0`` is not meaningful — argparse rejects."""
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '0',
        '--data-root', str(tmp_path / 'data'),
    ])
    assert r.returncode == 2
    assert 'positive integer' in (r.stderr + r.stdout)


# --------------------------------------------------------------------- #
# 7. Custom weights path                                                #
# --------------------------------------------------------------------- #

def test_custom_weights_path_writes_to_specified_file(tmp_path: Path):
    """``--weights-path`` redirects writes to a non-default
    location. Tests use this to keep the script deterministic
    without touching the canonical
    ``data/<scope>/state/routing_weights.json``."""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    custom_weights = tmp_path / 'isolated' / 'rw.json'
    _seed_weights(custom_weights, {'factual': 1.05})
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.050, ts=1.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--weights-path', str(custom_weights),
        '--apply',
    ])
    assert r.returncode == 0
    assert _read_weights(custom_weights)['type_weights']['factual'] == 1.000
    # Default scope path was never created.
    default_path = (
        tmp_path / 'data' / 'default' / 'state' / 'routing_weights.json'
    )
    assert not default_path.exists()


def test_apply_creates_weights_file_if_missing(tmp_path: Path):
    """If --weights-path doesn't exist yet, --apply creates it
    with the rolled-back type_weights entry. (Defensive — the
    canonical case is the file exists, but the manual rollback
    tool shouldn't need a pre-existing file to function.)"""
    apps_root = tmp_path / 'data' / 'default' / 'applications'
    custom_weights = tmp_path / 'rw.json'
    assert not custom_weights.exists()
    _seed_applications(apps_root, '2026-05-04', [
        _build_app(
            application_id='a1', signal_id='s1',
            before_weight=1.000, after_weight=1.050, ts=1.0,
        ),
    ])
    r = _run([
        '--scope', 'default',
        '--target', 'ROUTE:factual',
        '--steps', '1',
        '--data-root', str(tmp_path / 'data'),
        '--weights-path', str(custom_weights),
        '--apply',
    ])
    assert r.returncode == 0
    assert custom_weights.exists()
    assert _read_weights(custom_weights)['type_weights']['factual'] == 1.000
