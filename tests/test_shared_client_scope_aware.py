"""Phase 7.4 red tests — scope-aware SharedOpenAIClientManager.

Locks the contract from
``docs/bmam-2/07-per-tenant-llm.md`` §Phase 7.4:

  - ``get_chat_client(scope=...)`` resolves config via
    LLMConfigResolver and constructs the AsyncOpenAI client
    from the resolved api_key / base_url / model fields.
  - Caching is per-scope. Same scope → same instance; new
    scope → fresh instance.
  - Scope source priority:
      1. explicit ``scope=`` arg (test-friendly hook)
      2. ``current_scope_id()`` ContextVar (per-request)
      3. literal ``"default"`` fallback for non-API code paths
  - ``invalidate_scope(scope)`` drops one scope's clients.
  - ``reset_clients()`` (existing API) drops everything —
    matches the spirit of the old singleton reset.
  - ``get_embedding_client(scope=...)`` mirrors the chat side.

These tests run WITHOUT network — they monkeypatch
``AsyncOpenAI`` to a fake that records its construction
kwargs. The actual SDK is never invoked.

Red until the manager is rewritten in Phase 7.4 impl.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest


# --------------------------------------------------------------------- #
# Fake AsyncOpenAI — records what it was constructed with               #
# --------------------------------------------------------------------- #

class _FakeAsyncOpenAI:
    """Records constructor args; provides the surface
    ``instrument_client`` patches so the wrapping doesn't
    explode."""

    instances: list["_FakeAsyncOpenAI"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.init_kwargs = kwargs
        _FakeAsyncOpenAI.instances.append(self)
        # Shape needed by instrument_client — must have
        # chat.completions.create and embeddings.create as
        # attrs to be monkey-patched.
        self.chat = _Namespace()
        self.chat.completions = _Methods()
        self.embeddings = _Methods()

    @classmethod
    def reset(cls) -> None:
        cls.instances = []


class _Namespace:
    pass


class _Methods:
    async def create(self, **kwargs):
        raise AssertionError(
            "tests must not actually call the LLM — "
            "this fake's .create was invoked"
        )


@pytest.fixture(autouse=True)
def _reset_manager_and_fakes(monkeypatch):
    """Each test starts with a clean manager + fresh fake
    AsyncOpenAI record. ContextVar reset too."""

    # Patch AsyncOpenAI in the module under test.
    monkeypatch.setattr(
        "src.services.shared_openai_client.AsyncOpenAI",
        _FakeAsyncOpenAI,
    )
    _FakeAsyncOpenAI.reset()

    # Drop singleton state so each test gets a clean manager.
    from src.services.shared_openai_client import (
        SharedOpenAIClientManager,
    )
    SharedOpenAIClientManager._reset_for_tests()

    yield

    SharedOpenAIClientManager._reset_for_tests()
    _FakeAsyncOpenAI.reset()


def _set_global_env(monkeypatch, tmp_path: Path, **overrides) -> None:
    """Operator env baseline. Tests override individual
    fields as needed."""
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path / "data"))
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setenv("OPENAI_API_KEY",  overrides.get("OPENAI_API_KEY", "sk-operator"))
    monkeypatch.setenv("OPENAI_BASE_URL", overrides.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    monkeypatch.setenv("DEFAULT_MODEL",   overrides.get("DEFAULT_MODEL", "gpt-4o-mini"))
    monkeypatch.setenv("EMBEDDING_MODEL", overrides.get("EMBEDDING_MODEL", "text-embedding-3-small"))
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)


def _write_manifest(tmp_path: Path, scope: str, **fields) -> None:
    """Drop a manifest at the canonical resolver path."""
    scope_dir = tmp_path / "data" / scope
    scope_dir.mkdir(parents=True, exist_ok=True)
    (scope_dir / "llm_manifest.json").write_text(
        json.dumps({
            "api_key": fields.get("api_key"),
            "base_url": fields.get("base_url"),
            "chat_model": fields.get("chat_model"),
            "embedding_model": fields.get("embedding_model"),
            "embedding_locked": fields.get("embedding_locked", False),
            "embedding_locked_at": fields.get("embedding_locked_at"),
        }),
        encoding="utf-8",
    )


# --------------------------------------------------------------------- #
# 1. Fallback — no manifest → operator env config                       #
# --------------------------------------------------------------------- #

class TestFallbackToOperatorEnv:
    @pytest.mark.asyncio
    async def test_no_manifest_uses_operator_env(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        await shared_client_manager.get_chat_client(scope="alice")
        # Exactly one client constructed with operator's key.
        assert len(_FakeAsyncOpenAI.instances) == 1
        constructed = _FakeAsyncOpenAI.instances[0]
        assert constructed.init_kwargs["api_key"] == "sk-operator"


# --------------------------------------------------------------------- #
# 2. Per-scope resolution                                               #
# --------------------------------------------------------------------- #

class TestPerScopeConstruction:
    @pytest.mark.asyncio
    async def test_manifest_drives_client_kwargs(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(
            tmp_path, "alice",
            api_key="sk-alice-byok",
            base_url="http://localhost:11434/v1",
        )
        await shared_client_manager.get_chat_client(scope="alice")
        constructed = _FakeAsyncOpenAI.instances[-1]
        assert constructed.init_kwargs["api_key"]  == "sk-alice-byok"
        assert constructed.init_kwargs["base_url"] == (
            "http://localhost:11434/v1"
        )

    @pytest.mark.asyncio
    async def test_same_scope_returns_cached_instance(
        self, monkeypatch, tmp_path,
    ):
        # Caching is load-bearing — without it every LLM call
        # constructs a fresh client + a fresh httpx pool.
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        c1 = await shared_client_manager.get_chat_client(scope="alice")
        c2 = await shared_client_manager.get_chat_client(scope="alice")
        assert c1 is c2
        # Only one underlying AsyncOpenAI construction.
        assert len(_FakeAsyncOpenAI.instances) == 1

    @pytest.mark.asyncio
    async def test_different_scopes_different_instances(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice")
        _write_manifest(tmp_path, "bob",   api_key="sk-bob")
        c_alice = await shared_client_manager.get_chat_client(scope="alice")
        c_bob   = await shared_client_manager.get_chat_client(scope="bob")
        assert c_alice is not c_bob
        # Two underlying constructions, distinct api_keys.
        keys = sorted(
            inst.init_kwargs["api_key"]
            for inst in _FakeAsyncOpenAI.instances
        )
        assert keys == ["sk-alice", "sk-bob"]


# --------------------------------------------------------------------- #
# 3. Scope source priority                                              #
# --------------------------------------------------------------------- #

class TestScopeSourcePriority:
    @pytest.mark.asyncio
    async def test_explicit_scope_wins_over_contextvar(
        self, monkeypatch, tmp_path,
    ):
        from src.api.tenant_scope import set_current_scope_id
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice")
        _write_manifest(tmp_path, "bob",   api_key="sk-bob")
        # ContextVar says alice, but explicit arg says bob.
        token = set_current_scope_id("alice")
        try:
            await shared_client_manager.get_chat_client(scope="bob")
        finally:
            from src.api.tenant_scope import reset_current_scope_id
            reset_current_scope_id(token)
        # The constructed key reflects the EXPLICIT arg.
        assert _FakeAsyncOpenAI.instances[-1].init_kwargs[
            "api_key"
        ] == "sk-bob"

    @pytest.mark.asyncio
    async def test_contextvar_used_when_no_explicit_scope(
        self, monkeypatch, tmp_path,
    ):
        from src.api.tenant_scope import (
            reset_current_scope_id,
            set_current_scope_id,
        )
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice")
        token = set_current_scope_id("alice")
        try:
            await shared_client_manager.get_chat_client()
        finally:
            reset_current_scope_id(token)
        assert _FakeAsyncOpenAI.instances[-1].init_kwargs[
            "api_key"
        ] == "sk-alice"

    @pytest.mark.asyncio
    async def test_default_fallback_when_no_contextvar_no_arg(
        self, monkeypatch, tmp_path,
    ):
        # Benchmarks, CLI, background tasks — contextvar is
        # the default ("default"). No-arg call must still
        # work; resolves against "default" scope (no
        # manifest → operator env).
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        await shared_client_manager.get_chat_client()
        assert _FakeAsyncOpenAI.instances[-1].init_kwargs[
            "api_key"
        ] == "sk-operator"


# --------------------------------------------------------------------- #
# 4. Invalidation                                                       #
# --------------------------------------------------------------------- #

class TestInvalidation:
    @pytest.mark.asyncio
    async def test_invalidate_scope_drops_cached_client(
        self, monkeypatch, tmp_path,
    ):
        # When the PUT endpoint changes a scope's manifest,
        # it calls invalidate_scope() so the next LLM call
        # constructs a fresh client with the new config.
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice-v1")

        c1 = await shared_client_manager.get_chat_client(scope="alice")

        # Operator changes the manifest.
        _write_manifest(tmp_path, "alice", api_key="sk-alice-v2")
        shared_client_manager.invalidate_scope("alice")

        c2 = await shared_client_manager.get_chat_client(scope="alice")
        assert c1 is not c2
        # The fresh client carries the NEW key.
        assert c2.init_kwargs["api_key"] == "sk-alice-v2"

    @pytest.mark.asyncio
    async def test_invalidate_one_scope_keeps_others(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice")
        _write_manifest(tmp_path, "bob",   api_key="sk-bob")
        c_alice_before = await shared_client_manager.get_chat_client(scope="alice")
        c_bob_before   = await shared_client_manager.get_chat_client(scope="bob")

        shared_client_manager.invalidate_scope("alice")

        c_alice_after = await shared_client_manager.get_chat_client(scope="alice")
        c_bob_after   = await shared_client_manager.get_chat_client(scope="bob")
        assert c_alice_after is not c_alice_before   # invalidated
        assert c_bob_after   is     c_bob_before     # untouched

    @pytest.mark.asyncio
    async def test_invalidate_unknown_scope_no_op(
        self, monkeypatch, tmp_path,
    ):
        # Idempotent — invalidating a scope we never cached
        # must not raise. PUT for a fresh scope is the common
        # path that triggers this.
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        shared_client_manager.invalidate_scope("never-seen")
        # no exception


# --------------------------------------------------------------------- #
# 5. reset_clients drops everything                                     #
# --------------------------------------------------------------------- #

class TestResetClients:
    @pytest.mark.asyncio
    async def test_reset_clients_drops_all_scopes(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(tmp_path, "alice", api_key="sk-alice")
        _write_manifest(tmp_path, "bob",   api_key="sk-bob")

        await shared_client_manager.get_chat_client(scope="alice")
        await shared_client_manager.get_chat_client(scope="bob")
        # Two clients cached.

        shared_client_manager.reset_clients()

        await shared_client_manager.get_chat_client(scope="alice")
        await shared_client_manager.get_chat_client(scope="bob")
        # Four constructions total: 2 before reset + 2 after.
        assert len(_FakeAsyncOpenAI.instances) == 4


# --------------------------------------------------------------------- #
# 6. Embedding client mirrors chat client                               #
# --------------------------------------------------------------------- #

class TestEmbeddingClientScopeAware:
    @pytest.mark.asyncio
    async def test_embedding_client_uses_per_scope_config(
        self, monkeypatch, tmp_path,
    ):
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        _write_manifest(
            tmp_path, "alice",
            api_key="sk-alice",
            base_url="http://localhost:11434/v1",
        )
        await shared_client_manager.get_embedding_client(scope="alice")
        # Same construction kwargs as the chat path —
        # AsyncOpenAI is a single client class; chat/embed
        # are just methods on it.
        assert _FakeAsyncOpenAI.instances[-1].init_kwargs[
            "api_key"
        ] == "sk-alice"

    @pytest.mark.asyncio
    async def test_chat_and_embed_caches_are_separate(
        self, monkeypatch, tmp_path,
    ):
        # Chat and embedding clients are constructed
        # separately (different httpx pools, different
        # circuit-breaker scope). Invalidating one must NOT
        # drop the other.
        from src.services.shared_openai_client import (
            shared_client_manager,
        )
        _set_global_env(monkeypatch, tmp_path)
        chat  = await shared_client_manager.get_chat_client(scope="alice")
        embed = await shared_client_manager.get_embedding_client(scope="alice")
        # Two AsyncOpenAI instances — one per role.
        assert chat is not embed
        assert len(_FakeAsyncOpenAI.instances) == 2
