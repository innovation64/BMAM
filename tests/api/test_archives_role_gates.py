"""Role gates on /v1/archives/* — security pass §5.

Locks the contract from auth-permissions-design + the security
audit: archive export / import / upload are owner + operator
only. Viewer / member denied; operator is the "courier" for
whole-scope tarballs (offboarding restore, scheduled export)
and stays on the allowlist.

Endpoints (all currently use ``Depends(verify_api_key)`` only,
no role check — that's the gap this slice closes):

  POST /v1/archives/export/
  POST /v1/archives/import/
  POST /v1/archives/upload/

These tests are RED until each route swaps its dep for
``require_role(ROLE_OWNER, ROLE_OPERATOR)``.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app
from src.api.dependencies import set_adapter


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _setup(monkeypatch, tmp_path: Path) -> TestClient:
    """Four-role keys + stub adapter whose archive methods
    return success-shaped dicts so the role gate is what's
    being measured."""
    data_root = tmp_path / "data"
    (data_root / "alice").mkdir(parents=True)

    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "vk": {"scope": "alice", "role": "viewer"},
        "mk": {"scope": "alice", "role": "member"},
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
    }))
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()

    stub = MagicMock()
    # archives.py calls adapter.export_archive(body) and
    # adapter.import_archive(req) — both sync (the existing
    # route handlers are async-def but don't await; the
    # adapter wraps sync ops).
    stub.export_archive = MagicMock(return_value={
        "success": True,
        "archive_name": "test",
        "archive_path": "/tmp/test.tar.gz",
        "memory_count": 0,
    })
    stub.import_archive = MagicMock(return_value={
        "success": True,
        "archive_name": "test",
        "archive_path": "/tmp/test.tar.gz",
        "memory_count": 0,
    })
    set_adapter(stub)

    return TestClient(app)


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# POST /v1/archives/export/                                             #
# --------------------------------------------------------------------- #

class TestExportArchiveRoleGates:
    BODY = {"archive_name": "test"}

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/export/",
            json=self.BODY, headers=_hdr("vk"),
        )
        assert r.status_code == 403, r.text

    def test_member_denied(self, monkeypatch, tmp_path):
        # Member can write memories but not export whole-scope
        # tarballs — that's owner+operator only per the design.
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/export/",
            json=self.BODY, headers=_hdr("mk"),
        )
        assert r.status_code == 403, r.text

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/export/",
            json=self.BODY, headers=_hdr("ok"),
        )
        # Anything except 403 — stub returns success but the
        # gate is what matters here.
        assert r.status_code != 403, r.text

    def test_operator_allowed(self, monkeypatch, tmp_path):
        # Operator is the offboarding courier — produces the
        # tarball but never reads the content via API.
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/export/",
            json=self.BODY, headers=_hdr("op"),
        )
        assert r.status_code != 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.post(
            "/v1/archives/export/", json=self.BODY,
        ).status_code == 401


# --------------------------------------------------------------------- #
# POST /v1/archives/import/                                             #
# --------------------------------------------------------------------- #

class TestImportArchiveRoleGates:
    BODY = {"archive_path": "/tmp/test.tar.gz"}

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/import/",
            json=self.BODY, headers=_hdr("vk"),
        )
        assert r.status_code == 403, r.text

    def test_member_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/import/",
            json=self.BODY, headers=_hdr("mk"),
        )
        assert r.status_code == 403, r.text

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/import/",
            json=self.BODY, headers=_hdr("ok"),
        )
        assert r.status_code != 403, r.text

    def test_operator_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/import/",
            json=self.BODY, headers=_hdr("op"),
        )
        assert r.status_code != 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.post(
            "/v1/archives/import/", json=self.BODY,
        ).status_code == 401


# --------------------------------------------------------------------- #
# POST /v1/archives/upload/                                             #
# --------------------------------------------------------------------- #

class TestUploadArchiveRoleGates:
    """The upload endpoint takes multipart/form-data with a
    tar.gz file. We send a tiny placeholder; status codes
    (403 / 401 / not-403) are what the test measures."""

    @staticmethod
    def _files() -> dict:
        return {
            "file": (
                "x.tar.gz",
                io.BytesIO(b"placeholder"),
                "application/gzip",
            ),
        }

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/upload/",
            files=self._files(), headers=_hdr("vk"),
        )
        assert r.status_code == 403, r.text

    def test_member_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/upload/",
            files=self._files(), headers=_hdr("mk"),
        )
        assert r.status_code == 403, r.text

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/upload/",
            files=self._files(), headers=_hdr("ok"),
        )
        assert r.status_code != 403, r.text

    def test_operator_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/archives/upload/",
            files=self._files(), headers=_hdr("op"),
        )
        assert r.status_code != 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.post(
            "/v1/archives/upload/", files=self._files(),
        ).status_code == 401
