"""One scope's memory as a single portable file, and back.

The ``.bma`` export the API offered was written for the single-database layout (one global
SQLite database plus brain-region JSON). After the move to per-scope stores it found no
coordinator in pool mode and failed on every call (2026-10-13: ``'NoneType' object has no attribute
'export_memory_archive'``), and even in single-coordinator mode it would have packed the global
database rather than the scope's own stores. A scope now lives in two directories:

- ``core``: the coordinator's scope root, ``<data>/<scope>`` (KV store, vector index, temporal lobe,
  brain-region state, event log);
- ``runtime``: ``$BMAM_DATA_ROOT/<scope>`` (StoryArc v2, plastic persona, deferred write queue,
  media, LLM manifest).

An archive is a gzip tar holding both, plus ``manifest.json`` with a SHA-256 for every file.
Archives are read from and written to ``archive_dir(scope)`` only; a request cannot name another
path on the server. Restoring replaces both directories of the target scope, keeping the old ones
as ``<dir>.bak-import-<time>``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

FORMAT = "bmam-scope-archive/1"
SUFFIX = ".bma"
PARTS = ("core", "runtime")
_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ArchiveError(ValueError):
    """The archive is missing, outside the scope's archive directory, malformed or corrupted."""


def safe_name(name: str) -> str:
    """A file name with nothing but letters, digits, ``.``, ``_`` and ``-``, not starting with a dot."""
    return _NAME.sub("_", name).strip("._") or "archive"


def runtime_dir(scope: str) -> Path:
    return Path(os.getenv("BMAM_DATA_ROOT", "data")) / scope


def archive_dir(scope: str) -> Path:
    """Where this scope's archives are kept: ``$BMAM_ARCHIVE_DIR/<scope>``, by default a
    ``bmam_archives`` directory next to ``$BMAM_DATA_ROOT`` (not inside it, so an export never
    packs earlier exports)."""
    base = os.getenv("BMAM_ARCHIVE_DIR")
    root = Path(base) if base else Path(os.getenv("BMAM_DATA_ROOT", "data")).resolve().parent / "bmam_archives"
    return root / scope


def resolve(scope: str, name: str) -> Path:
    """An archive of this scope named by the caller (a bare file name, or a path that must
    already lie inside ``archive_dir(scope)``)."""
    base = archive_dir(scope).resolve()
    p = Path(name)
    p = (p if p.is_absolute() else base / p).resolve()
    if base not in p.parents:
        raise ArchiveError(f"archives are read from {base} only")
    if not p.is_file():
        raise ArchiveError(f"no archive {p.name} in {base}")
    return p


def _roots(core: Path, runtime: Path) -> Dict[str, Path]:
    """Both directories, or only ``core`` when the two are one (``BMAM_DATA_ROOT`` left at the
    coordinator's own data dir)."""
    if Path(runtime).resolve() == Path(core).resolve():
        return {"core": Path(core)}
    return {"core": Path(core), "runtime": Path(runtime)}


def _skipped(rel: Path) -> bool:
    # earlier backups and SQLite side files are not state
    return any(".bak" in part for part in rel.parts) or rel.name.endswith(("-wal", "-shm", "-journal"))


def _files(root: Path) -> Iterable[Tuple[Path, Path]]:
    if not root.is_dir():
        return
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not p.is_symlink() and not _skipped(rel):
            yield p, rel


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(src: Path, dst: Path) -> None:
    """Copy one file; SQLite databases through the backup API so a live writer cannot tear them."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix == ".db":
        try:
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            d = sqlite3.connect(dst)
            try:
                s.backup(d)
            finally:
                d.close()
                s.close()
            return
        except sqlite3.DatabaseError:
            dst.unlink(missing_ok=True)      # not a database after all: plain copy
    shutil.copy2(src, dst)


def _count_memories(core: Path) -> Optional[int]:
    db = core / "kv" / "kv_value_store.db"
    if not db.exists():
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_values'").fetchone():
            return 0
        return con.execute("SELECT count(*) FROM memory_values").fetchone()[0]
    finally:
        con.close()


def export(scope: str, core: Path, runtime: Path, name: str, description: str = "",
           tags: Optional[List[str]] = None, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pack the scope's two directories into ``archive_dir(scope)/<name>-<time>.bma``."""
    out_dir = archive_dir(scope)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_name(name)
    out = out_dir / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}{SUFFIX}"
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".export-") as tmp:
        stage = Path(tmp)
        files: Dict[str, str] = {}
        for part, root in _roots(core, runtime).items():
            for src, rel in _files(root):
                dst = stage / part / rel
                _snapshot(src, dst)
                files[f"{part}/{rel.as_posix()}"] = _sha256(dst)
        manifest = {
            "format": FORMAT,
            "scope": scope,
            "name": name,
            "description": description,
            "tags": tags or [],
            "metadata": metadata or {},
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "memory_count": _count_memories(stage / "core"),
            "files": files,
        }
        partial = out.with_name(out.name + ".partial")
        with tarfile.open(partial, "w:gz") as tar:
            data = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mtime = len(data), int(time.time())
            tar.addfile(info, io.BytesIO(data))
            for part in PARTS:
                if (stage / part).is_dir():
                    tar.add(stage / part, arcname=part)
        partial.replace(out)
    return {"archive_path": str(out), "archive_name": out.name, "scope": scope,
            "memory_count": manifest["memory_count"], "files": len(files),
            "size_bytes": out.stat().st_size}


def _manifest(tar: tarfile.TarFile) -> Dict[str, Any]:
    try:
        m = json.load(tar.extractfile("manifest.json"))
    except (KeyError, ValueError, TypeError) as e:
        raise ArchiveError(f"no readable manifest.json: {e}") from e
    if m.get("format") != FORMAT or not isinstance(m.get("files"), dict):
        raise ArchiveError(f"not a {FORMAT} archive")
    return m


def read_manifest(path: Path) -> Dict[str, Any]:
    try:
        with tarfile.open(path, "r:gz") as tar:
            return _manifest(tar)
    except tarfile.TarError as e:
        raise ArchiveError(f"not a gzip tar: {e}") from e


def _unpack(path: Path, stage: Path) -> Dict[str, Any]:
    """Extract into ``stage`` after checking every member, then check every file's hash."""
    try:
        with tarfile.open(path, "r:gz") as tar:
            m = _manifest(tar)
            for member in tar.getmembers():
                parts = Path(member.name).parts
                if member.name == "manifest.json":
                    continue
                if (Path(member.name).is_absolute() or ".." in parts or not parts
                        or parts[0] not in PARTS or not (member.isfile() or member.isdir())):
                    raise ArchiveError(f"refusing archive member {member.name!r}")
                if member.isfile() and member.name not in m["files"]:
                    raise ArchiveError(f"{member.name} is not listed in the manifest")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(stage, filter="data")
            else:                                           # pragma: no cover (Python < 3.11.4)
                tar.extractall(stage)
    except tarfile.TarError as e:
        raise ArchiveError(f"not a gzip tar: {e}") from e
    for rel, digest in m["files"].items():
        f = stage / rel
        if not f.is_file() or _sha256(f) != digest:
            raise ArchiveError(f"{rel} is missing or does not match its checksum")
    return m


def restore(path: Path, core: Path, runtime: Path) -> Dict[str, Any]:
    """Replace ``core`` and ``runtime`` with the archive's contents. The caller must have stopped
    whatever has these directories open. Nothing is touched unless the whole archive checks out;
    the old directories stay beside the new ones as ``.bak-import-<time>``."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    targets = _roots(core, runtime)
    for t in targets.values():
        t.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=core.parent, prefix=".import-") as tmp:
        stage = Path(tmp)
        m = _unpack(path, stage)
        if "runtime" not in targets and (stage / "runtime").exists():
            raise ArchiveError("the archive has a runtime part but this server keeps no separate runtime dir")
        moved: List[Tuple[Path, Path]] = []
        placed: List[Path] = []
        try:
            for part, target in targets.items():
                src = stage / part
                if target.exists():
                    bak = target.with_name(f"{target.name}.bak-import-{stamp}")
                    target.rename(bak)
                    moved.append((bak, target))
                if src.is_dir():
                    shutil.move(str(src), str(target))  # stage may sit on another filesystem than runtime
                else:
                    target.mkdir()
                placed.append(target)
        except Exception:
            for t in placed:
                shutil.rmtree(t, ignore_errors=True)
            for bak, target in moved:
                if not target.exists():
                    bak.rename(target)
            raise
    return {"restored_from": str(path), "source_scope": m.get("scope"), "archive_name": m.get("name"),
            "memory_count": m.get("memory_count"), "files": len(m["files"]),
            "backups": [str(b) for b, _ in moved]}
