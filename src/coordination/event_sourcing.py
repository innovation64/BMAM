"""BMAM-2 Phase 5.1 — MaterializedView protocol + MemoryFactView
+ EventSnapshot schema/log.

Schema-only foundation for Phase 5 event sourcing. No replayer
(5.2), no undo (5.3), no time-travel (5.4), no Phase 4 executor
integration (5.5).

Locked vocabulary per ``docs/bmam-2/05-event-sourcing.md``:

  - A **materialized view** is a namespace of pure-function
    reducers + a stable ``view_id`` class attribute. State is
    held externally and threaded through
    ``apply(state, event) -> state'``. The view class never
    holds mutable state of its own — that's how 5.2's replayer
    can fold the same events twice and get byte-equal output.

  - ``MemoryFactView`` (``view_id = 'memory_facts.v1'``) folds
    ``EXTRACT_FACT`` events into a dict keyed by
    ``content.fact_id`` (last-write-wins on the same fact_id).
    When an event has no ``fact_id`` it falls back to the
    ``idempotency_key`` as the dict key. All other Phase 2
    event types pass through unchanged.

  - Idempotency is enforced inside ``apply``: an event whose
    ``idempotency_key`` has already been seen is a complete
    no-op. The view tracks seen keys in a sorted list inside
    its state.

  - ``serialize_state`` produces canonical JSON
    (sort_keys=True, no whitespace separators). Byte-stable
    across calls and processes — that property is load-bearing
    for the ``state_sha256`` field on snapshots.

  - ``EventSnapshot`` is a frozen dataclass; ``state_sha256``
    is validated at construction against
    ``sha256(serialize_state(state))``. Tampered records raise
    ``ValueError`` rather than silently round-tripping bad data.

  - ``EventSnapshotLog`` mirrors ``RoutePlanLog`` /
    ``MemorySnapshotManifestLog``: per-scope, per-view, per-day
    JSONL at ``<root>/<view_id>/<YYYY-MM-DD>/snapshots.jsonl``.
    Reading the log returns ONLY snapshots whose ``view_id``
    matches; sibling view dirs under the same root are isolated.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    Type,
)


from .memory_events import MemoryEvent


logger = logging.getLogger(__name__)


EVENT_SOURCING_SCHEMA_VERSION: int = 1


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _canonical_json(payload: Any) -> str:
    """Sorted-keys, no-whitespace JSON. Byte-stable across calls
    so ``state_sha256`` and snapshot JSONL lines are reproducible.
    """
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        default=str,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def make_snapshot_id() -> str:
    """uuid4 hex, 32 lowercase hex chars. Stable format —
    snapshot consumers can validate without inspecting content."""
    return uuid.uuid4().hex


# --------------------------------------------------------------------- #
# MaterializedView protocol                                             #
# --------------------------------------------------------------------- #

class MaterializedView(Protocol):
    """Pure-function reducer over Phase 2 ``MemoryEvent``s.

    Locked shape:

      ``view_id``                     — stable class attribute
      ``initial_state() -> dict``     — fresh-per-call seed state
      ``apply(state, event) -> dict`` — pure fold step
      ``serialize_state(state) -> str``       — canonical JSON
      ``deserialize_state(payload) -> dict``  — inverse

    ``apply`` MUST NOT mutate ``state`` in place. The replayer
    in 5.2 will rely on input/output identity to detect bugs.
    """
    view_id: ClassVar[str]

    @classmethod
    def initial_state(cls) -> Dict[str, Any]: ...

    @classmethod
    def apply(
        cls, state: Dict[str, Any], event: MemoryEvent,
    ) -> Dict[str, Any]: ...

    @classmethod
    def serialize_state(cls, state: Dict[str, Any]) -> str: ...

    @classmethod
    def deserialize_state(cls, payload: str) -> Dict[str, Any]: ...


# --------------------------------------------------------------------- #
# MemoryFactView                                                        #
# --------------------------------------------------------------------- #

class MemoryFactView:
    """Locked v1 view over ``EXTRACT_FACT`` events.

    State shape (locked):

        {
            'facts':                Dict[str, Dict[str, Any]],
            'seen_idempotency_keys': List[str],   # sorted, deduped
        }

    where ``facts[<fact_id_or_idemp_key>]`` is a copy of the
    event's ``content`` dict.
    """
    view_id: ClassVar[str] = 'memory_facts.v1'

    EVENT_FILTER: ClassVar[frozenset] = frozenset({'EXTRACT_FACT'})

    @classmethod
    def initial_state(cls) -> Dict[str, Any]:
        return {
            'facts':                  {},
            'seen_idempotency_keys': [],
        }

    @classmethod
    def apply(
        cls, state: Dict[str, Any], event: MemoryEvent,
    ) -> Dict[str, Any]:
        # Filter contract: silently pass through events we don't
        # consume. State is returned unchanged (and IS the same
        # dict identity, so callers building lazy fold pipelines
        # don't pay a copy cost on no-op events).
        if event.type not in cls.EVENT_FILTER:
            return state

        # Idempotency: an event whose key was already folded is
        # a complete no-op. seen_idempotency_keys is sorted, so
        # we use ``in`` on a list — O(n) but n is small at
        # snapshot cadence; if it ever grows we lift the seen set
        # into a real set inside the state shape (state-shape
        # change → view_id bump).
        seen = state.get('seen_idempotency_keys') or []
        if event.idempotency_key in seen:
            return state

        # Locked dict-keying rule: prefer content.fact_id (so
        # multiple events about the same fact collapse via
        # last-write-wins); fall back to idempotency_key when
        # absent.
        content = event.content or {}
        dict_key = content.get('fact_id') or event.idempotency_key

        new_facts = dict(state.get('facts') or {})
        new_facts[dict_key] = dict(content)

        # Maintain the seen-keys list sorted+deduped so the
        # serialised state is byte-stable regardless of fold
        # order.
        new_seen = sorted(set(seen) | {event.idempotency_key})

        # Pure fold: NEW dict, never mutate ``state`` in place.
        return {
            'facts':                  new_facts,
            'seen_idempotency_keys': new_seen,
        }

    @classmethod
    def serialize_state(cls, state: Dict[str, Any]) -> str:
        return _canonical_json(state)

    @classmethod
    def deserialize_state(cls, payload: str) -> Dict[str, Any]:
        return json.loads(payload)


# --------------------------------------------------------------------- #
# EventSnapshot                                                         #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class EventSnapshot:
    """One materialized-view snapshot at a known event seq.

    Frozen — once persisted, the historical record is locked.
    Constructor validates ``state_sha256`` against the actual
    canonical-JSON serialisation of ``state``; tampered or
    corrupt records raise ``ValueError`` at construction.
    """
    snapshot_id:       str
    schema_version:    int
    view_id:           str
    scope:             str
    event_seq:         int
    event_id_at_seq:   str
    created_at:        float
    state_sha256:      str
    state:             Dict[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot_id, str) or not re.match(
            r'^[0-9a-f]{32}$', self.snapshot_id,
        ):
            raise ValueError(
                f'snapshot_id must be 32-char lowercase hex, '
                f'got {self.snapshot_id!r}'
            )
        if not isinstance(self.state_sha256, str) or not re.match(
            r'^[0-9a-f]{64}$', self.state_sha256,
        ):
            raise ValueError(
                f'state_sha256 must be 64-char lowercase hex, '
                f'got {self.state_sha256!r}'
            )
        # state_sha256 must match the canonical-JSON sha256 of
        # ``state``. Tamper detection at construction time.
        recomputed = hashlib.sha256(
            _canonical_json(self.state).encode('utf-8'),
        ).hexdigest()
        if recomputed != self.state_sha256:
            raise ValueError(
                f'state_sha256 mismatch: declared '
                f'{self.state_sha256!r}, recomputed {recomputed!r}'
            )
        if not isinstance(self.event_seq, int) or self.event_seq < 0:
            raise ValueError(
                f'event_seq must be non-negative int, '
                f'got {self.event_seq!r}'
            )

    # ----- serialisation -----

    def to_dict(self) -> Dict[str, Any]:
        return {
            'created_at':       self.created_at,
            'event_id_at_seq':  self.event_id_at_seq,
            'event_seq':        self.event_seq,
            'schema_version':   self.schema_version,
            'scope':            self.scope,
            'snapshot_id':      self.snapshot_id,
            'state':            self.state,
            'state_sha256':     self.state_sha256,
            'view_id':          self.view_id,
        }

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'EventSnapshot':
        return cls(
            snapshot_id=str(d['snapshot_id']),
            schema_version=int(d.get(
                'schema_version', EVENT_SOURCING_SCHEMA_VERSION,
            )),
            view_id=str(d['view_id']),
            scope=str(d['scope']),
            event_seq=int(d['event_seq']),
            event_id_at_seq=str(d['event_id_at_seq']),
            created_at=float(d['created_at']),
            state_sha256=str(d['state_sha256']),
            state=dict(d.get('state') or {}),
        )


# --------------------------------------------------------------------- #
# EventSnapshotLog                                                      #
# --------------------------------------------------------------------- #

class EventSnapshotLog:
    """Per-scope, per-view, per-day append-only JSONL log.

    Layout::

        <root>/<view_id>/<YYYY-MM-DD>/snapshots.jsonl

    where ``root`` is the per-scope event_snapshots dir
    (typically ``ScopePathResolver.store_root('event_snapshots')``).
    The log NEVER reads sibling view dirs — pinning per-view
    isolation so a future ``MemoryPreferenceView`` log under
    the same root can't accidentally surface in a
    ``MemoryFactView`` consumer's ``read_all``.
    """

    def __init__(
        self,
        root: Path,
        *,
        scope: str,
        view_id: str,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._root = Path(root)
        self._scope = scope
        self._view_id = view_id
        self._clock = clock or _utc_now
        # The view-scoped subdir under root. Per-view isolation:
        # read_all only consults this dir, never the parent.
        self._view_dir = self._root / self._view_id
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
    def view_id(self) -> str:
        return self._view_id

    @property
    def is_open(self) -> bool:
        return not self._closed

    # ----- path resolution -----

    def _today(self) -> str:
        return self._clock().strftime('%Y-%m-%d')

    def current_path(self) -> Path:
        return self._view_dir / self._today() / 'snapshots.jsonl'

    def _ensure_handle_for_today(self) -> None:
        if self._closed:
            raise RuntimeError(
                f'append after close: scope={self._scope!r} '
                f'view_id={self._view_id!r}'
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
        path = self._view_dir / today / 'snapshots.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, snapshot: EventSnapshot) -> None:
        if snapshot.view_id != self._view_id:
            raise ValueError(
                f'log view_id={self._view_id!r} cannot accept '
                f'snapshot with view_id={snapshot.view_id!r}'
            )
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(snapshot.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'event_snapshot: flush failed: {e}')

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

    def read_all(self) -> List[EventSnapshot]:
        """Return every snapshot under this view's subdir, in
        day-asc order. Sibling view dirs under the parent root
        are NOT consulted — per-view isolation locked."""
        if not self._view_dir.exists():
            return []
        out: List[EventSnapshot] = []
        for day_dir in sorted(
            p for p in self._view_dir.iterdir() if p.is_dir()
        ):
            f = day_dir / 'snapshots.jsonl'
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
                            f'event_snapshot: skipping malformed '
                            f'line in {f}: {e}'
                        )
                        continue
                    try:
                        out.append(EventSnapshot.from_dict(d))
                    except ValueError as e:
                        # Tampered/corrupt record (sha256 mismatch
                        # or shape error) — skip with a warning so
                        # one bad line doesn't poison the whole log.
                        logger.warning(
                            f'event_snapshot: skipping invalid '
                            f'record in {f}: {e}'
                        )
                        continue
        return out


# --------------------------------------------------------------------- #
# Phase 5.2 — replay_view                                               #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class ReplayViewResult:
    """Outcome of one ``replay_view`` call.

    Audit fields locked per Phase 5.2 design:

      ``view_id``               — the view class's stable id
      ``state``                 — the materialised state dict
      ``event_seq``             — total events folded
                                  (snapshot.event_seq + applied)
      ``event_id_at_seq``       — event_id of the LAST APPLIED
                                  event (NOT of any
                                  filtered/duplicate skip).
                                  ``None`` when no events applied
                                  AND no snapshot.
      ``events_applied``        — count of events that mutated
                                  state
      ``events_skipped``        — count of events that did NOT
                                  mutate state (out-of-vocab
                                  filter OR idempotency duplicate)
      ``stopped_at_event_id``   — ``until_event_id`` value when
                                  the loop broke; ``None``
                                  otherwise
    """
    view_id:             str
    state:               Dict[str, Any]
    event_seq:           int
    event_id_at_seq:     Optional[str]
    events_applied:      int
    events_skipped:      int
    stopped_at_event_id: Optional[str]


def replay_view(
    events: Iterable[MemoryEvent],
    view_class: Type[MaterializedView],
    *,
    snapshot: Optional[EventSnapshot] = None,
    until_event_id: Optional[str] = None,
) -> ReplayViewResult:
    """Pure-function fold of ``events`` into ``view_class``.

    Locked semantics:

      - Events are sorted internally by ``(ts ASC, event_id ASC)``
        before folding. The caller may pass them in any order;
        same input multiset → same serialized state.
      - ``snapshot`` is the starting state; the caller is
        responsible for passing only the suffix events.
      - ``snapshot.view_id`` MUST match ``view_class.view_id`` —
        raises ``ValueError`` otherwise.
      - ``until_event_id`` is INCLUSIVE: the named event is
        folded (or filter-skipped, if it's not in the view's
        event_filter), then the loop stops.
      - ``until_event_id`` not present in the input list raises
        ``ValueError`` (loud over silent).
      - ``view_class.apply`` is expected to return the SAME
        state object identity when no state change occurred
        (filter pass-through OR idempotency no-op). This is how
        the replayer counts ``events_skipped`` vs
        ``events_applied``. ``MemoryFactView`` satisfies this
        contract; future views must follow it.

    Determinism: ``replay_view(events) × 2`` produces byte-equal
    serialized state. Tests pin this.
    """
    # Validate snapshot view_id BEFORE materialising the events
    # iterable so a misuse blows up cheaply.
    if snapshot is not None and snapshot.view_id != view_class.view_id:
        raise ValueError(
            f'snapshot view_id {snapshot.view_id!r} does not match '
            f'view_class view_id {view_class.view_id!r}'
        )

    # Materialise the iterable once — we may need to scan twice
    # (once to validate until_event_id, once to fold).
    events_list = list(events)

    # Validate until_event_id is present in the input list. The
    # caller asked us to stop AT that id; if it's not there,
    # we'd silently process all events and never stop —
    # confusing. Raise loudly.
    if until_event_id is not None:
        if not any(e.event_id == until_event_id for e in events_list):
            raise ValueError(
                f'until_event_id {until_event_id!r} not in events; '
                f'cannot stop at an event that isn\'t there'
            )

    # Canonical sort: (ts ASC, event_id ASC). Same input
    # regardless of caller-passed order → same fold output.
    events_sorted = sorted(events_list, key=lambda e: (e.ts, e.event_id))

    # Initialise from snapshot or initial_state. Defensive deep
    # copy of snapshot.state via canonical-JSON round-trip so a
    # downstream apply that's accidentally mutating doesn't
    # corrupt the snapshot record passed in.
    if snapshot is not None:
        state = view_class.deserialize_state(
            view_class.serialize_state(snapshot.state),
        )
        starting_seq = snapshot.event_seq
        starting_event_id: Optional[str] = snapshot.event_id_at_seq
    else:
        state = view_class.initial_state()
        starting_seq = 0
        starting_event_id = None

    events_applied = 0
    events_skipped = 0
    last_applied_event_id: Optional[str] = starting_event_id
    stopped_at: Optional[str] = None

    for event in events_sorted:
        new_state = view_class.apply(state, event)
        # Identity check is the locked discriminator: the view
        # must return the SAME state object on a no-op (filter
        # rejection or idempotency duplicate). MemoryFactView
        # honours this; future views must too.
        if new_state is state:
            events_skipped += 1
        else:
            state = new_state
            events_applied += 1
            last_applied_event_id = event.event_id

        if until_event_id is not None and event.event_id == until_event_id:
            stopped_at = until_event_id
            break

    final_seq = starting_seq + events_applied

    return ReplayViewResult(
        view_id=view_class.view_id,
        state=state,
        event_seq=final_seq,
        event_id_at_seq=last_applied_event_id,
        events_applied=events_applied,
        events_skipped=events_skipped,
        stopped_at_event_id=stopped_at,
    )


# --------------------------------------------------------------------- #
# Phase 5.3 — undo_last_event                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class UndoResult:
    """Outcome of one ``undo_last_event`` call.

    Locked audit fields:

      ``removed_event_id``        — event_id of the dropped record
      ``remaining_event_count``   — lines remaining in the log
                                    after truncation
      ``view_result``             — ``ReplayViewResult`` from
                                    re-folding the surviving events
      ``log_path``                — pass-through of the input path,
                                    so callers can chain operations
                                    without re-passing the path
    """
    removed_event_id:        str
    remaining_event_count:   int
    view_result:             ReplayViewResult
    log_path:                Path


# Lock-poll cadence. Picked tight enough that 100 ms of contention
# wakes ~10 times — fine for tests, harmless in production where
# real contention should be rare.
_LOCK_POLL_INTERVAL_S: float = 0.01


def undo_last_event(
    event_log_path: Path,
    view_class: 'Type[MaterializedView]',
    *,
    lock_timeout_seconds: float = 1.0,
) -> UndoResult:
    """Drop the last physical line from a MemoryEvent JSONL log
    under an exclusive ``fcntl.flock``, then recompute the view
    via ``replay_view`` over the remaining events.

    Locked semantics (per docs/bmam-2/05-event-sourcing.md §4):

      - "Last event" = last physical line in the append-only
        log, NOT last canonical-sorted by ``(ts, event_id)``.
        Undo is a write-log rollback, not a semantic
        chronological one.

      - No new event types. No tombstones. No compensating
        events. Truncation IS the rollback.

      - Empty log raises ``ValueError`` ("nothing to undo").

      - Malformed final line raises ``ValueError`` and does
        NOT truncate the file. Better to fail loudly than
        silently lose what we don't understand.

      - Lock contention raises ``RuntimeError`` after
        ``lock_timeout_seconds``. The file is unchanged.

      - The lock is released on every exit path (success,
        ValueError, RuntimeError).

      - POSIX-only: relies on ``fcntl.flock``. Windows would
        need a separate primitive; 5.3 doesn't target it.
    """
    # Soft import to keep the module flake-light for pre-Phase-5
    # consumers.
    import fcntl

    if not event_log_path.exists():
        raise ValueError(
            f'event log not found: {event_log_path}'
        )

    # Open r+ so we can both read the existing content and
    # truncate-rewrite under the same fd. fcntl.flock is
    # advisory but our convention is universal under Phase 5.
    fp = open(str(event_log_path), 'r+', encoding='utf-8')
    try:
        # Acquire LOCK_EX with a poll-and-timeout loop. LOCK_NB
        # ensures we don't block forever; the deadline gives us
        # a tight upper bound the caller specified.
        deadline = time.monotonic() + lock_timeout_seconds
        while True:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f'failed to acquire exclusive lock on '
                        f'{event_log_path} within '
                        f'{lock_timeout_seconds}s'
                    )
                time.sleep(_LOCK_POLL_INTERVAL_S)

        # Read all non-empty lines under the held lock.
        fp.seek(0)
        raw = fp.read()
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        if not lines:
            raise ValueError(
                f'event log is empty: {event_log_path}'
            )

        # Validate the final line BEFORE truncating. If the
        # caller's last write produced garbage on disk, undo
        # refuses to act so a human can inspect.
        last_line = lines[-1]
        try:
            d = json.loads(last_line)
            removed_event = MemoryEvent.from_dict(d)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            raise ValueError(
                f'malformed final line in {event_log_path}: {e}'
            )

        # Rewrite the file with all lines except the last.
        # Trailing newline preserved when there's still content.
        remaining_lines = lines[:-1]
        new_content = '\n'.join(remaining_lines)
        if remaining_lines:
            new_content += '\n'
        fp.seek(0)
        fp.truncate(0)
        fp.write(new_content)
        fp.flush()
        os.fsync(fp.fileno())

        # Reparse remaining lines for replay. Defensive skip on
        # malformed middle lines mirrors MemoryEventLog.read_all
        # — one bad middle line shouldn't poison the recompute.
        remaining_events: List[MemoryEvent] = []
        for ln in remaining_lines:
            try:
                remaining_events.append(
                    MemoryEvent.from_dict(json.loads(ln))
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    f'undo_last_event: skipping malformed middle '
                    f'line in {event_log_path}'
                )
                continue
    finally:
        # Release the lock on every exit path. flock auto-releases
        # on close anyway, but being explicit guarantees the
        # release happens BEFORE our follow-up replay_view call
        # so concurrent readers can come through.
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        fp.close()

    # Recompute view (no lock held — pure-fn replay over an
    # in-memory event list).
    view_result = replay_view(remaining_events, view_class)

    return UndoResult(
        removed_event_id=removed_event.event_id,
        remaining_event_count=len(remaining_events),
        view_result=view_result,
        log_path=event_log_path,
    )


# --------------------------------------------------------------------- #
# Phase 5.4 — time_travel_view                                          #
# --------------------------------------------------------------------- #

# Distinct namespace prefix for time-travel scope ids. Phase 4's
# replay scopes use ``_replay_<rid8>`` and are mutation-guarded;
# time-travel scopes are read-only-by-convention. Keeping the
# prefixes disjoint prevents an executor that accepts either
# kind from accidentally treating a time-travel scope as a
# replay scope.
_TIME_TRAVEL_SCOPE_PREFIX: str = '_tt_'

# Phase 4's prefix — locked here too so the validator below
# can reject anything that smells like a replay scope.
_REPLAY_SCOPE_PREFIX: str = '_replay_'


def time_travel_view(
    events: 'Iterable[MemoryEvent]',
    view_class: 'Type[MaterializedView]',
    *,
    at_event_seq: int,
) -> ReplayViewResult:
    """Read-only view of state at exactly the first
    ``at_event_seq`` PHYSICAL events.

    Pure-function wrapper around :func:`replay_view`. Slicing is
    physical (input order from the iterable, matching Phase 5.3
    undo semantics); folding inside ``replay_view`` is canonical
    by ``(ts, event_id)``.

    Locked semantics:

      - ``at_event_seq = 0`` → ``initial_state``;
        ``event_seq=0``, ``event_id_at_seq=None``.
      - ``at_event_seq = N`` (0 < N <= len(events)) → fold the
        first N physical events.
      - ``at_event_seq < 0`` → ``ValueError``.
      - ``at_event_seq > len(events)`` → ``ValueError``.
      - Input ``events`` is materialised once into a list and
        sliced; the original iterable is not mutated.
      - No filesystem side effects. Pure function.
    """
    if not isinstance(at_event_seq, int) or at_event_seq < 0:
        raise ValueError(
            f'at_event_seq must be a non-negative int, '
            f'got {at_event_seq!r}'
        )

    # Materialise once. The caller's iterable is left intact —
    # iterating doesn't pop from a generator they reuse, because
    # we work on the materialised list from here on.
    events_list = list(events)
    if at_event_seq > len(events_list):
        raise ValueError(
            f'at_event_seq={at_event_seq} exceeds len(events)='
            f'{len(events_list)}'
        )

    # Physical slice — first N as the caller passed them in.
    head = events_list[:at_event_seq]

    # Hand off to replay_view, which canonical-sorts the slice
    # internally before folding.
    return replay_view(head, view_class)


def make_time_travel_scope_id(
    view_id: str, event_seq: int,
) -> str:
    """Build a time-travel scope identifier.

    Format (locked): ``_tt_<view_id>_<event_seq>``. The result is
    a stable string; this helper does NOT touch the filesystem.

    Phase 4's mutation-guarded replay scopes use the
    ``_replay_<rid8>`` namespace — distinct from this one. The
    helper rejects ``view_id`` strings that themselves start
    with ``_replay_`` so a future misuse can't accidentally
    construct a hybrid id that drifts toward Phase 4's
    territory.
    """
    if not isinstance(view_id, str) or not view_id:
        raise ValueError(
            f'view_id must be a non-empty str, got {view_id!r}'
        )
    if view_id.startswith(_REPLAY_SCOPE_PREFIX):
        raise ValueError(
            f'view_id {view_id!r} starts with {_REPLAY_SCOPE_PREFIX!r}; '
            f'that prefix is owned by Phase 4 mutation-guarded '
            f'replay scopes'
        )
    if not isinstance(event_seq, int) or event_seq < 0:
        raise ValueError(
            f'event_seq must be a non-negative int, got {event_seq!r}'
        )
    return f'{_TIME_TRAVEL_SCOPE_PREFIX}{view_id}_{event_seq}'


# --------------------------------------------------------------------- #
# Phase 5.5 — load_snapshot_by_id (executor consultation helper)        #
# --------------------------------------------------------------------- #

def load_snapshot_by_id(
    snapshot_log_root: Path,
    *,
    view_id: str,
    snapshot_id: str,
) -> EventSnapshot:
    """Locate one ``EventSnapshot`` by id under
    ``<snapshot_log_root>/<view_id>/<YYYY-MM-DD>/snapshots.jsonl``.

    Phase 5.5's executor consults this from inside
    ``ReplayDryRunExecutor.replay()`` when the caller passes
    ``event_snapshots={view_id: snapshot_id}``. The helper
    distinguishes two failure modes the executor surfaces
    differently in ``ReplayDryRunResult.error``:

      - ``LookupError``  — no record with that ``snapshot_id``
        was found anywhere under the view's day-dirs.
      - ``RuntimeError`` — a record with that ``snapshot_id``
        exists on disk, but ``EventSnapshot.from_dict`` rejects
        it (most commonly: ``state_sha256`` mismatch =
        tampered-or-corrupt). The exception message names the
        cause.

    Both LookupError and RuntimeError on the read path map to
    the same caller-visible outcome (replay-result error,
    replay scope preserved for inspection). They're separated
    in the helper so the eventual log message + post-mortem
    tooling can tell them apart.
    """
    view_dir = Path(snapshot_log_root) / view_id
    if not view_dir.exists():
        raise LookupError(
            f'event-snapshot view dir not found: {view_dir}'
        )
    for day_dir in sorted(p for p in view_dir.iterdir() if p.is_dir()):
        f = day_dir / 'snapshots.jsonl'
        if not f.is_file():
            continue
        with f.open('r', encoding='utf-8') as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    # Skip malformed lines silently — same
                    # convention as EventSnapshotLog.read_all.
                    continue
                if d.get('snapshot_id') != snapshot_id:
                    continue
                # The id matches. Try to construct — sha
                # validation runs in __post_init__.
                try:
                    return EventSnapshot.from_dict(d)
                except (ValueError, KeyError, TypeError) as e:
                    raise RuntimeError(
                        f'event snapshot {snapshot_id!r} is '
                        f'corrupt (view_id={view_id!r}): {e}'
                    )
    raise LookupError(
        f'event snapshot {snapshot_id!r} not found under {view_dir}'
    )
