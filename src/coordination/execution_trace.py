"""BMAM-2 Phase 3 — `ExecutionTrace` passive request-level log.

Contract: ``docs/bmam-2/03-trace.md``.

Phase 3.1 scope:
  - 13-field `ExecutionTrace` dataclass (locked vocabulary)
  - `TraceStatus` enum (SUCCESS / ERROR / TIMEOUT — adding a value
    is a contract change)
  - `make_request_id()` helper (uuid4 hex, 32 chars)
  - per-scope, per-day `ExecutionTraceLog`
    (``<root>/<scope>/<YYYY-MM-DD>/traces.jsonl``)
  - call-return visibility: flush at end of `process_user_input`,
    fsync on close

Phase 3.1 explicitly does NOT:
  - feed traces into any plasticity signal (Phase 3.2+)
  - replace/influence routing or answers (passive observer)
  - dedupe across replays (consumers do that, Phase 5+)
"""

from __future__ import annotations

import enum
import json
import logging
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

class TraceStatus(enum.Enum):
    """Outcome of one ``process_user_input`` call.

    Adding a value here is a contract change — update 03-trace.md
    first. Phase 3.1 callers do not branch on the status; downstream
    plasticity (Phase 3.2) will.
    """
    SUCCESS = 'success'
    ERROR = 'error'
    TIMEOUT = 'timeout'

    @classmethod
    def parse(cls, value: Union['TraceStatus', str]) -> 'TraceStatus':
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            key = value.strip().upper()
            if key in cls.__members__:
                return cls[key]
        raise ValueError(
            f'unknown TraceStatus: {value!r}; allowed: '
            f'{sorted(cls.__members__)}'
        )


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


def make_request_id() -> str:
    """Per-request opaque identifier (uuid4 hex, 32 chars)."""
    return uuid.uuid4().hex


# --------------------------------------------------------------------- #
# ExecutionTrace                                                        #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class ExecutionTrace:
    """One trace per ``process_user_input`` call.

    Frozen — once a request returns, its trace is immutable. Field
    naming follows user-confirmed snake_case: started_at / ended_at,
    not start_ts / end_ts.
    """
    request_id: str
    schema_version: int
    scope: str
    query: str
    started_at: float
    ended_at: float
    status: TraceStatus
    agents_involved: List[str]
    retrieved_memory_ids: List[str]
    strategies_used: List[str]
    fallbacks_used: List[str]
    errors: List[str]
    final_answer: str
    confidence: Optional[float]

    # ------------------------------------------------------------- #
    # Serialisation                                                 #
    # ------------------------------------------------------------- #

    def to_dict(self) -> Dict[str, Any]:
        return {
            'agents_involved':      list(self.agents_involved),
            'confidence':           self.confidence,
            'ended_at':             self.ended_at,
            'errors':               list(self.errors),
            'fallbacks_used':       list(self.fallbacks_used),
            'final_answer':         self.final_answer,
            'query':                self.query,
            'request_id':           self.request_id,
            'retrieved_memory_ids': list(self.retrieved_memory_ids),
            'schema_version':       self.schema_version,
            'scope':                self.scope,
            'started_at':           self.started_at,
            'status':               self.status.value,
            'strategies_used':      list(self.strategies_used),
        }

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'ExecutionTrace':
        return cls(
            request_id=d['request_id'],
            schema_version=d.get('schema_version', SCHEMA_VERSION),
            scope=d['scope'],
            query=d['query'],
            started_at=d['started_at'],
            ended_at=d['ended_at'],
            status=TraceStatus.parse(d['status']),
            agents_involved=list(d.get('agents_involved') or []),
            retrieved_memory_ids=list(d.get('retrieved_memory_ids') or []),
            strategies_used=list(d.get('strategies_used') or []),
            fallbacks_used=list(d.get('fallbacks_used') or []),
            errors=list(d.get('errors') or []),
            final_answer=d.get('final_answer', ''),
            confidence=d.get('confidence'),
        )


def make_trace(
    *,
    request_id: str,
    scope: str,
    query: str,
    started_at: float,
    ended_at: float,
    status: Union[TraceStatus, str],
    agents_involved: List[str],
    retrieved_memory_ids: List[str],
    strategies_used: List[str],
    fallbacks_used: List[str],
    errors: List[str],
    final_answer: str,
    confidence: Optional[float],
) -> ExecutionTrace:
    """Factory mirroring make_event(). Accepts ``status`` as enum or
    string; rejects unknown strings with ValueError."""
    return ExecutionTrace(
        request_id=request_id,
        schema_version=SCHEMA_VERSION,
        scope=scope,
        query=query,
        started_at=started_at,
        ended_at=ended_at,
        status=TraceStatus.parse(status),
        agents_involved=list(agents_involved),
        retrieved_memory_ids=list(retrieved_memory_ids),
        strategies_used=list(strategies_used),
        fallbacks_used=list(fallbacks_used),
        errors=list(errors),
        final_answer=final_answer,
        confidence=confidence,
    )


# --------------------------------------------------------------------- #
# ExecutionTraceLog                                                     #
# --------------------------------------------------------------------- #

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ExecutionTraceLog:
    """Per-scope, per-day append-only JSONL log.

    Layout (Phase 6.4)::

        <root>/<YYYY-MM-DD>/traces.jsonl

    `root` is now the per-scope traces directory the caller
    obtains from ``ScopePathResolver.store_root('traces')``. The
    log no longer concatenates a scope segment internally — the
    namespace boundary is owned by the resolver, not by this
    class. The ``scope`` parameter is retained as metadata used
    inside individual trace records but does not affect the
    on-disk path. (Pre-Phase-6.4 callers passed a global root
    plus scope; that layout is now expressed as caller-side
    composition.)

    The day component lets long-running scopes rotate without one
    file growing unboundedly, and lets debugging tools cheaply
    scope to a session window. Rotation happens on the next append
    after the wall clock crosses midnight UTC.

    Phase 6.4 addition:
      - ``legacy_roots`` — extra read-only directories searched
        for prior-layout day files. The default-scope resolver
        feeds this with the historical
        ``data/traces/default/`` root. Writes always go to
        ``root``.

    Phase 3.1 contract (unchanged):
      - ``append(trace)`` writes synchronously; Python-level buffering
        is permitted (no per-trace fsync).
      - ``flush()`` makes everything appended so far visible to a
        fresh reader. The coordinator calls this once per request.
      - ``close()`` flushes then closes the file handle. Idempotent.
      - ``read_all()`` returns every trace under all roots, ordered
        legacy-first then current, day-asc within each root.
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
        # Phase 6.4: root IS the per-scope traces dir. No internal
        # scope concatenation — the caller-side resolver owns that.
        self._scope_dir = self._root
        self._legacy_roots: List[Path] = [Path(p) for p in (legacy_roots or [])]
        # File handle is opened lazily — first append decides the
        # day directory based on the clock at write time.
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
        return self._scope_dir / self._today() / 'traces.jsonl'

    def _ensure_handle_for_today(self) -> None:
        if self._closed:
            raise RuntimeError(
                f'append after close: scope={self._scope!r}'
            )
        today = self._today()
        if self._fp is not None and self._current_day == today:
            return
        # Either first append, or day rolled over — close the old
        # handle and open a fresh one for today's directory.
        if self._fp is not None:
            try:
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None
        path = self._scope_dir / today / 'traces.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, trace: ExecutionTrace) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None  # for type-checkers
        self._fp.write(trace.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'execution_trace: flush failed: {e}')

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

    def _read_root(self, root: Path) -> List[ExecutionTrace]:
        if not root.exists():
            return []
        traces: List[ExecutionTrace] = []
        # Day directories sort lexicographically the same as
        # chronologically because of the YYYY-MM-DD format.
        for day_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            f = day_dir / 'traces.jsonl'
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
                            f'execution_trace: skipping malformed line in {f}: {e}'
                        )
                        continue
                    traces.append(ExecutionTrace.from_dict(d))
        return traces

    def read_all(self) -> List[ExecutionTrace]:
        """Return every trace under all roots, ordered legacy-first
        then current root, with day-ascending order inside each
        root. Always opens files fresh; the writer's buffer is
        independent.
        """
        traces: List[ExecutionTrace] = []
        for root in self._legacy_roots:
            traces.extend(self._read_root(root))
        traces.extend(self._read_root(self._root))
        return traces
