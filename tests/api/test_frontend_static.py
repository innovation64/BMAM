"""FastAPI serving for the built React UI."""

from __future__ import annotations

from fastapi.testclient import TestClient

import src.api.app as api_app


def test_ui_disabled_when_dist_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(api_app, "FRONTEND_DIST", tmp_path / "missing")
    app = api_app.create_app()
    client = TestClient(app)

    resp = client.get("/ui")

    assert resp.status_code == 404


def test_ui_index_and_spa_routes_served_from_dist(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        '<div id="root"></div><script src="/ui/assets/app.js"></script>',
        encoding="utf-8",
    )
    (assets / "app.js").write_text("console.log('bmam-ui')", encoding="utf-8")
    monkeypatch.setattr(api_app, "FRONTEND_DIST", dist)

    app = api_app.create_app()
    client = TestClient(app)

    index = client.get("/ui")
    spa = client.get("/ui/memories")
    asset = client.get("/ui/assets/app.js")

    assert index.status_code == 200
    assert "root" in index.text
    assert spa.status_code == 200
    assert "root" in spa.text
    assert asset.status_code == 200
    assert "bmam-ui" in asset.text


def test_api_root_remains_json_when_ui_mounted(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("ui", encoding="utf-8")
    monkeypatch.setattr(api_app, "FRONTEND_DIST", dist)

    app = api_app.create_app()
    client = TestClient(app)

    resp = client.get("/")

    assert resp.status_code == 200
    assert resp.json()["name"] == "BMAM Memory Middleware"
