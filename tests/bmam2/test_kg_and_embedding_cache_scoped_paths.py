"""Phase 6.5b — KG + embedding cache scoped paths.

Migrates two cache-shaped stores to the
``data/<scope>/cache/...`` layout via ScopePathResolver:

  - LightweightKnowledgeGraph (3 files: graph.pkl, nodes.json,
    edges.json under <save_dir>/)
  - EmbeddingCache (single file: embeddings.json under
    <cache_dir>/)

Per the 6.5 audit:
  - KG risk: MEDIUM (pickle + multi-file consistency)
  - embedding cache risk: LOW (JSON dict)

Both stay constructor-driven (callers pass a path); 6.5b adds a
`legacy_paths` / `legacy_save_dirs` kwarg so default-scope read
fallback works without changing the call sites that already
construct these classes.

Red until 6.5b impl lands.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.coordination.scope_paths import ScopePathResolver


# --------------------------------------------------------------------- #
# LightweightKnowledgeGraph                                             #
# --------------------------------------------------------------------- #

def test_kg_writes_to_scoped_path(tmp_path: Path):
    from src.memory.knowledge_graph import LightweightKnowledgeGraph
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    save_dir = resolver.path_for('cache', 'knowledge_graph')
    kg = LightweightKnowledgeGraph(save_dir=str(save_dir))
    kg.add_node('alice', 'person', 'Alice the painter')
    kg.add_node('caroline', 'person', 'Caroline the writer')
    kg.add_edge('alice', 'caroline', 'knows')
    kg.save_graph()
    assert (save_dir / 'graph.pkl').is_file()
    assert (save_dir / 'nodes.json').is_file()
    assert (save_dir / 'edges.json').is_file()


def test_kg_cross_scope_isolation(tmp_path: Path):
    from src.memory.knowledge_graph import LightweightKnowledgeGraph
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'cache', 'knowledge_graph',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'cache', 'knowledge_graph',
    )
    kg_a = LightweightKnowledgeGraph(save_dir=str(a))
    kg_a.add_node('alice', 'person', 'Alice')
    kg_a.save_graph()
    # Scope B's KG must not see alpha's nodes.
    kg_b = LightweightKnowledgeGraph(save_dir=str(b))
    assert 'alice' not in kg_b.nodes


def test_kg_default_scope_reads_legacy(tmp_path: Path):
    """Default scope must surface a pre-Phase-6 KG sitting at the
    legacy ``data/cache/knowledge_graph/`` path.

    The KG class learns about legacy paths via a new
    ``legacy_save_dirs`` kwarg fed from
    ``resolver.legacy_paths('cache', 'knowledge_graph')``.
    """
    from src.memory.knowledge_graph import LightweightKnowledgeGraph
    legacy_dir = tmp_path / 'cache' / 'knowledge_graph'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    # Seed legacy graph by constructing a KG against the legacy
    # path, adding a marker, and saving.
    seed_kg = LightweightKnowledgeGraph(save_dir=str(legacy_dir))
    seed_kg.add_node('legacy_marker', 'person', 'Pre-Phase-6 entity')
    seed_kg.save_graph()

    resolver = ScopePathResolver(tmp_path, scope='default')
    new_dir = resolver.path_for('cache', 'knowledge_graph')
    kg = LightweightKnowledgeGraph(
        save_dir=str(new_dir),
        legacy_save_dirs=resolver.legacy_paths('cache', 'knowledge_graph'),
    )
    assert 'legacy_marker' in kg.nodes


def test_kg_non_default_scope_ignores_legacy(tmp_path: Path):
    from src.memory.knowledge_graph import LightweightKnowledgeGraph
    legacy_dir = tmp_path / 'cache' / 'knowledge_graph'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    seed_kg = LightweightKnowledgeGraph(save_dir=str(legacy_dir))
    seed_kg.add_node('legacy_marker', 'person', 'Pre-Phase-6 entity')
    seed_kg.save_graph()

    resolver = ScopePathResolver(tmp_path, scope='alice')
    new_dir = resolver.path_for('cache', 'knowledge_graph')
    kg = LightweightKnowledgeGraph(
        save_dir=str(new_dir),
        legacy_save_dirs=resolver.legacy_paths('cache', 'knowledge_graph'),
    )
    assert 'legacy_marker' not in kg.nodes


# --------------------------------------------------------------------- #
# EmbeddingCache                                                        #
# --------------------------------------------------------------------- #

def test_embedding_cache_writes_to_scoped_path(tmp_path: Path):
    from src.services.openai_embedding_service import EmbeddingCache
    resolver = ScopePathResolver(tmp_path, scope='alpha')
    cache_dir = resolver.path_for('cache', 'embedding')
    cache = EmbeddingCache(cache_dir=str(cache_dir))
    # Force at least one save by populating + force_save.
    cache.put('hello', [0.1, 0.2, 0.3])
    cache.force_save()
    assert (cache_dir / 'embeddings.json').is_file()


def test_embedding_cache_cross_scope_isolation(tmp_path: Path):
    from src.services.openai_embedding_service import EmbeddingCache
    a = ScopePathResolver(tmp_path, scope='alpha').path_for(
        'cache', 'embedding',
    )
    b = ScopePathResolver(tmp_path, scope='beta').path_for(
        'cache', 'embedding',
    )
    cache_a = EmbeddingCache(cache_dir=str(a))
    cache_a.put('alpha-only', [0.5, 0.6])
    cache_a.force_save()
    cache_b = EmbeddingCache(cache_dir=str(b))
    assert cache_b.get('alpha-only') is None


def test_embedding_cache_default_scope_reads_legacy(tmp_path: Path):
    """Default-scope must read pre-Phase-6 cache at
    ``data/cache/embedding/embeddings.json``.

    EmbeddingCache learns about legacy paths via a new
    ``legacy_paths`` kwarg fed from
    ``resolver.legacy_paths('cache', 'embedding', 'embeddings.json')``.
    """
    from src.services.openai_embedding_service import EmbeddingCache
    legacy_dir = tmp_path / 'cache' / 'embedding'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / 'embeddings.json'
    # Seed a legacy cache file directly.
    from datetime import datetime
    legacy_file.write_text(json.dumps({
        'cache': {
            'legacy_key': {
                'embedding': [0.42, 0.42, 0.42],
                'timestamp': datetime.now().isoformat(),
            }
        }
    }))
    resolver = ScopePathResolver(tmp_path, scope='default')
    new_dir = resolver.path_for('cache', 'embedding')
    cache = EmbeddingCache(
        cache_dir=str(new_dir),
        legacy_paths=resolver.legacy_paths(
            'cache', 'embedding', 'embeddings.json',
        ),
    )
    # Internal cache key uses MD5 — but the seeded entry was keyed
    # already, so the load function should populate `_cache` with
    # the same key. We probe via direct dict access to avoid
    # depending on the internal hashing.
    assert 'legacy_key' in cache._cache  # noqa: SLF001


def test_embedding_cache_non_default_scope_ignores_legacy(tmp_path: Path):
    from src.services.openai_embedding_service import EmbeddingCache
    legacy_dir = tmp_path / 'cache' / 'embedding'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime
    (legacy_dir / 'embeddings.json').write_text(json.dumps({
        'cache': {
            'legacy_key': {
                'embedding': [0.0],
                'timestamp': datetime.now().isoformat(),
            }
        }
    }))
    resolver = ScopePathResolver(tmp_path, scope='alice')
    new_dir = resolver.path_for('cache', 'embedding')
    cache = EmbeddingCache(
        cache_dir=str(new_dir),
        legacy_paths=resolver.legacy_paths(
            'cache', 'embedding', 'embeddings.json',
        ),
    )
    assert 'legacy_key' not in cache._cache  # noqa: SLF001
