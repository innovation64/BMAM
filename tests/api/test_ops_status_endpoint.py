"""GET /v1/system/ops-status — single-screen readiness for closed beta.

Locks the contract for the operator's "is it safe to invite
users today?" view. Owner + operator only. Honestly reports
``"not_instrumented"`` for signals we don't measure yet
(request count, error count, OpenAI spend); reports real
numbers for what IS available (uptime, embedding cache,
backups summary, OpenAI configuration).

The load-bearing field is ``ready_for_users``: a bool plus a
``ready_for_users_reasons: list[str]`` saying what's wrong.
The closed-beta runbook checklist points operators here.

These tests are RED until the endpoint is added.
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
    seed_scopes: tuple = ("alice",),
    seed_backups_for: tuple = (),
    openai_key: str | None = "sk-set",
) -> TestClient:
    """Configure the four-role keys, seed scope dirs and
    optionally a fresh backup tarball, and (optionally) the
    OPENAI_API_KEY env. Returns a TestClient.

    seed_backups_for is a subset of seed_scopes — for each
    name, a fresh backup tarball is dropped into backups/.
    Anything in seed_scopes NOT in seed_backups_for ends up
    MISSING in the inventory (drives ``ready_for_users=False``).
    """
    data_root = tmp_path / "data"
    backups_root = tmp_path / "backups"
    data_root.mkdir()
    backups_root.mkdir()
    for name in seed_scopes:
        # canonical scope shape — has events/ subdir
        (data_root / name / "events").mkdir(parents=True)
    import time
    for name in seed_backups_for:
        p = backups_root / f"{name}.20260508.tar.gz"
        p.write_bytes(b"x" * 1024)

    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_BACKUPS_ROOT", str(backups_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "vk": {"scope": "alice", "role": "viewer"},
        "mk": {"scope": "alice", "role": "member"},
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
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

class TestOpsStatusRoleGates:
    def test_viewer_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/ops-status", headers=_hdr("vk"),
        ).status_code == 403

    def test_member_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/ops-status", headers=_hdr("mk"),
        ).status_code == 403

    def test_owner_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).status_code == 200

    def test_operator_allowed(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).status_code == 200

    def test_unauth_denied(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        assert c.get("/v1/system/ops-status").status_code == 401


# --------------------------------------------------------------------- #
# 2. Response shape — locked top-level keys                             #
# --------------------------------------------------------------------- #

class TestOpsStatusShape:
    def test_top_level_keys(self, monkeypatch, tmp_path):
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        # The closed-beta checklist depends on this set being
        # stable. Add fields by widening (never narrowing).
        for k in (
            "uptime_seconds",
            "log_path", "log_path_exists", "log_size_bytes",
            "request_count", "error_count",
            "openai", "embedding_cache", "backups",
            "ready_for_users", "ready_for_users_reasons",
        ):
            assert k in body, f"ops-status missing key {k!r}"

    def test_uptime_is_non_negative_number(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert isinstance(body["uptime_seconds"], (int, float))
        assert body["uptime_seconds"] >= 0


# --------------------------------------------------------------------- #
# 3. Honest "not_instrumented" reporting                                #
# --------------------------------------------------------------------- #

class TestInstrumentedSignals:
    """All observability signals on ops-status are now real
    numbers — no ``"not_instrumented"`` literals remain.

      - ``request_count`` / ``error_count`` flipped via the
        RequestCounterMiddleware slice.
      - ``openai.spend_usd`` + ``openai.tokens.*`` flipped via
        the openai-cost slice (``src/services/openai_cost.py``).

    Both reset on process restart (process-lifetime counters).
    """

    def test_request_count_is_integer_after_counter_slice(
        self, monkeypatch, tmp_path,
    ):
        # Flipped from "not_instrumented" to an int via the
        # RequestCounterMiddleware (src/api/middleware/
        # request_counter.py). At least 1 because the
        # ops-status GET itself counts.
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert isinstance(body["request_count"], int)
        assert body["request_count"] >= 1

    def test_error_count_is_integer_after_counter_slice(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert isinstance(body["error_count"], int)
        assert body["error_count"] >= 0

    def test_spend_usd_is_number_after_cost_slice(
        self, monkeypatch, tmp_path,
    ):
        # Flipped from "not_instrumented" to a real number via
        # the openai-cost slice. Before the first metered
        # LLM call it's exactly 0.0 — that's the honest answer
        # for a freshly-restarted process, not a gap signal.
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        spend = body["openai"]["spend_usd"]
        assert isinstance(spend, (int, float))
        assert not isinstance(spend, bool)  # bool is int — exclude
        assert spend >= 0.0

    def test_token_block_surfaced_after_cost_slice(
        self, monkeypatch, tmp_path,
    ):
        # Operators diagnosing a cost spike want to know
        # WHERE the tokens are going (chat vs embedding,
        # input vs output). Lock the sub-block shape so
        # dashboards can rely on it.
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        tokens = body["openai"]["tokens"]
        assert isinstance(tokens["prompt"], int)
        assert isinstance(tokens["completion"], int)
        assert isinstance(tokens["embedding"], int)
        assert tokens["prompt"] >= 0
        assert tokens["completion"] >= 0
        assert tokens["embedding"] >= 0

    def test_spend_usd_reflects_recorded_usage(
        self, monkeypatch, tmp_path,
    ):
        # Inject a metered call directly into the cost module
        # (no network) and verify ops-status surfaces it.
        # Guards against the wiring regression where the route
        # imports a stale reference.
        from src.services.openai_cost import (
            record_chat_usage,
            reset_openai_cost,
        )
        reset_openai_cost()
        record_chat_usage(None, "gpt-4o-mini", 1_000_000, 1_000_000)  # $0.75
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["openai"]["spend_usd"] == pytest.approx(
            0.75, rel=1e-6,
        )
        assert body["openai"]["tokens"]["prompt"] == 1_000_000
        assert body["openai"]["tokens"]["completion"] == 1_000_000
        reset_openai_cost()


# --------------------------------------------------------------------- #
# 4. ready_for_users derivation                                         #
# --------------------------------------------------------------------- #

class TestReadyForUsers:
    def test_ready_when_backups_ok_and_openai_set(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(
            monkeypatch, tmp_path,
            seed_scopes=("alice",),
            seed_backups_for=("alice",),
            openai_key="sk-configured",
        )
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["ready_for_users"] is True
        assert body["ready_for_users_reasons"] == []

    def test_not_ready_when_a_scope_has_no_backup(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(
            monkeypatch, tmp_path,
            seed_scopes=("alice", "bob"),
            seed_backups_for=("alice",),  # bob → MISSING
            openai_key="sk-configured",
        )
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["ready_for_users"] is False
        # Reason names "backup" specifically so an operator
        # reading the body knows where to look.
        joined = " ".join(body["ready_for_users_reasons"]).lower()
        assert "backup" in joined

    def test_not_ready_when_openai_key_missing(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(
            monkeypatch, tmp_path,
            seed_scopes=("alice",),
            seed_backups_for=("alice",),
            openai_key=None,
        )
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["ready_for_users"] is False
        joined = " ".join(body["ready_for_users_reasons"]).lower()
        assert "openai" in joined

    def test_not_ready_lists_all_blocking_reasons(
        self, monkeypatch, tmp_path,
    ):
        # Both gates fail — both reasons listed (don't short-
        # circuit on the first failure; operator wants the
        # full punch list).
        c = _setup(
            monkeypatch, tmp_path,
            seed_scopes=("alice",),
            seed_backups_for=(),  # missing
            openai_key=None,
        )
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["ready_for_users"] is False
        assert len(body["ready_for_users_reasons"]) >= 2


# --------------------------------------------------------------------- #
# 5. Backup summary counts                                              #
# --------------------------------------------------------------------- #

class TestBackupSummary:
    def test_backups_block_counts_by_status(
        self, monkeypatch, tmp_path,
    ):
        c = _setup(
            monkeypatch, tmp_path,
            seed_scopes=("alice", "bob", "charlie"),
            seed_backups_for=("alice",),  # bob, charlie missing
        )
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        b = body["backups"]
        assert b["ok"]      == 1
        assert b["missing"] == 2
        assert b["stale"]   == 0
        assert b["any_problem"] is True


# --------------------------------------------------------------------- #
# 6. Privacy — OPENAI_API_KEY value never echoed                        #
# --------------------------------------------------------------------- #

class TestPrivacyContract:
    def test_openai_key_value_never_in_body(
        self, monkeypatch, tmp_path,
    ):
        secret = "sk-DO-NOT-LEAK-on-ops-status"
        c = _setup(
            monkeypatch, tmp_path, openai_key=secret,
        )
        r = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        )
        assert r.status_code == 200
        assert secret not in r.text
        assert r.json()["openai"]["configured"] is True


# --------------------------------------------------------------------- #
# 7. Per-scope spend block — Phase 7.6                                  #
# --------------------------------------------------------------------- #

class TestPerScopeSpend:
    """per_scope_spend block exposes per-scope token/USD
    accounting. Operator-only — owner sees ``null`` (the
    block would otherwise leak cross-scope cost visibility).

    BYOK scopes get ``spend_usd: null`` (NOT 0.0) — BMAM
    doesn't see the tenant's bill at their provider.
    Token counts ARE still real (response.usage exists
    regardless of who pays).
    """

    def _record_chat(self, scope, model, prompt, completion):
        # Helper so tests don't reach into the module in
        # the assertion phase.
        from src.services.openai_cost import (
            record_chat_usage,
            reset_openai_cost,
        )
        # Re-reset on each helper call would clobber prior
        # usage — caller is responsible for one initial reset.
        record_chat_usage(scope, model, prompt, completion)

    def test_block_absent_for_owner(self, monkeypatch, tmp_path):
        # Owner sees ops-status but the per_scope block is
        # null — they only have visibility over their own
        # scope, and surfacing a single-row block would be
        # misleading shape. Future slice can add a
        # "my_scope_spend" key for the owner view.
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("ok"),
        ).json()
        assert body["per_scope_spend"] is None

    def test_block_present_for_operator(self, monkeypatch, tmp_path):
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        # Empty dict (no usage yet) — but it IS a dict, not
        # None. Locked shape.
        assert isinstance(body["per_scope_spend"], dict)

    def test_operator_paid_scope_shape(
        self, monkeypatch, tmp_path,
    ):
        # alice has no per-scope manifest → uses operator's
        # key → byok=false, spend_usd is a real float.
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record_chat("alice", "gpt-4o-mini", 1000, 500)
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        alice = body["per_scope_spend"]["alice"]
        assert alice["byok"] is False
        assert isinstance(alice["spend_usd"], (int, float))
        assert alice["spend_usd"] > 0
        assert alice["tokens"]["prompt"]    == 1000
        assert alice["tokens"]["completion"] == 500

    def test_byok_scope_spend_is_null(
        self, monkeypatch, tmp_path,
    ):
        # bob has a manifest with explicit api_key → byok.
        # Token counts are real; spend_usd is null (NOT 0.0).
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record_chat("bob", "llama-3.1-8b", 800, 200)
        c = _setup(
            monkeypatch, tmp_path, seed_scopes=("alice", "bob"),
        )
        # Drop a BYOK manifest at bob's scope dir.
        r = LLMConfigResolver(data_root=tmp_path / "data")
        r.put_manifest("bob", LLMManifest(
            api_key="sk-bob-byok",
            chat_model="llama-3.1-8b",
        ))
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        bob = body["per_scope_spend"]["bob"]
        assert bob["byok"] is True
        assert bob["spend_usd"] is None          # NOT 0.0
        assert bob["tokens"]["prompt"]     == 800
        assert bob["tokens"]["completion"] == 200

    def test_byok_api_key_value_never_echoed(
        self, monkeypatch, tmp_path,
    ):
        # Re-check the privacy invariant on the new block.
        # A BYOK scope's api_key value MUST NEVER appear in
        # the response, even though byok=true is surfaced.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record_chat("bob", "llama-3.1-8b", 100, 50)
        secret = "sk-bob-PROFOUNDLY-secret-byok-key"
        c = _setup(
            monkeypatch, tmp_path, seed_scopes=("alice", "bob"),
        )
        r = LLMConfigResolver(data_root=tmp_path / "data")
        r.put_manifest("bob", LLMManifest(api_key=secret))
        resp = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        )
        assert resp.status_code == 200
        assert secret not in resp.text


# --------------------------------------------------------------------- #
# 8. Per-scope quota surface — Phase 8.7                                #
# --------------------------------------------------------------------- #

class TestPerScopeQuotaSurface:
    """per_scope_spend per-scope entry exposes
    ``quota_usd_daily`` (None = unlimited) and
    ``spent_usd_today`` (UTC daily). Operator sees both at
    a glance and can act before the 429 fires."""

    def _record(self, scope, model, prompt, completion):
        from src.services.openai_cost import record_chat_usage
        record_chat_usage(scope, model, prompt, completion)

    def test_quota_field_surfaces_unlimited_when_unset(
        self, monkeypatch, tmp_path,
    ):
        # alice has no manifest, no env default → quota=None.
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record("alice", "gpt-4o-mini", 100, 50)
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        alice = body["per_scope_spend"]["alice"]
        assert "quota_usd_daily" in alice
        assert alice["quota_usd_daily"] is None

    def test_quota_from_manifest_surfaces(
        self, monkeypatch, tmp_path,
    ):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record("alice", "gpt-4o-mini", 100, 50)
        c = _setup(monkeypatch, tmp_path)
        r = LLMConfigResolver(data_root=tmp_path / "data")
        r.put_manifest("alice", LLMManifest(quota_usd_daily=5.00))
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        assert body["per_scope_spend"]["alice"][
            "quota_usd_daily"
        ] == 5.00

    def test_spent_usd_today_reflects_recorded(
        self, monkeypatch, tmp_path,
    ):
        # 1M+1M @ gpt-4o-mini = $0.75 today.
        from src.services.openai_cost import reset_openai_cost
        reset_openai_cost()
        self._record("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        c = _setup(monkeypatch, tmp_path)
        body = c.get(
            "/v1/system/ops-status", headers=_hdr("op"),
        ).json()
        alice = body["per_scope_spend"]["alice"]
        assert "spent_usd_today" in alice
        assert alice["spent_usd_today"] == pytest.approx(0.75)
        # spend_usd (lifetime) and spent_usd_today are
        # equal on a fresh process — same calls, no day
        # boundary crossed yet.
        assert alice["spend_usd"] == pytest.approx(0.75)
