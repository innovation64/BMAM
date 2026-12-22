"""Phase 7.2 red tests — per-tenant LLM config resolver.

Locks the unit-layer contract for ``src.services.llm_config``,
covering the engineering defaults from
``docs/bmam-2/07-per-tenant-llm.md``:

  - D2 OpenAI-compatible only — one ResolvedLLMConfig shape;
    api_key may be None (local LLM).
  - D3 Embedding-model pin — once memory has been stored in
    a scope, PUT with a different embedding_model raises
    EmbeddingModelLocked (translated to 409 at the endpoint
    layer in Phase 7.5).
  - D5 Resolution order:
      file → operator's env scopes.llm → global env.
  - Q2 Per-scope JSON file at data/{scope}/llm_manifest.json.

Endpoint-layer red tests (role gates, privacy redaction,
GET/PUT/DELETE shapes) land in Phase 7.5; this file is
unit-layer only.

This file is RED until ``src/services/llm_config.py`` exists.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# --------------------------------------------------------------------- #
# 1. LLMManifest — pure schema                                          #
# --------------------------------------------------------------------- #

class TestLLMManifestSchema:
    def test_all_fields_optional_for_pure_fallback(self):
        """An empty manifest is valid — every field falls back
        to the operator's env. Equivalent to "this scope opts
        into per-scope override later, no overrides set yet."
        """
        from src.services.llm_config import LLMManifest
        m = LLMManifest()
        assert m.api_key is None
        assert m.base_url is None
        assert m.chat_model is None
        assert m.embedding_model is None
        assert m.embedding_locked is False
        assert m.embedding_locked_at is None

    def test_explicit_fields_round_trip(self):
        from src.services.llm_config import LLMManifest
        m = LLMManifest(
            api_key="sk-tenant",
            base_url="http://localhost:11434/v1",  # Ollama
            chat_model="llama-3.1-8b",
            embedding_model="nomic-embed-text",
        )
        assert m.api_key == "sk-tenant"
        assert m.base_url == "http://localhost:11434/v1"
        assert m.chat_model == "llama-3.1-8b"
        assert m.embedding_model == "nomic-embed-text"

    def test_to_dict_round_trip_via_json(self):
        # Locked: the on-disk representation must round-trip
        # losslessly. The endpoint layer reads/writes via this.
        from src.services.llm_config import LLMManifest
        m = LLMManifest(api_key="sk", chat_model="gpt-4o-mini")
        data = m.to_dict()
        round_tripped = LLMManifest.from_dict(data)
        assert round_tripped == m

    def test_to_dict_includes_lock_state(self):
        from src.services.llm_config import LLMManifest
        m = LLMManifest(
            embedding_model="text-embedding-3-small",
            embedding_locked=True,
            embedding_locked_at="2026-05-11T10:00:00Z",
        )
        data = m.to_dict()
        assert data["embedding_locked"] is True
        assert data["embedding_locked_at"] == "2026-05-11T10:00:00Z"


# --------------------------------------------------------------------- #
# 2. File I/O — manifest read / write / delete                          #
# --------------------------------------------------------------------- #

class TestManifestFileIO:
    def test_get_manifest_absent_returns_none(self, tmp_path):
        from src.services.llm_config import LLMConfigResolver
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        assert r.get_manifest("alice") is None

    def test_put_then_get_returns_same_manifest(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        original = LLMManifest(
            api_key="sk-alice",
            chat_model="gpt-4o-mini",
            embedding_model="text-embedding-3-small",
        )
        r.put_manifest("alice", original)
        loaded = r.get_manifest("alice")
        assert loaded == original

    def test_put_writes_to_canonical_path(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(api_key="sk"))
        # Locked: any other reader (CLI, future migration tool,
        # operator inspection) finds the file here.
        assert (tmp_path / "alice" / "llm_manifest.json").is_file()

    def test_put_creates_scope_dir_if_missing(self, tmp_path):
        # Operator may PUT before the scope has stored any
        # memories — scope dir might not exist yet.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        r.put_manifest("brand-new", LLMManifest(api_key="sk"))
        assert (
            tmp_path / "brand-new" / "llm_manifest.json"
        ).is_file()

    def test_put_atomic_no_partial_writes(self, tmp_path):
        # Locked: a crash mid-write must NOT leave a half-
        # written JSON file. Implementation should write to a
        # temp file then rename. Smoke test: after a successful
        # put, no .tmp / .partial files linger.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(api_key="sk"))
        scope_dir = tmp_path / "alice"
        stale = [
            p for p in scope_dir.iterdir()
            if p.name != "llm_manifest.json"
        ]
        assert stale == [], f"stray files after atomic put: {stale}"

    def test_delete_removes_file(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(api_key="sk"))
        r.delete_manifest("alice")
        assert r.get_manifest("alice") is None
        assert not (
            tmp_path / "alice" / "llm_manifest.json"
        ).exists()

    def test_delete_when_absent_is_no_op(self, tmp_path):
        # Idempotent — deleting a non-existent manifest must
        # not raise. The endpoint contract maps to 204 No
        # Content in that case (not 404), so the underlying
        # resolver call has to be safe to repeat.
        from src.services.llm_config import LLMConfigResolver
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.delete_manifest("alice")  # no exception


# --------------------------------------------------------------------- #
# 3. resolve() — resolution order                                       #
# --------------------------------------------------------------------- #

class TestResolveOrder:
    """File → env BMAM_API_KEY_SCOPES.llm → global env."""

    def test_global_env_only_when_no_file_no_scope_llm(
        self, tmp_path, monkeypatch,
    ):
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
        monkeypatch.setenv(
            "OPENAI_BASE_URL", "https://api.openai.com/v1",
        )
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        )
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        (tmp_path / "alice").mkdir()

        r = LLMConfigResolver(data_root=tmp_path)
        resolved = r.resolve("alice")
        assert resolved.api_key == "sk-operator"
        assert resolved.base_url == "https://api.openai.com/v1"
        assert resolved.chat_model == "gpt-4o-mini"
        assert resolved.embedding_model == "text-embedding-3-small"
        assert resolved.source == "global"

    def test_env_scopes_llm_overrides_global(
        self, tmp_path, monkeypatch,
    ):
        # BMAM_API_KEY_SCOPES carries an optional llm block per
        # scope (Q2-α fallback for env-only operators). When
        # set, it wins over global env but loses to a file.
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        )
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "key-a": {
                "scope": "alice", "role": "owner",
                "llm": {
                    "api_key":     "sk-alice-env",
                    "chat_model":  "gpt-4o",
                },
            },
        }))
        (tmp_path / "alice").mkdir()
        r = LLMConfigResolver(data_root=tmp_path)
        resolved = r.resolve("alice")
        assert resolved.api_key == "sk-alice-env"
        assert resolved.chat_model == "gpt-4o"
        # Fields not specified in the scope's llm block fall
        # through to global env.
        assert resolved.embedding_model == "text-embedding-3-small"
        assert resolved.source == "env_scopes"

    def test_file_overrides_env_scopes_and_global(
        self, tmp_path, monkeypatch,
    ):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        )
        monkeypatch.setenv("BMAM_API_KEY_SCOPES", json.dumps({
            "key-a": {
                "scope": "alice", "role": "owner",
                "llm": {"chat_model": "gpt-4o"},
            },
        }))
        (tmp_path / "alice").mkdir()
        r = LLMConfigResolver(data_root=tmp_path)
        r.put_manifest("alice", LLMManifest(
            api_key="sk-alice-file",
            base_url="http://localhost:11434/v1",
            chat_model="llama-3.1-8b",
            embedding_model="nomic-embed-text",
        ))
        resolved = r.resolve("alice")
        assert resolved.api_key == "sk-alice-file"
        assert resolved.base_url == "http://localhost:11434/v1"
        assert resolved.chat_model == "llama-3.1-8b"
        assert resolved.embedding_model == "nomic-embed-text"
        assert resolved.source == "file"

    def test_file_with_partial_fields_falls_through_for_unset(
        self, tmp_path, monkeypatch,
    ):
        # Manifest sets api_key only; everything else falls
        # back through env. Honest "I want my own key on the
        # operator's default model" use case.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
        monkeypatch.setenv(
            "OPENAI_BASE_URL", "https://api.openai.com/v1",
        )
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        )
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        (tmp_path / "alice").mkdir()
        r = LLMConfigResolver(data_root=tmp_path)
        r.put_manifest("alice", LLMManifest(api_key="sk-byok"))
        resolved = r.resolve("alice")
        assert resolved.api_key == "sk-byok"           # from file
        assert resolved.base_url == "https://api.openai.com/v1"  # global
        assert resolved.chat_model == "gpt-4o-mini"    # global
        assert resolved.embedding_model == "text-embedding-3-small"  # global
        # Source is "file" because the file participated, even
        # if it only filled one field.
        assert resolved.source == "file"


# --------------------------------------------------------------------- #
# 4. Embedding-model pin — D3                                           #
# --------------------------------------------------------------------- #

class TestEmbeddingModelPin:
    """Once memory has been stored in a scope, changing
    embedding_model via PUT raises EmbeddingModelLocked.
    Translated to 409 Conflict at the endpoint layer."""

    def test_no_memories_then_change_is_allowed(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        # No data/alice/events/ → no memories stored yet.
        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-large",
        ))
        assert (
            r.get_manifest("alice").embedding_model
            == "text-embedding-3-large"
        )

    def test_memories_present_then_same_embedding_is_allowed(
        self, tmp_path,
    ):
        # Idempotent set — same value, same lock. PUT with the
        # exact same embedding_model must succeed (it's the
        # common path for "operator updates chat_model only,
        # leaving embedding alone").
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
            chat_model="gpt-4o-mini",
        ))
        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",  # same
            chat_model="gpt-4o",                       # different OK
        ))
        m = r.get_manifest("alice")
        assert m.embedding_model == "text-embedding-3-small"
        assert m.chat_model == "gpt-4o"

    def test_memories_present_then_change_raises(self, tmp_path):
        from src.services.llm_config import (
            EmbeddingModelLocked,
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        with pytest.raises(EmbeddingModelLocked) as exc_info:
            r.put_manifest("alice", LLMManifest(
                embedding_model="text-embedding-3-large",
            ))
        # Locked: the exception carries the current + requested
        # values so the endpoint can serve a 409 body that
        # explains what to reindex.
        assert exc_info.value.scope == "alice"
        assert exc_info.value.current == "text-embedding-3-small"
        assert exc_info.value.requested == "text-embedding-3-large"

    def test_memories_present_then_clear_to_none_is_allowed(
        self, tmp_path,
    ):
        # PUT with embedding_model=None means "fall back to
        # env" — semantically the same model if env hasn't
        # changed. Only an EXPLICIT different value triggers
        # the lock. None means "leave the pin alone."
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        r.put_manifest("alice", LLMManifest(
            api_key="sk-changed",
            embedding_model=None,  # not specifying
        ))
        # Lock survives — embedding_model is preserved from
        # the prior manifest, even though caller sent None.
        m = r.get_manifest("alice")
        assert m.embedding_model == "text-embedding-3-small"
        assert m.api_key == "sk-changed"

    def test_has_memory_been_stored_signal(self, tmp_path):
        # The "memory presence" signal must match what the
        # storage layer actually does. Today (Phase 6 namespace
        # isolation locked) every scope write puts at least
        # one file under data/{scope}/events/. Empty dir =
        # no memories.
        from src.services.llm_config import LLMConfigResolver
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        assert r.has_memory_been_stored("alice") is False
        (tmp_path / "alice" / "events").mkdir()
        assert r.has_memory_been_stored("alice") is False
        (tmp_path / "alice" / "events" / "20260511.jsonl").write_text("{}\n")
        assert r.has_memory_been_stored("alice") is True


# --------------------------------------------------------------------- #
# 5. ResolvedLLMConfig — load-bearing shape                             #
# --------------------------------------------------------------------- #

class TestResolvedLLMConfigShape:
    def test_resolved_carries_source_field(
        self, tmp_path, monkeypatch,
    ):
        # The source field ("file" | "env_scopes" | "global")
        # is load-bearing for the per-scope spend block on
        # ops-status (Phase 7.6) — it's how we detect BYOK
        # versus operator-paid for the spend_usd=null logic.
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        )
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)

        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        resolved = r.resolve("alice")
        assert resolved.source in (
            "file", "env_scopes", "global",
        )

    def test_resolved_api_key_may_be_none(
        self, tmp_path, monkeypatch,
    ):
        # Local Ollama use case — no key needed. Resolver
        # must NOT invent a placeholder. The downstream
        # AsyncOpenAI client construction is what decides
        # whether a None key is acceptable for the target.
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        monkeypatch.setenv("DEFAULT_MODEL", "llama-3.1-8b")
        monkeypatch.setenv("EMBEDDING_MODEL", "nomic-embed-text")
        monkeypatch.setenv(
            "OPENAI_BASE_URL", "http://localhost:11434/v1",
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        resolved = r.resolve("alice")
        assert resolved.api_key is None
        assert resolved.chat_model == "llama-3.1-8b"
        assert resolved.embedding_model == "nomic-embed-text"
        assert resolved.base_url == "http://localhost:11434/v1"


# --------------------------------------------------------------------- #
# 6. embedding_locked flag — follow-up to self-review #1                #
# --------------------------------------------------------------------- #

class TestEmbeddingLockedFlag:
    """The ``embedding_locked`` / ``embedding_locked_at``
    fields on LLMManifest must be authoritative — flipped to
    True by ``put_manifest`` when an effective pin exists
    AND memories have been stored. Before this fix they
    were dead state (defined, surfaced on GET, never
    actually set).
    """

    def test_lock_false_before_memory_stored(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        m = r.get_manifest("alice")
        # Pin isn't enforced yet — no memories. Honest report.
        assert m.embedding_locked is False
        assert m.embedding_locked_at is None

    def test_lock_true_after_memory_stored(self, tmp_path):
        import re
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        m = r.get_manifest("alice")
        assert m.embedding_locked is True
        # ISO8601 UTC, Z suffix — matches the doc example.
        assert isinstance(m.embedding_locked_at, str)
        assert re.match(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}.*Z$",
            m.embedding_locked_at,
        ), m.embedding_locked_at

    def test_locked_at_preserved_across_idempotent_puts(
        self, tmp_path,
    ):
        # Re-PUT with the same embedding_model must NOT
        # reset the lock timestamp — that timestamp is
        # forensic evidence ("when did this scope get
        # pinned?") and would lose meaning if it tracked
        # the latest PUT.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        first = r.get_manifest("alice").embedding_locked_at
        assert first is not None

        # Re-PUT with chat_model change (common path) —
        # embedding still same.
        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
            chat_model="gpt-4o",
        ))
        second = r.get_manifest("alice").embedding_locked_at
        assert second == first

    def test_lock_true_when_pin_inherited_via_none(
        self, tmp_path,
    ):
        # PUT with embedding_model=None pin-preserves from
        # current. After memory presence + pin preservation,
        # the lock flag must still be True — the pin is
        # effectively in force.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        scope = tmp_path / "alice"
        (scope / "events").mkdir(parents=True)
        (scope / "events" / "20260511.jsonl").write_text("{}\n")

        r.put_manifest("alice", LLMManifest(
            embedding_model="text-embedding-3-small",
        ))
        r.put_manifest("alice", LLMManifest(
            api_key="sk-changed",
            embedding_model=None,  # inherit
        ))
        m = r.get_manifest("alice")
        assert m.embedding_locked is True
        assert m.embedding_model == "text-embedding-3-small"


# --------------------------------------------------------------------- #
# 7. quota_usd_daily — Phase 8.3 manifest field                         #
# --------------------------------------------------------------------- #

class TestQuotaField:
    """Locks the manifest schema extension from
    ``docs/bmam-2/08-quota.md`` §D2/D5: a per-scope daily
    USD ceiling. None means "unlimited"."""

    def test_default_is_none(self):
        from src.services.llm_config import LLMManifest
        m = LLMManifest()
        assert m.quota_usd_daily is None

    def test_explicit_value_round_trips(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(quota_usd_daily=5.00))
        m = r.get_manifest("alice")
        assert m.quota_usd_daily == 5.00

    def test_resolved_carries_quota(self, tmp_path, monkeypatch):
        # ResolvedLLMConfig surfaces quota so downstream
        # enforcement code reads it from the same place as
        # api_key/base_url/model.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        monkeypatch.delenv("BMAM_DEFAULT_QUOTA_USD_DAILY", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(quota_usd_daily=2.50))
        resolved = r.resolve("alice")
        assert resolved.quota_usd_daily == 2.50

    def test_resolved_quota_falls_back_to_env_default(
        self, tmp_path, monkeypatch,
    ):
        # BMAM_DEFAULT_QUOTA_USD_DAILY env provides a
        # process-wide default for scopes that don't set
        # their own.
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.setenv("BMAM_DEFAULT_QUOTA_USD_DAILY", "10.00")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        # No manifest at all → env default flows through.
        resolved = r.resolve("alice")
        assert resolved.quota_usd_daily == 10.00

    def test_resolved_quota_none_when_no_config(
        self, tmp_path, monkeypatch,
    ):
        # No manifest, no env default → None = unlimited
        # (explicit opt-in semantics).
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        monkeypatch.delenv("BMAM_DEFAULT_QUOTA_USD_DAILY", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        resolved = r.resolve("alice")
        assert resolved.quota_usd_daily is None

    def test_file_quota_overrides_env_default(
        self, tmp_path, monkeypatch,
    ):
        # Per-scope file beats env default. Operator can
        # carve a tighter (or looser) budget for one tenant.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.setenv("BMAM_DEFAULT_QUOTA_USD_DAILY", "10.00")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(quota_usd_daily=1.00))
        assert r.resolve("alice").quota_usd_daily == 1.00


# --------------------------------------------------------------------- #
# 8. rate_limit_per_minute — per-scope HTTP throttle override            #
# --------------------------------------------------------------------- #

class TestRateLimitField:
    """Locks the manifest schema extension for per-scope HTTP
    rate-limit override. None = use the global env default
    (``rate_limit_per_minute`` from APISettings). The auth dep
    consults this on every authenticated request."""

    def test_default_is_none(self):
        from src.services.llm_config import LLMManifest
        m = LLMManifest()
        assert m.rate_limit_per_minute is None

    def test_explicit_value_round_trips(self, tmp_path):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(rate_limit_per_minute=30))
        m = r.get_manifest("alice")
        assert m.rate_limit_per_minute == 30

    def test_resolved_carries_rate_limit(
        self, tmp_path, monkeypatch,
    ):
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        r.put_manifest("alice", LLMManifest(rate_limit_per_minute=15))
        assert r.resolve("alice").rate_limit_per_minute == 15

    def test_resolved_rate_limit_none_when_unset(
        self, tmp_path, monkeypatch,
    ):
        # No manifest, no env override → None signals "use
        # the auth-layer default" (APISettings.rate_limit_per_
        # minute, not the resolver's concern).
        from src.services.llm_config import LLMConfigResolver
        monkeypatch.setenv("OPENAI_API_KEY", "sk")
        monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)
        r = LLMConfigResolver(data_root=tmp_path)
        (tmp_path / "alice").mkdir()
        assert r.resolve("alice").rate_limit_per_minute is None
