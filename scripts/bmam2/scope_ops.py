#!/usr/bin/env python3
"""Private-alpha scope backup / export / restore / delete tool.

This is intentionally file-based and stdlib-only. It does not import
``BrainInspiredCoordinator`` or any BMAM runtime module, so it can run
as a break-glass operator command even when the app cannot boot.

Every operation that writes to disk is dry-run by default; pass
``--apply`` to execute. Delete is quarantine-by-default: ``delete
--apply`` moves ``data/<scope>`` into ``data/.deleted_scopes/``.
Hard delete requires the extra ``--hard-delete`` flag.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tarfile
import time
from pathlib import Path
from typing import Iterable


SCOPE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
DEFAULT_ALIASES = frozenset({
    "default",
    "_default",
    "_default/_default/latest",
})


def canonicalize_scope(scope: str) -> str:
    if scope in DEFAULT_ALIASES:
        return "default"
    return scope


def validate_scope_id(scope: str) -> str:
    scope = canonicalize_scope(scope)
    if not scope or scope != scope.strip():
        raise argparse.ArgumentTypeError("scope must be non-empty and trimmed")
    if scope in {".", ".."}:
        raise argparse.ArgumentTypeError("scope cannot be a path token")
    if scope.startswith("/") or scope.startswith("\\"):
        raise argparse.ArgumentTypeError("scope cannot be absolute")
    if "/" in scope or "\\" in scope:
        raise argparse.ArgumentTypeError("scope cannot contain separators")
    if not SCOPE_ID_PATTERN.match(scope):
        raise argparse.ArgumentTypeError(
            "scope must match ^[a-zA-Z0-9._-]{1,64}$"
        )
    return scope


def _timestamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.gmtime())


def _data_root(path: str | Path) -> Path:
    return Path(path).resolve()


def _scope_root(data_root: Path, scope: str) -> Path:
    root = (data_root / scope).resolve()
    if data_root not in root.parents and root != data_root:
        raise RuntimeError("scope path escaped data root")
    return root


def _tree_stats(root: Path) -> dict:
    files = 0
    dirs = 0
    bytes_ = 0
    if not root.exists():
        return {"exists": False, "files": 0, "dirs": 0, "bytes": 0}
    for dirpath, dirnames, filenames in os.walk(root):
        dirs += len(dirnames)
        for name in filenames:
            files += 1
            try:
                bytes_ += (Path(dirpath) / name).stat().st_size
            except OSError:
                pass
    return {"exists": True, "files": files, "dirs": dirs, "bytes": bytes_}


def _print_plan(plan: dict) -> None:
    print(json.dumps(plan, indent=2, sort_keys=True))


def _safe_members(tf: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members = tf.getmembers()
    for member in members:
        name = member.name
        path = Path(name)
        if not name or path.is_absolute() or ".." in path.parts:
            raise RuntimeError(f"unsafe archive member: {name!r}")
        if member.issym() or member.islnk():
            raise RuntimeError(f"links are not allowed in scope archives: {name!r}")
    return members


def _top_level_dirs(members: Iterable[tarfile.TarInfo]) -> set[str]:
    roots: set[str] = set()
    for member in members:
        parts = Path(member.name).parts
        if parts:
            roots.add(parts[0])
    return roots


def _open_archive(path: Path) -> tarfile.TarFile:
    try:
        return tarfile.open(path, "r:gz")
    except tarfile.TarError as exc:
        raise RuntimeError(f"failed to open archive {path}: {exc}") from exc


def _backup(args: argparse.Namespace) -> int:
    data_root = _data_root(args.data_root)
    scope = validate_scope_id(args.scope)
    src = _scope_root(data_root, scope)
    if not src.is_dir():
        print(f"scope does not exist: {src}", file=sys.stderr)
        return 1

    output = Path(args.output) if args.output else (
        Path("backups") / f"bmam_scope_{scope}_{_timestamp()}.tar.gz"
    )
    output = output.resolve()
    plan = {
        "operation": args.command,
        "mode": "apply" if args.apply else "dry-run",
        "scope": scope,
        "source": str(src),
        "output": str(output),
        "tree": _tree_stats(src),
    }
    _print_plan(plan)
    if not args.apply:
        return 0

    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz") as tf:
        tf.add(src, arcname=scope)
    return 0


def _restore(args: argparse.Namespace) -> int:
    data_root = _data_root(args.data_root)
    scope = validate_scope_id(args.scope)
    archive = Path(args.archive).resolve()
    dest = _scope_root(data_root, scope)
    if not archive.is_file():
        print(f"archive does not exist: {archive}", file=sys.stderr)
        return 1

    try:
        with _open_archive(archive) as tf:
            members = _safe_members(tf)
            roots = _top_level_dirs(members)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if len(roots) != 1:
        print("archive must contain exactly one top-level scope dir", file=sys.stderr)
        return 1

    plan = {
        "operation": "restore",
        "mode": "apply" if args.apply else "dry-run",
        "scope": scope,
        "archive": str(archive),
        "destination": str(dest),
        "archive_root": next(iter(roots)),
        "destination_exists": dest.exists(),
        "force": bool(args.force),
    }
    _print_plan(plan)
    if not args.apply:
        return 0
    if dest.exists() and not args.force:
        print("destination exists; pass --force to replace", file=sys.stderr)
        return 1

    tmp = data_root / f".restore_tmp_{scope}_{_timestamp()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    replaced = None
    try:
        with _open_archive(archive) as tf:
            members = _safe_members(tf)
            tf.extractall(tmp, members=members)
        extracted_root = tmp / next(iter(roots))
        if not extracted_root.is_dir():
            raise RuntimeError("archive root is not a directory")
        if dest.exists():
            replaced = data_root / ".restore_replaced" / f"{scope}.{_timestamp()}"
            replaced.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest), str(replaced))
        shutil.move(str(extracted_root), str(dest))
    except Exception as exc:  # noqa: BLE001
        print(f"restore failed: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if replaced is not None:
        print(f"previous scope moved to {replaced}", file=sys.stderr)
    return 0


def _delete(args: argparse.Namespace) -> int:
    data_root = _data_root(args.data_root)
    scope = validate_scope_id(args.scope)
    if scope == "default" and not args.allow_default:
        print("refusing to delete default scope without --allow-default", file=sys.stderr)
        return 1
    target = _scope_root(data_root, scope)
    if not target.exists():
        print(f"scope does not exist: {target}", file=sys.stderr)
        return 1

    quarantine = data_root / ".deleted_scopes" / f"{scope}.{_timestamp()}"
    plan = {
        "operation": "delete",
        "mode": "apply" if args.apply else "dry-run",
        "scope": scope,
        "target": str(target),
        "hard_delete": bool(args.hard_delete),
        "quarantine": None if args.hard_delete else str(quarantine),
        "tree": _tree_stats(target),
    }
    _print_plan(plan)
    if not args.apply:
        return 0
    if args.hard_delete:
        shutil.rmtree(target)
        return 0
    quarantine.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(target), str(quarantine))
    return 0


def _list(args: argparse.Namespace) -> int:
    data_root = _data_root(args.data_root)
    scopes = []
    if data_root.is_dir():
        for item in sorted(data_root.iterdir()):
            if item.is_dir() and not item.name.startswith("."):
                try:
                    scope = validate_scope_id(item.name)
                except argparse.ArgumentTypeError:
                    continue
                scopes.append({
                    "scope": scope,
                    "path": str(item.resolve()),
                    "tree": _tree_stats(item),
                })
    _print_plan({"operation": "list", "data_root": str(data_root), "scopes": scopes})
    return 0


def _add_common_flags(p: argparse.ArgumentParser, *, write: bool = True) -> None:
    p.add_argument("--data-root", default="data", help="Data root. Default: data")
    if write:
        group = p.add_mutually_exclusive_group()
        group.add_argument("--apply", action="store_true", help="Perform the write")
        group.add_argument(
            "--dry-run",
            action="store_true",
            help="Explicit dry-run (default)",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scope_ops",
        description="Private-alpha BMAM per-scope backup/export/restore/delete.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("backup", "export"):
        p = sub.add_parser(name, help=f"{name} one data/<scope> tree")
        p.add_argument("--scope", required=True, help="Scope id")
        p.add_argument("--output", default=None, help="Output .tar.gz path")
        _add_common_flags(p)
        p.set_defaults(func=_backup)

    p = sub.add_parser("restore", help="Restore one archive into data/<scope>")
    p.add_argument("--scope", required=True, help="Destination scope id")
    p.add_argument("--archive", required=True, help="Input .tar.gz archive")
    p.add_argument(
        "--force",
        action="store_true",
        help="Replace existing destination by moving it aside first",
    )
    _add_common_flags(p)
    p.set_defaults(func=_restore)

    p = sub.add_parser("delete", help="Delete one data/<scope> tree")
    p.add_argument("--scope", required=True, help="Scope id")
    p.add_argument(
        "--hard-delete",
        action="store_true",
        help="Physically remove files instead of moving to quarantine",
    )
    p.add_argument(
        "--allow-default",
        action="store_true",
        help="Required when --scope default",
    )
    _add_common_flags(p)
    p.set_defaults(func=_delete)

    p = sub.add_parser("list", help="List scope directories")
    _add_common_flags(p, write=False)
    p.set_defaults(func=_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    except Exception as exc:  # noqa: BLE001
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
