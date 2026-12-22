"""stop() ends the loops start() spawned.

_start_runtime_loops() starts the message bus, the background memory processes and the
continuous learning loop. Phase-1 stop() only stopped the bus, so after a CoordinatorPool
eviction the other tasks kept the evicted coordinator (and all memories of its scope) alive
and kept forgetting/consolidating beside its replacement. Seen on a deployment as
~1 GB per rebuild of a 5.7k-memory scope, until the process was OOM-killed.
"""

from __future__ import annotations

import asyncio

from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
from src.coordination.lifecycle import LifecycleState


class _Loops:
    def __init__(self):
        self.stopped = 0
        self.tasks = []

    async def start(self):
        self.tasks = [asyncio.create_task(asyncio.sleep(3600)) for _ in range(5)]

    async def stop(self):
        self.stopped += 1
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class _Learning:
    def __init__(self):
        self.task = None

    async def stop_continuous_learning_loop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None


class _Bus:
    async def stop(self):
        pass


def test_stop_cancels_background_and_learning_tasks():
    async def run():
        c = BrainInspiredCoordinator.construct()
        bg, lm = _Loops(), _Learning()
        await bg.start()
        lm.task = asyncio.create_task(asyncio.sleep(3600))
        c.background_processes, c.learning_manager, c.message_bus_manager = bg, lm, _Bus()
        c._scope_paths = None
        c.is_running = True
        c._lifecycle_state = LifecycleState.RUNNING
        await c.stop()
        assert bg.stopped == 1
        assert lm.task is None
        assert all(t.cancelled() for t in bg.tasks)
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert left == [], left
        assert c._lifecycle_state == LifecycleState.STOPPED

    asyncio.run(run())
