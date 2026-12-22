"""2026-10-06: four faults found in the running kernel.

1. The embedding cache rewrote a 96 MB JSON on the event loop every 5 minutes; now it appends.
2. The hippocampus auto-save went to a scope-less file; now it follows the attached scope, keeps no
   embeddings in the file, and takes them back from the key-value store on load.
3. A memory written today got the bare date as its time; now it keeps the storage time.
4. RoutingManager / PersonaMemoryAgent had no clear_caches().
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np

from src.services.openai_embedding_service import EmbeddingCache


def test_embedding_cache_appends_instead_of_rewriting(tmp_path: Path):
    cache = EmbeddingCache(cache_dir=str(tmp_path), max_size=100, ttl_hours=24)
    for i in range(15):
        cache.put(f"text {i}", [float(i)] * 4)
    snap, log = tmp_path / "embeddings.json", tmp_path / "embeddings.jsonl"
    assert not snap.exists() or json.loads(snap.read_text())["cache"] == {}      # nothing rewritten the snapshot
    assert log.exists() and len(log.read_text().splitlines()) == 15
    # a fresh cache replays the log, folds it into the snapshot and empties the log
    again = EmbeddingCache(cache_dir=str(tmp_path), max_size=100, ttl_hours=24)
    assert again.get("text 7") == [7.0] * 4
    assert len(json.loads(snap.read_text())["cache"]) == 15 and log.read_text() == ""
    # a line cut short by a crash is skipped, everything before it survives
    again.put("text 99", [9.0] * 4)
    with open(log, "a") as f:
        f.write('{"k": "broken", "e": {"embedding": [1.0')
    third = EmbeddingCache(cache_dir=str(tmp_path), max_size=100, ttl_hours=24)
    assert third.get("text 99") == [9.0] * 4 and third.get("text 3") == [3.0] * 4
    third.force_save()
    assert len(json.loads(snap.read_text())["cache"]) == 16


def test_embedding_cache_compacts_in_the_background_after_many_appends(tmp_path: Path):
    import threading
    cache = EmbeddingCache(cache_dir=str(tmp_path), max_size=10000, ttl_hours=24)
    cache.COMPACT_AFTER = 5
    for i in range(5):
        cache.put(f"t{i}", [1.0])
    for t in threading.enumerate():
        if t.name == "embedding-cache-compact":
            t.join(5)
    assert len(json.loads((tmp_path / "embeddings.json").read_text())["cache"]) == 5
    assert (tmp_path / "embeddings.jsonl").read_text() == ""


class _Entry:
    def __init__(self, vec):
        self.vector_key = np.asarray(vec, dtype=np.float32)


class _Store:
    """The slice of KeyValueMemoryStore the hippocampus loader touches."""
    def __init__(self):
        self.key_store = type("K", (), {})()
        self.key_store.keys = {"row-1": _Entry([0.1, 0.2, 0.3])}
        self.value_store = self

    def batch_retrieve(self, ids):
        return {"row-1": {"content": "x", "details": json.dumps({"original_id": "hip1"})}}


def _agent(tmp_path: Path):
    from src.agents.brain_regions import HippocampusAgent
    from src.coordination.scope_paths import ScopePathResolver
    agent = HippocampusAgent(memory_system=_Store())
    resolver = ScopePathResolver(root=tmp_path, scope="s1")
    return agent, resolver


def test_hippocampus_state_follows_the_scope_without_embeddings_and_rehydrates_vectors(tmp_path: Path):
    from src.agents.brain_regions import HippocampusAgent
    agent, resolver = _agent(tmp_path)
    agent.load_state(resolver)
    assert Path(agent.state_file) == resolver.path_for("state", "hippocampus_state.json")
    state = {
        "brain_region": "hippocampus", "capacity": 20000, "current_event_id": None,
        "memories": [{"id": "hip1", "content": "他说 10 月 6 日修记忆内核", "timestamp": "2026-10-06T14:00:00",
                      "entities": [], "importance": 0.5, "metadata": {}, "embedding": None, "event_id": "e1"}],
        "entity_index": {}, "time_index": {"2026-10-06": ["hip1"]}, "event_index": {"e1": ["hip1"]},
        "entity_action_index": {}, "statistics": {"total_stored": 1},
    }
    agent.memory_store = None                      # the loader's KV sync is not under test
    agent._load_state_from_dict(state)
    assert agent.memory_dict["hip1"].embedding is None
    agent.memory_store = _Store()
    agent._load_state_from_dict(state)
    assert agent.memory_dict["hip1"].embedding == [np.float32(0.1), np.float32(0.2), np.float32(0.3)] or \
        [round(x, 3) for x in agent.memory_dict["hip1"].embedding] == [0.1, 0.2, 0.3]
    exported = agent.export_state(include_embeddings=False)
    assert exported["memories"][0]["embedding"] is None and len(json.dumps(exported)) < 2000
    assert agent.export_state()["memories"][0]["embedding"] is not None
    agent.memory_store = None
    agent._save_state_to_file()
    on_disk = json.loads(Path(agent.state_file).read_text())
    assert on_disk["memories"][0]["id"] == "hip1" and on_disk["memories"][0]["embedding"] is None
    assert not list(Path(agent.state_file).parent.glob("*.tmp"))


def test_a_memory_written_today_keeps_the_time_of_day():
    import asyncio
    from src.agents.brain_regions import HippocampusAgent
    agent = HippocampusAgent(memory_system=None)
    agent._save_state_to_file = lambda: None
    r = asyncio.run(agent.store_memory(content="今天我们把记忆内核修了",
                                       metadata={"conversation_date": datetime.now().isoformat()}))
    mem = agent.memory_dict[r["memory_id"]]
    assert mem.timestamp.date() == datetime.now().date()
    assert (datetime.now() - mem.timestamp).total_seconds() < 60          # the storage time, not midnight
    assert mem.metadata["event_time_extraction"] == "context_approximate"
    assert mem.metadata["event_time"] == mem.timestamp.isoformat()


def test_routing_and_persona_agents_clear_caches():
    from src.coordination.routing_manager import RoutingManager
    from src.agents.core.persona_memory import PersonaMemoryAgent
    rm = RoutingManager.__new__(RoutingManager)
    assert rm.clear_caches() is None
    pa = PersonaMemoryAgent.__new__(PersonaMemoryAgent)
    saved = []
    pm = type("PM", (), {"cache": {"user-a": object()}, "_save_all_portraits": lambda self: saved.append(1)})()
    pa.portrait_manager, pa.total_persona_memories = pm, 3
    pa.clear_caches()
    assert pm.cache == {} and saved == [1] and pa.total_persona_memories == 0
