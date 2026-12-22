"""Pure reporter for backup-status — operator visibility for closed-beta.

Locks the contract for ``scripts/bmam2/backup_status.py`` so an
operator can answer three questions in one command:

  1. Which scopes have a recent backup, and where is it?
  2. Which scopes have NO backup at all?
  3. Which scopes have a stale backup (older than the warn
     threshold)?

The CLI on top is a thin wrapper that prints a table; this
module covers the load-bearing logic so the smoke script can
trust the data.

Filename patterns recognised (from existing scripts/bmam2 +
the runbook):

  - scheduled: ``bmam_scope_<scope>_<ts>.tar.gz``
                (written by ``backup_all_scopes.py``)
  - manual:    ``<scope>.<YYYYMMDD>.tar.gz``
                (written by ``scope_ops.py backup --output …``)

Anything else under ``backups/`` is ignored (operator-managed
artifacts that don't match a scope-named pattern).

These tests are RED until the module is implemented.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from src.api.tenant_scope import (  # sanity — scope-id allowlist  # noqa
    validate_scope_id,
)

from scripts.bmam2.backup_status import (  # noqa: E402
    BackupInventory,
    ScopeBackupStatus,
    list_backup_status,
)


# --------------------------------------------------------------------- #
# Fixture builders                                                      #
# --------------------------------------------------------------------- #

def _make_scope_dir(data_root: Path, name: str) -> None:
    """A scope dir with a load-bearing subdir (events/) so the
    reporter recognises it as a real scope, not a global cache
    folder. Mirrors what ``data/<scope>/`` looks like in
    production."""
    p = data_root / name / "events"
    p.mkdir(parents=True, exist_ok=True)


def _write_backup(
    backups_root: Path,
    relative: str,
    *,
    size_bytes: int = 1024,
    mtime: float | None = None,
) -> Path:
    p = backups_root / relative
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size_bytes)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


# --------------------------------------------------------------------- #
# 1. Empty data root → empty inventory                                  #
# --------------------------------------------------------------------- #

class TestEmptyOrMissing:
    def test_empty_data_root_returns_empty_items(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        backups = tmp_path / "backups"
        backups.mkdir()
        inv = list_backup_status(data, backups)
        assert isinstance(inv, BackupInventory)
        assert inv.items == []

    def test_missing_backups_root_doesnt_raise(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        _make_scope_dir(data, "alice")
        # backups/ does not exist on disk — no side-effect creation.
        inv = list_backup_status(data, tmp_path / "no-backups-dir")
        assert len(inv.items) == 1
        assert inv.items[0].scope == "alice"
        assert inv.items[0].has_backup is False
        assert inv.items[0].is_stale is True
        # Reader must NOT have created the missing dir.
        assert not (tmp_path / "no-backups-dir").exists()


# --------------------------------------------------------------------- #
# 2. Scope-dir filtering — non-scope names excluded                     #
# --------------------------------------------------------------------- #

class TestScopeDirFiltering:
    def test_known_non_scope_dirs_are_filtered(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        # Real scopes
        _make_scope_dir(data, "alice")
        _make_scope_dir(data, "bob")
        # Things that LOOK like scope dirs but aren't
        for non_scope in (
            "cache", "embedding_cache", "checkpoints", "logs",
            "events", "memory", "state", "datasets", "current",
            "results", "signals", "locomo", "prefeval",
            "personamem", "backups",
        ):
            (data / non_scope).mkdir()

        inv = list_backup_status(data, tmp_path / "backups")
        names = sorted(s.scope for s in inv.items)
        assert names == ["alice", "bob"]

    def test_underscore_prefixed_dirs_filtered(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        _make_scope_dir(data, "alice")
        # Replay sandboxes use _replay_<rid>; should never count.
        for n in ("_replay_abc12345", "_internal", ".deleted_scopes"):
            (data / n).mkdir()
        inv = list_backup_status(data, tmp_path / "backups")
        assert sorted(s.scope for s in inv.items) == ["alice"]

    def test_files_at_top_level_ignored(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        _make_scope_dir(data, "alice")
        # Top-level files like consolidated_facts.json must not
        # be mistaken for a scope.
        (data / "consolidated_facts.json").write_text("{}")
        (data / "insights.log").write_text("x")
        inv = list_backup_status(data, tmp_path / "backups")
        assert sorted(s.scope for s in inv.items) == ["alice"]

    def test_experiment_backup_snapshot_dir_excluded(self, tmp_path):
        # ``data/experiment_backup_<YYYYMMDD>/`` is an
        # operator-managed snapshot that contains memory/ +
        # state/ subdirs (so the positive-signal alone would
        # accept it). The name pattern blocklist filters it.
        data = tmp_path / "data"
        data.mkdir()
        _make_scope_dir(data, "alice")
        snap = data / "experiment_backup_20260303"
        (snap / "memory").mkdir(parents=True)
        (snap / "state").mkdir()
        inv = list_backup_status(data, tmp_path / "backups")
        assert sorted(s.scope for s in inv.items) == ["alice"]

    def test_dir_without_scope_subdirs_excluded(self, tmp_path):
        # A dir whose name passes the allowlist but contains no
        # canonical scope subdir (events / memory / state) is
        # not a real scope — operator-managed folder, ignore.
        data = tmp_path / "data"
        data.mkdir()
        _make_scope_dir(data, "alice")
        (data / "user_notes").mkdir()
        (data / "user_notes" / "README.md").write_text("just notes")
        inv = list_backup_status(data, tmp_path / "backups")
        assert sorted(s.scope for s in inv.items) == ["alice"]


# --------------------------------------------------------------------- #
# 3. Backup discovery — per scope, picks newest                         #
# --------------------------------------------------------------------- #

class TestBackupDiscovery:
    def test_scheduled_naming_picked_up(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        # Two backups for alice, one for bob (no scope dir → not in items)
        _write_backup(
            backups, "20260501/bmam_scope_alice_1777840000.tar.gz",
            size_bytes=2048, mtime=1777840000.0,
        )
        _write_backup(
            backups, "20260508/bmam_scope_alice_1778060000.tar.gz",
            size_bytes=4096, mtime=1778060000.0,
        )

        inv = list_backup_status(data, backups)
        assert len(inv.items) == 1
        item = inv.items[0]
        assert item.scope == "alice"
        assert item.has_backup is True
        # Newest by mtime wins.
        assert item.latest_backup_path.name == \
            "bmam_scope_alice_1778060000.tar.gz"
        assert item.latest_backup_size == 4096

    def test_manual_naming_picked_up(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        _write_backup(
            backups, "alice.20260508.tar.gz",
            size_bytes=512, mtime=1778060000.0,
        )
        inv = list_backup_status(data, backups)
        assert inv.items[0].latest_backup_path.name == \
            "alice.20260508.tar.gz"

    def test_mixed_naming_newest_wins(self, tmp_path):
        # Operator runs both the scheduled wrapper AND a one-off
        # scope_ops backup. The reporter shows whichever is
        # most recent by mtime.
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        _write_backup(
            backups, "20260501/bmam_scope_alice_1777840000.tar.gz",
            mtime=1777840000.0,
        )
        manual = _write_backup(
            backups, "alice.20260508.tar.gz",
            mtime=1778100000.0,  # newer
        )
        inv = list_backup_status(data, backups)
        assert inv.items[0].latest_backup_path == manual

    def test_unrelated_tarballs_ignored(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        # Random archive not matching either scope-name pattern.
        _write_backup(backups, "random_archive.tar.gz")
        _write_backup(
            backups, "20260501/bmam_scope_charlie_1777840000.tar.gz",
            mtime=1777840000.0,
        )
        inv = list_backup_status(data, backups)
        # alice has no backup; charlie isn't a scope dir.
        assert inv.items[0].scope == "alice"
        assert inv.items[0].has_backup is False


# --------------------------------------------------------------------- #
# 4. Age + stale-warning threshold                                      #
# --------------------------------------------------------------------- #

class TestAgeAndStaleness:
    def test_fresh_backup_not_stale(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        _write_backup(
            backups, "20260508/bmam_scope_alice_1.tar.gz",
            mtime=time.time() - 3600,  # 1 hour old
        )
        inv = list_backup_status(
            data, backups, warn_after_days=7.0,
        )
        item = inv.items[0]
        assert item.is_stale is False
        assert item.age_days is not None and item.age_days < 1.0

    def test_stale_backup_flagged(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        _write_backup(
            backups, "20260101/bmam_scope_alice_1.tar.gz",
            mtime=time.time() - (15 * 86400),  # 15 days old
        )
        inv = list_backup_status(
            data, backups, warn_after_days=7.0,
        )
        assert inv.items[0].is_stale is True

    def test_missing_backup_is_stale_with_no_age(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        inv = list_backup_status(data, backups)
        item = inv.items[0]
        assert item.has_backup is False
        assert item.is_stale is True
        assert item.age_days is None
        assert item.latest_backup_path is None
        assert item.latest_backup_size == 0


# --------------------------------------------------------------------- #
# 5. Inventory shape                                                    #
# --------------------------------------------------------------------- #

class TestInventoryShape:
    def test_warn_threshold_echoed_back(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        inv = list_backup_status(data, backups, warn_after_days=14.0)
        assert inv.warn_threshold_days == 14.0

    def test_items_sorted_by_scope_name(self, tmp_path):
        # Stable output makes operator scripting easier.
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        for n in ("charlie", "alice", "bob"):
            _make_scope_dir(data, n)
        inv = list_backup_status(data, backups)
        assert [s.scope for s in inv.items] == [
            "alice", "bob", "charlie",
        ]

    def test_scope_status_is_frozen(self, tmp_path):
        data = tmp_path / "data"; data.mkdir()
        backups = tmp_path / "backups"; backups.mkdir()
        _make_scope_dir(data, "alice")
        inv = list_backup_status(data, backups)
        # Frozen dataclasses raise on attribute set.
        with pytest.raises((AttributeError, Exception)):
            inv.items[0].scope = "tampered"  # type: ignore
