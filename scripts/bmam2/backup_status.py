"""Operator-facing backup-status reporter for the closed-beta runbook.

Pure reporter: walks ``data/`` for scope dirs and ``backups/``
for tarballs, returning a frozen ``BackupInventory`` so the
CLI on top can render a table without re-doing any of the
correctness work.

Naming patterns recognised (see runbook §4):

  - scheduled wrapper output:
      ``backups/<YYYYMMDD>/bmam_scope_<scope>_<ts>.tar.gz``
  - manual ``scope_ops backup --output``:
      ``backups/<scope>.<YYYYMMDD>.tar.gz``

Anything else under ``backups/`` is operator-managed and not
counted; the reader silently skips unrelated tarballs.

Locked privacy reminder (printed by the CLI):

    Older backups may still contain memories that were
    hard-deleted since the backup was taken. Re-run hard
    delete after restoring an older backup if those memories
    must remain unrecoverable.

The reporter is read-only — never creates the backups dir,
never touches scope content. Safe to run on a live deployment.

Run:

    python scripts/bmam2/backup_status.py
    python scripts/bmam2/backup_status.py --warn-after-days 14
    python scripts/bmam2/backup_status.py --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional


# --------------------------------------------------------------- #
# Locked vocabulary — non-scope dirs that operators commonly      #
# see at the top of data/. Cross-checked against the live tree    #
# so the reporter doesn't false-positive on cache / log /         #
# replay / experiment-snapshot folders.                           #
# --------------------------------------------------------------- #

_NON_SCOPE_DIRS: frozenset = frozenset({
    "backups", "cache", "checkpoints", "current",
    "datasets", "embedding_cache", "events",
    "logs", "locomo", "memory", "personamem",
    "prefeval", "results", "signals", "state",
})

# Allowlist for scope-id naming (mirrors validate_scope_id)
_SCOPE_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")

# Operator-managed snapshot dirs that share the data root but
# aren't tenant scopes. They contain memory/ and state/ subdirs
# (so the positive-signal check would falsely accept them) but
# the name pattern is unambiguous.
_NON_SCOPE_PATTERNS = (
    re.compile(r"^experiment_backup_\d+$"),
)

# Backup filename patterns.
_SCHEDULED_RE = re.compile(
    r"^bmam_scope_([a-zA-Z0-9._-]+?)_\d+\.tar\.gz$"
)
_MANUAL_RE = re.compile(
    r"^([a-zA-Z0-9._-]+?)\.\d{8}\.tar\.gz$"
)

# Default warn threshold (days).
DEFAULT_WARN_AFTER_DAYS: float = 7.0

# Bytes-per-line for size formatting.
_KB = 1024
_MB = _KB * 1024
_GB = _MB * 1024


# --------------------------------------------------------------- #
# Data types                                                      #
# --------------------------------------------------------------- #

@dataclass(frozen=True)
class ScopeBackupStatus:
    """One row in the inventory: a scope's latest backup info."""
    scope:               str
    latest_backup_path:  Optional[Path]
    latest_backup_size:  int
    latest_backup_mtime: Optional[float]
    age_days:            Optional[float]
    has_backup:          bool
    is_stale:            bool


@dataclass(frozen=True)
class BackupInventory:
    """Cross-scope backup inventory."""
    items:               List[ScopeBackupStatus] = field(
                             default_factory=list
                         )
    warn_threshold_days: float = DEFAULT_WARN_AFTER_DAYS


# --------------------------------------------------------------- #
# Pure reporter                                                   #
# --------------------------------------------------------------- #

def list_backup_status(
    data_root:         Path,
    backups_root:      Path,
    *,
    warn_after_days:   float = DEFAULT_WARN_AFTER_DAYS,
    now_ts:            Optional[float] = None,
) -> BackupInventory:
    """Walk ``data_root`` for scope dirs and ``backups_root``
    for matching tarballs; return one ``ScopeBackupStatus``
    per scope.

    Read-only. Tolerant of missing ``backups_root`` (treated
    as "no backups exist yet"). Items sorted by scope name
    for stable output."""
    now = time.time() if now_ts is None else now_ts
    scopes = _list_scope_dirs(data_root)
    items: List[ScopeBackupStatus] = []
    for scope in scopes:
        latest = _latest_backup_for(backups_root, scope)
        if latest is None:
            items.append(ScopeBackupStatus(
                scope=scope,
                latest_backup_path=None,
                latest_backup_size=0,
                latest_backup_mtime=None,
                age_days=None,
                has_backup=False,
                # No backup is treated as the worst possible
                # staleness so it sorts/colors correctly.
                is_stale=True,
            ))
            continue
        st = latest.stat()
        age_days = (now - st.st_mtime) / 86400.0
        items.append(ScopeBackupStatus(
            scope=scope,
            latest_backup_path=latest,
            latest_backup_size=st.st_size,
            latest_backup_mtime=st.st_mtime,
            age_days=age_days,
            has_backup=True,
            is_stale=age_days > warn_after_days,
        ))
    return BackupInventory(
        items=items,
        warn_threshold_days=warn_after_days,
    )


def _list_scope_dirs(data_root: Path) -> List[str]:
    """Real scope dirs only — three filters:
      1. Name-allowlist (regex) and explicit non-scope blocklist
         (cache / events / memory / state / etc.) catch the
         obvious cases.
      2. Leading underscore (replay sandboxes) or dot
         (deleted_scopes) excluded.
      3. Positive signal — a scope dir canonically contains at
         least one of ``events/``, ``memory/``, or ``state/``
         per Phase 6 namespace isolation. This filters out
         experiment-snapshot dirs and any operator-managed
         folder that happens to pass the name allowlist."""
    if not data_root.is_dir():
        return []
    out: List[str] = []
    for child in data_root.iterdir():
        if not child.is_dir():
            continue
        name = child.name
        if name in _NON_SCOPE_DIRS:
            continue
        if name.startswith("_") or name.startswith("."):
            continue
        if any(p.match(name) for p in _NON_SCOPE_PATTERNS):
            continue
        if not _SCOPE_NAME_RE.match(name):
            continue
        if not _has_scope_subdir(child):
            continue
        out.append(name)
    return sorted(out)


def _has_scope_subdir(scope_path: Path) -> bool:
    """True iff this dir has at least one of the canonical
    scope subdirs. Belt-and-suspenders alongside the name
    blocklist."""
    for sub in ("events", "memory", "state"):
        if (scope_path / sub).is_dir():
            return True
    return False


def _latest_backup_for(
    backups_root: Path, scope: str,
) -> Optional[Path]:
    if not backups_root.is_dir():
        return None
    candidates: List[Path] = []
    for path in backups_root.rglob("*.tar.gz"):
        if not path.is_file():
            continue
        m_sched = _SCHEDULED_RE.match(path.name)
        m_man = _MANUAL_RE.match(path.name)
        if m_sched and m_sched.group(1) == scope:
            candidates.append(path)
        elif m_man and m_man.group(1) == scope:
            candidates.append(path)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


# --------------------------------------------------------------- #
# CLI rendering                                                   #
# --------------------------------------------------------------- #

def _fmt_size(n: int) -> str:
    if n >= _GB:
        return f"{n / _GB:.1f} GB"
    if n >= _MB:
        return f"{n / _MB:.1f} MB"
    if n >= _KB:
        return f"{n / _KB:.1f} KB"
    return f"{n} B"


def _fmt_age(d: Optional[float]) -> str:
    if d is None:
        return "-"
    if d < 1.0:
        hours = d * 24
        if hours < 1.0:
            return f"{hours * 60:.0f} min"
        return f"{hours:.1f} hr"
    return f"{d:.1f} days"


def _status_label(item: ScopeBackupStatus) -> str:
    if not item.has_backup:
        return "MISSING"
    if item.is_stale:
        return "STALE"
    return "OK"


def render_table(inv: BackupInventory) -> str:
    """Plain-text table — operator-friendly, no terminal-color
    dependencies so the output is good in logs and SSH shells."""
    if not inv.items:
        return (
            "(no scope dirs found under data/; "
            "is BMAM_DATA_ROOT pointing somewhere unexpected?)\n"
        )

    rows = [
        (
            item.scope,
            _status_label(item),
            _fmt_age(item.age_days),
            _fmt_size(item.latest_backup_size)
            if item.has_backup else "-",
            str(item.latest_backup_path)
            if item.latest_backup_path else "(no backup)",
        )
        for item in inv.items
    ]
    headers = ("SCOPE", "STATUS", "AGE", "SIZE", "LATEST")
    widths = [
        max(len(h), max((len(r[i]) for r in rows), default=0))
        for i, h in enumerate(headers)
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines: List[str] = []
    lines.append(fmt.format(*headers))
    lines.append(fmt.format(*("-" * w for w in widths)))
    for r in rows:
        lines.append(fmt.format(*r))
    lines.append("")
    lines.append(
        f"warn threshold: {inv.warn_threshold_days:.1f} days"
    )
    lines.append(
        "MISSING + STALE rows mean a scope is at risk; run "
        "`make backup-now SCOPE=<name>` (or scheduled wrapper)."
    )
    lines.append("")
    lines.append(
        "REMINDER: older backups may still contain memories "
        "that were hard-deleted after the backup was taken. "
        "Re-run hard delete on those memory ids after restoring "
        "an older backup if they must remain unrecoverable."
    )
    return "\n".join(lines) + "\n"


def render_json(inv: BackupInventory) -> str:
    """Machine-readable form for monitoring/CI integrations."""
    payload = {
        "warn_threshold_days": inv.warn_threshold_days,
        "items": [
            {
                "scope":               i.scope,
                "has_backup":          i.has_backup,
                "is_stale":            i.is_stale,
                "age_days":            i.age_days,
                "latest_backup_path":  (
                    str(i.latest_backup_path)
                    if i.latest_backup_path else None
                ),
                "latest_backup_size":  i.latest_backup_size,
                "latest_backup_mtime": i.latest_backup_mtime,
            }
            for i in inv.items
        ],
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


# --------------------------------------------------------------- #
# Argparse                                                        #
# --------------------------------------------------------------- #

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="backup_status",
        description=(
            "Per-scope backup status report. Walks data/ for "
            "scope dirs and backups/ for matching tarballs; "
            "shows latest age + size + path per scope. "
            "Read-only."
        ),
    )
    p.add_argument(
        "--data-root", default="data", type=Path,
        help="Path to the data root (default: data).",
    )
    p.add_argument(
        "--backups-root", default="backups", type=Path,
        help="Path to the backups root (default: backups).",
    )
    p.add_argument(
        "--warn-after-days", type=float,
        default=DEFAULT_WARN_AFTER_DAYS,
        help=(
            f"Mark a scope STALE if its newest backup is older "
            f"than this many days (default: "
            f"{DEFAULT_WARN_AFTER_DAYS})."
        ),
    )
    p.add_argument(
        "--json", action="store_true",
        help="Emit JSON instead of the table (for monitoring).",
    )
    return p


def main() -> int:
    args = _build_parser().parse_args()
    inv = list_backup_status(
        args.data_root,
        args.backups_root,
        warn_after_days=args.warn_after_days,
    )
    if args.json:
        sys.stdout.write(render_json(inv))
    else:
        sys.stdout.write(render_table(inv))
    # Exit 1 if any scope is missing/stale so monitoring can
    # branch on it without parsing stdout.
    any_problem = any(i.is_stale for i in inv.items)
    return 1 if any_problem else 0


if __name__ == "__main__":
    sys.exit(main())
