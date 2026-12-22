"""Role gates on /v1/system/* endpoints.

Locks the contract from auth-permissions-design §6 + §9 plus
the user-locked tightening for content-adjacent endpoints:

  /healthz                       public (unchanged — pure liveness)
  GET /v1/system/health          owner + operator
                                 (feature flags, no scope content)
  GET /v1/system/stats           OWNER only
                                 (per-scope counts today; operator
                                  is deferred until the aggregate
                                  refactor lands — the design lists
                                  it as owner+operator but per-scope
                                  semantics make operator a privacy
                                  leak in the current implementation)
  GET /v1/system/productization  owner + operator
                                 + response carries auth.role so
                                   the UI can gate affordances

In every gated case:
  - viewer → 403
  - member → 403
  - unauth → 401 (existing contract preserved)

Currently RED. The follow-up slice wires require_role on
each handler and adds auth.role to the productization body.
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
from src.api.models.system import HealthResponse, SystemStatsResponse


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _setup(monkeypatch, tmp_path: Path) -> TestClient:
    """Four-key setup with a stub adapter whose health/stats
    return valid response models so the role-gate is what's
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
    stub.health = MagicMock(return_value=HealthResponse(
        status="healthy",
        features={"brain_inspired": True},
        healthy_count=1,
        total_count=1,
        degraded_features=[],
        health_percentage=100.0,
    ))
    stub.stats = AsyncMock(return_value=SystemStatsResponse(
        total_memories=0,
        episodic_memories=0,
        semantic_memories=0,
        database_url="",
    ))
    set_adapter(stub)

    return TestClient(app)


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. /healthz — pure liveness, public                                   #
# --------------------------------------------------------------------- #

class TestPublicHealthz:
    """The app-level /healthz remains public per the existing
    contract. Used by Docker / systemd / load balancers."""

    def test_public_healthz_unauth_succeeds(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/healthz")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

    def test_public_healthz_with_bogus_key_still_succeeds(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/healthz", headers={"X-API-Key": "anything"})
        assert r.status_code == 200


# --------------------------------------------------------------------- #
# 2. GET /v1/system/health — feature flags, owner + operator           #
# --------------------------------------------------------------------- #

class TestSystemHealthRoleGates:
    def test_viewer_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/health", headers=_hdr("vk"),
        ).status_code == 403

    def test_member_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/health", headers=_hdr("mk"),
        ).status_code == 403

    def test_owner_allowed(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/health", headers=_hdr("ok"))
        assert r.status_code == 200, r.text

    def test_operator_allowed(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/health", headers=_hdr("op"))
        assert r.status_code == 200, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/system/health").status_code == 401


# --------------------------------------------------------------------- #
# 3. GET /v1/system/stats — OWNER only (operator deferred)              #
# --------------------------------------------------------------------- #

class TestSystemStatsRoleGates:
    """Stats today returns per-scope counts (the adapter is
    scope-bound). Granting operator would let them see the
    default scope's counts — a privacy leak vs. the operator
    contract. Lock to owner only until a separate slice makes
    stats truly aggregate (sum across scopes the operator
    governs, not a single scope's numbers)."""

    def test_viewer_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/stats", headers=_hdr("vk"),
        ).status_code == 403

    def test_member_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/stats", headers=_hdr("mk"),
        ).status_code == 403

    def test_owner_allowed(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/stats", headers=_hdr("ok"))
        assert r.status_code == 200, r.text

    def test_operator_denied_until_aggregate_refactor(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Per-scope semantics make operator a privacy leak;
        # promote to allowed once a follow-up slice makes
        # stats aggregate.
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/stats", headers=_hdr("op"),
        ).status_code == 403

    def test_unauth_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/system/stats").status_code == 401


# --------------------------------------------------------------------- #
# 4. GET /v1/system/productization — owner + operator + auth.role      #
# --------------------------------------------------------------------- #

class TestProductizationRoleGates:
    def test_viewer_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/productization", headers=_hdr("vk"),
        ).status_code == 403

    def test_member_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/productization", headers=_hdr("mk"),
        ).status_code == 403

    def test_owner_allowed_with_role_in_response(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get(
            "/v1/system/productization", headers=_hdr("ok"),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        # Locked: auth.role is on the response so the UI can
        # gate affordances without a second round-trip.
        assert body["auth"]["role"] == "owner"
        # The other locked auth-block fields stay in place.
        assert body["auth"]["mode"] == "scoped_api_keys"
        assert body["auth"]["protected"] is True
        assert "hard_delete_api_enabled" in body["auth"]

    def test_operator_allowed_with_role_in_response(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        c = _setup(monkeypatch, tmp_path)
        r = c.get(
            "/v1/system/productization", headers=_hdr("op"),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["auth"]["role"] == "operator"
        # Operator's scope is the locked literal "*"; the
        # productization response surfaces it via current_scope.
        assert body["current_scope"] == "*"

    def test_runtime_block_does_not_leak_openai_key(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Existing privacy contract preserved: even when the
        # endpoint succeeds for owner/operator, the OPENAI_API_KEY
        # value MUST NEVER appear in the body.
        secret = "sk-DO-NOT-LEAK-9X8Y7Z"
        monkeypatch.setenv("OPENAI_API_KEY", secret)
        c = _setup(monkeypatch, tmp_path)
        r = c.get(
            "/v1/system/productization", headers=_hdr("ok"),
        )
        assert r.status_code == 200, r.text
        assert secret not in r.text
        assert r.json()["runtime"]["openai_key_configured"] is True

    def test_unauth_denied(self, monkeypatch, tmp_path: Path) -> None:
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/system/productization").status_code == 401
