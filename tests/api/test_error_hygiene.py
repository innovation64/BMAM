"""Error response hygiene — security pass §2 + §6.

Locks the rule that internal exception detail (filesystem
paths, third-party stack text, environment hints) MUST NOT
leak to clients via 500 responses.

Today's pattern across brain.py / search.py / system.py is
``raise HTTPException(status_code=500, detail=str(exc))``.
If a downstream lib raises ``FileNotFoundError(/data/alice/…)``
or `RuntimeError("sk-... not valid")`, that string ends up
in the response body. The fix is a single ``raise_internal``
helper that returns a generic detail and logs the full
exception server-side.

Tests force a 500 from each high-risk route by making the
stub adapter raise an exception carrying a recognizable
sentinel string; the assertion checks that the sentinel is
**not** in the response body. The sentinel includes both an
internal-path shape and a "secret"-looking shape so any
future regression that echoes secrets is also caught.

These tests are RED until ``src.api.errors.raise_internal``
exists and replaces the ``detail=str(exc)`` cluster.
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

# RED import — fails until the helper exists.
from src.api.errors import raise_internal  # noqa: F401, E402


# A sentinel that combines a filesystem path AND a
# secret-looking suffix. Any leak shape will include either.
_SENTINEL_PATH   = "/data/alice/memory/brain_memory.db"
_SENTINEL_SECRET = "sk-DO-NOT-LEAK-xyz"
_SENTINEL_FULL   = f"FileNotFoundError({_SENTINEL_PATH!r}) {_SENTINEL_SECRET}"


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
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
    }))
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()

    # Every adapter method raises an exception that contains
    # the sentinel. The HTTP response must NOT echo it.
    stub = MagicMock()
    stub.brain_retrieve   = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.process_input    = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.consolidate      = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.forget           = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.apply_feedback   = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.get_preferences  = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.search           = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    stub.stats            = AsyncMock(side_effect=RuntimeError(_SENTINEL_FULL))
    # health() is sync per the route signature.
    stub.health           = MagicMock(side_effect=RuntimeError(_SENTINEL_FULL))
    set_adapter(stub)
    return TestClient(app)


def _hdr(key: str) -> dict:
    return {"X-API-Key": key}


def _assert_generic_500(r) -> None:
    """Locked v1 contract for internal-error responses."""
    assert r.status_code == 500, r.text
    body = r.text
    assert _SENTINEL_PATH not in body, (
        f"path leak: {_SENTINEL_PATH!r} appeared in body"
    )
    assert _SENTINEL_SECRET not in body, (
        f"secret leak: {_SENTINEL_SECRET!r} appeared in body"
    )
    assert "RuntimeError" not in body, (
        "exception class name leaked into body"
    )
    # The locked generic detail string.
    parsed = r.json()
    assert parsed.get("detail") == "internal error", parsed


# --------------------------------------------------------------------- #
# 1. brain.py — six raise sites                                         #
# --------------------------------------------------------------------- #

class TestBrainErrorHygiene:
    def test_brain_retrieve_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/retrieve/",
            json={"query": "anything", "k": 5},
            headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_process_input_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/process/",
            json={"input": "hi", "user_id": "ignored"},
            headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_consolidate_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/consolidate/", json={}, headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_forget_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/forget/", json={}, headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_feedback_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/feedback/",
            json={"query_type": "factual", "reward_signal": 1.0},
            headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_get_preferences_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get(
            "/v1/brain/preferences/?query=anything",
            headers=_hdr("ok"),
        )
        _assert_generic_500(r)


# --------------------------------------------------------------------- #
# 2. search.py + system.py                                              #
# --------------------------------------------------------------------- #

class TestSearchAndSystemErrorHygiene:
    def test_search_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json={"query": "anything", "limit": 5},
            headers=_hdr("ok"),
        )
        _assert_generic_500(r)

    def test_system_health_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/health", headers=_hdr("ok"))
        _assert_generic_500(r)

    def test_system_stats_500_generic(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get("/v1/system/stats", headers=_hdr("ok"))
        _assert_generic_500(r)


# --------------------------------------------------------------------- #
# 3. memories.py hard-delete — 404 path leak                            #
# --------------------------------------------------------------------- #

class TestHardDeletePathLeak:
    """The hard-delete handler returned a 404 detail that
    interpolated ``scope_root`` (the resolved data-root path).
    Owner-only endpoint so the blast radius is limited, but
    not zero — owner-level info isn't a license to leak the
    server's data-root layout."""

    def test_hard_delete_scope_dir_missing_no_path_leak(
        self, monkeypatch, tmp_path,
    ):
        # Point data_root at a tmp dir that has NO scope dir
        # for "alice" (we delete it before the request). The
        # handler should 404 without echoing the resolved path.
        data_root = tmp_path / "data"
        data_root.mkdir(parents=True)
        # No data_root/alice/ — triggers the 404 branch.
        monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "ok": {"scope": "alice", "role": "owner"},
        }))
        monkeypatch.setenv("BMAM_ENABLE_HARD_DELETE_API", "1")
        monkeypatch.delenv("BMAM_API_KEY", raising=False)
        api_config._settings = None

        app = create_app()
        # Real adapter not needed for this path — hard-delete
        # branch reads scope dir directly.
        set_adapter(MagicMock())
        c = TestClient(app)
        r = c.delete(
            "/v1/memories/mem_x?hard=true&reason=test",
            headers=_hdr("ok"),
        )
        assert r.status_code == 404, r.text
        # The resolved tmp_path string MUST NOT appear in the
        # body. We use the tmp_path prefix as the leak shape.
        assert str(tmp_path) not in r.text, (
            f"data-root path leaked: {tmp_path}"
        )
