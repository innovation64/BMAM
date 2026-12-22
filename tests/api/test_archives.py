"""Tests for /v1/archives/* endpoints (one scope's memory as a portable file)."""

import json
import sqlite3


def _scope(mock_coordinator, tmp_path, monkeypatch):
    core = tmp_path / "core" / "default"
    (core / "kv").mkdir(parents=True)
    con = sqlite3.connect(core / "kv" / "kv_value_store.db")
    con.execute("CREATE TABLE memory_values (memory_id TEXT, content TEXT)")
    con.execute("INSERT INTO memory_values VALUES ('m1', 'he likes tea')")
    con.commit()
    con.close()
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("BMAM_ARCHIVE_DIR", str(tmp_path / "archives"))
    (tmp_path / "runtime" / "default" / "story").mkdir(parents=True)
    (tmp_path / "runtime" / "default" / "story" / "events.json").write_text("{}")
    mock_coordinator._scope_paths.scope_root = core
    return core


class TestExportArchive:
    def test_export(self, client, mock_coordinator, tmp_path, monkeypatch):
        _scope(mock_coordinator, tmp_path, monkeypatch)
        resp = client.post(
            "/v1/archives/export/",
            json={
                "archive_name": "test_soul_v1",
                "description": "Test export",
                "tags": ["test"],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True, data
        assert data["details"]["memory_count"] == 1
        assert data["details"]["archive_name"].startswith("test_soul_v1-")

    def test_output_dir_cannot_send_the_archive_elsewhere(self, client, mock_coordinator, tmp_path, monkeypatch):
        _scope(mock_coordinator, tmp_path, monkeypatch)
        elsewhere = tmp_path / "elsewhere"
        resp = client.post("/v1/archives/export/",
                           json={"archive_name": "x", "output_dir": str(elsewhere)})
        assert resp.json()["success"] is True
        assert not elsewhere.exists()


class TestImportArchive:
    def test_import(self, client, mock_coordinator, tmp_path, monkeypatch):
        core = _scope(mock_coordinator, tmp_path, monkeypatch)
        name = client.post("/v1/archives/export/", json={"archive_name": "a"}).json()["details"]["archive_name"]
        (core / "kv" / "kv_value_store.db").unlink()
        resp = client.post("/v1/archives/import/", json={"archive_path": name, "validate": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True, data
        con = sqlite3.connect(core / "kv" / "kv_value_store.db")
        assert con.execute("SELECT content FROM memory_values").fetchall() == [("he likes tea",)]
        con.close()

    def test_import_refuses_a_path_outside_the_scope_archives(self, client, mock_coordinator, tmp_path, monkeypatch):
        _scope(mock_coordinator, tmp_path, monkeypatch)
        resp = client.post("/v1/archives/import/", json={"archive_path": "/tmp/test_archive.bma"})
        data = resp.json()
        assert data["success"] is False
        assert "archives are read from" in data["message"]
