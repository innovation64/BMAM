"""Role gates on DELETE /v1/memories/{id} — first route-wiring slice.

Locks the contract from auth-permissions-design §3 + §9 for
the soft-delete and hard-delete handlers:

  Soft delete (no ?hard):
    - viewer  → 403  (read-only role; no destructive
                       affordance, even reversible ones)
    - member  → reaches adapter (200 with stub)
    - owner   → reaches adapter (200 with stub)
    - operator → 403 (operator never touches scope content)

  Hard delete (?hard=true&reason=...):
    - viewer   → 403  (role gate, outer dep)
    - member   → 403  (role gate; member soft-deletes only,
                        irreversibility is owner-grade)
    - operator → 403  (role gate; operator's hard-delete path
                        is the local CLI, not HTTP)
    - owner + BMAM_ENABLE_HARD_DELETE_API=1 → 200 cascade
    - owner + env gate OFF → 403 (env gate fires after role
                                  gate; owner role isn't enough)

Both gates run on EVERY request before the env / reason / scope
checks. The owner-only check for the hard branch is layered as
a belt-and-suspenders inside the route handler so a future
refactor that moves the ``hard=true`` dispatch can't silently
let member through.

Currently RED: the route still uses ``Depends(verify_api_key)``
without role enforcement. The follow-up slice changes the dep
to ``Depends(require_role(ROLE_MEMBER, ROLE_OWNER))`` and adds
an inner ``role == owner`` check on the hard branch.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app
from src.api.dependencies import set_adapter


# --------------------------------------------------------------------- #
# Fixtures + helpers                                                    #
# --------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


def _seed_brain_memory(scope_root: Path, ids) -> None:
    p = scope_root / "memory" / "brain_memory.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)"
        )
        for mid in ids:
            conn.execute(
                "INSERT INTO memories VALUES (?, ?)", (mid, f"c {mid}")
            )
        conn.commit()
    finally:
        conn.close()


def _setup(
    monkeypatch,
    tmp_path: Path,
    *,
    enable_hard_delete: bool,
) -> TestClient:
    """Build a client with viewer / member / owner / operator
    keys configured in the new dict form. All four content
    keys land on ``scope=alice``; the operator key uses the
    locked ``"*"``."""
    data_root = tmp_path / "data"
    alice_root = data_root / "alice"
    alice_root.mkdir(parents=True)
    # Seed two rows so the happy-path hard delete has something
    # to remove and a sibling to leave intact.
    _seed_brain_memory(alice_root, ["mem_kill", "mem_keep"])

    monkeypatch.setenv("BMAM_DATA_ROOT", str(data_root))
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
        "vk": {"scope": "alice", "role": "viewer"},
        "mk": {"scope": "alice", "role": "member"},
        "ok": {"scope": "alice", "role": "owner"},
        "op": {"scope": "*",     "role": "operator"},
    }))
    if enable_hard_delete:
        monkeypatch.setenv("BMAM_ENABLE_HARD_DELETE_API", "1")
    else:
        monkeypatch.delenv("BMAM_ENABLE_HARD_DELETE_API", raising=False)
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    api_config._settings = None

    app = create_app()

    # Stub adapter so the soft-delete branch reaches a real
    # handler. We don't care what delete() returns for the
    # role-gate tests; True is the simplest "memory found and
    # hidden" outcome.
    stub = MagicMock()
    stub.delete = AsyncMock(return_value=True)
    set_adapter(stub)

    return TestClient(app)


def _delete(
    client: TestClient,
    memory_id: str,
    *,
    key: str,
    hard: bool = False,
    reason: str = "",
):
    params: dict[str, str] = {}
    if hard:
        params["hard"] = "true"
    if reason:
        params["reason"] = reason
    return client.delete(
        f"/v1/memories/{memory_id}",
        params=params,
        headers={"X-API-Key": key},
    )


# --------------------------------------------------------------------- #
# 1. Soft delete role gates                                             #
# --------------------------------------------------------------------- #

class TestSoftDeleteRoleGates:
    def test_viewer_soft_delete_denied(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = _delete(client, "mem_kill", key="vk")
        assert r.status_code == 403, r.text

    def test_member_soft_delete_allowed(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Member reaches the adapter and the stub returns True,
        # so the legacy soft-delete contract emits 200 with the
        # standard body.
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = _delete(client, "mem_kill", key="mk")
        assert r.status_code == 200, r.text

    def test_owner_soft_delete_allowed(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = _delete(client, "mem_kill", key="ok")
        assert r.status_code == 200, r.text

    def test_operator_soft_delete_denied(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Operator never touches scope content via API. Even
        # the reversible soft-delete is blocked at the dep
        # layer.
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = _delete(client, "mem_kill", key="op")
        assert r.status_code == 403, r.text


# --------------------------------------------------------------------- #
# 2. Hard delete role gates                                             #
# --------------------------------------------------------------------- #

class TestHardDeleteRoleGates:
    def test_viewer_hard_delete_denied(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=True)
        r = _delete(
            client, "mem_kill", key="vk", hard=True, reason="gdpr",
        )
        assert r.status_code == 403, r.text

    def test_member_hard_delete_denied_even_with_env_on(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Locked: members can soft-delete but NOT hard-delete.
        # Hard-delete is irreversible (modulo backups) and is
        # owner-grade — the user's GDPR right-to-be-forgotten
        # is not delegable to a member collaborator.
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=True)
        r = _delete(
            client, "mem_kill", key="mk", hard=True, reason="gdpr",
        )
        assert r.status_code == 403, r.text

    def test_operator_hard_delete_denied(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Operator's hard-delete path is the local CLI, not the
        # HTTP API. We deliberately do NOT add an admin-style
        # /v1/admin/hard_delete in v1 (see design §3).
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=True)
        r = _delete(
            client, "mem_kill", key="op", hard=True, reason="gdpr",
        )
        assert r.status_code == 403, r.text

    def test_owner_hard_delete_with_env_on_succeeds(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Both gates open: role=owner AND env=1. The handler
        # returns the structured CLI-shaped body unchanged
        # from the existing hard-delete contract.
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=True)
        r = _delete(
            client, "mem_kill", key="ok", hard=True, reason="gdpr",
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["target"] == {"kind": "memory_id", "id": "mem_kill"}
        assert body["scope"] == "alice"
        assert body["operator_reason"] == "gdpr"
        assert body["deleted_total"] >= 1
        assert body["tombstone_event_id"] is not None

    def test_owner_hard_delete_with_env_off_returns_403(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Owner passes the role gate but env gate fires. The
        # existing hard-delete contract names the env flag in
        # its detail message; preserve that for operator UX.
        client = _setup(monkeypatch, tmp_path, enable_hard_delete=False)
        r = _delete(
            client, "mem_kill", key="ok", hard=True, reason="gdpr",
        )
        assert r.status_code == 403, r.text
        assert (
            "enable_hard_delete_api"
            in r.json()["detail"].lower()
        )
