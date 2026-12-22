"""Private-alpha productization status endpoint."""

from __future__ import annotations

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


def test_productization_status_reports_scoped_auth_without_keys(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", '{"secret-a":"alice","secret-b":"bob"}')
    monkeypatch.setenv("BMAM2_RETRIEVAL_TRACE", "1")
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()
    client = TestClient(app)

    resp = client.get(
        "/v1/system/productization",
        headers={"X-API-Key": "secret-a"},
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["stage"] == "private_alpha"
    assert data["current_scope"] == "alice"
    assert data["auth"]["mode"] == "scoped_api_keys"
    assert data["auth"]["protected"] is True
    assert data["auth"]["scoped_key_count"] == 2
    assert data["auth"]["rate_limit_per_minute"] == 0
    # Hard-delete API gate is exposed so the UI can hide the
    # "Permanently delete" button when off. Default off.
    assert data["auth"]["hard_delete_api_enabled"] is False
    assert data["diagnostics"]["BMAM2_RETRIEVAL_TRACE"] is True
    assert "secret-a" not in resp.text
    assert "secret-b" not in resp.text


def test_productization_status_rejects_wrong_key(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", '{"secret":"alice"}')
    api_config._settings = None

    app = create_app()
    client = TestClient(app)

    resp = client.get(
        "/v1/system/productization",
        headers={"X-API-Key": "wrong"},
    )

    assert resp.status_code == 401


# --------------------------------------------------------------------- #
# Runtime visibility — the operator/admin pane needs OpenAI/model state #
# without ever seeing the raw secret.                                   #
# --------------------------------------------------------------------- #

class TestProductizationRuntimeBlock:
    def test_runtime_reports_openai_and_model_safely(
        self, monkeypatch, tmp_path,
    ):
        # Arrange: realistic env. The api_key value MUST NOT
        # appear anywhere in the response body.
        secret_token = 'sk-xxxxxxxx-secret-do-not-leak'
        monkeypatch.setenv('OPENAI_API_KEY', secret_token)
        monkeypatch.setenv(
            'OPENAI_BASE_URL', 'https://api.openai.com/v1',
        )
        monkeypatch.setenv('DEFAULT_MODEL', 'gpt-4o-mini')
        monkeypatch.setenv(
            'EMBEDDING_MODEL', 'text-embedding-3-small',
        )
        monkeypatch.delenv('BMAM_API_KEY', raising=False)
        monkeypatch.delenv('BMAM_API_KEY_SCOPES', raising=False)
        api_config._settings = None

        app = create_app()
        client = TestClient(app)

        resp = client.get('/v1/system/productization')
        assert resp.status_code == 200
        data = resp.json()

        rt = data.get('runtime')
        assert isinstance(rt, dict), 'runtime block missing'
        # Boolean for the secret — never the secret itself.
        assert rt.get('openai_key_configured') is True
        # Non-secret env values mirrored.
        assert rt.get('openai_base_url') == \
            'https://api.openai.com/v1'
        assert rt.get('default_model') == 'gpt-4o-mini'
        assert rt.get('embedding_model') == \
            'text-embedding-3-small'
        # Embedding cache shape.
        cache = rt.get('embedding_cache') or {}
        assert isinstance(cache.get('path'), str) and cache['path']
        assert isinstance(cache.get('exists'), bool)
        assert isinstance(cache.get('bytes'), int) and \
            cache['bytes'] >= 0
        # Privacy contract: secret never echoed.
        assert secret_token not in resp.text

    def test_runtime_when_openai_key_missing(self, monkeypatch):
        monkeypatch.delenv('OPENAI_API_KEY', raising=False)
        monkeypatch.delenv('BMAM_API_KEY', raising=False)
        monkeypatch.delenv('BMAM_API_KEY_SCOPES', raising=False)
        api_config._settings = None

        app = create_app()
        client = TestClient(app)
        resp = client.get('/v1/system/productization')
        assert resp.status_code == 200
        data = resp.json()
        assert data['runtime']['openai_key_configured'] is False

    def test_runtime_empty_string_key_treated_as_missing(
        self, monkeypatch,
    ):
        # An operator who exports OPENAI_API_KEY="" effectively
        # has no key. The dashboard should not show 'configured'.
        monkeypatch.setenv('OPENAI_API_KEY', '')
        monkeypatch.delenv('BMAM_API_KEY', raising=False)
        monkeypatch.delenv('BMAM_API_KEY_SCOPES', raising=False)
        api_config._settings = None

        app = create_app()
        client = TestClient(app)
        resp = client.get('/v1/system/productization')
        assert resp.status_code == 200
        assert resp.json()['runtime']['openai_key_configured'] \
            is False
