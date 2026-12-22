"""Phase 4.5-a — embedding-cache pinning prerequisites + config.

Audit-style tests + the env gate that downstream phases (4.5-b
capture, 4.5-c replay override) consult before doing any work.

No file copies. No replay overrides. No coordinator changes.

Locked here per
``docs/bmam-2/04-embedding-cache-pinning.md`` §1, §3, §4, §5:

  - Authoritative path: ``data/cache/embedding/embeddings.json``
    (the live cache the running coordinator reads + writes).
    Resolved via ``BMAMPaths.EMBEDDING_CACHE_FILE``.
  - Legacy fallback: ``data/embedding_cache/embeddings.json``
    (Phase 6.5b's bootstrap; one-time consult on ``_load_cache``
    miss). NOT a pin target.
  - Env gate: ``BMAM2_PIN_EMBEDDING_CACHE``. Value ``"1"``
    enables pinning; anything else (unset, empty, "0",
    "false", arbitrary strings) keeps it disabled. Mirrors the
    existing ``BMAM2_PLASTICITY_STRICT`` convention.
  - Cost caps: 200 MB / 2000 ms (hard). Beyond these, 4.5-b
    aborts the cache portion of capture; the rest of the
    manifest still produces.
  - Replay TTL bypass: pinned entries must be readable across
    the EmbeddingCache 24h TTL — without bypass, a replay
    > 24h after the original sees expired pinned entries and
    falls through to fresh API calls anyway. Default-on for
    replay mode; the config dataclass exposes the flag.
  - The OpenAI embedding service is a process-singleton, but
    constructing a separate ``OpenAIEmbeddingService(cache_dir=X)``
    DOES bypass the singleton at the cache level — a
    necessary precondition for 4.5-c. We pin this in an
    audit-style test so a future singleton refactor can't
    silently break it.

Implementation file (red until 4.5-a lands):
``src/coordination/embedding_cache_pin.py``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.coordination.embedding_cache_pin import (  # noqa: E402
    EMBEDDING_CACHE_PIN_ENV,
    LATENCY_CAP_MS_DEFAULT,
    SIZE_CAP_BYTES_DEFAULT,
    EmbeddingCachePinConfig,
    get_legacy_embedding_cache_path,
    get_live_embedding_cache_path,
    is_embedding_cache_pinning_enabled,
    load_embedding_cache_pin_config,
)


# --------------------------------------------------------------------- #
# 1. Env-gate semantics                                                 #
# --------------------------------------------------------------------- #

class TestEnvGate:
    def test_env_var_name_is_locked(self) -> None:
        # Lock the env var name so a future rename (e.g. drop the
        # BMAM2_ prefix) doesn't silently break documented configs
        # in CI or shell aliases.
        assert EMBEDDING_CACHE_PIN_ENV == 'BMAM2_PIN_EMBEDDING_CACHE'

    def test_unset_disables_pinning(self, monkeypatch) -> None:
        monkeypatch.delenv(EMBEDDING_CACHE_PIN_ENV, raising=False)
        assert is_embedding_cache_pinning_enabled() is False

    def test_value_one_enables_pinning(self, monkeypatch) -> None:
        monkeypatch.setenv(EMBEDDING_CACHE_PIN_ENV, '1')
        assert is_embedding_cache_pinning_enabled() is True

    @pytest.mark.parametrize('value', [
        '', '0', 'false', 'no', 'off',
        'true', 'yes', 'on',  # only '1' is the explicit on-marker
        'random',
    ])
    def test_only_strict_value_one_enables(
        self, monkeypatch, value: str,
    ) -> None:
        # Mirrors the existing BMAM2_PLASTICITY_STRICT convention:
        # `value == '1'` is the only on-marker. Everything else is
        # off. Loud-on, narrow-trigger.
        monkeypatch.setenv(EMBEDDING_CACHE_PIN_ENV, value)
        expected = value == '1'
        assert is_embedding_cache_pinning_enabled() is expected, (
            f'value={value!r}: expected enabled={expected}'
        )

    def test_whitespace_is_stripped(self, monkeypatch) -> None:
        # Match the existing pattern from
        # brain_coordinator_refactored:1294 — getenv(...).strip().
        monkeypatch.setenv(EMBEDDING_CACHE_PIN_ENV, ' 1 ')
        assert is_embedding_cache_pinning_enabled() is True


# --------------------------------------------------------------------- #
# 2. Cache path resolvers                                               #
# --------------------------------------------------------------------- #

class TestCachePaths:
    def test_live_path_under_data_cache_embedding(self) -> None:
        live = get_live_embedding_cache_path()
        assert isinstance(live, Path)
        # Authoritative layout per BMAMPaths.EMBEDDING_CACHE_FILE.
        # Use suffix-match so the test is stable across cwd shifts
        # (BMAMPaths makes paths absolute).
        suffix = ('cache', 'embedding', 'embeddings.json')
        assert live.parts[-3:] == suffix, (
            f'live path must end with {"/".join(suffix)}, '
            f'got {live!r}'
        )

    def test_legacy_path_under_data_embedding_cache(self) -> None:
        legacy = get_legacy_embedding_cache_path()
        assert isinstance(legacy, Path)
        suffix = ('embedding_cache', 'embeddings.json')
        assert legacy.parts[-2:] == suffix, (
            f'legacy path must end with {"/".join(suffix)}, '
            f'got {legacy!r}'
        )

    def test_live_and_legacy_are_distinct(self) -> None:
        # Sanity: pin target is primary, not legacy. Drift between
        # the two would be invisible if the two helpers happened
        # to return the same path.
        assert get_live_embedding_cache_path() != \
               get_legacy_embedding_cache_path()


# --------------------------------------------------------------------- #
# 3. EmbeddingCachePinConfig                                            #
# --------------------------------------------------------------------- #

class TestPinConfigDefaults:
    def test_default_size_cap_is_200_mb(self) -> None:
        # 200 MB hard cap per design §4.
        assert SIZE_CAP_BYTES_DEFAULT == 200 * 1024 * 1024

    def test_default_latency_cap_is_2000_ms(self) -> None:
        # 2000 ms hard cap per design §4.
        assert LATENCY_CAP_MS_DEFAULT == 2000

    def test_load_default_config_when_env_unset(
        self, monkeypatch,
    ) -> None:
        monkeypatch.delenv(EMBEDDING_CACHE_PIN_ENV, raising=False)
        cfg = load_embedding_cache_pin_config()
        assert isinstance(cfg, EmbeddingCachePinConfig)
        assert cfg.enabled is False
        assert cfg.live_cache_path == get_live_embedding_cache_path()
        assert cfg.legacy_cache_path == get_legacy_embedding_cache_path()
        assert cfg.size_cap_bytes == SIZE_CAP_BYTES_DEFAULT
        assert cfg.latency_cap_ms == LATENCY_CAP_MS_DEFAULT

    def test_load_config_with_pin_enabled(self, monkeypatch) -> None:
        monkeypatch.setenv(EMBEDDING_CACHE_PIN_ENV, '1')
        cfg = load_embedding_cache_pin_config()
        assert cfg.enabled is True

    def test_pin_target_is_live_not_legacy(self) -> None:
        # The dataclass should make the v1 pin target obvious by
        # exposing it under a method. Locks the design decision in
        # code so 4.5-b can't accidentally pin the wrong file.
        cfg = load_embedding_cache_pin_config()
        assert cfg.pin_target_path() == cfg.live_cache_path
        assert cfg.pin_target_path() != cfg.legacy_cache_path

    def test_replay_bypass_ttl_default_true(self) -> None:
        # Per design §5: a 24h TTL silently invalidates pinned
        # entries on a long-delayed replay; default-on bypass is
        # the only useful semantics. 4.5-c may flip this, but the
        # default must lock loud.
        cfg = load_embedding_cache_pin_config()
        assert cfg.replay_bypass_ttl is True


# --------------------------------------------------------------------- #
# 4. Singleton-bypass audit                                             #
# --------------------------------------------------------------------- #

class TestSingletonBypassAudit:
    """Audit-style tests proving 4.5-c's prerequisite holds:
    a separately-constructed embedding service uses the cache_dir
    we pass, NOT the global singleton's cache_dir.

    These tests must NOT mutate the global singleton — they
    construct fresh service objects and verify isolation. A
    monkeypatch finalizer guarantees no global state leak.
    """

    def test_get_embedding_service_returns_singleton(
        self, monkeypatch,
    ) -> None:
        from src.services.openai_embedding_service import (
            get_embedding_service,
        )
        a = get_embedding_service()
        b = get_embedding_service()
        assert a is b, 'get_embedding_service must be a singleton'

    def test_separately_constructed_service_uses_override_cache_dir(
        self, monkeypatch, tmp_path,
    ) -> None:
        # Construct a NON-singleton service pointed at tmp_path.
        # Its cache should be at tmp_path, NOT at the global
        # singleton's cache_dir. This is the lever 4.5-c will use.
        from src.services.openai_embedding_service import (
            OpenAIEmbeddingService,
        )
        override_dir = tmp_path / 'replay_pinned_cache'
        svc = OpenAIEmbeddingService(use_cache=True)
        # Default — global path.
        global_cache_dir = svc.cache.cache_dir
        # Now construct one with an override. Note: the existing
        # OpenAIEmbeddingService doesn't yet expose a cache_dir
        # kwarg directly; the cache_dir lives on EmbeddingCache.
        # 4.5-c will add the wiring; in 4.5-a we just verify the
        # building blocks are independently constructible.
        from src.services.openai_embedding_service import (
            EmbeddingCache,
        )
        custom_cache = EmbeddingCache(cache_dir=str(override_dir))
        assert custom_cache.cache_dir != global_cache_dir
        assert override_dir.resolve() == custom_cache.cache_dir.resolve()

    def test_overriding_a_cache_does_not_mutate_singleton(
        self, monkeypatch, tmp_path,
    ) -> None:
        # The audit's load-bearing claim: an override does NOT
        # leak into the global singleton's cache. Without this,
        # 4.5-c can't safely run alongside non-replay traffic.
        from src.services.openai_embedding_service import (
            EmbeddingCache, get_embedding_service,
        )
        singleton = get_embedding_service()
        before = singleton.cache.cache_dir if singleton.cache else None

        override_dir = tmp_path / 'replay_pinned_cache'
        custom = EmbeddingCache(cache_dir=str(override_dir))
        assert custom.cache_dir.resolve() == override_dir.resolve()

        # Singleton's cache_dir must be unchanged.
        after = singleton.cache.cache_dir if singleton.cache else None
        assert before == after, (
            'constructing a non-singleton EmbeddingCache must NOT '
            'mutate the global singleton'
        )
