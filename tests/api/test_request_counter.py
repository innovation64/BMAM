"""HTTP request + error counters — closes the
``"not_instrumented"`` honest-gap on /v1/system/ops-status.

Locks two module-level counters incremented by an ASGI
middleware:

  metrics.request_count  — total HTTP requests handled
  metrics.error_count    — requests whose response status was
                           in [400, 600)

Counters reset on process restart (in-memory only, same as
the uptime tracker). WebSocket scope is ignored. The counter
runs as the innermost HTTP middleware so it sees only
requests that pass CORS + body-size; preflights and 413s
are NOT counted (they're CORS / middleware noise, not user
traffic).

These tests are RED until ``src.api.metrics`` and the
RequestCounterMiddleware exist.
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

# RED imports — fail until the module + middleware land.
from src.api.metrics import (  # noqa: E402
    error_count,
    request_count,
    reset_metrics,
)


@pytest.fixture(autouse=True)
def _reset_state():
    api_config._settings = None
    reset_metrics()
    try:
        yield
    finally:
        api_config._settings = None
        reset_metrics()


def _client(monkeypatch, tmp_path: Path) -> TestClient:
    data_root = tmp_path / "data"
    (data_root / "alice").mkdir(parents=True)
    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "ok": {"scope": "alice", "role": "owner"},
    }))
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()
    set_adapter(MagicMock())
    return TestClient(app)


def _hdr(key: str | None = "ok") -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. Counters start at zero, increment on each request                  #
# --------------------------------------------------------------------- #

class TestRequestCounterIncrement:
    def test_zero_at_startup(self, monkeypatch, tmp_path):
        _client(monkeypatch, tmp_path)
        assert request_count() == 0
        assert error_count() == 0

    def test_single_200_increments_request_only(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        r = c.get("/healthz")
        assert r.status_code == 200
        assert request_count() == 1
        assert error_count() == 0

    def test_multiple_requests_count_up(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        for _ in range(5):
            c.get("/healthz")
        assert request_count() == 5
        assert error_count() == 0


# --------------------------------------------------------------------- #
# 2. Error responses bump error_count too                               #
# --------------------------------------------------------------------- #

class TestErrorCounter:
    def test_401_counts_as_request_and_error(
        self, monkeypatch, tmp_path,
    ):
        # Unauth on an auth-protected route → 401.
        c = _client(monkeypatch, tmp_path)
        r = c.get("/v1/system/whoami")  # no key
        assert r.status_code == 401
        assert request_count() == 1
        assert error_count() == 1

    def test_404_unknown_path_counts_as_error(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        r = c.get("/v1/no-such-route")
        assert r.status_code == 404
        assert request_count() == 1
        assert error_count() == 1

    def test_mixed_success_and_error(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        # 3 successes
        for _ in range(3):
            c.get("/healthz")
        # 2 errors (401)
        c.get("/v1/system/whoami")
        c.get("/v1/system/whoami")
        assert request_count() == 5
        assert error_count() == 2


# --------------------------------------------------------------------- #
# 3. WebSocket scope is ignored                                         #
# --------------------------------------------------------------------- #

class TestWebSocketNotCounted:
    def test_websocket_handshake_does_not_count_as_http_request(
        self, monkeypatch, tmp_path,
    ):
        # Even an immediate close on the ws handshake is a
        # WebSocket scope, not HTTP — counter must ignore it.
        c = _client(monkeypatch, tmp_path)
        try:
            with c.websocket_connect("/ws"):
                pass
        except Exception:
            pass  # likely closes with 1008 (no role); fine
        assert request_count() == 0
        assert error_count() == 0


# --------------------------------------------------------------------- #
# 4. ops-status surfaces real integers + error_rate                     #
# --------------------------------------------------------------------- #

class TestOpsStatusSurfacesCounts:
    def test_ops_status_returns_integers_not_strings(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        # Drive some traffic first so the counts aren't trivially zero.
        for _ in range(3):
            c.get("/healthz")
        c.get("/v1/system/whoami")  # 401
        # Now hit ops-status (also adds 1 to request_count).
        r = c.get("/v1/system/ops-status", headers=_hdr("ok"))
        assert r.status_code == 200
        body = r.json()
        # request_count flipped from "not_instrumented" to int.
        assert isinstance(body["request_count"], int)
        assert body["request_count"] >= 4
        # error_count likewise.
        assert isinstance(body["error_count"], int)
        assert body["error_count"] >= 1
        # New derived field: error_rate (float, 0..1).
        assert isinstance(body["error_rate"], float)
        assert 0.0 <= body["error_rate"] <= 1.0
        # openai.spend_usd flipped to a real number via the
        # cost-instrumentation slice
        # (src/services/openai_cost.py). 0.0 on a fresh
        # process is honest, not a gap signal.
        spend = body["openai"]["spend_usd"]
        assert isinstance(spend, (int, float))
        assert not isinstance(spend, bool)
        assert spend >= 0.0

    def test_error_rate_zero_when_no_errors_yet(
        self, monkeypatch, tmp_path,
    ):
        c = _client(monkeypatch, tmp_path)
        # Drive successes only.
        for _ in range(5):
            c.get("/healthz")
        r = c.get("/v1/system/ops-status", headers=_hdr("ok"))
        body = r.json()
        assert body["error_count"] == 0
        assert body["error_rate"] == 0.0
