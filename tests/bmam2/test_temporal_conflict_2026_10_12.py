"""2026-10-12: different events in the same hour are not a conflict, and nothing gets superseded."""
import asyncio

from src.coordination.learning_manager import LearningManager
from src.optimization.metacognition import ConflictDetector


def test_events_in_the_same_hour_are_not_a_conflict():
    mems = [
        {"id": "a", "content": "读了居酒屋的夜间社会学", "timestamp": "2026-10-12T00:03:04"},
        {"id": "b", "content": "主人说今晚吃拉面", "timestamp": "2026-10-12T00:40:00"},
    ]
    assert not [c for c in ConflictDetector().detect_conflicts(mems) if c["type"] == "temporal"]


def test_temporal_resolution_never_supersedes_by_default():
    updates = []

    class Hippo:
        async def get_memory(self, mid):
            return {"id": mid, "timestamp": {"a": "2026-10-12T00:03", "b": "2026-10-12T00:40"}[mid]}

        async def update_memory(self, mid, patch):
            updates.append((mid, patch))

    lm = LearningManager(None, ConflictDetector(), hippocampus=Hippo())
    out = asyncio.run(lm._resolve_conflict_automatically(
        {"type": "temporal", "conflicting_memories": ["a", "b"], "description": "Multiple events at 2026-10-12 00"}))
    assert not out.get("resolved") and updates == []
