"""Auto-pin embedding model on first memory write.

Closes the Phase 7 D3 known limitation
(``docs/bmam-2/07-per-tenant-llm.md``): without auto-pin,
a tenant could store memories using the operator's env
``EMBEDDING_MODEL``, then an operator could later PUT a
manifest with a different ``embedding_model`` — the
resolver's pin enforcement compares against the *manifest*
that wasn't there at index time, so the silent FAISS-
vector dim/semantic mismatch slips through.

This module's contract:

  - The ``MemoryEventBus.emit`` path calls a helper that, on
    the first observed event for a scope, writes a manifest
    that pins ``embedding_model`` to the current resolved
    value. ``embedding_locked=True``, ``embedding_locked_at``
    minted at that moment.

  - Idempotent per process: an in-memory cache of pinned
    scopes prevents re-running on subsequent events.

  - If a manifest already exists with ``embedding_model``
    set, auto-pin is a no-op — operator intent wins.

  - Auto-pin failures are caught and logged; an emit() call
    is NEVER turned into a failure by metadata bookkeeping.

Red until ``_auto_pin_embedding_for_scope`` (or whatever
the impl names it) is wired into ``MemoryEventBus.emit``.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _reset_auto_pin_cache(monkeypatch):
    """Each test starts with the auto-pin cache cleared so
    scope state from earlier tests doesn't leak through."""
    from src.coordination.memory_events import (
        _reset_auto_pin_cache_for_tests,
    )
    _reset_auto_pin_cache_for_tests()
    yield
    _reset_auto_pin_cache_for_tests()


def _setup_env(monkeypatch, tmp_path, embedding_model="text-embedding-3-small"):
    """Standard env: BMAM_DATA_ROOT + an EMBEDDING_MODEL the
    resolver will return."""
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EMBEDDING_MODEL", embedding_model)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-operator")
    monkeypatch.setenv("DEFAULT_MODEL", "gpt-4o-mini")
    monkeypatch.delenv("BMAM_API_KEY_SCOPES", raising=False)


def _emit_ingest(scope: str, content_text: str = "hi"):
    """Build + emit an INGEST event through a fresh bus."""
    from src.coordination.memory_events import (
        MemoryEventBus,
        MemoryEventLog,
        make_event,
    )
    from pathlib import Path
    data_root = Path(os.environ["BMAM_DATA_ROOT"])
    log_path = data_root / scope / "events" / "events.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    bus = MemoryEventBus()
    log = MemoryEventLog(path=log_path)
    bus.attach_log(log)
    try:
        bus.emit(make_event(
            type="INGEST",
            source="test",
            scope=scope,
            content={"text": content_text},
        ))
        bus.flush()
    finally:
        bus.detach_log()


# --------------------------------------------------------------------- #
# 1. First INGEST → manifest auto-pinned                                #
# --------------------------------------------------------------------- #

class TestAutoPinOnFirstWrite:
    def test_first_ingest_creates_pinned_manifest(
        self, monkeypatch, tmp_path,
    ):
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path)
        _emit_ingest("alice")
        # Resolver sees a manifest now, with embedding_locked=True.
        r = LLMConfigResolver(data_root=tmp_path)
        m = r.get_manifest("alice")
        assert m is not None
        assert m.embedding_model == "text-embedding-3-small"
        assert m.embedding_locked is True
        assert isinstance(m.embedding_locked_at, str)

    def test_pinned_model_matches_env(self, monkeypatch, tmp_path):
        # Operator's env EMBEDDING_MODEL is the lock value —
        # whatever model the embedder is about to use, that's
        # what gets recorded so future PUTs can't drift away.
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path, embedding_model="custom-embed-v9")
        _emit_ingest("alice")
        r = LLMConfigResolver(data_root=tmp_path)
        assert r.get_manifest("alice").embedding_model == (
            "custom-embed-v9"
        )

    def test_different_scopes_pin_independently(
        self, monkeypatch, tmp_path,
    ):
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path, embedding_model="model-a")
        _emit_ingest("alice")
        # Operator changes the env between scope onboardings —
        # bob locks the new model.
        monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
        _emit_ingest("bob")
        r = LLMConfigResolver(data_root=tmp_path)
        assert r.get_manifest("alice").embedding_model == "model-a"
        assert r.get_manifest("bob").embedding_model   == "model-b"


# --------------------------------------------------------------------- #
# 2. Idempotency                                                        #
# --------------------------------------------------------------------- #

class TestAutoPinIdempotent:
    def test_second_event_for_same_scope_no_churn(
        self, monkeypatch, tmp_path,
    ):
        # Second + Nth event for alice must NOT change the
        # manifest — locked_at must stay the original mint
        # timestamp.
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path)
        _emit_ingest("alice", "first")
        r = LLMConfigResolver(data_root=tmp_path)
        first_locked_at = r.get_manifest("alice").embedding_locked_at

        _emit_ingest("alice", "second")
        _emit_ingest("alice", "third")
        assert r.get_manifest("alice").embedding_locked_at == (
            first_locked_at
        )

    def test_explicit_manifest_is_respected(
        self, monkeypatch, tmp_path,
    ):
        # If operator pre-set the manifest (Phase 7 endpoint),
        # auto-pin must NOT overwrite it. Operator intent wins.
        from src.services.llm_config import (
            LLMConfigResolver,
            LLMManifest,
        )
        _setup_env(monkeypatch, tmp_path)
        r = LLMConfigResolver(data_root=tmp_path)
        r.put_manifest("alice", LLMManifest(
            api_key="sk-pre-existing",
            embedding_model="operator-chose-this",
        ))
        _emit_ingest("alice")
        m = r.get_manifest("alice")
        assert m.embedding_model == "operator-chose-this"
        assert m.api_key == "sk-pre-existing"


# --------------------------------------------------------------------- #
# 3. Failure isolation                                                  #
# --------------------------------------------------------------------- #

class TestAutoPinFailureIsolated:
    def test_emit_succeeds_even_if_pin_raises(
        self, monkeypatch, tmp_path,
    ):
        # If the pin path errors (e.g., bad data_root, file
        # permissions, etc), emit() must NOT raise. The event
        # is still written to the log; only the bookkeeping
        # is skipped.
        from src.coordination.memory_events import (
            _auto_pin_embedding_for_scope,
        )
        # Patch the helper to raise.
        original = _auto_pin_embedding_for_scope

        def boom(scope: str) -> None:
            raise RuntimeError("synthetic auto-pin failure")

        monkeypatch.setattr(
            "src.coordination.memory_events._auto_pin_embedding_for_scope",
            boom,
        )
        _setup_env(monkeypatch, tmp_path)
        # Should NOT raise.
        _emit_ingest("alice")
        # And the event still got written.
        log_path = tmp_path / "alice" / "events" / "events.jsonl"
        assert log_path.is_file()
        assert log_path.read_text("utf-8").strip().count("\n") == 0  # one line


# --------------------------------------------------------------------- #
# 4. Trigger gating                                                     #
# --------------------------------------------------------------------- #

class TestAutoPinTriggers:
    def test_extract_fact_alone_doesnt_pin(
        self, monkeypatch, tmp_path,
    ):
        # EXTRACT_FACT / EXTRACT_PREF / KG_TRIPLE / DELETE_TOMBSTONE
        # are derived events. They must not auto-pin a fresh
        # scope on their own — only INGEST / INGEST_TURN
        # represent "user content entered the system" and so
        # are the right trigger.
        from pathlib import Path
        from src.coordination.memory_events import (
            MemoryEventBus,
            MemoryEventLog,
            make_event,
        )
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path)
        data_root = Path(os.environ["BMAM_DATA_ROOT"])
        log_path = data_root / "alice" / "events" / "events.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        bus = MemoryEventBus()
        log = MemoryEventLog(path=log_path)
        bus.attach_log(log)
        try:
            bus.emit(make_event(
                type="EXTRACT_FACT",
                source="test",
                scope="alice",
                content={"fact": "x"},
            ))
            bus.flush()
        finally:
            bus.detach_log()
        # No manifest yet — alice has no real INGEST.
        r = LLMConfigResolver(data_root=tmp_path)
        assert r.get_manifest("alice") is None

    def test_ingest_turn_triggers_pin(self, monkeypatch, tmp_path):
        # INGEST_TURN is the "User+Assistant pair" variant of
        # INGEST. Both should trigger auto-pin.
        from pathlib import Path
        from src.coordination.memory_events import (
            MemoryEventBus,
            MemoryEventLog,
            make_event,
        )
        from src.services.llm_config import LLMConfigResolver
        _setup_env(monkeypatch, tmp_path)
        data_root = Path(os.environ["BMAM_DATA_ROOT"])
        log_path = data_root / "alice" / "events" / "events.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        bus = MemoryEventBus()
        log = MemoryEventLog(path=log_path)
        bus.attach_log(log)
        try:
            bus.emit(make_event(
                type="INGEST_TURN",
                source="test",
                scope="alice",
                content={"turn": "user said hi / asst replied"},
            ))
            bus.flush()
        finally:
            bus.detach_log()
        r = LLMConfigResolver(data_root=tmp_path)
        assert r.get_manifest("alice") is not None
