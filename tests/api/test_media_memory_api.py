"""Pictures attached to memories, through the API: stored per scope, served only to that scope."""

from __future__ import annotations

import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import src.api.config as api_config
from src.api.app import create_app
from src.api.dependencies import set_adapter
from src.api.middleware_adapter import MiddlewareAdapter
from tests.api.conftest import _make_mock_coordinator


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


@pytest.fixture()
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "ak": {"scope": "alice", "role": "member"},
        "av": {"scope": "alice", "role": "viewer"},
        "bk": {"scope": "bob", "role": "owner"},
    }))
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None
    coord = _make_mock_coordinator()
    app = create_app()
    set_adapter(MiddlewareAdapter(coord))
    return TestClient(app), coord, tmp_path


def png() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "blue").save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def test_create_with_a_picture_stores_it_and_puts_the_caption_in_the_text(setup):
    client, coord, root = setup
    resp = client.post("/v1/memories/", headers={"X-API-Key": "ak"}, json={
        "content": "他发来一张照片", "metadata": {"channel": "web"},
        "media": [{"data_b64": png(), "caption": "一面蓝色的墙", "source": "https://a.example/w.png"}]})
    assert resp.status_code == 201, resp.text
    rec = resp.json()["media"][0]
    assert rec["caption"] == "一面蓝色的墙" and rec["width"] == 40 and "data_b64" not in rec
    assert (root / "alice" / "media" / rec["file"]).exists()
    assert coord.store_memory_with_timestamp.call_args.kwargs["content"] == "他发来一张照片\n[图像：一面蓝色的墙]"

    got = client.get(f"/v1/memories/media/{rec['sha256']}", headers={"X-API-Key": "av"})
    assert got.status_code == 200 and got.headers["content-type"] == "image/png"
    assert client.get(f"/v1/memories/media/{rec['sha256']}", headers={"X-API-Key": "bk"}).status_code == 404   # another scope
    assert client.get(f"/v1/memories/media/{rec['sha256']}").status_code == 401
    assert client.get("/v1/memories/media/" + "0" * 64, headers={"X-API-Key": "ak"}).status_code == 404


def test_a_memory_without_pictures_is_unchanged(setup):
    client, coord, root = setup
    resp = client.post("/v1/memories/", headers={"X-API-Key": "ak"}, json={"content": "I love hiking"})
    assert resp.status_code == 201 and resp.json()["media"] == []
    assert coord.store_memory_with_timestamp.call_args.kwargs["content"] == "I love hiking"
    assert not (root / "alice" / "media").exists()


def test_what_is_not_a_picture_is_refused_and_nothing_is_stored(setup):
    client, coord, _ = setup
    bad = base64.b64encode(b"<html>" * 10).decode()
    for media in ([{"data_b64": bad}], [{"kind": "video", "data_b64": png()}], [{"data_b64": png()}] * 5):
        resp = client.post("/v1/memories/", headers={"X-API-Key": "ak"}, json={"content": "x", "media": media})
        assert resp.status_code == 422, resp.text
    coord.store_memory_with_timestamp.assert_not_called()


def test_a_picture_in_the_search_request_reaches_the_circuit_as_a_small_data_url(setup, monkeypatch):
    client, coord, _ = setup
    seen = {}

    async def circuit(coordinator, query, k, ctx):
        seen.update(ctx)
        return [], {}
    monkeypatch.setenv("BMAM_BRAIN_LOOP", "circuit")
    monkeypatch.setattr("src.api.middleware_adapter._brain_loop.circuit_retrieve", circuit)
    resp = client.post("/v1/memories/search/", headers={"X-API-Key": "ak"}, json={"query": "这是哪里", "image_b64": png()})
    assert resp.status_code == 200, resp.text
    assert seen["query_image"].startswith("data:image/jpeg;base64,")
    resp = client.post("/v1/memories/search/", headers={"X-API-Key": "ak"}, json={"query": "q", "image_b64": "!!!"})
    assert resp.status_code >= 400


def test_a_timestamp_with_a_timezone_is_stored_as_naive_local_time(setup):
    from datetime import datetime, timedelta, timezone
    client, coord, _ = setup
    aware = datetime(2026, 9, 30, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    resp = client.post("/v1/memories/", headers={"X-API-Key": "ak"}, json={"content": "x", "timestamp": aware.isoformat()})
    assert resp.status_code == 201
    got = coord.store_memory_with_timestamp.call_args.kwargs["timestamp"]
    assert got.tzinfo is None and got == aware.astimezone().replace(tzinfo=None)
