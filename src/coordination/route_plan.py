"""BMAM-2 Phase 4.1 — `SchedulerPlan` passive route-plan record.

Contract: ``docs/bmam-2/04-route-replay.md`` §2 (locked schema).

Phase 4.1 scope:
  - ``SchedulerPlan`` frozen dataclass with locked field set
  - ``make_plan()`` factory that defaults all optional structures
    to ``{}`` / ``[]`` (NEVER None — replay tooling iterates these
    without None-checks)
  - per-scope per-day JSONL log (`RoutePlanLog`) mirroring the
    ``ExecutionTraceLog`` shape
  - lifecycle: opens in ``BrainInspiredCoordinator.attach_state``,
    closes in ``stop()``; the coordinator emits one plan per
    ``process_user_input`` in the same finally block as the
    trace

Phase 4.1 explicitly does NOT:
  - run a replay executor (Phase 4.2)
  - mutate routing or plasticity state (passive observer)
  - capture full LLM transcripts (only call summaries — model_id /
    temperature / prompt_sha256 / response_token_count)
  - canonicalise async LLM call ordering (Phase 4.x decision)

Storage layout::

    data/<scope>/route_plans/<YYYY-MM-DD>/route_plans.jsonl

Caller-side scope isolation: the log is constructed against
``ScopePathResolver.store_root('route_plans')`` and does not
concatenate a scope segment internally. The ``scope`` parameter
is metadata used inside individual plan records.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1


# Default policy version stamp. Phase 4.1 ships a single static
# value; Phase 4.x bumps it as the routing policy changes (e.g.
# when LearnableRouter migration in 3.4 ships, this becomes
# 'route_policy_v3' or similar). The string is opaque to the
# replay executor — comparison only.
DEFAULT_POLICY_VERSION = 'route_policy_v2'


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        default=str,
    )


def make_plan_id() -> str:
    """Per-plan opaque identifier (uuid4 hex, 32 chars)."""
    return uuid.uuid4().hex


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------- #
# SchedulerPlan                                                         #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class SchedulerPlan:
    """One plan per ``process_user_input`` call.

    Frozen — once a request returns, its plan is immutable. Sits
    alongside the ``ExecutionTrace`` for the same request_id;
    Phase 4.2's replay executor reads BOTH (trace for the
    end-state diff, plan for the decision diff).

    Field semantics: see ``docs/bmam-2/04-route-replay.md`` §2.
    """
    plan_id: str
    schema_version: int
    request_id: str
    scope: str
    started_at: float
    ended_at: float
    query_features: Dict[str, Any]
    route_decision: Dict[str, Any]
    learnable_route: Dict[str, Any]
    capability_decision: Dict[str, Any]
    agent_dispatch: List[str]
    llm_call_summary: List[Dict[str, Any]]
    random_state: Dict[str, Any]
    policy_version: str
    metadata: Optional[Dict[str, Any]] = None
    # Phase 4.4-a: opaque uuid-hex pointer to a sibling
    # ``MemorySnapshotManifest`` record. ``None`` for pre-4.4
    # plans on disk and for plans where capture was deliberately
    # skipped. Replay tooling falls back to current data/<scope>/
    # behaviour when this is None — back-compat is automatic.
    manifest_id: Optional[str] = None

    # ----- serialisation -----

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            'agent_dispatch':       list(self.agent_dispatch),
            'capability_decision':  dict(self.capability_decision),
            'ended_at':             self.ended_at,
            'learnable_route':      dict(self.learnable_route),
            'llm_call_summary':     [dict(c) for c in self.llm_call_summary],
            'plan_id':              self.plan_id,
            'policy_version':       self.policy_version,
            'query_features':       dict(self.query_features),
            'random_state':         dict(self.random_state),
            'request_id':           self.request_id,
            'route_decision':       dict(self.route_decision),
            'schema_version':       self.schema_version,
            'scope':                self.scope,
            'started_at':           self.started_at,
        }
        if self.metadata is not None:
            d['metadata'] = self.metadata
        # Phase 4.4-a: ``manifest_id`` follows the same
        # optional-field-absent-when-None pattern as ``metadata``.
        # Pre-4.4 plans never had this key, so "key absent" is
        # the back-compat-safe shape on disk.
        if self.manifest_id is not None:
            d['manifest_id'] = self.manifest_id
        return d

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'SchedulerPlan':
        return cls(
            plan_id=d['plan_id'],
            schema_version=d.get('schema_version', SCHEMA_VERSION),
            request_id=d['request_id'],
            scope=d['scope'],
            started_at=float(d['started_at']),
            ended_at=float(d['ended_at']),
            query_features=dict(d.get('query_features') or {}),
            route_decision=dict(d.get('route_decision') or {}),
            learnable_route=dict(d.get('learnable_route') or {}),
            capability_decision=dict(d.get('capability_decision') or {}),
            agent_dispatch=list(d.get('agent_dispatch') or []),
            llm_call_summary=[
                dict(c) for c in (d.get('llm_call_summary') or [])
            ],
            random_state=dict(d.get('random_state') or {}),
            policy_version=str(d.get('policy_version', DEFAULT_POLICY_VERSION)),
            metadata=d.get('metadata'),
            manifest_id=d.get('manifest_id'),
        )


def make_plan(
    *,
    request_id: str,
    scope: str,
    started_at: float,
    ended_at: float,
    plan_id: Optional[str] = None,
    query_features: Optional[Dict[str, Any]] = None,
    route_decision: Optional[Dict[str, Any]] = None,
    learnable_route: Optional[Dict[str, Any]] = None,
    capability_decision: Optional[Dict[str, Any]] = None,
    agent_dispatch: Optional[List[str]] = None,
    llm_call_summary: Optional[List[Dict[str, Any]]] = None,
    random_state: Optional[Dict[str, Any]] = None,
    policy_version: str = DEFAULT_POLICY_VERSION,
    metadata: Optional[Dict[str, Any]] = None,
    manifest_id: Optional[str] = None,
) -> SchedulerPlan:
    """Factory. All optional structures default to empty containers
    (``{}`` / ``[]``) — never None. Replay tooling can iterate
    every field without None-checks.

    ``plan_id`` is auto-generated if omitted.
    ``manifest_id`` (Phase 4.4-a) is opaque uuid hex pointing at
    a sibling MemorySnapshotManifest record; defaults to None for
    pre-4.4 callers.
    """
    return SchedulerPlan(
        plan_id=plan_id if plan_id is not None else make_plan_id(),
        schema_version=SCHEMA_VERSION,
        request_id=request_id,
        scope=scope,
        started_at=float(started_at),
        ended_at=float(ended_at),
        query_features=dict(query_features) if query_features else {},
        route_decision=dict(route_decision) if route_decision else {},
        learnable_route=dict(learnable_route) if learnable_route else {},
        capability_decision=(
            dict(capability_decision) if capability_decision else {}
        ),
        agent_dispatch=list(agent_dispatch) if agent_dispatch else [],
        llm_call_summary=(
            [dict(c) for c in llm_call_summary] if llm_call_summary else []
        ),
        random_state=dict(random_state) if random_state else {},
        policy_version=policy_version,
        metadata=metadata,
        manifest_id=manifest_id,
    )


# --------------------------------------------------------------------- #
# RoutePlanLog                                                          #
# --------------------------------------------------------------------- #

class RoutePlanLog:
    """Per-scope, per-day append-only JSONL log.

    Layout (Phase 4.1)::

        <root>/<YYYY-MM-DD>/route_plans.jsonl

    ``root`` is the per-scope route_plans dir the caller obtains
    from ``ScopePathResolver.store_root('route_plans')``. The
    ``scope`` parameter is retained as metadata used inside
    individual plan records but does not affect the on-disk path
    — caller-side resolver owns the namespace boundary.

    ``legacy_roots`` (default-scope-only convenience) is searched
    for prior-layout day files on read; writes always go to
    ``root``. Mirrors the trace / signal / application log shape.
    Phase 4.1 defaults to ``[]`` — there is no pre-Phase-4 plan
    history to consult.
    """

    def __init__(
        self,
        root: Path,
        *,
        scope: str,
        clock: Optional[Callable[[], datetime]] = None,
        legacy_roots: Optional[List[Path]] = None,
    ) -> None:
        self._root = Path(root)
        self._scope = scope
        self._clock = clock or _utc_now
        self._scope_dir = self._root
        self._legacy_roots: List[Path] = [
            Path(p) for p in (legacy_roots or [])
        ]
        self._fp = None
        self._current_day: Optional[str] = None
        self._closed = False

    # ----- properties -----

    @property
    def root(self) -> Path:
        return self._root

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def legacy_roots(self) -> List[Path]:
        return list(self._legacy_roots)

    @property
    def is_open(self) -> bool:
        return not self._closed

    # ----- path resolution -----

    def _today(self) -> str:
        return self._clock().strftime('%Y-%m-%d')

    def current_path(self) -> Path:
        return self._scope_dir / self._today() / 'route_plans.jsonl'

    def _ensure_handle_for_today(self) -> None:
        if self._closed:
            raise RuntimeError(
                f'append after close: scope={self._scope!r}'
            )
        today = self._today()
        if self._fp is not None and self._current_day == today:
            return
        if self._fp is not None:
            try:
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None
        path = self._scope_dir / today / 'route_plans.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, plan: SchedulerPlan) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(plan.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'route_plan: flush failed: {e}')

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._fp is not None:
                try:
                    self._fp.flush()
                finally:
                    self._fp.close()
        finally:
            self._fp = None
            self._closed = True

    # ----- read -----

    def _read_root(self, root: Path) -> List[SchedulerPlan]:
        if not root.exists():
            return []
        plans: List[SchedulerPlan] = []
        for day_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            f = day_dir / 'route_plans.jsonl'
            if not f.is_file():
                continue
            with f.open('r', encoding='utf-8') as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            f'route_plan: skipping malformed line in {f}: {e}'
                        )
                        continue
                    plans.append(SchedulerPlan.from_dict(d))
        return plans

    def read_all(self) -> List[SchedulerPlan]:
        """Return every plan under all roots, ordered legacy-first
        then current root, day-asc inside each.
        """
        plans: List[SchedulerPlan] = []
        for root in self._legacy_roots:
            plans.extend(self._read_root(root))
        plans.extend(self._read_root(self._root))
        return plans
