"""2026-10-12: faults found in the running kernel after the previous fix.

1. The segmentation write path (the one the service uses) still gave today's memories 00:00.
2. The hippocampus load-time KV sync wrote a second row of every memory.
3. StoryArc v1 kept one timeline for every scope; with v2 on it is neither written nor read.
4. StoryArc v2 filed what the assistant said she had read as his events.
5. The embedding cache failed its first save (_pending_writes) and kept expired entries forever.
6. The fallback boundary detector called asyncio.run() inside the running loop.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

from src.services.openai_embedding_service import EmbeddingCache


def _hippo():
    from src.agents.brain_regions import HippocampusAgent
    agent = HippocampusAgent(memory_system=None)
    agent._save_state_to_file = lambda: None
    return agent


def test_segmentation_path_gives_a_bare_date_of_today_the_time_of_writing():
    agent = _hippo()
    today = datetime.now().strftime("%Y-%m-%d")
    r = asyncio.run(agent.store_memory_with_event_segmentation(
        content=f"user: （灵主动开口）\nassistant: {today} 读了一篇讲孤独死的文章",
        metadata={"conversation_date": datetime.now().isoformat()}))
    mem = agent.memory_dict[r["memory_id"]]
    assert (datetime.now() - mem.timestamp).total_seconds() < 60          # not 00:00
    old = asyncio.run(agent.store_memory_with_event_segmentation(
        content="user: 2026-09-30 那天我们开了组会\nassistant: 记下了",
        metadata={"conversation_date": datetime.now().isoformat()}))
    assert agent.memory_dict[old["memory_id"]].timestamp.date().isoformat() == "2026-09-30"


def test_bare_today_helper_leaves_other_days_and_given_times_alone():
    from src.agents.brain_regions.hippocampus_agent.storage import _bare_today_to_now
    now = datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    assert _bare_today_to_now(midnight, now) == now
    assert _bare_today_to_now(midnight - timedelta(days=1), now) == midnight - timedelta(days=1)
    nine = midnight.replace(hour=9)
    assert _bare_today_to_now(nine, now) == nine
    assert _bare_today_to_now(None, now) is None


class _Entry:
    def __init__(self, vec):
        self.vector_key = vec


class _Store:
    """A store that already holds hip1 under its own uuid row (details.original_id = hip1)."""
    def __init__(self):
        self.key_store = type("K", (), {})()
        self.key_store.keys = {"row-uuid": _Entry([0.1, 0.2])}
        self.value_store = self
        self.written = []

    def batch_retrieve(self, ids):
        return {"row-uuid": {"content": "x", "details": json.dumps({"original_id": "hip1"})}}

    def store_memory_sync(self, memory_id, **kw):
        self.written.append(memory_id)


def test_load_does_not_write_a_second_row_of_a_memory_the_store_holds():
    agent = _hippo()
    store = _Store()
    agent.memory_store = store
    mem = {"content": "c", "timestamp": "2026-10-06T14:00:00", "entities": [], "importance": 0.5,
           "metadata": {}, "embedding": None}
    agent._load_state_from_dict({
        "brain_region": "hippocampus", "memories": [dict(mem, id="hip1"), dict(mem, id="hip2")],
        "entity_index": {}, "time_index": {}, "event_index": {}, "entity_action_index": {}, "statistics": {}})
    assert store.written == ["hip2"]                 # only the one the store lacks


def test_v2_retires_the_process_wide_v1_timeline(monkeypatch):
    from src.agents.brain_regions.hippocampus_agent import storage
    called = []
    monkeypatch.setattr(storage, "get_story_arc_manager", lambda: called.append(1))
    monkeypatch.setenv("BMAM_STORY_ARC", "v2")
    agent = _hippo()
    mem = type("M", (), {"id": "m", "content": "他明天去开会", "entities": [], "importance": 0.5, "speaker": None})()
    asyncio.run(agent._add_to_story_arc(mem, datetime.now(), "absolute"))
    assert called == []


def test_v2_skips_turns_the_assistant_opened_and_labels_speakers(tmp_path):
    from src.story import StoryStore
    from src.story.consolidate import _speakers
    store = StoryStore("s1", data_root=str(tmp_path))
    assert store.ingest("m1", "user: （灵主动开口）\nassistant: 我明天去读那篇论文", datetime.now()) == []
    assert not (store.dir / "inbox.jsonl").exists()
    store.ingest("m2", "user: 我明天下午三点开组会\nassistant: 好", datetime.now())
    assert (store.dir / "inbox.jsonl").exists()
    text = _speakers("user: 你昨天都学习了什么\nassistant: 昨天读了两批")
    assert text == "他：你昨天都学习了什么\n助手：昨天读了两批"


def test_embedding_cache_folds_its_log_on_load_without_failing_and_drops_expired(tmp_path, caplog):
    cache = EmbeddingCache(cache_dir=str(tmp_path), max_size=100, ttl_hours=24)
    cache.put("fresh", [1.0])
    cache._cache["old"] = {"embedding": [2.0], "timestamp": (datetime.now() - timedelta(days=3)).isoformat()}
    cache._append("old", cache._cache["old"])
    with caplog.at_level("WARNING"):
        again = EmbeddingCache(cache_dir=str(tmp_path), max_size=100, ttl_hours=24)
    assert "Failed to save cache" not in caplog.text
    snap = json.loads((tmp_path / "embeddings.json").read_text())["cache"]
    assert again.get("fresh") == [1.0] and "old" not in snap


def test_fallback_boundary_detector_awaits_the_embedding():
    import numpy as np
    from src.agents.brain_regions.hippocampus_agent.advanced_search.event_boundary_fallback import \
        FallbackBoundaryDetector

    class Emb:
        async def encode_text(self, text):
            return np.array([0.0, 1.0])

    agent = type("A", (), {"embedding_service": Emb(),
                           "_cosine_similarity": staticmethod(lambda a, b: float(np.dot(a, b)))})()
    last = type("M", (), {"embedding": [1.0, 0.0], "content": "a b c"})()
    is_boundary, reason = asyncio.run(FallbackBoundaryDetector(agent).detect("x y z", last, 0.5))
    assert is_boundary and reason.startswith("topic_shift")       # the semantic check ran
