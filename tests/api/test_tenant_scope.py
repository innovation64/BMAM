"""Private-alpha tenant scope routing for the REST API."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app
from src.api.dependencies import set_adapter
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.brain import ProcessInputRequest
from src.api.tenant_scope import (
    ScopeAssignment,
    TenantScopeConfigError,
    parse_api_key_scopes,
    reset_current_scope_id,
    set_current_scope_id,
)


@dataclass
class _ProcessResult:
    response: str = "ok"
    routing_decision: Dict[str, Any] = field(default_factory=dict)
    agents_involved: List[str] = field(default_factory=list)
    memories_retrieved: List[Dict[str, Any]] = field(default_factory=list)
    memory_stored: bool = False
    processing_time: float = 0.01
    agent_logs: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    insights: Dict[str, Any] = field(default_factory=dict)
    success: bool = True
    error: Optional[str] = None
    activation_trace: Optional[List[Dict[str, Any]]] = None


class _LifecycleCoordinator:
    def __init__(self) -> None:
        self.memory_system = MagicMock()
        self.memory_system.db_manager = MagicMock()
        self._lifecycle_state = "wired"
        self._scope: Optional[str] = None
        self.attach_calls: list[str] = []
        self.stop_calls = 0
        self.start_calls = 0
        self.process_contexts: list[dict[str, Any]] = []

    def initialize_resources(self) -> None:
        self._lifecycle_state = "resources_ready"

    async def attach_state(self, scope: str) -> None:
        self.attach_calls.append(scope)
        self._scope = scope
        self._lifecycle_state = "attached"

    async def start(self) -> None:
        self.start_calls += 1
        self._lifecycle_state = "running"

    async def stop(self) -> None:
        self.stop_calls += 1
        self._lifecycle_state = "stopped"

    async def process_user_input(
        self, user_input: str, context: Dict[str, Any] | None = None
    ) -> _ProcessResult:
        _ = user_input
        self.process_contexts.append(dict(context or {}))
        return _ProcessResult()


@pytest.fixture(autouse=True)
def _reset_api_settings(monkeypatch):
    monkeypatch.delenv("BMAM_API_KEY", raising=False)
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
    api_config._settings = None
    token = set_current_scope_id("default")
    try:
        yield
    finally:
        reset_current_scope_id(token)
        api_config._settings = None


def test_parse_api_key_scopes_accepts_json_and_pair_forms():
    # Backwards-compat anchor: string-form values parse as
    # owner of the named scope (role-aware shape; new contract
    # locked in test_tenant_scope_roles.py).
    assert parse_api_key_scopes('{"secret-a": "alice"}') == {
        "secret-a": ScopeAssignment(scope="alice", role="owner"),
    }
    assert parse_api_key_scopes("k1=alice,k2=bob") == {
        "k1": ScopeAssignment(scope="alice", role="owner"),
        "k2": ScopeAssignment(scope="bob",   role="owner"),
    }


def test_parse_api_key_scopes_rejects_bad_scope_values():
    with pytest.raises(TenantScopeConfigError):
        parse_api_key_scopes("k1=../alice")


def test_route_auth_key_drives_scope_not_body_user_id(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", '{"secret": "tenant_a"}')
    api_config._settings = None

    coord = _LifecycleCoordinator()
    app = create_app()
    set_adapter(MiddlewareAdapter(coord))
    client = TestClient(app)

    resp = client.post(
        "/v1/brain/process/",
        headers={"X-API-Key": "secret"},
        json={"input": "hello", "user_id": "body_user"},
    )

    assert resp.status_code == 200
    assert coord.attach_calls == ["tenant_a"]
    assert coord.start_calls == 1
    assert coord.process_contexts[-1]["user_id"] == "tenant_a"


def test_route_rejects_unmapped_api_key(monkeypatch):
    monkeypatch.setenv("BMAM_API_KEY_SCOPES", '{"secret": "tenant_a"}')
    api_config._settings = None

    coord = _LifecycleCoordinator()
    app = create_app()
    set_adapter(MiddlewareAdapter(coord))
    client = TestClient(app)

    resp = client.post(
        "/v1/brain/process/",
        headers={"X-API-Key": "wrong"},
        json={"input": "hello"},
    )

    assert resp.status_code == 401
    assert coord.attach_calls == []


@pytest.mark.asyncio
async def test_adapter_reuses_scope_and_switches_by_stop_attach_start():
    coord = _LifecycleCoordinator()
    adapter = MiddlewareAdapter(coord)

    token = set_current_scope_id("alice")
    try:
        await adapter.process_input(ProcessInputRequest(input="one"))
    finally:
        reset_current_scope_id(token)

    token = set_current_scope_id("alice")
    try:
        await adapter.process_input(ProcessInputRequest(input="two"))
    finally:
        reset_current_scope_id(token)

    token = set_current_scope_id("bob")
    try:
        await adapter.process_input(ProcessInputRequest(input="three"))
    finally:
        reset_current_scope_id(token)

    assert coord.attach_calls == ["alice", "bob"]
    assert coord.stop_calls == 1
    assert coord.start_calls == 2
    assert [c["user_id"] for c in coord.process_contexts] == [
        "alice",
        "alice",
        "bob",
    ]
