"""Private-alpha in-process request rate limiting."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

import src.api.config as api_config
from src.api.app import create_app
from src.api.rate_limit import reset_rate_limits


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
    monkeypatch.delenv("BMAM_RATE_LIMIT_PER_MINUTE", raising=False)
    api_config._settings = None
    reset_rate_limits()
    try:
        yield
    finally:
        api_config._settings = None
        reset_rate_limits()


def test_rate_limit_disabled_by_default():
    app = create_app()
    client = TestClient(app)

    assert client.get("/v1/system/productization").status_code == 200
    assert client.get("/v1/system/productization").status_code == 200


def test_rate_limit_applies_per_scope(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", '{"a-key":"alice","b-key":"bob"}')
    monkeypatch.setenv("BMAM_RATE_LIMIT_PER_MINUTE", "1")
    api_config._settings = None
    app = create_app()
    client = TestClient(app)

    first = client.get("/v1/system/productization", headers={"X-API-Key": "a-key"})
    second = client.get("/v1/system/productization", headers={"X-API-Key": "a-key"})
    other_scope = client.get("/v1/system/productization", headers={"X-API-Key": "b-key"})

    assert first.status_code == 200
    assert second.status_code == 429
    assert other_scope.status_code == 200


def test_manifest_overrides_env_rate_limit(monkeypatch, tmp_path):
    """Per-scope rate-limit override from the LLM manifest.

    Env BMAM_RATE_LIMIT_PER_MINUTE is 1 (one request per
    minute). alice's manifest sets rate_limit_per_minute=5.
    Alice should pass 5 requests; the 6th 429s. bob (no
    override) still 429s on the 2nd.
    """
    from pathlib import Path
    from src.services.llm_config import LLMConfigResolver, LLMManifest

    data_root = tmp_path / "data"
    data_root.mkdir()
    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES",
                       '{"a-key":"alice","b-key":"bob"}')
    monkeypatch.setenv("BMAM_RATE_LIMIT_PER_MINUTE", "1")
    api_config._settings = None

    # Drop a manifest carrying a higher rate limit for alice.
    r = LLMConfigResolver(data_root=data_root)
    r.put_manifest("alice", LLMManifest(rate_limit_per_minute=5))

    app = create_app()
    client = TestClient(app)

    # Alice gets 5 OK then 429.
    for i in range(5):
        r1 = client.get(
            "/v1/system/productization",
            headers={"X-API-Key": "a-key"},
        )
        assert r1.status_code == 200, (
            f"alice request {i+1}/5 should pass: {r1.status_code}"
        )
    r_over = client.get(
        "/v1/system/productization",
        headers={"X-API-Key": "a-key"},
    )
    assert r_over.status_code == 429

    # Bob (no manifest override) gets the env default — 1 request.
    r_bob1 = client.get(
        "/v1/system/productization",
        headers={"X-API-Key": "b-key"},
    )
    r_bob2 = client.get(
        "/v1/system/productization",
        headers={"X-API-Key": "b-key"},
    )
    assert r_bob1.status_code == 200
    assert r_bob2.status_code == 429
