"""Unauthenticated liveness endpoint for deployment probes."""

from fastapi.testclient import TestClient
import pytest

import src.api.config as api_config
from src.api.app import create_app


@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def test_healthz_is_public(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY", "secret")
    app = create_app()
    client = TestClient(app)

    resp = client.get("/healthz")

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
