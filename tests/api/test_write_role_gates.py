"""Role gates on content-write routes — third route-wiring slice.

Locks the contract from auth-permissions-design §9 for the two
write endpoints:

  POST /v1/memories/         (create)
  PUT  /v1/memories/{id}     (update)

  Allowed roles: member / owner.
  Denied:        viewer (read-only tier; cannot mutate).
                 operator (privacy boundary; no scope-content
                           writes either).
  Unauth:        401 (existing contract preserved).

These tests are RED until each route swaps its existing
``Depends(verify_api_key)`` (or get_adapter-only signature)
for ``Depends(require_role(ROLE_MEMBER, ROLE_OWNER))``.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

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
    """Same four-key setup as the reads slice plus a stub
    adapter whose write methods return success-shaped values
    so the tests can assert on the role-gate outcome alone."""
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
    # adapter.add returns MemoryCreateResponse-shaped dict.
    stub.add = AsyncMock(return_value={
        "id": "newly-created-id",
        "message": "Memory created successfully",
    })
    # adapter.update returns True on success.
    stub.update = AsyncMock(return_value=True)
    set_adapter(stub)

    return TestClient(app)


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. POST /v1/memories/  — create                                       #
# --------------------------------------------------------------------- #

class TestCreateMemoryRoleGates:
    BODY = {"content": "test memory", "memory_type": "episodic"}

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post("/v1/memories/", json=self.BODY, headers=_hdr("vk"))
        assert r.status_code == 403, r.text

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post("/v1/memories/", json=self.BODY, headers=_hdr("mk"))
        # 201 is the locked status from the route decorator.
        assert r.status_code == 201, r.text

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post("/v1/memories/", json=self.BODY, headers=_hdr("ok"))
        assert r.status_code == 201, r.text

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post("/v1/memories/", json=self.BODY, headers=_hdr("op"))
        assert r.status_code == 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post("/v1/memories/", json=self.BODY)
        assert r.status_code == 401, r.text


# --------------------------------------------------------------------- #
# 2. PUT /v1/memories/{id}  — update                                    #
# --------------------------------------------------------------------- #

class TestUpdateMemoryRoleGates:
    BODY = {"content": "updated content", "importance": 0.7}

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/memories/abc", json=self.BODY, headers=_hdr("vk"),
        )
        assert r.status_code == 403, r.text

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/memories/abc", json=self.BODY, headers=_hdr("mk"),
        )
        # Stub returns True → 200 with success body.
        assert r.status_code == 200, r.text

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/memories/abc", json=self.BODY, headers=_hdr("ok"),
        )
        assert r.status_code == 200, r.text

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/memories/abc", json=self.BODY, headers=_hdr("op"),
        )
        assert r.status_code == 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.put("/v1/memories/abc", json=self.BODY)
        assert r.status_code == 401, r.text
