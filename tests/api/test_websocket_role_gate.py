"""Role gate on /ws — security pass §5.

WebSocket carries chat content. Per the design:

  - member / owner allowed (writes content into the brain
    pipeline, same as POST /v1/brain/process/)
  - viewer denied (read-only role; chat is a write)
  - operator denied (privacy boundary — operator never
    handles scope content)
  - unauth denied

The current endpoint at ``src/api/routes/websocket.py`` calls
``authenticate_api_key_value`` inline but does NO role check;
any auth'd role can connect today. That's the gap this slice
closes.

Tests use Starlette's TestClient.websocket_connect; on close
before accept the client side surfaces a WebSocketDisconnect
with the server's close code (1008 for policy / auth).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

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
    """Four-role keys; no adapter stub needed for the
    role-gate tests because the gate fires before any
    coordinator code is reached."""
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
    # The websocket handler resolves the adapter immediately
    # after authentication (BEFORE the role check fires in
    # the current code path is being changed). A stub keeps
    # the allowed-role tests from crashing on RuntimeError
    # so we can observe the post-accept "connected" greeting.
    set_adapter(MagicMock())
    return TestClient(create_app())


def _ws_url(key: str | None) -> tuple[str, dict]:
    """Build the path + headers. The endpoint accepts key via
    header (preferred) or ``?api_key=…`` query for browser
    cases — we test the header form."""
    if key is None:
        return "/ws", {}
    return "/ws", {"X-API-Key": key}


# --------------------------------------------------------------------- #
# Denied roles — viewer, operator, unauth                               #
# --------------------------------------------------------------------- #

class TestWebSocketDeniedRoles:
    """Each denied role should be refused at handshake time
    with close code 1008 (Policy Violation). The TestClient
    surfaces this as a WebSocketDisconnect."""

    def test_viewer_refused(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        url, hdr = _ws_url("vk")
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect(url, headers=hdr):
                pass
        assert exc.value.code == 1008

    def test_operator_refused(self, monkeypatch, tmp_path):
        # Operator carries chat content if allowed → privacy
        # boundary breach. Refuse at handshake.
        c = _setup(monkeypatch, tmp_path)
        url, hdr = _ws_url("op")
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect(url, headers=hdr):
                pass
        assert exc.value.code == 1008

    def test_unauth_refused(self, monkeypatch, tmp_path):
        # No key at all — already-existing behaviour, locked
        # in case the gate refactor changes how unauth maps.
        c = _setup(monkeypatch, tmp_path)
        url, _ = _ws_url(None)
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect(url):
                pass
        assert exc.value.code == 1008

    def test_unknown_key_refused(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        url, hdr = _ws_url("not-a-real-key")
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect(url, headers=hdr):
                pass
        assert exc.value.code == 1008


# --------------------------------------------------------------------- #
# Allowed roles — member, owner                                         #
# --------------------------------------------------------------------- #

class TestWebSocketAllowedRoles:
    """Member and owner should reach ``ws.accept()`` and the
    initial ``"type": "connected"`` greeting."""

    def test_member_accepted(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        url, hdr = _ws_url("mk")
        with c.websocket_connect(url, headers=hdr) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "connected"

    def test_owner_accepted(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        url, hdr = _ws_url("ok")
        with c.websocket_connect(url, headers=hdr) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "connected"
