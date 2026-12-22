"""BMAM-2 Phase 4.5-c — replay-side embedding-cache override.

Narrow helper that replaces the coordinator's embedding cache
with one rooted at a pinned ``cache_dir`` (typically inside the
replay scope) so retrieval reads original-time embeddings instead
of the live process-singleton's drifted state.

Critically, the global ``get_embedding_service()`` singleton is
NOT mutated — the replay must not bleed into production traffic
running concurrently in the same process. The helper finds the
coord's per-instance cache via the
``coord.memory_system.embedding_service.service.cache``
attribute chain (matches ``AdvancedMemorySystem.embedding_service``
→ ``EmbeddingService.service`` → ``OpenAIEmbeddingService.cache``)
and replaces only that.

TTL behaviour: the new ``EmbeddingCache`` is constructed with
``ttl_hours = 24 * 365 * 100`` (~100 years). The default 24 h
TTL would silently invalidate pinned entries on long-delayed
replays — not a correct semantics for "reproduce original-time
state". Effectively-disabled TTL is the only honest choice; any
finite TTL would let an entry quietly expire mid-replay and
fall through to a fresh API call.

The helper is **passive**: when the coord's embedding-service
hierarchy is missing (test fakes, partially-initialised stubs),
it silently no-ops. It never raises into the replay path.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)


# Reldir under the replay scope where the override cache_dir
# lives. The materialised manifest blob lands at:
#     <replay_scope>/<REPLAY_EMBEDDING_CACHE_RELDIR>/embeddings.json
# Aligned with EMBEDDING_CACHE_MANIFEST_RELPATH from
# memory_snapshot.py: 'cache/embedding/embeddings.json'.
REPLAY_EMBEDDING_CACHE_RELDIR: str = 'cache/embedding'


# 24 h × 365 days × 100 years. Picked to be obviously
# "effectively forever" while staying well inside Python's
# timedelta range. The EmbeddingCache.ttl_hours plumbing accepts
# arbitrary positive ints, so this is always safe.
_REPLAY_TTL_HOURS_EFFECTIVELY_NEVER: int = 24 * 365 * 100


def configure_replay_embedding_cache(
    coord: Any,
    *,
    cache_dir: Path,
    ttl_hours: int = _REPLAY_TTL_HOURS_EFFECTIVELY_NEVER,
) -> None:
    """Swap the coord's embedding cache for a fresh one rooted
    at ``cache_dir`` with TTL effectively disabled.

    The lookup path is:

      ``coord.memory_system``                    — AdvancedMemorySystem
      ``.embedding_service``                     — EmbeddingService wrapper
      ``.service``                               — OpenAIEmbeddingService
      ``.cache``                                 — EmbeddingCache  (← we replace this)

    Each step is checked with ``getattr(..., None)``; any missing
    attribute aborts cleanly with a debug log, not an exception.
    The global ``get_embedding_service()`` singleton has its own
    independent cache attribute and is never inspected — so this
    function CANNOT mutate it by accident.
    """
    # Defer the EmbeddingCache import so this module stays
    # importable even when the OpenAI service module is being
    # mocked out at test time.
    from ..services.openai_embedding_service import EmbeddingCache

    memory_system = getattr(coord, 'memory_system', None)
    if memory_system is None:
        logger.debug(
            'configure_replay_embedding_cache: coord has no '
            'memory_system; nothing to override'
        )
        return
    embedding_service = getattr(memory_system, 'embedding_service', None)
    if embedding_service is None:
        logger.debug(
            'configure_replay_embedding_cache: memory_system has '
            'no embedding_service; nothing to override'
        )
        return
    inner = getattr(embedding_service, 'service', None)
    if inner is None:
        logger.debug(
            'configure_replay_embedding_cache: embedding_service '
            'has no .service; nothing to override'
        )
        return
    if not hasattr(inner, 'cache'):
        logger.debug(
            'configure_replay_embedding_cache: inner service has '
            'no .cache attribute; nothing to override'
        )
        return

    inner.cache = EmbeddingCache(
        cache_dir=str(cache_dir),
        ttl_hours=ttl_hours,
    )
    logger.info(
        f'replay-cache override: pointed coord at {cache_dir} '
        f'(ttl_hours={ttl_hours})'
    )
