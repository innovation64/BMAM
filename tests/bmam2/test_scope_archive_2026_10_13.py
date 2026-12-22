"""A scope's memory exported to one file and restored from it (2026-10-13).

Before this, /v1/archives/export failed on every call in pool mode (no coordinator outside a scoped
request) and packed the global database instead of the scope's stores; import copied files to a
caller-chosen directory.
"""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.system import ArchiveExportRequest, ArchiveImportRequest
from src.api.tenant_scope import set_current_scope_id
from src.coordination import scope_archive
from src.coordination.coordinator_pool import CoordinatorPool
from src.coordination.scope_paths import ScopePathResolver


def _kv(core: Path, rows):
    (core / "kv").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(core / "kv" / "kv_value_store.db")
    con.execute("CREATE TABLE IF NOT EXISTS memory_values (memory_id TEXT, content TEXT)")
    con.execute("DELETE FROM memory_values")
    con.executemany("INSERT INTO memory_values VALUES (?, ?)", rows)
    con.commit()
    con.close()


def _rows(core: Path):
    con = sqlite3.connect(core / "kv" / "kv_value_store.db")
    try:
        return con.execute("SELECT memory_id, content FROM memory_values ORDER BY memory_id").fetchall()
    finally:
        con.close()


@pytest.fixture()
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("BMAM_ARCHIVE_DIR", str(tmp_path / "archives"))
    core = tmp_path / "core" / "alice"
    runtime = tmp_path / "runtime" / "alice"
    _kv(core, [("m1", "he likes tea"), ("m2", "he moved to Gwangju")])
    (core / "state").mkdir()
    (core / "state" / "hippocampus_state.json").write_text('{"n": 2}')
    (core / "state" / "hippocampus_state.json.bak-w077").write_text("old")
    (runtime / "story").mkdir(parents=True)
    (runtime / "story" / "events.json").write_text('{"e1": {"what": "moved"}}')
    (runtime / "soul").mkdir()
    (runtime / "soul" / "persona.json").write_text('{"warmth": 0.6}')
    return core, runtime


def test_a_scope_comes_back_whole_from_its_archive(scope):
    core, runtime = scope
    out = scope_archive.export("alice", core, runtime, "before move")
    assert out["memory_count"] == 2
    assert Path(out["archive_path"]).parent == scope_archive.archive_dir("alice")

    _kv(core, [("m9", "something else")])
    (runtime / "story" / "events.json").write_text("{}")
    res = scope_archive.restore(Path(out["archive_path"]), core, runtime)

    assert _rows(core) == [("m1", "he likes tea"), ("m2", "he moved to Gwangju")]
    assert json.loads((runtime / "story" / "events.json").read_text()) == {"e1": {"what": "moved"}}
    assert json.loads((runtime / "soul" / "persona.json").read_text()) == {"warmth": 0.6}
    assert not (core / "state" / "hippocampus_state.json.bak-w077").exists()   # backups are not state
    assert len(res["backups"]) == 2 and all(Path(b).exists() for b in res["backups"])
    assert _rows(Path(res["backups"][0])) == [("m9", "something else")]


def test_only_archives_in_the_scope_archive_dir_can_be_named(scope, tmp_path):
    core, runtime = scope
    name = Path(scope_archive.export("alice", core, runtime, "a")["archive_path"]).name
    assert scope_archive.resolve("alice", name).name == name
    for bad in ("/etc/passwd", "../bob/x.bma", str(tmp_path / "core" / "alice" / "kv" / "kv_value_store.db")):
        with pytest.raises(scope_archive.ArchiveError):
            scope_archive.resolve("alice", bad)
    with pytest.raises(scope_archive.ArchiveError):        # another scope's archives are not alice's
        scope_archive.resolve("bob", str(scope_archive.archive_dir("alice") / name))


def _rewrite(src: Path, dst: Path, edit):
    with tarfile.open(src, "r:gz") as tin, tarfile.open(dst, "w:gz") as tout:
        for m in tin.getmembers():
            data = tin.extractfile(m).read() if m.isfile() else None
            m, data = edit(m, data)
            if m is not None:
                tout.addfile(m, io.BytesIO(data) if data is not None else None)


@pytest.mark.parametrize("edit", [
    # a file whose content no longer matches the manifest
    lambda m, d: (m, d.replace(b"moved", b"MOVED")) if m.name.endswith("events.json") else (m, d),
    # a member that would land outside the target
    lambda m, d: (tarfile.TarInfo("core/../../evil.txt"), d) if m.name.endswith("persona.json") else (m, d),
    # a symlink
    lambda m, d: ((lambda t: (setattr(t, "type", tarfile.SYMTYPE), setattr(t, "linkname", "/etc/passwd"), t)[-1])(
        tarfile.TarInfo("runtime/link")), None) if m.name.endswith("persona.json") else (m, d),
])
def test_a_tampered_archive_changes_nothing(scope, edit):
    core, runtime = scope
    good = Path(scope_archive.export("alice", core, runtime, "a")["archive_path"])
    bad = good.with_name("bad.bma")
    def fix_size(m, d):
        m, d = edit(m, d)
        if d is not None:
            m.size = len(d)
        return m, d
    _rewrite(good, bad, fix_size)
    _kv(core, [("m9", "current")])
    with pytest.raises(scope_archive.ArchiveError):
        scope_archive.restore(bad, core, runtime)
    assert _rows(core) == [("m9", "current")]
    assert not list(core.parent.glob("*.bak-import-*"))


def test_one_directory_when_runtime_root_is_the_core_root(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("BMAM_ARCHIVE_DIR", str(tmp_path / "archives"))
    core = tmp_path / "data" / "alice"
    _kv(core, [("m1", "x")])
    (core / "story").mkdir()
    (core / "story" / "events.json").write_text("{}")
    out = scope_archive.export("alice", core, scope_archive.runtime_dir("alice"), "a")
    assert out["files"] == 2
    _kv(core, [])
    scope_archive.restore(Path(out["archive_path"]), core, scope_archive.runtime_dir("alice"))
    assert _rows(core) == [("m1", "x")]


class _Coordinator:
    """Just the lifecycle the pool and the adapter use."""

    def __init__(self, root: Path):
        self.root, self._scope_paths, self.stopped, self.persisted = root, None, False, 0

    async def attach_state(self, scope):
        self._scope_paths = ScopePathResolver(root=self.root, scope=scope)

    async def start(self):
        pass

    async def stop(self):
        self.stopped = True

    def persist(self):
        self.persisted += 1


async def test_the_api_exports_and_restores_the_callers_scope_in_pool_mode(scope, tmp_path):
    core, runtime = scope
    built = []
    def factory():
        built.append(_Coordinator(tmp_path / "core"))
        return built[-1]
    adapter = MiddlewareAdapter.from_pool(CoordinatorPool(factory=factory, capacity=2))
    set_current_scope_id("alice")

    r = await adapter.export_archive(ArchiveExportRequest(archive_name="x", output_dir="/tmp/nowhere"))
    assert r.success, r.message
    assert r.details["memory_count"] == 2 and built[0].persisted == 1

    _kv(core, [("m9", "after")])
    r = await adapter.import_archive(ArchiveImportRequest(archive_path=r.details["archive_name"]))
    assert r.success, r.message
    assert built[0].stopped                       # the old coordinator is gone before files moved
    assert _rows(core) == [("m1", "he likes tea"), ("m2", "he moved to Gwangju")]

    await adapter.export_archive(ArchiveExportRequest(archive_name="y"))
    assert len(built) == 2                        # the next request built a fresh coordinator


async def test_an_archive_from_another_scope_needs_force(scope, tmp_path):
    core, runtime = scope
    name = Path(scope_archive.export("alice", core, runtime, "a")["archive_path"]).name
    bob_dir = scope_archive.archive_dir("bob")
    bob_dir.mkdir(parents=True)
    (bob_dir / name).write_bytes((scope_archive.archive_dir("alice") / name).read_bytes())
    adapter = MiddlewareAdapter.from_pool(CoordinatorPool(factory=lambda: _Coordinator(tmp_path / "core"), capacity=2))
    set_current_scope_id("bob")

    r = await adapter.import_archive(ArchiveImportRequest(archive_path=name))
    assert not r.success and "force" in r.message
    assert not (tmp_path / "core" / "bob" / "kv").exists()

    r = await adapter.import_archive(ArchiveImportRequest(archive_path=name, force=True))
    assert r.success, r.message
    assert _rows(tmp_path / "core" / "bob") == [("m1", "he likes tea"), ("m2", "he moved to Gwangju")]
