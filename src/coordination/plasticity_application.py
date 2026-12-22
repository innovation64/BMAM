"""BMAM-2 Phase 3.3b — PlasticitySignal consumption: application
schema, log, and helpers.

Contract: ``docs/bmam-2/03-plasticity-consumption.md``.

Phase 3.3b boundary:
  - This module owns the audit-trail dataclass
    (``PlasticityApplication``), its per-scope per-day JSONL log
    (``PlasticityApplicationLog``), and the pure-function
    consumption matrix (``classify_band``).
  - It also exposes orphan detection (``find_orphan_signals``)
    and a replay summariser (``replay_applications``) that the
    consumer uses to validate the no-state-change-without-audit
    contract.
  - The actual mutator — ``RoutingManager.consume_signal`` — lives
    in ``routing_manager.py``. Phase 3.3b explicitly does NOT
    migrate LearningManager, LearnableRouter, retriever weights,
    memory weights, or compression rules; those wait until
    RoutingManager proves stable (Phase 3.3c gate).

Critical invariant (locked):

    no PlasticityApplication record ⇒ no weight mutation

The consumer must persist the application BEFORE the mutation
(append + flush, then mutate). The inverse risks a weight change
without audit, which Phase 5 event-sourced rollback cannot
recover from.
"""

from __future__ import annotations

import enum
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .plasticity_signal import (
    PlasticitySignal,
    PlasticitySignalLog,
    SignalSource,
    SignalTarget,
    TargetKind,
    _canonical_json,
)


logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1


# --------------------------------------------------------------------- #
# Band — locked consumption matrix                                      #
# --------------------------------------------------------------------- #

class Band(enum.Enum):
    """Reach allowed for a given signal.

    Values mirror ``docs/bmam-2/03-plasticity-consumption.md``
    §"Consumption matrix" exactly. Renaming a value is a contract
    change.
    """
    RECORD_ONLY = 'record_only'
    USER_SCOPE = 'user_scope'
    GLOBAL = 'global'

    @classmethod
    def parse(cls, value: Union['Band', str]) -> 'Band':
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            for m in cls:
                if m.value == value:
                    return m
        raise ValueError(
            f'unknown Band: {value!r}; allowed: {[m.value for m in cls]}'
        )


def classify_band(signal: PlasticitySignal) -> Band:
    """Pure function. Implements the design-doc matrix:

      - HEURISTIC: always RECORD_ONLY (override).
      - ENVIRONMENT: never GLOBAL — RECORD_ONLY below 0.5,
        USER_SCOPE at/above 0.5 (override).
      - USER / EVALUATOR / ARBITER: r<0.5 → RECORD_ONLY,
        0.5≤r<0.8 → USER_SCOPE, r≥0.8 → GLOBAL.
    """
    src = signal.source
    r = signal.reliability
    if src == SignalSource.HEURISTIC:
        return Band.RECORD_ONLY
    if src == SignalSource.ENVIRONMENT:
        if r < 0.5:
            return Band.RECORD_ONLY
        return Band.USER_SCOPE
    # USER / EVALUATOR / ARBITER
    if r < 0.5:
        return Band.RECORD_ONLY
    if r < 0.8:
        return Band.USER_SCOPE
    return Band.GLOBAL


# --------------------------------------------------------------------- #
# PlasticityApplication                                                 #
# --------------------------------------------------------------------- #

def make_application_id() -> str:
    """Per-application opaque identifier (uuid4 hex, 32 chars)."""
    return uuid.uuid4().hex


@dataclass(frozen=True)
class PlasticityApplication:
    """One record of a consumed PlasticitySignal.

    Frozen — once written, an application is immutable. Phase 5
    rollback walks ``before_weight``/``after_weight``/``applied_delta``
    backwards over the log to reconstruct prior state, so any
    mutation would invalidate the audit trail.
    """
    application_id: str
    schema_version: int
    scope: str
    ts: float
    signal_id: str
    target: SignalTarget
    before_weight: float
    after_weight: float
    base_delta: float
    applied_delta: float
    consumer: str
    band: Band
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            'application_id': self.application_id,
            'applied_delta': self.applied_delta,
            'band':           self.band.value,
            'base_delta':     self.base_delta,
            'before_weight':  self.before_weight,
            'after_weight':   self.after_weight,
            'consumer':       self.consumer,
            'schema_version': self.schema_version,
            'scope':          self.scope,
            'signal_id':      self.signal_id,
            'target':         self.target.to_dict(),
            'ts':             self.ts,
        }
        if self.metadata is not None:
            d['metadata'] = self.metadata
        return d

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'PlasticityApplication':
        return cls(
            application_id=d['application_id'],
            schema_version=d.get('schema_version', SCHEMA_VERSION),
            scope=d['scope'],
            ts=float(d['ts']),
            signal_id=d['signal_id'],
            target=SignalTarget.from_dict(d['target']),
            before_weight=float(d['before_weight']),
            after_weight=float(d['after_weight']),
            base_delta=float(d['base_delta']),
            applied_delta=float(d['applied_delta']),
            consumer=d['consumer'],
            band=Band.parse(d['band']),
            metadata=d.get('metadata'),
        )


def make_application(
    *,
    scope: str,
    signal_id: str,
    target: SignalTarget,
    before_weight: float,
    after_weight: float,
    base_delta: float,
    applied_delta: float,
    consumer: str,
    band: Union[Band, str],
    metadata: Optional[Dict[str, Any]] = None,
) -> PlasticityApplication:
    """Factory that auto-fills ``application_id``, ``schema_version``,
    and ``ts``, and validates the ``band`` value at construction.
    """
    if not isinstance(target, SignalTarget):
        raise ValueError(
            f'target must be SignalTarget, got {type(target).__name__}'
        )
    band_value = Band.parse(band)
    return PlasticityApplication(
        application_id=make_application_id(),
        schema_version=SCHEMA_VERSION,
        scope=scope,
        ts=time.time(),
        signal_id=signal_id,
        target=target,
        before_weight=float(before_weight),
        after_weight=float(after_weight),
        base_delta=float(base_delta),
        applied_delta=float(applied_delta),
        consumer=consumer,
        band=band_value,
        metadata=metadata,
    )


# --------------------------------------------------------------------- #
# PlasticityApplicationLog                                              #
# --------------------------------------------------------------------- #

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PlasticityApplicationLog:
    """Per-scope, per-day append-only JSONL log.

    Layout (mirrors PlasticitySignalLog after Phase 6.4)::

        <root>/<YYYY-MM-DD>/applications.jsonl

    ``root`` is the per-scope applications dir the caller obtains
    from ``ScopePathResolver.store_root('applications')``. The
    log does not concatenate a scope segment internally — the
    caller-side resolver owns the namespace boundary. The
    ``scope`` parameter is retained as metadata used inside
    individual application records but does not affect the
    on-disk path.

    ``legacy_roots`` (default-scope-only convenience) is searched
    for prior-layout day files on read; writes always go to
    ``root``. Mirrors the signal log's legacy reader.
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
        return self._scope_dir / self._today() / 'applications.jsonl'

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
        path = self._scope_dir / today / 'applications.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, application: PlasticityApplication) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(application.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'plasticity_application: flush failed: {e}')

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

    def _read_root(self, root: Path) -> List[PlasticityApplication]:
        if not root.exists():
            return []
        applications: List[PlasticityApplication] = []
        for day_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            f = day_dir / 'applications.jsonl'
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
                            f'plasticity_application: skipping malformed '
                            f'line in {f}: {e}'
                        )
                        continue
                    applications.append(
                        PlasticityApplication.from_dict(d)
                    )
        return applications

    def read_all(self) -> List[PlasticityApplication]:
        """Return every application under all roots, ordered
        legacy-first then current root, day-ascending inside each.
        """
        results: List[PlasticityApplication] = []
        for root in self._legacy_roots:
            results.extend(self._read_root(root))
        results.extend(self._read_root(self._root))
        return results


# --------------------------------------------------------------------- #
# Audit helpers                                                         #
# --------------------------------------------------------------------- #

def find_orphan_signals(
    signal_log: PlasticitySignalLog,
    application_log: PlasticityApplicationLog,
) -> List[str]:
    """Return signal_ids present in ``signal_log`` that have no
    backing application in ``application_log``. Order preserves
    signal-log ordering so the caller can correlate with day
    boundaries.

    Used at boot time to detect the "crash between signal append
    and application append" case. The locked policy is: log a
    warning, do NOT auto-apply. Phase 5 may add quarantine/replay.
    """
    consumed = {a.signal_id for a in application_log.read_all()}
    return [
        s.signal_id for s in signal_log.read_all()
        if s.signal_id not in consumed
    ]


def replay_applications(
    applications: List[PlasticityApplication],
) -> Dict[Tuple[TargetKind, str], float]:
    """Sum ``applied_delta`` per ``(target.kind, target.id)`` across
    a sequence of applications. The resulting dict is the audit-log
    view of total weight movement per target, which must agree with
    the live state if no out-of-band writes happened.
    """
    net: Dict[Tuple[TargetKind, str], float] = {}
    for a in applications:
        key = (a.target.kind, a.target.id)
        net[key] = net.get(key, 0.0) + a.applied_delta
    return net
