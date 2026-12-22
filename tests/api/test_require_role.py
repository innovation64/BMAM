"""Role-aware ``require_role`` dependency + ``role_allows`` hierarchy.

Locks the helper slice from auth-permissions-design §2 + §7
plus the load-bearing fail-closed guard:

  - ``role_allows`` hierarchy: viewer ⊂ member ⊂ owner;
    operator is orthogonal (NOT above owner).
  - ``require_role`` admits callers whose role satisfies the
    declared set; 403 otherwise.
  - operator only satisfies operator-required endpoints;
    owner / member / viewer never satisfy operator.
  - owner does NOT satisfy operator-required endpoints (the
    "operator is not above owner" axiom).
  - ``scope="*"`` on a content (non-operator) endpoint returns
    ``403`` even if the role check would otherwise pass —
    defense in depth against direct ``TenantAuthContext``
    construction or future parser bugs.
  - Normal owner / member / viewer keys with a real scope
    pass the appropriate checks end-to-end through a tiny
    FastAPI app.

Helper-level only: no production endpoint is wired to
``require_role`` yet. The follow-up slice (when we choose to
build) does the route wiring.

These tests are RED: ``role_allows`` and ``require_role`` do
not exist yet.
"""

from __future__ import annotations

import json

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.api.config as api_config

# Imports that fail until the green slice lands.
from src.api.auth import require_role  # noqa: E402
from src.api.tenant_scope import (  # noqa: E402
    TenantAuthContext,
    role_allows,
)


# --------------------------------------------------------------------- #
# Fixtures                                                              #
# --------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _make_app() -> FastAPI:
    """Throwaway app with one endpoint per role-gate variant.
    Each endpoint echoes the auth context so we can confirm
    the dep returns it untouched on success."""
    app = FastAPI()

    @app.get("/viewer-or-above")
    async def viewer_or_above(
        auth: TenantAuthContext = Depends(require_role("viewer")),
    ):
        return {"role": auth.role, "scope": auth.scope_id}

    @app.get("/member-or-above")
    async def member_or_above(
        auth: TenantAuthContext = Depends(require_role("member")),
    ):
        return {"role": auth.role, "scope": auth.scope_id}

    @app.get("/owner-only")
    async def owner_only(
        auth: TenantAuthContext = Depends(require_role("owner")),
    ):
        return {"role": auth.role, "scope": auth.scope_id}

    @app.get("/operator-only")
    async def operator_only(
        auth: TenantAuthContext = Depends(require_role("operator")),
    ):
        return {"role": auth.role, "scope": auth.scope_id}

    @app.get("/owner-or-operator")
    async def owner_or_operator(
        auth: TenantAuthContext = Depends(
            require_role("owner", "operator")
        ),
    ):
        return {"role": auth.role, "scope": auth.scope_id}

    return app


def _client(monkeypatch) -> TestClient:
    """One TestClient pre-loaded with one key per role.

    All four content keys land on scope='alice'; the operator
    key lands on the locked '*' scope (parser-enforced)."""
    monkeypatch.setenv(
        "BMAM_API_KEY_SCOPES",
        json.dumps({
            "vk": {"scope": "alice", "role": "viewer"},
            "mk": {"scope": "alice", "role": "member"},
            "ok": {"scope": "alice", "role": "owner"},
            "op": {"scope": "*",     "role": "operator"},
        }),
    )
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None
    return TestClient(_make_app())


def _hit(client: TestClient, path: str, key: str) -> int:
    return client.get(path, headers={"X-API-Key": key}).status_code


# --------------------------------------------------------------------- #
# 1. role_allows pure hierarchy                                         #
# --------------------------------------------------------------------- #

class TestRoleAllowsContentHierarchy:
    """viewer ⊂ member ⊂ owner. Each higher role subsumes
    everything below it on the content axis."""

    @pytest.mark.parametrize("required,actual,expected", [
        # viewer required — admits all three content roles
        ("viewer", "viewer", True),
        ("viewer", "member", True),
        ("viewer", "owner",  True),
        # member required — admits member + owner only
        ("member", "viewer", False),
        ("member", "member", True),
        ("member", "owner",  True),
        # owner required — owner only
        ("owner", "viewer",  False),
        ("owner", "member",  False),
        ("owner", "owner",   True),
    ])
    def test_content_role_subsumption(
        self, required, actual, expected,
    ):
        assert role_allows(required, actual) is expected


class TestRoleAllowsOperatorOrthogonal:
    """operator is NOT above owner. operator only satisfies
    operator. Content roles never satisfy operator."""

    @pytest.mark.parametrize("required", [
        "viewer", "member", "owner",
    ])
    def test_operator_actual_does_not_satisfy_content(
        self, required,
    ):
        # Operator caller hitting a content endpoint: ALWAYS
        # rejected. The operator role is orthogonal — system
        # axis, not content axis.
        assert role_allows(required, "operator") is False

    @pytest.mark.parametrize("actual", [
        "viewer", "member", "owner",
    ])
    def test_content_actual_does_not_satisfy_operator(
        self, actual,
    ):
        # Content caller hitting an operator endpoint: 403.
        # Owner is NOT a superset of operator.
        assert role_allows("operator", actual) is False

    def test_operator_satisfies_operator(self):
        assert role_allows("operator", "operator") is True


class TestRoleAllowsDefensive:
    """Unknown / malformed roles defensively return False."""

    @pytest.mark.parametrize("required,actual", [
        ("admin",  "owner"),     # unknown required
        ("owner",  "admin"),     # unknown actual
        ("",       ""),          # empty
        ("VIEWER", "viewer"),    # case-sensitive — uppercase fails
        ("viewer", "Viewer"),    # case-sensitive — uppercase actual fails
    ])
    def test_unknown_or_miscased_returns_false(
        self, required, actual,
    ):
        assert role_allows(required, actual) is False


# --------------------------------------------------------------------- #
# 2. require_role end-to-end via FastAPI app                            #
# --------------------------------------------------------------------- #

class TestRequireRoleViewer:
    """``require_role('viewer')`` admits viewer + member + owner;
    denies operator (orthogonal axis)."""

    def test_viewer_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/viewer-or-above", "vk") == 200

    def test_member_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/viewer-or-above", "mk") == 200

    def test_owner_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/viewer-or-above", "ok") == 200

    def test_operator_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/viewer-or-above", "op") == 403


class TestRequireRoleMember:
    def test_viewer_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/member-or-above", "vk") == 403

    def test_member_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/member-or-above", "mk") == 200

    def test_owner_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/member-or-above", "ok") == 200

    def test_operator_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/member-or-above", "op") == 403


class TestRequireRoleOwner:
    def test_viewer_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-only", "vk") == 403

    def test_member_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-only", "mk") == 403

    def test_owner_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-only", "ok") == 200

    def test_operator_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-only", "op") == 403


class TestRequireRoleOperator:
    """Operator-only endpoints are open to operator and to
    nobody else. Owner does NOT satisfy operator."""

    def test_viewer_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/operator-only", "vk") == 403

    def test_member_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/operator-only", "mk") == 403

    def test_owner_denied(self, monkeypatch):
        # Locked: owner is not a superset of operator.
        c = _client(monkeypatch)
        assert _hit(c, "/operator-only", "ok") == 403

    def test_operator_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/operator-only", "op") == 200


class TestRequireRoleOwnerOrOperator:
    """Endpoints declaring both axes — e.g. productization,
    system stats, future backup endpoint."""

    def test_viewer_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-or-operator", "vk") == 403

    def test_member_denied(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-or-operator", "mk") == 403

    def test_owner_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-or-operator", "ok") == 200

    def test_operator_passes(self, monkeypatch):
        c = _client(monkeypatch)
        assert _hit(c, "/owner-or-operator", "op") == 200


# --------------------------------------------------------------------- #
# 3. Fail-closed scope="*" guard (defense in depth)                     #
# --------------------------------------------------------------------- #

class TestFailClosedStarScopeGuard:
    """The parser rejects scope='*' for non-operator roles; this
    test class proves require_role ALSO rejects that combination
    if it ever bypasses the parser (direct context construction,
    test fixtures, future code paths). The dep is the second
    line of defense.

    These tests call the dep directly with a hand-built
    ``TenantAuthContext`` since the parser path won't produce
    the bogus combinations.
    """

    async def test_viewer_with_star_scope_rejected(self):
        dep = require_role("viewer")
        bogus = TenantAuthContext(
            api_key="k", scope_id="*", role="viewer",
        )
        with pytest.raises(HTTPException) as exc:
            await dep(auth=bogus)
        assert exc.value.status_code == 403

    async def test_owner_with_star_scope_rejected(self):
        dep = require_role("owner")
        bogus = TenantAuthContext(
            api_key="k", scope_id="*", role="owner",
        )
        with pytest.raises(HTTPException) as exc:
            await dep(auth=bogus)
        assert exc.value.status_code == 403

    async def test_owner_or_operator_endpoint_blocks_owner_with_star(
        self,
    ):
        # Even an endpoint that allows operator must reject a
        # non-operator caller carrying scope='*'. The role gate
        # passes (owner is allowed) but the scope guard fires.
        dep = require_role("owner", "operator")
        bogus = TenantAuthContext(
            api_key="k", scope_id="*", role="owner",
        )
        with pytest.raises(HTTPException) as exc:
            await dep(auth=bogus)
        assert exc.value.status_code == 403

    async def test_operator_with_star_scope_passes_operator_only(
        self,
    ):
        # The single legal combination of scope='*' + dep success.
        dep = require_role("operator")
        ctx = TenantAuthContext(
            api_key="op", scope_id="*", role="operator",
        )
        result = await dep(auth=ctx)
        assert result is ctx

    async def test_operator_with_real_scope_rejected_on_content(
        self,
    ):
        # Bizarre combination (operator role with a real scope
        # — parser rejects this) hitting a content endpoint:
        # the role check fires first (operator doesn't satisfy
        # owner), 403.
        dep = require_role("owner")
        bogus = TenantAuthContext(
            api_key="k", scope_id="alice", role="operator",
        )
        with pytest.raises(HTTPException) as exc:
            await dep(auth=bogus)
        assert exc.value.status_code == 403


# --------------------------------------------------------------------- #
# 4. Auth context passes through unchanged on success                   #
# --------------------------------------------------------------------- #

class TestAuthContextPassthrough:
    """The dep must return the auth context object so endpoints
    can read scope_id / role / api_key downstream."""

    def test_owner_response_carries_role_and_real_scope(
        self, monkeypatch,
    ):
        c = _client(monkeypatch)
        r = c.get("/owner-only", headers={"X-API-Key": "ok"})
        assert r.status_code == 200
        assert r.json() == {"role": "owner", "scope": "alice"}

    def test_operator_response_carries_star_scope(
        self, monkeypatch,
    ):
        c = _client(monkeypatch)
        r = c.get("/operator-only", headers={"X-API-Key": "op"})
        assert r.status_code == 200
        assert r.json() == {"role": "operator", "scope": "*"}


# --------------------------------------------------------------------- #
# 5. Factory misuse                                                     #
# --------------------------------------------------------------------- #

class TestFactoryMisuse:
    """``require_role()`` with no allowed roles is a programmer
    error — fail at factory time, not at first request."""

    def test_no_allowed_roles_raises(self):
        with pytest.raises((TypeError, ValueError)):
            require_role()
