"""Role gates on /v1/brain/* — security pass §5.

Locks the three role tiers across the brain surface:

  Content read (viewer / member / owner; operator denied):
    POST /v1/brain/retrieve/
    GET  /v1/brain/preferences/

  Content write (member / owner; viewer + operator denied):
    POST /v1/brain/process/
    POST /v1/brain/consolidate/
    POST /v1/brain/forget/
    POST /v1/brain/feedback/
    POST /v1/brain/chat/stream

  Deployment metadata (owner + operator; viewer + member denied):
    GET  /v1/brain/health/components

These tests are RED until each route swaps its existing
``Depends(verify_api_key)`` (router-level only, no role check)
for the appropriate ``require_role(...)`` parameter dep.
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
    """Four-role keys + stub adapter whose every brain method
    returns something benign. Tests measure role-gate status
    codes, not adapter behavior."""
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
    # Async adapter methods — return success-shaped dicts so the
    # response_model on the route doesn't 500 the success path
    # (when it matters; for denied tests the role gate fires
    # first regardless).
    stub.brain_retrieve = AsyncMock(return_value={
        "memories": [], "agents_involved": [], "total": 0,
        "retrieval_time_ms": 0.0,
        # BrainRetrieveResponse also requires path_type /
        # iterations / confidence — add zero-shaped values so
        # the FastAPI response_model validator doesn't 500
        # the allowed-role tests before our gate check.
        "path_type": "fast",
        "iterations": 0,
        "confidence": 0.0,
    })
    stub.process_input = AsyncMock(return_value={
        "response": "ok", "agents_involved": [],
        "memories_retrieved": [], "memory_stored": False,
        "processing_time": 0.01,
    })
    stub.consolidate = AsyncMock(return_value={
        "consolidated_count": 0,
    })
    stub.forget = AsyncMock(return_value={"forgotten_count": 0})
    stub.apply_feedback = AsyncMock(return_value={
        "feedback_applied": True,
        "routing_weights_updated": False,
    })
    stub.get_preferences = AsyncMock(return_value={
        "preferences": [], "total": 0,
    })
    # /health/components reaches adapter.coordinator.get_component_health().
    # MagicMock chains return MagicMock by default; we override
    # the leaf to return a JSON-serialisable dict.
    stub.coordinator.get_component_health = MagicMock(
        return_value={"components": [], "healthy_count": 0}
    )
    set_adapter(stub)

    return TestClient(app)


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# Tier 1: content read — viewer / member / owner allowed                #
# --------------------------------------------------------------------- #

class TestBrainContentReadGates:
    """Endpoints that read content. Viewer is the lowest tier
    admitted; operator is denied because operators never see
    scope content."""

    READ_ENDPOINTS = [
        ("POST", "/v1/brain/retrieve/",
         {"query": "anything", "limit": 5}),
        ("GET",  "/v1/brain/preferences/?query=any", None),
    ]

    @pytest.mark.parametrize("method,url,body", READ_ENDPOINTS)
    def test_viewer_allowed(
        self, monkeypatch, tmp_path, method, url, body,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.request(method, url, json=body, headers=_hdr("vk"))
        assert r.status_code != 403, f"{method} {url}: {r.text}"

    @pytest.mark.parametrize("method,url,body", READ_ENDPOINTS)
    def test_member_allowed(
        self, monkeypatch, tmp_path, method, url, body,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.request(method, url, json=body, headers=_hdr("mk"))
        assert r.status_code != 403, f"{method} {url}: {r.text}"

    @pytest.mark.parametrize("method,url,body", READ_ENDPOINTS)
    def test_owner_allowed(
        self, monkeypatch, tmp_path, method, url, body,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.request(method, url, json=body, headers=_hdr("ok"))
        assert r.status_code != 403, f"{method} {url}: {r.text}"

    @pytest.mark.parametrize("method,url,body", READ_ENDPOINTS)
    def test_operator_denied(
        self, monkeypatch, tmp_path, method, url, body,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.request(method, url, json=body, headers=_hdr("op"))
        assert r.status_code == 403, f"{method} {url}: {r.text}"

    @pytest.mark.parametrize("method,url,body", READ_ENDPOINTS)
    def test_unauth_denied(
        self, monkeypatch, tmp_path, method, url, body,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.request(method, url, json=body)
        assert r.status_code == 401, f"{method} {url}: {r.text}"


# --------------------------------------------------------------------- #
# Tier 2: content write — member / owner; viewer + operator denied      #
# --------------------------------------------------------------------- #

class TestBrainContentWriteGates:
    """Routes that write or trigger writes. Viewer is read-only;
    operator never touches scope content via API."""

    WRITE_ENDPOINTS = [
        ("/v1/brain/process/",
         {"input": "hi", "user_id": "ignored"}),
        ("/v1/brain/consolidate/", {}),
        ("/v1/brain/forget/",      {}),
        ("/v1/brain/feedback/",
         {"query": "q", "feedback_type": "positive"}),
        ("/v1/brain/chat/stream",
         {"input": "hi", "user_id": "ignored"}),
    ]

    @pytest.mark.parametrize("url,body", WRITE_ENDPOINTS)
    def test_viewer_denied(self, monkeypatch, tmp_path, url, body):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(url, json=body, headers=_hdr("vk"))
        assert r.status_code == 403, f"{url}: {r.text}"

    @pytest.mark.parametrize("url,body", WRITE_ENDPOINTS)
    def test_member_allowed(self, monkeypatch, tmp_path, url, body):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(url, json=body, headers=_hdr("mk"))
        assert r.status_code != 403, f"{url}: {r.text}"

    @pytest.mark.parametrize("url,body", WRITE_ENDPOINTS)
    def test_owner_allowed(self, monkeypatch, tmp_path, url, body):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(url, json=body, headers=_hdr("ok"))
        assert r.status_code != 403, f"{url}: {r.text}"

    @pytest.mark.parametrize("url,body", WRITE_ENDPOINTS)
    def test_operator_denied(self, monkeypatch, tmp_path, url, body):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(url, json=body, headers=_hdr("op"))
        assert r.status_code == 403, f"{url}: {r.text}"

    @pytest.mark.parametrize("url,body", WRITE_ENDPOINTS)
    def test_unauth_denied(self, monkeypatch, tmp_path, url, body):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(url, json=body)
        assert r.status_code == 401, f"{url}: {r.text}"


# --------------------------------------------------------------------- #
# Tier 3: deployment metadata — owner + operator; others denied         #
# --------------------------------------------------------------------- #

class TestBrainSystemHealthGate:
    """/v1/brain/health/components reports per-component
    coordinator health. Not user content — same tier as
    /v1/system/health (owner + operator)."""

    URL = "/v1/brain/health/components"

    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(self.URL, headers=_hdr("vk")).status_code == 403

    def test_member_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(self.URL, headers=_hdr("mk")).status_code == 403

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get(self.URL, headers=_hdr("ok"))
        assert r.status_code != 403, r.text

    def test_operator_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get(self.URL, headers=_hdr("op"))
        assert r.status_code != 403, r.text

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(self.URL).status_code == 401
