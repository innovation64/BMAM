"""Tests for the scheduled private-alpha backup wrapper."""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path


SCRIPT = Path("scripts/bmam2/backup_all_scopes.py")


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        text=True,
        capture_output=True,
    )


def test_dry_run_discovers_valid_scopes_without_writing(tmp_path):
    data_root = tmp_path / "data"
    output_root = tmp_path / "backups"
    (data_root / "alice").mkdir(parents=True)
    (data_root / "alice" / "memory.txt").write_text("a", encoding="utf-8")
    (data_root / ".deleted_scopes").mkdir()
    (data_root / "bad/scope").mkdir(parents=True)

    result = run_cli(
        "--data-root",
        str(data_root),
        "--output-root",
        str(output_root),
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["mode"] == "dry-run"
    assert [item["scope"] for item in payload["scopes"]] == ["alice", "bad"]
    assert payload["archives"] == []
    assert not output_root.exists()


def test_apply_writes_one_archive_per_scope(tmp_path):
    data_root = tmp_path / "data"
    output_root = tmp_path / "backups"
    (data_root / "alice").mkdir(parents=True)
    (data_root / "alice" / "memory.txt").write_text("a", encoding="utf-8")
    (data_root / "bob").mkdir()
    (data_root / "bob" / "memory.txt").write_text("b", encoding="utf-8")
    (data_root / ".hidden").mkdir()

    result = run_cli(
        "--data-root",
        str(data_root),
        "--output-root",
        str(output_root),
        "--apply",
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["mode"] == "apply"
    assert [item["scope"] for item in payload["archives"]] == ["alice", "bob"]
    archives = sorted(output_root.glob("*/*.tar.gz"))
    assert len(archives) == 2
    with tarfile.open(archives[0], "r:gz") as tf:
        names = set(tf.getnames())
    assert any(name.endswith("/memory.txt") for name in names)


def test_missing_data_root_is_empty_success(tmp_path):
    result = run_cli(
        "--data-root",
        str(tmp_path / "missing"),
        "--output-root",
        str(tmp_path / "backups"),
        "--apply",
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["scope_count"] == 0
    assert payload["archives"] == []
