"""Brain-loop wiring: opt-in flag, coordinator store/embedder reuse, dict output."""

import asyncio
import zlib
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from src.coordination.brain_loop import integration
from src.coordination.brain_loop.channels import tokenize
from src.memory.key_value_stores import KeyValueMemoryStore


def vec(text):
    v = np.zeros(256, dtype=np.float32)
    for t in tokenize(text):
        v[zlib.crc32(t.encode()) % 256] += 1.0
    return v / (np.linalg.norm(v) or 1)


class Embedder:
    calls = 0

    async def encode_text(self, text):
        Embedder.calls += 1
        return vec(text)


def coordinator(tmp_path):
    store = KeyValueMemoryStore(value_store_path=str(tmp_path / "v.db"))
    for mid, text in [("a", "小明喜欢喝乌龙茶"), ("b", "今天在实验室调试 Reachy")]:
        store.store_memory_sync(memory_id=mid, content=text, embedding=vec(text).tolist(),
                                timestamp=datetime(2026, 9, 29))
    hip = SimpleNamespace(memory_store=store, embedding_service=Embedder())
    return SimpleNamespace(hippocampus=hip)


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("BMAM_BRAIN_LOOP", raising=False)
    assert not integration.enabled()
    monkeypatch.setenv("BMAM_BRAIN_LOOP", "circuit")
    assert integration.enabled()


def test_circuit_retrieve_uses_coordinator_store_and_embedder(tmp_path):
    coord = coordinator(tmp_path)
    mems, trace = asyncio.run(integration.circuit_retrieve(
        coord, "他喜欢喝什么茶", 2, {"allow_escalation": False}))
    assert mems[0]["id"] == "a" and mems[0]["content"].startswith("小明")
    assert trace["llm_calls"] == 0 and Embedder.calls >= 1
    # Loop is cached per store instance.
    assert integration.loop_for(coord) is integration.loop_for(coord)


def test_no_store_means_fallback(tmp_path):
    assert asyncio.run(integration.circuit_retrieve(SimpleNamespace(), "q", 3)) is None
