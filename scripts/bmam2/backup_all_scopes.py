#!/usr/bin/env python3
"""Private-alpha scheduled backup for every data/<scope> tree.

The single-scope break-glass tool lives in ``scope_ops.py``. This
script is the scheduled wrapper for private alpha: it discovers scope
directories, writes one archive per scope, and keeps writes dry-run by
default unless ``--apply`` is passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tarfile
import time
from pathlib import Path


SCOPE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")


def _timestamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.gmtime())


def _day() -> str:
    return time.strftime("%Y%m%d", time.gmtime())


def _validate_scope_id(scope: str) -> str:
    if not scope or scope != scope.strip():
        raise ValueError("scope must be non-empty and trimmed")
    if scope in {".", ".."}:
        raise ValueError("scope cannot be a path token")
    if "/" in scope or "\\" in scope:
        raise ValueError("scope cannot contain separators")
    if not SCOPE_ID_PATTERN.match(scope):
        raise ValueError("scope must match ^[a-zA-Z0-9._-]{1,64}$")
    return scope


def _tree_stats(root: Path) -> dict:
    files = 0
    dirs = 0
    bytes_ = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirs += len(dirnames)
        for name in filenames:
            files += 1
            try:
                bytes_ += (Path(dirpath) / name).stat().st_size
            except OSError:
                pass
    return {"files": files, "dirs": dirs, "bytes": bytes_}


def discover_scopes(data_root: Path) -> list[Path]:
    """Return valid non-hidden scope directories under ``data_root``."""

    if not data_root.is_dir():
        return []
    scopes = []
    for item in sorted(data_root.iterdir()):
        if not item.is_dir() or item.name.startswith("."):
            continue
        try:
            _validate_scope_id(item.name)
        except ValueError:
            continue
        scopes.append(item)
    return scopes


def _archive_path(output_root: Path, scope: str, timestamp: str) -> Path:
    return output_root / _day() / f"bmam_scope_{scope}_{timestamp}.tar.gz"


def _backup_scope(scope_root: Path, output_root: Path, timestamp: str) -> dict:
    output = _archive_path(output_root, scope_root.name, timestamp)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz") as tf:
        tf.add(scope_root, arcname=scope_root.name)
    return {
        "scope": scope_root.name,
        "archive": str(output.resolve()),
        "tree": _tree_stats(scope_root),
    }


def build_plan(data_root: Path, output_root: Path) -> dict:
    scopes = discover_scopes(data_root)
    return {
        "operation": "backup-all",
        "data_root": str(data_root.resolve()),
        "output_root": str(output_root.resolve()),
        "scope_count": len(scopes),
        "scopes": [
            {
                "scope": scope.name,
                "source": str(scope.resolve()),
                "tree": _tree_stats(scope),
            }
            for scope in scopes
        ],
    }


def run_backup_all(*, data_root: Path, output_root: Path, apply: bool) -> dict:
    plan = build_plan(data_root, output_root)
    plan["mode"] = "apply" if apply else "dry-run"
    if not apply:
        plan["archives"] = []
        return plan

    timestamp = _timestamp()
    plan["archives"] = [
        _backup_scope(scope, output_root, timestamp)
        for scope in discover_scopes(data_root)
    ]
    return plan


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup_all_scopes",
        description="Private-alpha scheduled backup for every data/<scope> tree.",
    )
    parser.add_argument("--data-root", default="data", help="Data root. Default: data")
    parser.add_argument(
        "--output-root",
        default="backups",
        help="Backup output root. Default: backups",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="Write archives")
    group.add_argument("--dry-run", action="store_true", help="Explicit dry-run")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    data_root = Path(args.data_root)
    output_root = Path(args.output_root)
    result = run_backup_all(
        data_root=data_root,
        output_root=output_root,
        apply=bool(args.apply),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
