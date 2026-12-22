"""Phase 8.6 — QuotaExceeded → 429 HTTP mapping.

When the cost meter raises QuotaExceeded mid-request, the
FastAPI app must translate it into 429 with the locked
body shape from ``docs/bmam-2/08-quota.md`` §D6:

    {
      "reason": "quota_exceeded",
      "scope":      "alice",
      "window":     "daily",
      "limit_usd":  5.00,
      "spent_usd":  5.012,
      "resets_at":  "2026-05-13T00:00:00Z"
    }

Top-level keys (NOT wrapped in FastAPI's ``detail``
envelope) so dashboards parse ``reason`` directly — matches
the Phase 7 409 contract for embedding-lock.

Test strategy: register a one-shot route on the real app
that raises QuotaExceeded; hit it; inspect the response.
"""

from __future__ import annotations

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.services.openai_cost import QuotaExceeded


@pytest.fixture
def client(monkeypatch):
    """A TestClient against a real create_app() with one
    extra route added that raises QuotaExceeded.

    The handler under test is installed at app construction
    so this fixture exercises it through the regular
    FastAPI exception flow.
    """
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
    app = create_app()

    @app.get("/_test/raise_quota_exceeded")
    async def _raise():
        raise QuotaExceeded(
            scope     = "alice",
            limit_usd = 5.00,
            spent_usd = 5.012345,
            window    = "daily",
            resets_at = "2026-05-13T00:00:00Z",
        )

    return TestClient(app)


# --------------------------------------------------------------------- #
# 1. Status + body shape                                                #
# --------------------------------------------------------------------- #

class TestQuotaExceededHandler:
    def test_returns_429(self, client):
        r = client.get("/_test/raise_quota_exceeded")
        assert r.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    def test_body_has_top_level_keys(self, client):
        body = client.get("/_test/raise_quota_exceeded").json()
        # Locked: NOT wrapped in {"detail": {...}}.
        for k in (
            "reason", "scope", "window", "limit_usd",
            "spent_usd", "resets_at",
        ):
            assert k in body, f"missing top-level {k!r} in {body!r}"

    def test_body_field_values(self, client):
        body = client.get("/_test/raise_quota_exceeded").json()
        assert body["reason"]    == "quota_exceeded"
        assert body["scope"]     == "alice"
        assert body["window"]    == "daily"
        assert body["limit_usd"] == 5.00
        assert body["spent_usd"] == pytest.approx(5.012345)
        assert body["resets_at"] == "2026-05-13T00:00:00Z"

    def test_no_detail_envelope(self, client):
        # FastAPI's default would wrap a non-HTTPException
        # in a 500 with a generic message OR put the raised
        # str under {"detail": ...}. Our handler must give
        # the top-level shape — no "detail" key whatsoever.
        body = client.get("/_test/raise_quota_exceeded").json()
        assert "detail" not in body
