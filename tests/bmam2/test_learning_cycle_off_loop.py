"""the continuous learning cycle must not freeze the event loop.

On desktop a cycle over a big scope took ~130 s of pure CPU on the loop, so /healthz,
recall and writes all stalled every 30 minutes. The cycle now runs in a worker thread.
"""
import asyncio
import time

from src.coordination.learning_manager import LearningManager
from src.optimization.metacognition import (
    ConflictDetector, ContinuousLearner, HISTORY_CAP,
)


class _SlowHippocampus:
    def __init__(self, n=20, per_item_s=0.05):
        self.memories = list(range(n))
        self._per = per_item_s

    def _memory_to_dict(self, m):
        time.sleep(self._per)  # stands in for CPU-heavy conversion (blocks its thread)
        return {"content": f"memory {m}", "metadata": {}}


class _Pref:
    def extract_from_memories(self, memories):
        return {"likes": [], "dislikes": []}


class _Conf:
    evaluation_history = []


def _manager():
    det = ConflictDetector()
    learner = ContinuousLearner(_Pref(), _Conf(), det)
    return LearningManager(learner, det), learner


def test_cycle_does_not_block_event_loop():
    mgr, _ = _manager()
    hip = _SlowHippocampus(n=20, per_item_s=0.05)  # ~1 s of blocking work

    async def main():
        ticks = []
        stop = False

        async def ticker():
            while not stop:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        res = await mgr.run_continuous_learning_cycle(hip)
        nonlocal_stop = True
        return res, ticks, t

    async def run():
        res, ticks, t = await main()
        t.cancel()
        return res, ticks

    res, ticks = asyncio.run(run())
    assert res["cycle_complete"] is True
    assert res["reflection"]["memories_analyzed"] == 20
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert len(ticks) > 20, "loop barely ran during the cycle"
    assert max(gaps) < 0.5, f"event loop stalled {max(gaps):.2f}s"


def test_learning_history_is_capped():
    mgr, learner = _manager()
    hip = _SlowHippocampus(n=1, per_item_s=0)
    for _ in range(HISTORY_CAP + 10):
        asyncio.run(mgr.run_continuous_learning_cycle(hip))
    assert len(learner.learning_history) == HISTORY_CAP
    assert len(learner.adjustments_made) <= HISTORY_CAP
    assert len(learner.conflict_detector.detected_conflicts) <= HISTORY_CAP
