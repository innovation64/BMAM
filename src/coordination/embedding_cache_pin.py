"""BMAM-2 Phase 4.5-a — embedding-cache pinning prerequisites + config.

Schema-only. No file copies. No replay overrides. No coordinator
changes. Phase 4.5-b consumes this config to gate capture; Phase
4.5-c consumes it to drive the replay-side cache_dir override.

Locked here per ``docs/bmam-2/04-embedding-cache-pinning.md``:

  - The env gate ``BMAM2_PIN_EMBEDDING_CACHE`` is the single
    on/off switch for the whole pipeline. Default off.
  - The pin target is the **live** cache file
    (``data/cache/embedding/embeddings.json`` via
    ``BMAMPaths.EMBEDDING_CACHE_FILE``), NOT the legacy 78 MB
    fallback at ``data/embedding_cache/embeddings.json``.
  - Hard caps: 200 MB / 2000 ms (4.5-b aborts the cache portion
    of capture beyond these; the rest of the manifest still
    produces).
  - The config exposes ``replay_bypass_ttl`` so 4.5-c can pass
    pinned entries through the EmbeddingCache 24h-TTL gate
    during replay. Default-on — see §5 of the design doc.

Convention for the env value mirrors the existing
``BMAM2_PLASTICITY_STRICT`` pattern (``brain_coordinator_refactored.py:1294``):
strict equality with ``'1'`` after ``.strip()``. Loud-on,
narrow-trigger.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ..utils.paths import BMAMPaths


# --------------------------------------------------------------------- #
# Env gate                                                              #
# --------------------------------------------------------------------- #

EMBEDDING_CACHE_PIN_ENV = 'BMAM2_PIN_EMBEDDING_CACHE'


def is_embedding_cache_pinning_enabled() -> bool:
    """Is the embedding-cache pin opt-in env gate set?

    Mirror of ``BMAM2_PLASTICITY_STRICT`` semantics: only the
    literal string ``'1'`` (after ``.strip()``) enables it.
    Anything else — unset, empty, ``'0'``, ``'false'``, arbitrary
    text — keeps it disabled.
    """
    raw = os.getenv(EMBEDDING_CACHE_PIN_ENV, '').strip()
    return raw == '1'


# --------------------------------------------------------------------- #
# Cost caps                                                             #
# --------------------------------------------------------------------- #

# 200 MB ceiling per design §4. Beyond this, capture is suspect
# (the cache's max_size=10000 entries × ~3 KB/entry ≈ 30 MB; a
# 200 MB file means something else has been writing to it).
SIZE_CAP_BYTES_DEFAULT: int = 200 * 1024 * 1024

# 2000 ms ceiling per design §4. Beyond this, the request hot
# path stutters visibly to the user — fall back to "skip embedding
# pin for this request" rather than block.
LATENCY_CAP_MS_DEFAULT: int = 2000


# --------------------------------------------------------------------- #
# Cache path resolvers                                                  #
# --------------------------------------------------------------------- #

def get_live_embedding_cache_path() -> Path:
    """Authoritative live cache path.

    Resolves to ``BMAMPaths.EMBEDDING_CACHE_FILE``
    (``<data_root>/cache/embedding/embeddings.json``) — the file
    the running coordinator's singleton ``EmbeddingCache`` reads
    on construction and writes to in batched flushes.
    """
    return Path(BMAMPaths.EMBEDDING_CACHE_FILE)


def get_legacy_embedding_cache_path() -> Path:
    """Pre-Phase-6 legacy fallback path.

    ``<data_root>/embedding_cache/embeddings.json``. Phase 6.5b
    consults this on first ``_load_cache`` only when the live
    file is missing — it's a one-time bootstrap. NOT a pin
    target. Held here for parity tests + audit only.
    """
    return Path(BMAMPaths.DATA_DIR) / 'embedding_cache' / 'embeddings.json'


# --------------------------------------------------------------------- #
# Pin config                                                            #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class EmbeddingCachePinConfig:
    """Locked v1 config consumed by 4.5-b/c.

    Constructed once per request via
    ``load_embedding_cache_pin_config()`` so env-driven changes
    take effect on the next request without a process restart.
    """
    enabled: bool
    live_cache_path: Path
    legacy_cache_path: Path
    size_cap_bytes: int = SIZE_CAP_BYTES_DEFAULT
    latency_cap_ms: int = LATENCY_CAP_MS_DEFAULT
    # Per design §5: pinned entries must read through the
    # EmbeddingCache 24h TTL during replay; otherwise replays
    # > 24h after capture see expired pinned entries and fall
    # through to fresh API calls. Default-on for replay mode.
    replay_bypass_ttl: bool = True

    def pin_target_path(self) -> Path:
        """Locked: v1 pins the live file, NOT the legacy 78 MB
        bootstrap. A test in tests/bmam2/test_embedding_cache_pinning_config.py
        keeps this honest if a future refactor flips it.
        """
        return self.live_cache_path


def load_embedding_cache_pin_config() -> EmbeddingCachePinConfig:
    """Build the per-request config from current env state.

    Path resolvers are evaluated lazily so tests that monkey-patch
    ``BMAMPaths.DATA_DIR`` see fresh paths without module reimport.
    """
    return EmbeddingCachePinConfig(
        enabled=is_embedding_cache_pinning_enabled(),
        live_cache_path=get_live_embedding_cache_path(),
        legacy_cache_path=get_legacy_embedding_cache_path(),
    )
