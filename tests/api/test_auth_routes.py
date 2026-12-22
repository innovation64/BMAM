"""Phase 11.4 + 11.7 — auth route integration tests.

Locks the public-signup gate (default closed; operator-only)
plus the basic signup → login → /me round-trip.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app


@pytest.fixture(autouse=True)
def _reset_settings_and_secret(monkeypatch):
    """Each test starts with a clean env + the JWT secret pinned."""
    api_config._settings = None
    monkeypatch.setenv("BMAM_JWT_SECRET", "x" * 64)
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
    monkeypatch.setenv("BMAM_AUTH_ALLOW_PUBLIC_SIGNUP", "false")
    # Reset JWT module cache too — secret changes mid-test
    # shouldn't bleed across cases.
    from src.api.account_store import _reset_jwt_secret_cache_for_tests
    _reset_jwt_secret_cache_for_tests()
    try:
        yield
    finally:
        api_config._settings = None
        _reset_jwt_secret_cache_for_tests()


def _client(monkeypatch, tmp_path):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    api_config._settings = None
    return TestClient(create_app())


# --------------------------------------------------------------------- #
# 1. Public signup gate                                                 #
# --------------------------------------------------------------------- #

class TestPublicSignupClosedByDefault:
    def test_signup_without_key_denied(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        r = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
        )
        # No key + closed signup → operator-credentials-required.
        # Auth dep returns 401 when no key matches scopes.
        assert r.status_code in (401, 403)
        assert "operator" in r.json()["detail"].lower()

    def test_signup_with_member_key_denied(self, monkeypatch, tmp_path):
        # Provision a non-operator key via the scopes env.
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "mk": {"scope": "alice", "role": "member"},
        }))
        c = _client(monkeypatch, tmp_path)
        r = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "mk"},
        )
        assert r.status_code == 403
        assert "operator" in r.json()["detail"].lower()

    def test_signup_with_operator_key_allowed(
        self, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        r = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "opkey"},
        )
        assert r.status_code == 201
        body = r.json()
        assert body["username"] == "alice"
        assert body["token_type"] == "Bearer"
        assert body["access_token"]


class TestPublicSignupOpenWhenEnabled:
    def test_signup_without_key_allowed_when_open(
        self, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv("BMAM_AUTH_ALLOW_PUBLIC_SIGNUP", "true")
        c = _client(monkeypatch, tmp_path)
        r = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
        )
        assert r.status_code == 201


# --------------------------------------------------------------------- #
# 2. Login is always open                                               #
# --------------------------------------------------------------------- #

class TestLoginAlwaysOpen:
    def test_login_works_without_key(self, monkeypatch, tmp_path):
        # Pre-provision alice via operator key.
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "opkey"},
        )
        # Login as alice — no operator key needed for login.
        r = c.post(
            "/v1/auth/login",
            json={"username": "alice", "password": "password-1234"},
        )
        assert r.status_code == 200
        assert r.json()["username"] == "alice"

    def test_login_wrong_password_401_same_as_missing_user(
        self, monkeypatch, tmp_path,
    ):
        # D8 privacy — missing user and wrong password return
        # the same 401, same body. Enumeration prevention.
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "opkey"},
        )
        r_wrong = c.post(
            "/v1/auth/login",
            json={"username": "alice", "password": "wrong-pw"},
        )
        r_missing = c.post(
            "/v1/auth/login",
            json={"username": "ghost", "password": "anything-x"},
        )
        assert r_wrong.status_code == 401
        assert r_missing.status_code == 401
        assert r_wrong.json() == r_missing.json()


# --------------------------------------------------------------------- #
# 3. /me round-trip                                                     #
# --------------------------------------------------------------------- #

class TestMeRoundTrip:
    def test_me_returns_authenticated_account(
        self, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        signup = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "opkey"},
        )
        token = signup.json()["access_token"]
        # /me via Authorization: Bearer
        r = c.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["username"] == "alice"
        assert r.json()["role"] == "owner"

    def test_me_via_x_api_key_jwt(self, monkeypatch, tmp_path):
        # JWT can also live in X-API-Key — backend
        # 3-segment-shape check detects it.
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        signup = c.post(
            "/v1/auth/signup",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": "opkey"},
        )
        token = signup.json()["access_token"]
        r = c.get("/v1/auth/me", headers={"X-API-Key": token})
        assert r.status_code == 200

    def test_me_no_token_401(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        r = c.get("/v1/auth/me")
        assert r.status_code == 401

    def test_me_via_operator_key(self, monkeypatch, tmp_path):
        # Admin panel proves operator identity without a JWT.
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "opkey": {"scope": "*", "role": "operator"},
        }))
        c = _client(monkeypatch, tmp_path)
        r = c.get("/v1/auth/me", headers={"X-API-Key": "opkey"})
        assert r.status_code == 200
        body = r.json()
        assert body["role"] == "operator"
        assert body["username"] == "<operator>"


# --------------------------------------------------------------------- #
# 4. Admin routes                                                       #
# --------------------------------------------------------------------- #

class TestAdminRoutes:
    OPKEY = "opkey-admin-test"

    def _operator_client(self, monkeypatch, tmp_path):
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            self.OPKEY: {"scope": "*", "role": "operator"},
        }))
        return _client(monkeypatch, tmp_path)

    def test_admin_list_no_key_denied(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        r = c.get("/v1/auth/admin/accounts")
        assert r.status_code in (401, 403)

    def test_admin_list_member_key_denied(self, monkeypatch, tmp_path):
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "mk": {"scope": "alice", "role": "member"},
        }))
        c = _client(monkeypatch, tmp_path)
        r = c.get(
            "/v1/auth/admin/accounts",
            headers={"X-API-Key": "mk"},
        )
        assert r.status_code == 403

    def test_admin_list_empty(self, monkeypatch, tmp_path):
        c = self._operator_client(monkeypatch, tmp_path)
        r = c.get(
            "/v1/auth/admin/accounts",
            headers={"X-API-Key": self.OPKEY},
        )
        assert r.status_code == 200
        assert r.json() == {"accounts": []}

    def test_admin_create_then_list(self, monkeypatch, tmp_path):
        c = self._operator_client(monkeypatch, tmp_path)
        # Create via admin route
        r = c.post(
            "/v1/auth/admin/accounts",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": self.OPKEY},
        )
        assert r.status_code == 201
        assert r.json() == {"username": "alice", "created": True}
        # List shows alice
        r = c.get(
            "/v1/auth/admin/accounts",
            headers={"X-API-Key": self.OPKEY},
        )
        assert r.status_code == 200
        usernames = [a["username"] for a in r.json()["accounts"]]
        assert usernames == ["alice"]
        # alice can log in with the supplied password
        r = c.post(
            "/v1/auth/login",
            json={"username": "alice", "password": "password-1234"},
        )
        assert r.status_code == 200

    def test_admin_create_duplicate_409(self, monkeypatch, tmp_path):
        c = self._operator_client(monkeypatch, tmp_path)
        for _ in range(2):
            r = c.post(
                "/v1/auth/admin/accounts",
                json={"username": "bob", "password": "password-1234"},
                headers={"X-API-Key": self.OPKEY},
            )
        assert r.status_code == 409

    def test_admin_delete(self, monkeypatch, tmp_path):
        c = self._operator_client(monkeypatch, tmp_path)
        c.post(
            "/v1/auth/admin/accounts",
            json={"username": "carol", "password": "password-1234"},
            headers={"X-API-Key": self.OPKEY},
        )
        r = c.delete(
            "/v1/auth/admin/accounts/carol",
            headers={"X-API-Key": self.OPKEY},
        )
        assert r.status_code == 200
        # 404 on second delete
        r = c.delete(
            "/v1/auth/admin/accounts/carol",
            headers={"X-API-Key": self.OPKEY},
        )
        assert r.status_code == 404
        # carol can no longer log in
        r = c.post(
            "/v1/auth/login",
            json={"username": "carol", "password": "password-1234"},
        )
        assert r.status_code == 401

    def test_admin_delete_non_operator_denied(
        self, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            self.OPKEY: {"scope": "*", "role": "operator"},
            "mk":       {"scope": "alice", "role": "member"},
        }))
        c = _client(monkeypatch, tmp_path)
        c.post(
            "/v1/auth/admin/accounts",
            json={"username": "alice", "password": "password-1234"},
            headers={"X-API-Key": self.OPKEY},
        )
        r = c.delete(
            "/v1/auth/admin/accounts/alice",
            headers={"X-API-Key": "mk"},
        )
        assert r.status_code == 403
