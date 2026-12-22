"""Bus + lifecycle integration contract (Phase 2.1).

Asserts the bindings from §Lifecycle integration:

    construct           bus = None,            log = None
    wire                bus = MemoryEventBus()
    initialize_resources mkdir -p data/events
    attach_state(scope) bus.attach_log(scope) — opens scoped JSONL
    stop                bus.detach_log()     — closes file
    persist             no-op for the bus

Phase 2.1 has zero subscribers reading from the bus. Tests that
assert legacy write paths emit events are deferred to Phase 2.2
and marked xfail(strict=True).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
from src.coordination.lifecycle import LifecycleState
from src.coordination.memory_events import (
    MemoryEventBus,
    MemoryEventLog,
    make_event,
)


# ---------- bus standalone ----------

def test_bus_starts_with_no_log_attached():
    bus = MemoryEventBus()
    assert not bus.has_log


def test_bus_emit_without_log_does_not_raise():
    """Phase 2.1: emitting before attach_log is silently dropped.
    Production code paths never hit this case (lifecycle ensures
    log binds in attach_state before start), but the bus must
    not crash if a stray emit fires during teardown.
    """
    bus = MemoryEventBus()
    e = make_event(type='INGEST', source='s', scope='default', content={'x': 1})
    bus.emit(e)  # no exception
    bus.flush()  # no exception either


def test_bus_attach_then_emit_then_flush(tmp_path: Path):
    bus = MemoryEventBus()
    log = MemoryEventLog(tmp_path / 'default' / 'events.jsonl')
    bus.attach_log(log)
    assert bus.has_log
    e = make_event(type='INGEST', source='s', scope='default', content={'x': 1})
    bus.emit(e)
    bus.flush()
    events = MemoryEventLog(log.path).read_all()
    assert len(events) == 1
    assert events[0].event_id == e.event_id
    bus.detach_log()
    assert not bus.has_log


def test_bus_detach_idempotent():
    bus = MemoryEventBus()
    bus.detach_log()
    bus.detach_log()  # no exception


# ---------- coordinator lifecycle integration ----------

def test_construct_has_no_bus_no_log():
    """Bus exists only after wire(); log only after attach_state()."""
    coord = BrainInspiredCoordinator.construct()
    assert getattr(coord, 'event_bus', None) is None or not getattr(
        coord.event_bus, 'has_log', True
    )


def test_wire_creates_bus():
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    assert isinstance(getattr(coord, 'event_bus', None), MemoryEventBus)
    assert not coord.event_bus.has_log


@pytest.mark.asyncio
async def test_attach_state_binds_scoped_log(tmp_path: Path, monkeypatch):
    """attach_state(scope) opens data/events/<scope>/events.jsonl
    on the bus. Phase 6 will enforce stronger namespace
    isolation; Phase 2 only asserts the file path follows the
    scope name.
    """
    monkeypatch.chdir(tmp_path)
    coord = BrainInspiredCoordinator.construct()
    coord.wire()
    coord.initialize_resources()
    await coord.attach_state('default')
    assert coord.event_bus.has_log
    log_path = coord.event_bus._log.path  # type: ignore[attr-defined]
    assert 'default' in str(log_path)
    assert log_path.name == 'events.jsonl'


@pytest.mark.asyncio
async def test_stop_detaches_log():
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    assert coord.event_bus.has_log
    await coord.stop()
    assert not coord.event_bus.has_log


@pytest.mark.asyncio
async def test_legacy_path_creates_bus_and_log():
    """The legacy `BrainInspiredCoordinator()` + `await initialize()`
    path must end up with a bus AND a log attached, even though no
    write path emits yet in Phase 2.1.
    """
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    assert isinstance(coord.event_bus, MemoryEventBus)
    assert coord.event_bus.has_log


# ---------- Phase 2.2: legacy write paths emit events ----------

@pytest.mark.asyncio
async def test_store_memory_with_timestamp_emits_ingest_turn_event():
    """A successful store_memory_with_timestamp call appends one
    INGEST_TURN event to the scope's log. Source field carries
    the originating method name so consumers (Phase 3+) can
    distinguish the two main write paths.
    """
    from datetime import datetime
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    log = coord.event_bus._log  # type: ignore[attr-defined]
    before = len(log.read_all())

    await coord.memory_coordinator.store_memory_with_timestamp(
        content='phase 2.2 ingest_turn smoke test fact',
        timestamp=datetime.now(),
        speaker='User',
        importance=0.5,
        auto_chunk=False,
    )
    coord.event_bus.flush()

    after = log.read_all()
    assert len(after) == before + 1, (
        f'expected exactly one new event, got {len(after) - before}'
    )
    new_event = after[-1]
    assert new_event.type == 'INGEST_TURN'
    assert new_event.source == 'store_memory_with_timestamp'
    assert 'text' in new_event.content
    assert 'metadata' in new_event.content
    assert 'legacy_result' in new_event.content
    assert (new_event.metadata or {}).get('provenance_tier') == 1


@pytest.mark.asyncio
async def test_store_memory_if_needed_emits_ingest_event():
    """A successful store_memory_if_needed call appends one INGEST
    event (NOT INGEST_TURN — store_memory_if_needed is the
    lighter "is this turn worth storing" path; using a distinct
    type keeps non-conversation corpora cleanly separable in
    later CORTEX-class workloads).
    """
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    log = coord.event_bus._log  # type: ignore[attr-defined]
    before = len(log.read_all())

    stored = await coord.memory_coordinator.store_memory_if_needed(
        user_input='hello',
        response='hi there',
        context={'importance': 0.4},
    )
    coord.event_bus.flush()

    assert stored is True
    after = log.read_all()
    assert len(after) == before + 1
    new_event = after[-1]
    assert new_event.type == 'INGEST'
    assert new_event.source == 'store_memory_if_needed'
    assert 'User: hello' in new_event.content['text']
    assert 'Assistant: hi there' in new_event.content['text']


@pytest.mark.asyncio
async def test_skip_memory_store_skips_emit():
    """When the caller passes skip_memory_store=True, neither the
    legacy write nor the event emit happens. The bus stays at
    its prior state."""
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    log = coord.event_bus._log  # type: ignore[attr-defined]
    before = len(log.read_all())

    stored = await coord.memory_coordinator.store_memory_if_needed(
        user_input='hello',
        response='hi',
        context={'skip_memory_store': True},
    )
    coord.event_bus.flush()

    assert stored is False
    after = log.read_all()
    assert len(after) == before, 'no event when legacy write is skipped'


@pytest.mark.asyncio
async def test_emit_does_not_break_legacy_write_when_bus_has_no_log():
    """If the bus exists but no log is attached (e.g. coordinator
    is mid-teardown), emit silently drops and the legacy write
    still returns success."""
    from datetime import datetime
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    # Simulate teardown race: detach the log mid-flight.
    coord.event_bus.detach_log()
    assert not coord.event_bus.has_log

    result = await coord.memory_coordinator.store_memory_with_timestamp(
        content='fact written while bus has no log',
        timestamp=datetime.now(),
        importance=0.5,
        auto_chunk=False,
    )
    assert result and result.get('memory_id'), (
        'legacy write must succeed even when bus cannot persist the event'
    )


@pytest.mark.asyncio
async def test_process_user_input_flushes_bus_on_return():
    """Per §Q3, "after process_user_input call returns, every event
    emitted during that call is visible in the scoped log."
    Verified by emitting an event mid-request and ensuring a
    fresh reader sees it after the call returns.
    """
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    log_path = coord.event_bus._log.path  # type: ignore[attr-defined]
    before = len(MemoryEventLog(log_path).read_all())

    # Use skip_memory_store so the legacy memory path is short, but
    # process_user_input still goes through the request lifecycle
    # so its finally-block flush executes. We then directly emit
    # a sentinel event — flush at request end must persist it.
    from src.coordination.memory_events import make_event
    sentinel = make_event(
        type='INGEST',
        source='test_sentinel',
        scope=coord._scope or 'default',
        content={'text': 'sentinel'},
    )
    coord.event_bus.emit(sentinel)
    # Before flush, fresh reader may or may not see it
    # (Python file buffer behaviour). After process call returns,
    # it MUST.
    await coord.process_user_input(
        'hello',
        context={'skip_memory_store': True},
    )
    after = MemoryEventLog(log_path).read_all()
    new_ids = {e.event_id for e in after} - {e.event_id for e in MemoryEventLog(log_path).read_all()[:before]}
    assert sentinel.event_id in {e.event_id for e in after}, (
        'sentinel event must be visible to a fresh reader after '
        'process_user_input returns'
    )
