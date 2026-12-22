"""Body size limits — security pass §3 (the closed-beta blocker).

Locks two layers of bounding:

  1. Global HTTP body cap via an ASGI middleware that inspects
     Content-Length BEFORE the handler runs. Overshoot → 413.
  2. Per-field max_length on the high-risk request models so
     a payload that fits the global cap but contains a 100K
     user-text field returns 422 (Pydantic validation, not a
     500 from a downstream lib choking).

Tests cover the user-listed matrix:

  - oversized raw HTTP body → 413 before handler
  - oversized memory content → 422
  - oversized brain input → 422
  - oversized search query → 422
  - oversized websocket text frame → close 1009 (separate
    test file at test_websocket_message_size)
  - normal requests still pass

WebSocket message-size enforcement is verified in
test_websocket_message_size.py to keep this file focused
on HTTP.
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


# Locked import targets — these are what the impl slice adds.
# Imported here so the test fails red until the module exists.
from src.api.limits import (  # noqa: E402
    MAX_QUERY_FIELD,
    MAX_TEXT_FIELD,
)


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _setup(
    monkeypatch,
    tmp_path: Path,
    *,
    max_request_bytes: int | None = None,
) -> TestClient:
    """Build an app + client with owner+member keys configured
    so we can hit write routes (POST /v1/memories/,
    /v1/brain/process/). Optionally override the global body
    cap via env for the 413 test."""
    data_root = tmp_path / "data"
    (data_root / "alice").mkdir(parents=True)
    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "ok": {"scope": "alice", "role": "owner"},
        "mk": {"scope": "alice", "role": "member"},
    }))
    if max_request_bytes is not None:
        monkeypatch.setenv(
            "BMAM_MAX_REQUEST_BYTES", str(max_request_bytes),
        )
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()

    stub = MagicMock()
    stub.add = AsyncMock(return_value={
        "id": "x", "message": "Memory created successfully",
    })
    stub.process_input = AsyncMock(return_value={
        "response": "ok", "agents_involved": [],
        "memories_retrieved": [], "memory_stored": False,
        "processing_time": 0.01,
    })
    stub.search = AsyncMock(return_value={
        "results": [], "total": 0, "query": "test",
        "retrieval_mode": "semantic",
    })
    set_adapter(stub)
    return TestClient(app)


def _hdr(key: str) -> dict:
    return {"X-API-Key": key}


# --------------------------------------------------------------------- #
# 1. Global body cap — 413 before handler                              #
# --------------------------------------------------------------------- #

class TestGlobalBodyLimit:
    def test_oversized_body_returns_413(self, monkeypatch, tmp_path):
        # Tight cap (1 KB) via env so we don't have to allocate
        # 26 MB per test. Send a body well over the cap; the
        # middleware should 413 before the handler runs.
        c = _setup(monkeypatch, tmp_path, max_request_bytes=1024)
        # 2 KB body — clearly over the 1 KB cap.
        body = "x" * 2048
        r = c.post(
            "/v1/memories/",
            content=body,
            headers={
                **_hdr("ok"),
                "Content-Type": "application/json",
            },
        )
        assert r.status_code == 413, r.text
        # Detail message names a size so the operator/client
        # knows what the cap is.
        assert "1024" in r.text or "bytes" in r.text.lower()

    def test_body_at_cap_passes_413_gate(
        self, monkeypatch, tmp_path,
    ):
        # Just under the cap shouldn't 413 (other validation
        # may 422; the 413 gate specifically should be quiet).
        c = _setup(monkeypatch, tmp_path, max_request_bytes=4096)
        # Small valid memory payload.
        r = c.post(
            "/v1/memories/",
            json={"content": "hi", "memory_type": "episodic"},
            headers=_hdr("ok"),
        )
        assert r.status_code != 413, r.text


# --------------------------------------------------------------------- #
# 2. Per-field max_length — 422 from Pydantic                          #
# --------------------------------------------------------------------- #

class TestMemoryContentMaxLength:
    def test_oversized_memory_content_returns_422(
        self, monkeypatch, tmp_path,
    ):
        # Body well under the global cap (default 25 MB) but
        # the content field exceeds MAX_TEXT_FIELD.
        c = _setup(monkeypatch, tmp_path)
        big = "x" * (MAX_TEXT_FIELD + 1)
        r = c.post(
            "/v1/memories/",
            json={"content": big, "memory_type": "episodic"},
            headers=_hdr("ok"),
        )
        assert r.status_code == 422, r.text
        # The validation error should mention the field.
        assert "content" in r.text.lower()

    def test_normal_memory_content_passes(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/",
            json={"content": "small note", "memory_type": "episodic"},
            headers=_hdr("ok"),
        )
        assert r.status_code not in (413, 422), r.text


class TestBrainProcessInputMaxLength:
    def test_oversized_brain_input_returns_422(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        big = "x" * (MAX_TEXT_FIELD + 1)
        r = c.post(
            "/v1/brain/process/",
            json={"input": big, "user_id": "ignored"},
            headers=_hdr("mk"),
        )
        assert r.status_code == 422, r.text
        assert "input" in r.text.lower()

    def test_normal_brain_input_passes(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/brain/process/",
            json={"input": "hello", "user_id": "ignored"},
            headers=_hdr("mk"),
        )
        assert r.status_code not in (413, 422), r.text


class TestSearchQueryMaxLength:
    def test_oversized_search_query_returns_422(
        self, monkeypatch, tmp_path,
    ):
        # Search queries get the tighter MAX_QUERY_FIELD cap
        # (2 KB) — a search bar shouldn't accept a novel.
        c = _setup(monkeypatch, tmp_path)
        big = "x" * (MAX_QUERY_FIELD + 1)
        r = c.post(
            "/v1/memories/search/",
            json={"query": big, "limit": 5},
            headers=_hdr("ok"),
        )
        assert r.status_code == 422, r.text
        assert "query" in r.text.lower()

    def test_normal_search_query_passes(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.post(
            "/v1/memories/search/",
            json={"query": "hello", "limit": 5},
            headers=_hdr("ok"),
        )
        assert r.status_code not in (413, 422), r.text
