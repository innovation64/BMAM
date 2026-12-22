"""Phase 7.5 red tests — per-tenant LLM config HTTP endpoints.

Locks the contract for the three new endpoints from
``docs/bmam-2/07-per-tenant-llm.md`` §Q2:

    GET    /v1/system/scopes/{scope}/llm
    PUT    /v1/system/scopes/{scope}/llm
    DELETE /v1/system/scopes/{scope}/llm

Role matrix (§D4):

  - viewer  / member   → 403 always (api_key is a secret).
  - owner   → own scope only; cross-scope → 403.
  - operator → any scope.

Privacy invariant (§D6 / §Privacy contract):

  - The raw ``api_key`` value MUST NEVER appear in any
    response body. GET / PUT responses redact it to the
    literal ``"<set>"`` (or null when unset).

409 contract (§D3):

  - PUT with a different ``embedding_model`` for a scope
    that already has stored memories returns 409 with body
    naming ``scope``, ``current``, ``requested``.

This file is RED until ``src/api/routes/llm_config.py``
exists and is registered in ``create_app``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app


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
    scopes: tuple[str, ...] = ("alice",),
    openai_key: str | None = "sk-operator",
) -> TestClient:
    """Set up env + four role keys + scope dirs.

    Same shape as test_ops_status_endpoint._setup. owner key
    'ok' is bound to scope 'alice'; operator key 'op' to '*'.
    """
    data_root = tmp_path / "data"
    backups_root = tmp_path / "backups"
    data_root.mkdir()
    backups_root.mkdir()
    for name in scopes:
        (data_root / name / "events").mkdir(parents=True)

    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_BACKUPS_ROOT", str(backups_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "vk": {"scope": "alice", "role": "viewer"},
        "mk": {"scope": "alice", "role": "member"},
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
        # Owner of a different scope — to test cross-scope.
        "ok2": {"scope": "bob",  "role": "owner"},
    }))
    if openai_key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", openai_key)
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    return TestClient(create_app())


def _hdr(key: str | None) -> dict:
    return {"X-API-Key": key} if key else {}


# --------------------------------------------------------------------- #
# 1. Role gates                                                         #
# --------------------------------------------------------------------- #

class TestRoleGates:
    def test_viewer_get_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("vk"),
        ).status_code == 403

    def test_member_get_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("mk"),
        ).status_code == 403

    def test_owner_own_scope_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        ).status_code in (200, 404)  # 404 if no manifest, fine

    def test_owner_cross_scope_denied(self, monkeypatch, tmp_path):
        # owner of bob trying to read alice's llm config.
        c = _setup(
            monkeypatch, tmp_path, scopes=("alice", "bob"),
        )
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok2"),
        ).status_code == 403

    def test_operator_any_scope_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("op"),
        ).status_code in (200, 404)

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/scopes/alice/llm",
        ).status_code == 401

    def test_put_role_gate_mirrors_get(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        body = {"chat_model": "gpt-4o-mini"}
        assert c.put(
            "/v1/system/scopes/alice/llm",
            json=body, headers=_hdr("vk"),
        ).status_code == 403
        assert c.put(
            "/v1/system/scopes/alice/llm",
            json=body, headers=_hdr("mk"),
        ).status_code == 403
        assert c.put(
            "/v1/system/scopes/alice/llm",
            json=body, headers=_hdr("ok"),
        ).status_code == 200
        assert c.put(
            "/v1/system/scopes/alice/llm",
            json=body, headers=_hdr("op"),
        ).status_code == 200

    def test_delete_role_gate_mirrors_get(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        assert c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("vk"),
        ).status_code == 403
        assert c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("mk"),
        ).status_code == 403
        # owner own scope: 204 even when nothing to delete
        assert c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        ).status_code == 204


# --------------------------------------------------------------------- #
# 2. GET — shape + redaction                                            #
# --------------------------------------------------------------------- #

class TestGetShape:
    def test_get_when_absent_returns_404(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        r = c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert r.status_code == 404

    def test_get_after_put_returns_view(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        c.put(
            "/v1/system/scopes/alice/llm",
            json={
                "api_key":     "sk-tenant-secret",
                "chat_model":  "gpt-4o",
                "base_url":    "http://localhost:11434/v1",
            },
            headers=_hdr("ok"),
        )
        r = c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert r.status_code == 200
        body = r.json()
        # Top-level keys are locked.
        for k in (
            "api_key", "base_url", "chat_model", "embedding_model",
            "embedding_locked", "embedding_locked_at",
        ):
            assert k in body
        # Non-secret fields echo back verbatim.
        assert body["chat_model"] == "gpt-4o"
        assert body["base_url"]  == "http://localhost:11434/v1"

    def test_get_redacts_api_key(self, monkeypatch, tmp_path):
        # The raw api_key MUST NEVER appear in any response.
        # GET returns the literal "<set>" so the UI can show
        # "Configured: yes" without ever rendering the secret.
        c = _setup(monkeypatch, tmp_path)
        c.put(
            "/v1/system/scopes/alice/llm",
            json={"api_key": "sk-tenant-PROFOUNDLY-secret"},
            headers=_hdr("ok"),
        )
        r = c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert r.status_code == 200
        body = r.json()
        assert body["api_key"] == "<set>"
        assert "sk-tenant-PROFOUNDLY-secret" not in r.text

    def test_get_api_key_null_when_unset(
        self, monkeypatch, tmp_path,
    ):
        # PUT without api_key → GET returns api_key: null
        # (NOT "<set>"). Distinguishable so the UI can show
        # the field as empty vs configured.
        c = _setup(monkeypatch, tmp_path)
        c.put(
            "/v1/system/scopes/alice/llm",
            json={"chat_model": "gpt-4o"},
            headers=_hdr("ok"),
        )
        body = c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        ).json()
        assert body["api_key"] is None


# --------------------------------------------------------------------- #
# 3. PUT — happy path + persistence                                     #
# --------------------------------------------------------------------- #

class TestPutHappyPath:
    def test_put_persists_to_file(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        c.put(
            "/v1/system/scopes/alice/llm",
            json={
                "api_key":    "sk-on-disk",
                "chat_model": "gpt-4o-mini",
            },
            headers=_hdr("ok"),
        )
        # The on-disk file matches the resolver's contract.
        manifest_path = (
            tmp_path / "data" / "alice" / "llm_manifest.json"
        )
        assert manifest_path.is_file()
        data = json.loads(manifest_path.read_text("utf-8"))
        # Raw key WAS stored on disk (resolver needs it to
        # construct the AsyncOpenAI client) but the GET
        # response redacts it — separate concerns.
        assert data["api_key"] == "sk-on-disk"
        assert data["chat_model"] == "gpt-4o-mini"

    def test_put_returns_redacted_view(self, monkeypatch, tmp_path):
        # PUT response body is the same shape as GET, so the UI
        # can render after a single round trip without re-GET.
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={
                "api_key":    "sk-just-set",
                "chat_model": "gpt-4o",
            },
            headers=_hdr("ok"),
        )
        assert r.status_code == 200
        body = r.json()
        assert body["api_key"]    == "<set>"
        assert body["chat_model"] == "gpt-4o"
        assert "sk-just-set" not in r.text

    def test_put_empty_body_creates_pass_through_manifest(
        self, monkeypatch, tmp_path,
    ):
        # PUT with {} is the "set up the slot, override
        # nothing" use case — valid, creates an all-null
        # manifest that just falls through to env globals.
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={}, headers=_hdr("ok"),
        )
        assert r.status_code == 200
        body = r.json()
        assert body["api_key"]    is None
        assert body["chat_model"] is None


# --------------------------------------------------------------------- #
# 4. PUT — 409 on embedding-model lock conflict                          #
# --------------------------------------------------------------------- #

class TestPutEmbeddingLock:
    def test_change_embedding_after_memory_returns_409(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        # Simulate memories present.
        events_dir = tmp_path / "data" / "alice" / "events"
        (events_dir / "20260511.jsonl").write_text("{}\n")

        # First PUT pins embedding_model.
        c.put(
            "/v1/system/scopes/alice/llm",
            json={"embedding_model": "text-embedding-3-small"},
            headers=_hdr("ok"),
        )
        # Second PUT with a different value → 409.
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={"embedding_model": "text-embedding-3-large"},
            headers=_hdr("ok"),
        )
        assert r.status_code == 409
        body = r.json()
        # Locked: body names what needs reindexing.
        assert body.get("reason") == "embedding_model_locked"
        assert body.get("scope") == "alice"
        assert body.get("current") == "text-embedding-3-small"
        assert body.get("requested") == "text-embedding-3-large"

    def test_same_embedding_idempotent_no_409(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        events_dir = tmp_path / "data" / "alice" / "events"
        (events_dir / "20260511.jsonl").write_text("{}\n")

        c.put(
            "/v1/system/scopes/alice/llm",
            json={"embedding_model": "text-embedding-3-small"},
            headers=_hdr("ok"),
        )
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={
                "embedding_model": "text-embedding-3-small",  # same
                "chat_model":      "gpt-4o",                  # change
            },
            headers=_hdr("ok"),
        )
        assert r.status_code == 200
        assert r.json()["chat_model"] == "gpt-4o"


# --------------------------------------------------------------------- #
# 5. DELETE                                                             #
# --------------------------------------------------------------------- #

class TestDelete:
    def test_delete_removes_manifest(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        c.put(
            "/v1/system/scopes/alice/llm",
            json={"api_key": "sk-temp"},
            headers=_hdr("ok"),
        )
        r = c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert r.status_code == 204
        # GET should now 404.
        assert c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        ).status_code == 404

    def test_delete_when_absent_is_204(
        self, monkeypatch, tmp_path,
    ):
        # Idempotent — no manifest, still 204 (not 404). The
        # operation is "ensure no per-scope override exists,"
        # which is already true.
        c = _setup(monkeypatch, tmp_path)
        r = c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert r.status_code == 204


# --------------------------------------------------------------------- #
# 6. Privacy contract — global sweep                                    #
# --------------------------------------------------------------------- #

class TestPutValidation:
    """Empty strings on secret/URL/model fields would store
    a useless value and surface as opaque downstream errors.
    Pydantic min_length=1 turns them into honest 422s with
    a field pointer. Follow-up to self-review #2.
    """

    @pytest.mark.parametrize("field", [
        "api_key", "base_url", "chat_model", "embedding_model",
    ])
    def test_put_empty_string_returns_422(
        self, monkeypatch, tmp_path, field,
    ):
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={field: ""},
            headers=_hdr("ok"),
        )
        assert r.status_code == 422, (
            f"empty {field!r} should be rejected, "
            f"got {r.status_code}: {r.text}"
        )

    def test_put_extra_field_returns_422(
        self, monkeypatch, tmp_path,
    ):
        # extra="forbid" — typo in field name fails loud
        # rather than silently doing nothing.
        c = _setup(monkeypatch, tmp_path)
        r = c.put(
            "/v1/system/scopes/alice/llm",
            json={"model": "gpt-4o"},  # should be chat_model
            headers=_hdr("ok"),
        )
        assert r.status_code == 422


class TestPrivacyContract:
    def test_api_key_never_echoed_across_lifecycle(
        self, monkeypatch, tmp_path,
    ):
        # The raw key is touched by 3 endpoints (PUT body,
        # PUT response, GET response). It must appear ONLY
        # in the PUT request body — never in any response.
        secret = "sk-DO-NOT-LEAK-from-llm-endpoint"
        c = _setup(monkeypatch, tmp_path)
        r1 = c.put(
            "/v1/system/scopes/alice/llm",
            json={"api_key": secret},
            headers=_hdr("ok"),
        )
        r2 = c.get(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        r3 = c.delete(
            "/v1/system/scopes/alice/llm", headers=_hdr("ok"),
        )
        assert secret not in r1.text
        assert secret not in r2.text
        assert secret not in r3.text  # DELETE returns 204 / empty
