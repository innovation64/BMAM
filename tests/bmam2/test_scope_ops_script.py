"""Private-alpha per-scope operator CLI tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "scripts" / "bmam2" / "scope_ops.py"


def _run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _seed_scope(data_root: Path, scope: str = "alice") -> Path:
    root = data_root / scope
    (root / "memory").mkdir(parents=True)
    (root / "state").mkdir(parents=True)
    (root / "memory" / "brain_memory.db").write_text("db", encoding="utf-8")
    (root / "state" / "routing_weights.json").write_text(
        '{"type_weights": {}}',
        encoding="utf-8",
    )
    return root


def _json(stdout: str) -> dict:
    return json.loads(stdout)


def test_backup_defaults_to_dry_run(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root)
    output = tmp_path / "alice.tar.gz"

    r = _run([
        "backup",
        "--scope", "alice",
        "--data-root", str(data_root),
        "--output", str(output),
    ])

    assert r.returncode == 0, r.stderr
    assert not output.exists()
    plan = _json(r.stdout)
    assert plan["mode"] == "dry-run"
    assert plan["tree"]["files"] == 2


def test_backup_apply_creates_archive(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root)
    output = tmp_path / "alice.tar.gz"

    r = _run([
        "backup",
        "--scope", "alice",
        "--data-root", str(data_root),
        "--output", str(output),
        "--apply",
    ])

    assert r.returncode == 0, r.stderr
    assert output.is_file()
    with tarfile.open(output, "r:gz") as tf:
        names = set(tf.getnames())
    assert "alice/memory/brain_memory.db" in names
    assert "alice/state/routing_weights.json" in names


def test_restore_defaults_to_dry_run(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root, "source")
    archive = tmp_path / "source.tar.gz"
    assert _run([
        "backup", "--scope", "source", "--data-root", str(data_root),
        "--output", str(archive), "--apply",
    ]).returncode == 0

    r = _run([
        "restore",
        "--scope", "restored",
        "--data-root", str(data_root),
        "--archive", str(archive),
    ])

    assert r.returncode == 0, r.stderr
    assert not (data_root / "restored").exists()
    assert _json(r.stdout)["mode"] == "dry-run"


def test_restore_apply_extracts_to_requested_scope(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root, "source")
    archive = tmp_path / "source.tar.gz"
    assert _run([
        "export", "--scope", "source", "--data-root", str(data_root),
        "--output", str(archive), "--apply",
    ]).returncode == 0

    r = _run([
        "restore",
        "--scope", "restored",
        "--data-root", str(data_root),
        "--archive", str(archive),
        "--apply",
    ])

    assert r.returncode == 0, r.stderr
    assert (data_root / "restored" / "memory" / "brain_memory.db").read_text(
        encoding="utf-8"
    ) == "db"


def test_restore_refuses_existing_without_force(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root, "source")
    _seed_scope(data_root, "restored")
    archive = tmp_path / "source.tar.gz"
    assert _run([
        "backup", "--scope", "source", "--data-root", str(data_root),
        "--output", str(archive), "--apply",
    ]).returncode == 0

    r = _run([
        "restore",
        "--scope", "restored",
        "--data-root", str(data_root),
        "--archive", str(archive),
        "--apply",
    ])

    assert r.returncode == 1
    assert "destination exists" in r.stderr


def test_restore_force_moves_existing_aside(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root, "source")
    existing = _seed_scope(data_root, "restored")
    (existing / "old.txt").write_text("old", encoding="utf-8")
    archive = tmp_path / "source.tar.gz"
    assert _run([
        "backup", "--scope", "source", "--data-root", str(data_root),
        "--output", str(archive), "--apply",
    ]).returncode == 0

    r = _run([
        "restore",
        "--scope", "restored",
        "--data-root", str(data_root),
        "--archive", str(archive),
        "--apply",
        "--force",
    ])

    assert r.returncode == 0, r.stderr
    assert not (data_root / "restored" / "old.txt").exists()
    replaced = list((data_root / ".restore_replaced").glob("restored.*"))
    assert len(replaced) == 1
    assert (replaced[0] / "old.txt").read_text(encoding="utf-8") == "old"


def test_delete_defaults_to_dry_run(tmp_path: Path):
    data_root = tmp_path / "data"
    target = _seed_scope(data_root)

    r = _run([
        "delete",
        "--scope", "alice",
        "--data-root", str(data_root),
    ])

    assert r.returncode == 0, r.stderr
    assert target.exists()
    assert _json(r.stdout)["mode"] == "dry-run"


def test_delete_apply_quarantines_by_default(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root)

    r = _run([
        "delete",
        "--scope", "alice",
        "--data-root", str(data_root),
        "--apply",
    ])

    assert r.returncode == 0, r.stderr
    assert not (data_root / "alice").exists()
    quarantined = list((data_root / ".deleted_scopes").glob("alice.*"))
    assert len(quarantined) == 1
    assert (quarantined[0] / "memory" / "brain_memory.db").is_file()


def test_delete_hard_apply_removes_scope(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root)

    r = _run([
        "delete",
        "--scope", "alice",
        "--data-root", str(data_root),
        "--apply",
        "--hard-delete",
    ])

    assert r.returncode == 0, r.stderr
    assert not (data_root / "alice").exists()
    assert not (data_root / ".deleted_scopes").exists()


def test_delete_default_requires_explicit_allow_default(tmp_path: Path):
    data_root = tmp_path / "data"
    _seed_scope(data_root, "default")

    r = _run([
        "delete",
        "--scope", "default",
        "--data-root", str(data_root),
        "--apply",
    ])

    assert r.returncode == 1
    assert "without --allow-default" in r.stderr
    assert (data_root / "default").exists()


def test_restore_rejects_path_traversal_archive(tmp_path: Path):
    data_root = tmp_path / "data"
    archive = tmp_path / "bad.tar.gz"
    evil = tmp_path / "source_evil.txt"
    evil.write_text("nope", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(evil, arcname="../owned.txt")

    r = _run([
        "restore",
        "--scope", "restored",
        "--data-root", str(data_root),
        "--archive", str(archive),
        "--apply",
    ])

    assert r.returncode == 1
    assert "unsafe archive member" in r.stderr
    assert not (data_root / "owned.txt").exists()
