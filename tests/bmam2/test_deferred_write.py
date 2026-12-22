"""Deferred write path: LLM steps queue per scope and replay offline; failures stay queued."""

import asyncio
from types import SimpleNamespace

from src.coordination import deferred_write as dw


def test_flag(monkeypatch):
    monkeypatch.delenv("BMAM_DEFER_WRITE_LLM", raising=False)
    assert not dw.enabled()
    monkeypatch.setenv("BMAM_DEFER_WRITE_LLM", "1")
    assert dw.enabled()


def test_enqueue_is_per_scope_and_replayed(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    dw.enqueue("consolidate", {"memory_id": "m1"}, scope="a")
    dw.enqueue("shaping", {"memory_id": "m1", "memory_data": {}}, scope="a")
    dw.enqueue("consolidate", {"memory_id": "m9"}, scope="b")
    assert len(dw.pending("a")) == 2 and len(dw.pending("b")) == 1

    calls = []

    class Hip:
        memory_dict = {"m1": SimpleNamespace(id="m1")}
        temporal_lobe = object()

        async def _should_consolidate_memory(self, m):
            calls.append(("decide", m.id)); return True

        async def _consolidate_to_temporal_lobe(self, m):
            calls.append(("transfer", m.id))

    class Shaping:
        async def on_new_memory_stored(self, mid, data):
            calls.append(("shape", mid))

    coord = SimpleNamespace(hippocampus=Hip(), adaptive_shaping=Shaping())
    out = asyncio.run(dw.run_deferred(coord, "a"))
    assert {k: out[k] for k in ("processed", "failed", "remaining")} == {"processed": 2, "failed": 0, "remaining": 0}
    assert calls == [("decide", "m1"), ("transfer", "m1"), ("shape", "m1")]
    assert dw.pending("a") == [] and len(dw.pending("b")) == 1   # other scope untouched


def test_failures_stay_queued(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    dw.enqueue("nonsense", {}, scope="a")
    out = asyncio.run(dw.run_deferred(SimpleNamespace(), "a"))
    assert out["failed"] == 1 and out["remaining"] == 1 and len(dw.pending("a")) == 1


def test_event_boundary_with_a_recent_memory_does_not_crash_when_deferred(monkeypatch):
    """Regression: with BMAM_DEFER_WRITE_LLM=1, a second memory from the same speaker within 6 h hit
    an unassigned `fallback_detector` and the whole write failed (memory lost)."""
    import asyncio
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from src.agents.brain_regions.hippocampus_agent.advanced_search.event_boundary import EventBoundaryMixin

    monkeypatch.setenv("BMAM_DEFER_WRITE_LLM", "1")
    t0 = datetime(2026, 10, 1, 0, 50)
    last = SimpleNamespace(timestamp=t0, speaker="user", content="给我唱首歌吧", emotion_tags=[], entities=[])
    agent = EventBoundaryMixin()
    out = asyncio.run(agent._detect_event_boundary("你会唱七里香吗", t0 + timedelta(minutes=2), "user", [], [last]))
    assert isinstance(out, tuple) and isinstance(out[0], bool) and isinstance(out[1], str)
