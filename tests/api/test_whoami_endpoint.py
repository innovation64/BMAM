"""GET /v1/system/whoami — role-discovery endpoint for the UI.

Locks the contract for the smallest endpoint that closes the
UI gating gap created by the productization owner+operator
restriction. Any authenticated role can read its own
``{role, scope, hard_delete_api_enabled}`` so the UI can gate
affordances without a second round-trip and without leaking
ops detail to viewer/member.

Locked rules:

  - Allowed: viewer / member / owner / operator (any auth'd
    role). Defended via require_role with all four passed in.
  - Unauth: 401 (existing contract).
  - Response shape: ``{role, scope, hard_delete_api_enabled}``.
    No secrets, no runtime config, no scope content, no
    diagnostics. Smaller surface than productization on purpose.
  - Operator caller: scope == "*" passes through unchanged.
  - The OPENAI_API_KEY value MUST NEVER appear in the response
    (defense in depth — even though we don't include it, the
    test asserts absence).

Currently RED until the route is added.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _setup(monkeypatch, tmp_path: Path,
           *, enable_hard_delete: bool = False) -> TestClient:
    data_root = tmp_path / "data"
    (data_root / "alice").mkdir(parents=True)
    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "vk": {"scope": "alice", "role": "viewer"},
        "mk": {"scope": "alice", "role": "member"},
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
    }))
    if enable_hard_delete:
        monkeypatch.setenv("BMAM_ENABLE_HARD_DELETE_API", "1")
    else:
        monkeypatch.delenv("BMAM_ENABLE_HARD_DELETE_API", raising=False)
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None
    return TestClient(create_app())


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. All four auth'd roles can read their own role                      #
# --------------------------------------------------------------------- #

class TestWhoamiAllowsEveryAuthedRole:
    def test_viewer_sees_self_role(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("vk"))
        assert r.status_code == 200, r.text
        assert r.json() == {
            "role":  "viewer",
            "scope": "alice",
            "hard_delete_api_enabled": False,
        }

    def test_member_sees_self_role(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("mk"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["role"] == "member"
        assert body["scope"] == "alice"

    def test_owner_sees_self_role(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("ok"))
        assert r.status_code == 200, r.text
        assert r.json()["role"] == "owner"

    def test_operator_sees_self_role_with_star_scope(
        self, monkeypatch, tmp_path,
    ):
        # Operator's locked sentinel scope passes through.
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("op"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["role"] == "operator"
        assert body["scope"] == "*"


# --------------------------------------------------------------------- #
# 2. hard_delete_api_enabled flag mirrors the env state                 #
# --------------------------------------------------------------------- #

class TestWhoamiHardDeleteFlag:
    def test_flag_false_when_env_unset(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = c.get("/v1/system/whoami", headers=_hdr("ok"))
        assert r.status_code == 200
        assert r.json()["hard_delete_api_enabled"] is False

    def test_flag_true_when_env_set(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path, enable_hard_delete=True)
        r = c.get("/v1/system/whoami", headers=_hdr("ok"))
        assert r.status_code == 200
        assert r.json()["hard_delete_api_enabled"] is True


# --------------------------------------------------------------------- #
# 3. Auth required                                                      #
# --------------------------------------------------------------------- #

class TestWhoamiAuthRequired:
    def test_unauth_returns_401(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/system/whoami").status_code == 401

    def test_wrong_key_returns_401(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/whoami", headers=_hdr("not-a-key"),
        ).status_code == 401


# --------------------------------------------------------------------- #
# 4. Privacy: response surface is minimal                               #
# --------------------------------------------------------------------- #

class TestWhoamiResponseShape:
    def test_response_keys_are_locked_to_three(
        self, monkeypatch, tmp_path,
    ):
        # The whole point of /whoami is to be smaller than
        # productization. Lock the response shape so future
        # additions are explicit (and reviewed for privacy).
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("vk"))
        assert r.status_code == 200
        assert set(r.json().keys()) == {
            "role", "scope", "hard_delete_api_enabled",
        }

    def test_openai_key_value_never_in_body(
        self, monkeypatch, tmp_path,
    ):
        secret = "sk-DO-NOT-LEAK-via-whoami"
        monkeypatch.setenv("OPENAI_API_KEY", secret)
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami", headers=_hdr("ok"))
        assert r.status_code == 200
        assert secret not in r.text
