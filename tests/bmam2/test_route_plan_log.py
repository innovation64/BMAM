"""Phase 4.1 — SchedulerPlan + RoutePlanLog contract tests.

Locks the structural invariants for the new route-plan record and
its lifecycle wiring inside BrainInspiredCoordinator. Mirrors the
3.1 ExecutionTrace test shape (test_execution_trace_*) for
consistency.

Phase 4.1 invariants this file pins:

  Schema:
    - SchedulerPlan is a frozen dataclass with schema_version=1
    - locked field set per docs/bmam-2/04-route-replay.md §2
    - to_dict / from_dict round-trip via JSONL
    - missing optional fields default to empty {} or [], NEVER None
      (random_state, route_decision, learnable_route,
      capability_decision, query_features, agent_dispatch,
      llm_call_summary)

  Log:
    - per-scope per-day layout
      <root>/<YYYY-MM-DD>/route_plans.jsonl
    - append / flush / close lifecycle mirrors ExecutionTraceLog
    - close idempotent, close-implies-flush

  Lifecycle integration:
    - attach_state(scope) opens route_plan_log under
      sp.store_root('route_plans')
    - stop() closes it
    - process_user_input emits one plan per call
    - plan.request_id == trace.request_id (1-to-1 link)
    - plan.scope == coord.scope_paths.scope_id
    - emit failure is swallowed; process_user_input still returns

Implementation (src/coordination/route_plan.py) does not exist
at the time this file is written. Imports are RED until 4.1
implementation lands.
"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

# Red imports — module does not exist yet. Phase 4.1
# implementation creates src/coordination/route_plan.py.
from src.coordination.route_plan import (  # noqa: E402
    RoutePlanLog,
    SchedulerPlan,
    make_plan,
    make_plan_id,
)


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

class _FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _example_plan(
    *,
    request_id: str = 'req_abc',
    scope: str = 'default',
    plan_id: str = 'plan_123',
    started_at: float = 1.0,
    ended_at: float = 2.0,
) -> SchedulerPlan:
    """Build a fully-populated plan for round-trip / shape tests."""
    return SchedulerPlan(
        plan_id=plan_id,
        schema_version=1,
        request_id=request_id,
        scope=scope,
        started_at=started_at,
        ended_at=ended_at,
        query_features={'word_count': 5, 'temporal_nature': False},
        route_decision={
            'recommended_strategy': 'hybrid',
            'confidence': 0.72,
            'alpha': 0.5,
            'reasoning': 'mixed signal',
            'scores': {'hybrid': 0.72, 'episodic': 0.6},
        },
        learnable_route={
            'selected_agents': ['hippocampus', 'temporal_lobe'],
            'scores': [0.81, 0.62],
        },
        capability_decision={'capability': 'fact_recall', 'score': 0.88},
        agent_dispatch=['hippocampus', 'temporal_lobe', 'prefrontal'],
        llm_call_summary=[
            {
                'model_id': 'gpt-4',
                'temperature': 0.0,
                'prompt_sha256': 'abcd1234',
                'response_token_count': 42,
                'elapsed_ms': 1230,
            },
        ],
        random_state={},
        policy_version='route_policy_v2',
        metadata={'note': 'first run'},
    )


# --------------------------------------------------------------------- #
# 1. SchedulerPlan schema                                               #
# --------------------------------------------------------------------- #

class TestSchedulerPlanSchema:

    def test_plan_is_frozen_dataclass(self):
        plan = _example_plan()
        with pytest.raises((FrozenInstanceError, AttributeError)):
            plan.policy_version = 'tampered'  # type: ignore[misc]

    def test_plan_required_fields_present(self):
        plan = _example_plan()
        assert plan.plan_id == 'plan_123'
        assert plan.schema_version == 1
        assert plan.request_id == 'req_abc'
        assert plan.scope == 'default'
        assert plan.started_at == 1.0
        assert plan.ended_at == 2.0
        assert plan.policy_version == 'route_policy_v2'

    def test_plan_to_dict_roundtrip(self):
        plan = _example_plan()
        d = plan.to_dict()
        # JSON-serialisable.
        json.dumps(d)
        again = SchedulerPlan.from_dict(d)
        assert again == plan

    def test_plan_schema_version_is_one(self):
        plan = _example_plan()
        assert plan.schema_version == 1

    def test_make_plan_id_is_uuid_hex(self):
        a = make_plan_id()
        b = make_plan_id()
        assert a != b
        assert len(a) == 32
        assert len(b) == 32
        # uuid4 hex is lowercase a-f0-9 only.
        assert all(c in '0123456789abcdef' for c in a)


# --------------------------------------------------------------------- #
# 2. Default values for optional fields                                 #
# --------------------------------------------------------------------- #

class TestDefaultValues:
    """Per the 4.0 design + user instruction: missing optional
    fields default to empty {} or [], NEVER None. Stable schema
    is more important than precise typing here — replay tooling
    can rely on iteration without None-checks."""

    def test_make_plan_minimum_args_defaults_optional_to_empty(self):
        """``make_plan`` accepts only the load-bearing fields and
        fills the rest with empty containers."""
        plan = make_plan(
            request_id='req_001',
            scope='default',
            started_at=1.0,
            ended_at=2.0,
        )
        # Required identity fields filled in.
        assert plan.request_id == 'req_001'
        assert plan.scope == 'default'
        # Optional structures default to empty, not None.
        assert plan.query_features == {}
        assert plan.route_decision == {}
        assert plan.learnable_route == {}
        assert plan.capability_decision == {}
        assert plan.agent_dispatch == []
        assert plan.llm_call_summary == []
        assert plan.random_state == {}
        # policy_version is a stable string identifier (Phase 4.1
        # ships a default; later phases may bump it).
        assert isinstance(plan.policy_version, str)
        assert plan.policy_version  # non-empty

    def test_make_plan_does_not_emit_none_for_dict_fields(self):
        """Defensive — JSONL replay tools must not have to handle
        a `None` where they expect a `{}` or `[]`."""
        plan = make_plan(
            request_id='req_002', scope='default',
            started_at=0.0, ended_at=0.1,
        )
        d = plan.to_dict()
        for k in (
            'query_features', 'route_decision', 'learnable_route',
            'capability_decision', 'random_state',
        ):
            assert d[k] == {}, f'{k} must default to empty dict, got {d[k]!r}'
        for k in ('agent_dispatch', 'llm_call_summary'):
            assert d[k] == [], f'{k} must default to empty list, got {d[k]!r}'


# --------------------------------------------------------------------- #
# 3. RoutePlanLog                                                       #
# --------------------------------------------------------------------- #

class TestRoutePlanLog:

    def test_log_creates_day_directory(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc))
        log = RoutePlanLog(tmp_path, scope='default', clock=clock)
        log.append(_example_plan())
        log.flush()
        assert (tmp_path / '2026-05-04').is_dir()
        assert (tmp_path / '2026-05-04' / 'route_plans.jsonl').is_file()
        log.close()

    def test_append_flush_then_read(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc))
        log = RoutePlanLog(tmp_path, scope='default', clock=clock)
        plan = _example_plan(plan_id='p1', request_id='r1')
        log.append(plan)
        log.flush()
        roundtrip = log.read_all()
        assert len(roundtrip) == 1
        assert roundtrip[0] == plan
        log.close()

    def test_close_idempotent(self, tmp_path: Path):
        log = RoutePlanLog(tmp_path, scope='default')
        log.close()
        log.close()  # no exception

    def test_close_implies_flush(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc))
        log = RoutePlanLog(tmp_path, scope='default', clock=clock)
        log.append(_example_plan(plan_id='close_test'))
        log.close()  # no explicit flush
        log2 = RoutePlanLog(tmp_path, scope='default', clock=clock)
        assert len(log2.read_all()) == 1
        log2.close()

    def test_two_scopes_dont_share_files(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc))
        # Caller-side scope isolation, mirrors ExecutionTraceLog.
        root_a = tmp_path / 'default' / 'route_plans'
        root_b = tmp_path / 'alice' / 'route_plans'
        log_a = RoutePlanLog(root_a, scope='default', clock=clock)
        log_b = RoutePlanLog(root_b, scope='alice', clock=clock)
        a = _example_plan(plan_id='pa', request_id='ra', scope='default')
        b = _example_plan(plan_id='pb', request_id='rb', scope='alice')
        log_a.append(a); log_a.close()
        log_b.append(b); log_b.close()
        a_ids = {
            r.plan_id
            for r in RoutePlanLog(root_a, scope='default', clock=clock).read_all()
        }
        b_ids = {
            r.plan_id
            for r in RoutePlanLog(root_b, scope='alice', clock=clock).read_all()
        }
        assert a.plan_id in a_ids and a.plan_id not in b_ids
        assert b.plan_id in b_ids and b.plan_id not in a_ids


# --------------------------------------------------------------------- #
# 4. Lifecycle integration with BrainInspiredCoordinator               #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
class TestLifecycleIntegration:

    async def _new_coord(self):
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )
        coord = BrainInspiredCoordinator()
        await coord.initialize()
        return coord

    async def test_attach_state_opens_route_plan_log(self):
        coord = await self._new_coord()
        try:
            assert coord.route_plan_log is not None
            assert coord.route_plan_log.is_open
        finally:
            await coord.stop()

    async def test_stop_closes_route_plan_log(self):
        coord = await self._new_coord()
        assert coord.route_plan_log.is_open
        await coord.stop()
        assert not coord.route_plan_log.is_open

    async def test_process_user_input_emits_plan_with_matching_request_id(
        self,
    ):
        """One process_user_input call → one plan, one trace, same
        request_id linking them."""
        coord = await self._new_coord()
        try:
            before_plans = len(coord.route_plan_log.read_all())
            before_traces = len(coord.trace_log.read_all())
            await coord.process_user_input('what year was Alice born?')
            after_plans = coord.route_plan_log.read_all()
            after_traces = coord.trace_log.read_all()

            assert len(after_plans) == before_plans + 1
            assert len(after_traces) == before_traces + 1

            new_plan = after_plans[-1]
            new_trace = after_traces[-1]
            assert new_plan.request_id == new_trace.request_id
            assert new_plan.scope == new_trace.scope
        finally:
            await coord.stop()

    async def test_plan_carries_scope_id(self):
        coord = await self._new_coord()
        try:
            await coord.process_user_input('q')
            plan = coord.route_plan_log.read_all()[-1]
            assert plan.scope == coord.scope_paths.scope_id
        finally:
            await coord.stop()

    async def test_plan_optional_fields_are_empty_not_none(self):
        """Phase 4.1 may not populate every optional field yet;
        the schema must still emit empty containers, not None."""
        coord = await self._new_coord()
        try:
            await coord.process_user_input('q')
            plan = coord.route_plan_log.read_all()[-1]
            d = plan.to_dict()
            for k in (
                'query_features', 'route_decision', 'learnable_route',
                'capability_decision', 'random_state',
            ):
                v = d[k]
                assert v != None, (  # noqa: E711
                    f'plan.{k} must be empty dict, never None'
                )
                assert isinstance(v, dict), (
                    f'plan.{k} must be a dict, got {type(v).__name__}'
                )
            for k in ('agent_dispatch', 'llm_call_summary'):
                v = d[k]
                assert v != None, (  # noqa: E711
                    f'plan.{k} must be empty list, never None'
                )
                assert isinstance(v, list), (
                    f'plan.{k} must be a list, got {type(v).__name__}'
                )
        finally:
            await coord.stop()

    async def test_plan_records_route_decision_when_available(self):
        """If RoutingManager.decide_retrieval_route ran successfully
        during the request, the plan's ``route_decision`` field
        carries the recommended_strategy. (When the runtime
        couldn't resolve a route — e.g. an exception swallowed
        the call — the field stays {} per the default-empty
        invariant.) Either is acceptable; the field is just never
        None."""
        coord = await self._new_coord()
        try:
            await coord.process_user_input('what color is the sky?')
            plan = coord.route_plan_log.read_all()[-1]
            assert isinstance(plan.route_decision, dict)
            # If non-empty, it must include the recommended_strategy
            # key (locked vocabulary from RoutingManager.decide_retrieval_route).
            if plan.route_decision:
                assert 'recommended_strategy' in plan.route_decision
        finally:
            await coord.stop()

    async def test_plan_started_at_le_ended_at(self):
        coord = await self._new_coord()
        try:
            await coord.process_user_input('q')
            plan = coord.route_plan_log.read_all()[-1]
            assert plan.started_at <= plan.ended_at
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 5. Emit failure isolation                                             #
# --------------------------------------------------------------------- #

@pytest.mark.asyncio
class TestEmitFailureIsolation:
    """Locked invariant from Phase 3.1 inherited: passive log
    failures must NEVER affect the user-facing response. Phase
    4.1 keeps that contract for the new plan log too."""

    async def _new_coord(self):
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )
        coord = BrainInspiredCoordinator()
        await coord.initialize()
        return coord

    async def test_route_plan_log_append_failure_does_not_break_request(
        self, monkeypatch,
    ):
        coord = await self._new_coord()
        try:
            def _broken_append(plan):
                raise OSError('disk gone')

            monkeypatch.setattr(coord.route_plan_log, 'append', _broken_append)
            result = await coord.process_user_input('q')
            # process_user_input returns normally despite the
            # broken plan-log append.
            assert result is not None
        finally:
            await coord.stop()

    async def test_route_plan_log_flush_failure_does_not_break_request(
        self, monkeypatch,
    ):
        coord = await self._new_coord()
        try:
            def _broken_flush():
                raise OSError('disk gone')

            monkeypatch.setattr(coord.route_plan_log, 'flush', _broken_flush)
            result = await coord.process_user_input('q')
            assert result is not None
        finally:
            await coord.stop()

    async def test_route_plan_log_none_does_not_break_request(self):
        """Defensive: if route_plan_log got cleared mid-flight
        (lifecycle bug), process_user_input must still return."""
        coord = await self._new_coord()
        try:
            coord.route_plan_log = None
            result = await coord.process_user_input('q')
            assert result is not None
        finally:
            # restore for stop()
            from src.coordination.route_plan import RoutePlanLog
            coord.route_plan_log = RoutePlanLog(
                coord.scope_paths.store_root('route_plans'),
                scope=coord.scope_paths.scope_id,
            )
            await coord.stop()
