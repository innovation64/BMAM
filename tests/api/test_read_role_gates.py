"""Role gates on read routes — second route-wiring slice.

Locks the contract from auth-permissions-design §9 for all
content-read endpoints:

  Endpoints:
    GET  /v1/memories/         (legacy DB list)
    GET  /v1/memories/events   (event-backed list)
    GET  /v1/memories/{id}     (single legacy fetch)
    POST /v1/memories/search/  (DB-backed search)

  Allowed roles: viewer / member / owner.
  Denied:        operator (privacy boundary; operator never
                           reads scope content).
  Unauth:        401 (existing contract preserved).

These tests are RED until each read route swaps its existing
``Depends(verify_api_key)`` for
``Depends(require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER))``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app
from src.api.dependencies import set_adapter


# --------------------------------------------------------------------- #
# Fixtures + helpers                                                    #
# --------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _seed_one_ingest_event(scope_root: Path) -> None:
    """One INGEST event so the events endpoint returns a row
    (not just an empty page) for the allowed-role tests."""
    p = scope_root / "events" / "events.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    ev = {
        "event_id": "alice-evt-1",
        "schema_version": 1,
        "scope": "alice",
        "ts": time.time() - 60,
        "type": "INGEST",
        "source": "test_seed",
        "idempotency_key": "idem-alice-1",
        "metadata": {"provenance_tier": 1},
        "content": {
            "text": "User: hi alice\nAssistant: hello",
            "metadata": {
                "importance": 0.5,
                "timestamp": "2026-05-08T08:00:00Z",
                "type": "conversation",
            },
            "legacy_result": {"stored": True},
        },
    }
    with p.open("w", encoding="utf-8") as f:
        f.write(json.dumps(ev, sort_keys=True) + "\n")


def _setup(monkeypatch, tmp_path: Path) -> TestClient:
    """Four keys (viewer/member/owner/operator) all on
    scope=alice (operator on '*'). Stub adapter so the
    legacy list/get/search endpoints reach a real handler.
    Events.jsonl seeded so the events endpoint returns one
    row instead of the empty default."""
    data_root = tmp_path / "data"
    alice_root = data_root / "alice"
    alice_root.mkdir(parents=True)
    _seed_one_ingest_event(alice_root)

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

    # Stub adapter — minimum-viable responses that satisfy each
    # response_model so the role-gate logic is what's measured,
    # not the data shape.
    stub = MagicMock()
    stub.get_all = AsyncMock(return_value={
        "memories": [],
        "total": 0,
        "page": 1,
        "page_size": 50,
    })
    stub.get = AsyncMock(return_value={
        "id": "abc",
        "content": "stubbed",
        "memory_type": "episodic",
        "importance": 0.5,
        "brain_region": "hippocampus",
        "consolidation_level": 0,
        "access_frequency": 0,
        "timestamp": None,
        "emotion_tags": [],
        "context_tags": [],
        "metadata": {},
    })
    stub.search = AsyncMock(return_value={
        "results": [],
        "total": 0,
        "query": "test",
        "retrieval_mode": "semantic",
    })
    set_adapter(stub)

    return TestClient(app)


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. GET /v1/memories/  — legacy DB list                                #
# --------------------------------------------------------------------- #

class TestListMemoriesRoleGates:
    def test_viewer_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/", headers=_hdr("vk")).status_code == 200

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/", headers=_hdr("mk")).status_code == 200

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/", headers=_hdr("ok")).status_code == 200

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/", headers=_hdr("op")).status_code == 403

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/").status_code == 401


# --------------------------------------------------------------------- #
# 2. GET /v1/memories/events  — event-backed list                       #
# --------------------------------------------------------------------- #

class TestListEventMemoriesRoleGates:
    def test_viewer_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/memories/events", headers=_hdr("vk"))
        assert r.status_code == 200
        # Sanity: viewer sees alice's seeded event (tenant scope honored).
        assert r.json()["total"] == 1

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/events", headers=_hdr("mk"),
        ).status_code == 200

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/events", headers=_hdr("ok"),
        ).status_code == 200

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/events", headers=_hdr("op"),
        ).status_code == 403

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/events").status_code == 401


# --------------------------------------------------------------------- #
# 3. GET /v1/memories/{id}  — single legacy fetch                       #
# --------------------------------------------------------------------- #

class TestGetMemoryRoleGates:
    def test_viewer_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/abc", headers=_hdr("vk"),
        ).status_code == 200

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/abc", headers=_hdr("mk"),
        ).status_code == 200

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/abc", headers=_hdr("ok"),
        ).status_code == 200

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/memories/abc", headers=_hdr("op"),
        ).status_code == 403

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/memories/abc").status_code == 401


# --------------------------------------------------------------------- #
# 4. POST /v1/memories/search/  — DB-backed search                      #
# --------------------------------------------------------------------- #

class TestSearchMemoriesRoleGates:
    BODY = {"query": "anything", "limit": 5}

    def test_viewer_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json=self.BODY, headers=_hdr("vk"),
        )
        assert r.status_code == 200, r.text

    def test_member_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json=self.BODY, headers=_hdr("mk"),
        )
        assert r.status_code == 200

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json=self.BODY, headers=_hdr("ok"),
        )
        assert r.status_code == 200

    def test_operator_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json=self.BODY, headers=_hdr("op"),
        )
        assert r.status_code == 403

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.post(
            "/v1/memories/search/", json=self.BODY,
        ).status_code == 401
