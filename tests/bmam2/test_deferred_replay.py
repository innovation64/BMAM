"""deferred replay is crash-safe, bounded per call, concurrent, and retires items that keep failing."""

import asyncio
import json
import time
from types import SimpleNamespace

from src.coordination import deferred_write as dw


class Hip:
    def __init__(self, ids, fail=(), slow=0.0, crash_after=None, log=None):
        self.memory_dict = {i: SimpleNamespace(id=i) for i in ids}
        self.temporal_lobe = object()
        self.fail, self.slow, self.crash_after = set(fail), slow, crash_after
        self.log = log if log is not None else []
        self.live = self.peak = 0

    async def _should_consolidate_memory(self, m):
        if self.crash_after is not None and len(self.log) >= self.crash_after:
            raise KeyboardInterrupt  # simulates the process dying mid-run (not an ordinary item failure)
        self.live += 1
        self.peak = max(self.peak, self.live)
        await asyncio.sleep(self.slow)
        self.live -= 1
        if m.id in self.fail:
            raise RuntimeError("llm timeout")
        self.log.append(m.id)
        return False


def _fill(n, scope="life"):
    for k in range(n):
        dw.enqueue("consolidate", {"memory_id": f"m{k}"}, scope=scope)


def test_a_crash_mid_run_loses_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    _fill(35)
    hip = Hip([f"m{k}" for k in range(35)], crash_after=12)
    try:
        asyncio.run(dw.run_deferred(SimpleNamespace(hippocampus=hip), "life", limit=100))
    except KeyboardInterrupt:
        pass
    left = [x["memory_id"] for x in dw.pending("life")]
    # the first window of 10 was acknowledged; the window that was running when it died is still queued
    assert left == [f"m{k}" for k in range(10, 35)]


def test_items_written_during_a_run_are_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    _fill(20)

    class H(Hip):
        async def _should_consolidate_memory(self, m):
            if m.id == "m3":
                dw.enqueue("consolidate", {"memory_id": "new"}, scope="life")  # world sync writes meanwhile
            return await super()._should_consolidate_memory(m)

    out = asyncio.run(dw.run_deferred(SimpleNamespace(hippocampus=H([f"m{k}" for k in range(20)])), "life"))
    assert out["processed"] == 20 and [x["memory_id"] for x in dw.pending("life")] == ["new"]


def test_budget_bounds_one_call_and_the_rest_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    _fill(40)
    hip = Hip([f"m{k}" for k in range(40)], slow=0.02)
    out = asyncio.run(dw.run_deferred(SimpleNamespace(hippocampus=hip), "life", limit=1000, budget_s=0.1))
    assert 0 < out["processed"] < 40 and out["remaining"] == 40 - out["processed"]
    assert [x["memory_id"] for x in dw.pending("life")][0] == f"m{out['processed']}"  # oldest first, in order


def test_concurrency_is_bounded_and_faster(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("BMAM_DEFERRED_CONCURRENCY", "3")
    _fill(30)
    hip = Hip([f"m{k}" for k in range(30)], slow=0.03)
    t0 = time.monotonic()
    out = asyncio.run(dw.run_deferred(SimpleNamespace(hippocampus=hip), "life", limit=100))
    assert out["processed"] == 30 and hip.peak == 3
    assert time.monotonic() - t0 < 30 * 0.03 * 0.6


def test_an_item_that_keeps_failing_retires_to_dead_letter(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    _fill(3)
    coord = SimpleNamespace(hippocampus=Hip(["m0", "m1", "m2"], fail={"m1"}))
    for night in range(3):
        out = asyncio.run(dw.run_deferred(coord, "life"))
    assert out == {"processed": 0, "failed": 1, "remaining": 0, "seconds": out["seconds"], "dead": 1}
    assert dw.pending("life") == [] and dw.dead_count("life") == 1
    dead = json.loads((tmp_path / "life" / "deferred" / "dead.jsonl").read_text().strip())
    assert dead["memory_id"] == "m1" and dead["tries"] == 3 and "llm timeout" in dead["last_error"]


def test_a_second_call_on_the_same_scope_does_not_double_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    _fill(10)
    hip = Hip([f"m{k}" for k in range(10)], slow=0.02)
    coord = SimpleNamespace(hippocampus=hip)

    async def both():
        return await asyncio.gather(dw.run_deferred(coord, "life"), dw.run_deferred(coord, "life"))

    a, b = asyncio.run(both())
    assert sorted([a.get("busy", False), b.get("busy", False)]) == [False, True]
    assert sorted(hip.log) == sorted(f"m{k}" for k in range(10))  # each replayed exactly once
