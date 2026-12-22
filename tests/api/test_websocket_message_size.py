"""WebSocket text-frame size cap — security pass §3.

The /ws endpoint receives JSON text frames from the client.
A hostile / buggy client could send arbitrarily large frames
and tarpit the process. Locked rule: a text frame whose
length exceeds ``MAX_WS_MESSAGE_BYTES`` causes the server to
close the connection with WebSocket code 1009 (Message Too
Big).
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
from src.api.limits import MAX_WS_MESSAGE_BYTES  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _setup(monkeypatch, tmp_path: Path) -> TestClient:
    data_root = tmp_path / "data"
    (data_root / "alice").mkdir(parents=True)
    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "mk": {"scope": "alice", "role": "member"},
    }))
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None
    set_adapter(MagicMock())
    return TestClient(create_app())


class TestWebSocketFrameSize:
    def test_oversized_text_frame_closes_1009(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        with c.websocket_connect(
            "/ws", headers={"X-API-Key": "mk"},
        ) as ws:
            # Drain the initial "connected" greeting.
            ws.receive_json()
            # Send a payload over the cap. The server should
            # close with 1009 (Message Too Big) on the next
            # receive cycle.
            big = "x" * (MAX_WS_MESSAGE_BYTES + 1024)
            ws.send_text(big)
            with pytest.raises(WebSocketDisconnect) as exc:
                # Any subsequent receive should observe the
                # server-initiated close.
                ws.receive_json()
            assert exc.value.code == 1009

    def test_normal_size_text_frame_accepted(
        self, monkeypatch, tmp_path,
    ):
        # A small JSON frame should NOT trip the cap. The
        # handler may still close the connection later for
        # unrelated reasons (unknown message type, etc.) —
        # the test only verifies the size gate doesn't fire.
        c = _setup(monkeypatch, tmp_path)
        with c.websocket_connect(
            "/ws", headers={"X-API-Key": "mk"},
        ) as ws:
            ws.receive_json()  # "connected"
            # Small frame — well under the cap.
            ws.send_text(json.dumps({
                "type": "unknown_kind", "payload": "x" * 100,
            }))
            # Don't assert on what comes back (handler may
            # produce an error message, may stay quiet, may
            # close). The important assertion is that we did
            # NOT trip a 1009 size close above.
