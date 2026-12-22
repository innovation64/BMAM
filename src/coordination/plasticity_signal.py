"""BMAM-2 Phase 3.2 — `PlasticitySignal` passive feedback stream.

Contract: ``docs/bmam-2/03-trace.md`` §PlasticitySignal.

Phase 3.2 scope:
  - locked source vocabulary (USER / EVALUATOR / ENVIRONMENT /
    ARBITER / HEURISTIC) with a reliability ladder enforced at
    construction time.
  - locked target vocabulary (AGENT / ROUTE / RETRIEVER / MEMORY /
    COMPRESSION_RULE).
  - per-scope, per-day JSONL log mirroring ExecutionTraceLog.
  - emit sites are wired in BrainInspiredCoordinator (Phase 3.2
    feat commit). No subscriber consumes signals — they are
    observed only via the log.

Phase 3.2 explicitly does NOT:
  - feed signals into routing weights, learning, or memory updates
  - dedupe across replays
  - cap signal volume — Phase 3.3 will decide retention.
"""

from __future__ import annotations

import enum
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union


logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1


# --------------------------------------------------------------------- #
# Vocabulary                                                            #
# --------------------------------------------------------------------- #

class SignalSource(enum.Enum):
    """Where a plasticity signal came from. Adding a value is a
    contract change — the reliability ladder below depends on the
    enum being closed.
    """
    USER = 'user'
    EVALUATOR = 'evaluator'
    ENVIRONMENT = 'environment'
    ARBITER = 'arbiter'
    HEURISTIC = 'heuristic'

    @classmethod
    def parse(cls, value: Union['SignalSource', str]) -> 'SignalSource':
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            key = value.strip().upper()
            if key in cls.__members__:
                return cls[key]
        raise ValueError(
            f'unknown SignalSource: {value!r}; allowed: '
            f'{sorted(cls.__members__)}'
        )


class TargetKind(enum.Enum):
    """What the signal is about.

    AGENT             — a single brain-region or capability agent
    ROUTE             — a routing tier / query-type lane
    RETRIEVER         — a retriever variant (BM25/dense/KG/fusion)
    MEMORY            — a specific memory record (memory_id)
    COMPRESSION_RULE  — a stored compression / summarisation rule
    """
    AGENT = 'agent'
    ROUTE = 'route'
    RETRIEVER = 'retriever'
    MEMORY = 'memory'
    COMPRESSION_RULE = 'compression_rule'

    @classmethod
    def parse(cls, value: Union['TargetKind', str]) -> 'TargetKind':
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            key = value.strip().upper()
            if key in cls.__members__:
                return cls[key]
        raise ValueError(
            f'unknown TargetKind: {value!r}; allowed: '
            f'{sorted(cls.__members__)}'
        )


# Reliability ladder — locked.
#
# HEURISTIC signals come from rule-based guesses with no human
# in the loop, so their cap is 0.3 (consumers in Phase 3.3 will
# use this band as "advisory only").
#
# ENVIRONMENT signals come from telemetry / scripted checks; they
# are stronger than rules of thumb but weaker than human or
# arbiter feedback, so they are bounded at 0.5.
#
# USER, EVALUATOR, and ARBITER signals can claim any reliability
# in (0, 1.0], reflecting the trust we place in their source.
_RELIABILITY_CAPS: Dict[SignalSource, float] = {
    SignalSource.HEURISTIC: 0.3,
    SignalSource.ENVIRONMENT: 0.5,
    SignalSource.USER: 1.0,
    SignalSource.EVALUATOR: 1.0,
    SignalSource.ARBITER: 1.0,
}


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


def make_signal_id() -> str:
    """Per-signal opaque identifier (uuid4 hex, 32 chars)."""
    return uuid.uuid4().hex


# --------------------------------------------------------------------- #
# SignalTarget                                                          #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class SignalTarget:
    """What the signal is observing — kind + opaque id.

    The ``id`` is interpreted by Phase 3.3 consumers; for routes it
    is typically the query_type ("factual", "temporal"); for
    agents it is the agent_id; for memories it is the memory_id.
    """
    kind: TargetKind
    id: str

    def __post_init__(self) -> None:
        # Normalise enum-like strings at construction so callers can
        # pass either form interchangeably (mirrors TraceStatus.parse).
        kind = self.kind
        if not isinstance(kind, TargetKind):
            object.__setattr__(self, 'kind', TargetKind.parse(kind))
        if not isinstance(self.id, str) or not self.id:
            raise ValueError(
                f'SignalTarget.id must be non-empty string, got {self.id!r}'
            )

    def to_dict(self) -> Dict[str, Any]:
        return {'id': self.id, 'kind': self.kind.value}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'SignalTarget':
        return cls(kind=TargetKind.parse(d['kind']), id=d['id'])


# --------------------------------------------------------------------- #
# PlasticitySignal                                                      #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class PlasticitySignal:
    """One observation that could plausibly inform plasticity.

    Frozen — once emitted, a signal is immutable.
    """
    signal_id: str
    schema_version: int
    scope: str
    ts: float
    source: SignalSource
    reliability: float
    target: SignalTarget
    polarity: float
    evidence: List[str]
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            'evidence':       list(self.evidence),
            'polarity':       self.polarity,
            'reliability':    self.reliability,
            'schema_version': self.schema_version,
            'scope':          self.scope,
            'signal_id':      self.signal_id,
            'source':         self.source.value,
            'target':         self.target.to_dict(),
            'ts':             self.ts,
        }
        if self.metadata is not None:
            d['metadata'] = self.metadata
        return d

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'PlasticitySignal':
        return cls(
            signal_id=d['signal_id'],
            schema_version=d.get('schema_version', SCHEMA_VERSION),
            scope=d['scope'],
            ts=d['ts'],
            source=SignalSource.parse(d['source']),
            reliability=float(d['reliability']),
            target=SignalTarget.from_dict(d['target']),
            polarity=float(d['polarity']),
            evidence=list(d.get('evidence') or []),
            metadata=d.get('metadata'),
        )


def make_signal(
    *,
    scope: str,
    source: Union[SignalSource, str],
    reliability: float,
    target: SignalTarget,
    polarity: float,
    evidence: List[str],
    metadata: Optional[Dict[str, Any]] = None,
) -> PlasticitySignal:
    """Factory enforcing the source-typed reliability ladder.

    Raises ``ValueError`` if reliability/polarity are out of range
    or if the source's reliability cap is exceeded.
    """
    src = SignalSource.parse(source)
    if not isinstance(reliability, (int, float)):
        raise ValueError(f'reliability must be numeric, got {reliability!r}')
    reliability = float(reliability)
    if reliability < 0.0 or reliability > 1.0:
        raise ValueError(
            f'reliability must be in [0.0, 1.0], got {reliability}'
        )
    cap = _RELIABILITY_CAPS[src]
    if reliability > cap:
        raise ValueError(
            f'{src.name} reliability {reliability} exceeds cap {cap} '
            f'(see docs/bmam-2/03-trace.md §PlasticitySignal)'
        )
    if not isinstance(polarity, (int, float)):
        raise ValueError(f'polarity must be numeric, got {polarity!r}')
    polarity = float(polarity)
    if polarity < -1.0 or polarity > 1.0:
        raise ValueError(
            f'polarity must be in [-1.0, 1.0], got {polarity}'
        )
    if not isinstance(target, SignalTarget):
        raise ValueError(
            f'target must be SignalTarget, got {type(target).__name__}'
        )
    return PlasticitySignal(
        signal_id=make_signal_id(),
        schema_version=SCHEMA_VERSION,
        scope=scope,
        ts=time.time(),
        source=src,
        reliability=reliability,
        target=target,
        polarity=polarity,
        evidence=list(evidence),
        metadata=metadata,
    )


# --------------------------------------------------------------------- #
# PlasticitySignalLog                                                   #
# --------------------------------------------------------------------- #

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PlasticitySignalLog:
    """Per-scope, per-day append-only JSONL log.

    Layout (Phase 6.4)::

        <root>/<YYYY-MM-DD>/signals.jsonl

    `root` is now the per-scope signals directory the caller
    obtains from ``ScopePathResolver.store_root('signals')``. The
    log no longer concatenates a scope segment internally — the
    namespace boundary is owned by the resolver. The ``scope``
    parameter is retained as metadata used inside individual
    signal records but does not affect the on-disk path.

    Phase 6.4 addition:
      - ``legacy_roots`` — extra read-only directories searched
        for prior-layout day files. The default-scope resolver
        feeds this with the historical ``data/signals/default/``
        root. Writes always go to ``root``.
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
        # Phase 6.4: root IS the per-scope signals dir. No internal
        # scope concatenation — caller-side resolver owns that.
        self._scope_dir = self._root
        self._legacy_roots: List[Path] = [Path(p) for p in (legacy_roots or [])]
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
        return self._scope_dir / self._today() / 'signals.jsonl'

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
        path = self._scope_dir / today / 'signals.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, signal: PlasticitySignal) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(signal.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'plasticity_signal: flush failed: {e}')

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

    def _read_root(self, root: Path) -> List[PlasticitySignal]:
        if not root.exists():
            return []
        signals: List[PlasticitySignal] = []
        for day_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            f = day_dir / 'signals.jsonl'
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
                            f'plasticity_signal: skipping malformed line in {f}: {e}'
                        )
                        continue
                    signals.append(PlasticitySignal.from_dict(d))
        return signals

    def read_all(self) -> List[PlasticitySignal]:
        """Return every signal under all roots, ordered legacy-first
        then current root, with day-ascending order inside each
        root.
        """
        signals: List[PlasticitySignal] = []
        for root in self._legacy_roots:
            signals.extend(self._read_root(root))
        signals.extend(self._read_root(self._root))
        return signals
