"""Shared fixtures for bmam-2 acceptance tests.

Tests in this directory are the executable form of
`docs/bmam-2/01-lifecycle.md` (and later phase docs). When the
contract document and a test disagree, fix the test or the
implementation — never the contract silently.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest


# Quiet existing logging the same way the benchmark runner does so
# pytest output stays readable when tests touch the coordinator.
import logging
import warnings

warnings.filterwarnings('ignore')
logging.getLogger().setLevel(logging.CRITICAL)
for _name in ('src', 'openai', 'httpx', 'httpcore', 'urllib3', 'faiss',
              'sentence_transformers', 'transformers', 'huggingface_hub',
              'filelock'):
    logging.getLogger(_name).setLevel(logging.CRITICAL)
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')

# Make the repo root importable for `from src...`.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

# Load .env so OPENAI_API_KEY is set the same way the benchmark
# runner sees it. Without this, tests that exercise legacy write
# paths (Phase 2.2 emit verification) fail at the embedding call.
#
# override=True is required because tests/conftest.py (parent
# directory) runs first and pins OPENAI_API_KEY='test-key-for-testing'
# via os.environ.setdefault. Without override the dotenv call has no
# effect on tests that need the real key.
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv(REPO_ROOT / '.env', override=True)
except Exception:  # noqa: BLE001
    pass


@pytest.fixture(autouse=True)
def _offline_embeddings_without_a_key(monkeypatch):
    """With no real key (a fresh clone, CI) embeddings are computed locally from a hash of the text, so the
    suite needs no network. With a key in .env the configured endpoint is used, as before."""
    if os.environ.get('OPENAI_API_KEY') not in (None, '', 'test-key-for-testing'):
        return
    import hashlib

    import numpy as np
    from src.services import openai_embedding_service as oes

    def vec(self, text):
        seed = int.from_bytes(hashlib.sha256(text.encode('utf-8')).digest()[:8], 'big')
        v = np.random.default_rng(seed).standard_normal(self.dimension).astype(np.float32)
        return v / np.linalg.norm(v)

    async def one(self, text, *args, **kwargs):
        return vec(self, text)

    async def many(self, texts, *args, **kwargs):
        return [vec(self, t) for t in texts]

    monkeypatch.setattr(oes.OpenAIEmbeddingService, '_compute_embedding', one)
    monkeypatch.setattr(oes.OpenAIEmbeddingService, '_compute_batch_embeddings', many)


@pytest.fixture
def event_loop():
    """Per-test event loop so async tests don't share state."""
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.close()
