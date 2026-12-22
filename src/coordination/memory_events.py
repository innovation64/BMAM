"""BMAM-2 Phase 2 — `MemoryEvent` unified write stream.

Contract: ``docs/bmam-2/02-memory-event.md``.

Phase 2.1 scope:
  - the `MemoryEvent` schema (8 required fields + optional metadata)
  - the controlled `EVENT_TYPES` vocabulary (extending it is a
    contract change)
  - canonical-JSON `idempotency_key` formula
  - per-scope append-only `MemoryEventLog` (JSONL, simple buffered
    sync append; flush on call-return, fsync on close)
  - `MemoryEventBus` with no subscribers (passive observer)

Phase 2.1 explicitly does NOT:
  - replay events
  - dedupe via idempotency_key (consumers do that, Phase 3+)
  - replace any legacy storage path
  - emit events from any legacy write path (that's Phase 2.2)
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Vocabulary                                                            #
# --------------------------------------------------------------------- #

# Allowed `type` values for Phase 2.x. Adding to this set is a
# contract change — update the design doc first.
EVENT_TYPES = frozenset({
    'INGEST',           # raw user input enters the system
    'INGEST_TURN',      # one conversation turn (User+Assistant pair)
    'EXTRACT_FACT',     # a fact derived from earlier INGEST events
    'EXTRACT_PREF',     # a preference derived similarly
    'KG_TRIPLE',        # a knowledge-graph triple derived
    'DELETE_TOMBSTONE', # operator-issued hard delete; references
                        # target id and records cascade outcome.
                        # Append-only; cannot be hard-deleted.
                        # See docs/bmam-2/hard-delete-cascade-design.md
                        # §Tombstone event schema.
})

SCHEMA_VERSION = 1


# --------------------------------------------------------------------- #
# Auto-pin embedding model on first memory write per scope.             #
# Closes the Phase 7 D3 known limitation                                #
# (docs/bmam-2/07-per-tenant-llm.md). Without auto-pin, a tenant can    #
# accumulate memories under the operator's env EMBEDDING_MODEL, then    #
# an operator can later PUT a manifest with a different value — the    #
# pin enforcement compares against a manifest that wasn't there at      #
# index time, so the FAISS dim/semantic mismatch slips through.         #
# --------------------------------------------------------------------- #

# Trigger event types — only these signal "real user content
# entered the system." EXTRACT_FACT / KG_TRIPLE / DELETE_TOMBSTONE
# are derived events and would otherwise pin scopes that never
# actually accumulated indexed vectors.
_AUTO_PIN_TRIGGERS = frozenset({'INGEST', 'INGEST_TURN'})

# Per-process cache: scopes we've already auto-pinned. Prevents
# the file-I/O round trip on every event after the first.
_auto_pin_cache: set = set()


def _auto_pin_embedding_for_scope(scope: str) -> None:
    """Idempotent: pin the scope's embedding_model to the
    currently resolved value if no manifest is in place.

    Called from ``MemoryEventBus.emit`` on the first
    ``INGEST``/``INGEST_TURN`` event observed for a scope.
    Re-running for the same scope is a no-op via the
    in-memory cache.

    Failures are caught at the caller and logged at DEBUG —
    metadata bookkeeping must NEVER turn a successful emit
    into a failure.
    """
    if scope in _auto_pin_cache:
        return
    _auto_pin_cache.add(scope)
    # Lazy imports — keep memory_events.py's top-level
    # import surface clean for non-API contexts.
    import os
    from pathlib import Path

    from ..services.llm_config import (
        LLMConfigResolver,
        LLMManifest,
    )

    data_root = Path(os.environ.get("BMAM_DATA_ROOT", "data"))
    resolver = LLMConfigResolver(data_root=data_root)
    current = resolver.get_manifest(scope)
    # Operator intent wins — if a manifest already has an
    # embedding_model, do nothing.
    if current is not None and current.embedding_model is not None:
        return
    resolved = resolver.resolve(scope)
    # Compose a manifest that keeps any existing user fields
    # (api_key / base_url / chat_model from a prior partial
    # PUT) and adds the embedding pin.
    manifest = LLMManifest(
        api_key         = current.api_key      if current else None,
        base_url        = current.base_url     if current else None,
        chat_model      = current.chat_model   if current else None,
        embedding_model = resolved.embedding_model,
    )
    # put_manifest detects memory presence and flips
    # embedding_locked True with a fresh timestamp on its own.
    resolver.put_manifest(scope, manifest)


def _reset_auto_pin_cache_for_tests() -> None:
    """Test-only hook to clear the cache between cases."""
    _auto_pin_cache.clear()


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _canonical_json(payload: Any) -> str:
    """Deterministic JSON encoding — sort_keys, no whitespace, UTF-8.

    Used for idempotency hashing and for to_jsonl serialisation so
    cat/jq diffs stay clean across runs.
    """
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        default=str,
    )


def make_idempotency_key(scope: str, type_: str, content: Any) -> str:
    """``sha256(scope || '\\0' || type || '\\0' || canonical_json(content))``,
    truncated to 32 hex characters (128 bits).

    Same `(scope, type, content)` from any source path produces the
    same key. Different scopes never collide. The 128-bit prefix is
    sufficient for collision resistance at expected per-scope event
    volumes.
    """
    material = f'{scope}\0{type_}\0{_canonical_json(content)}'.encode(
        'utf-8', errors='ignore'
    )
    return hashlib.sha256(material).hexdigest()[:32]


# --------------------------------------------------------------------- #
# MemoryEvent                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class MemoryEvent:
    """One observation emitted onto the bus when a write occurs.

    Frozen so the same event cannot be retroactively mutated — once
    emitted, the record is immutable. Re-emission produces a new
    `event_id` (and possibly the same `idempotency_key`).
    """
    event_id:        str
    schema_version:  int
    scope:           str
    ts:              float
    type:            str
    source:          str
    content:         Dict[str, Any]
    idempotency_key: str
    # Optional metadata bag — schema-loose by design so Phase 2 does
    # not over-commit on which signals every event must carry.
    metadata:        Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------- #
    # Serialisation                                                 #
    # ------------------------------------------------------------- #

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            'event_id':        self.event_id,
            'schema_version':  self.schema_version,
            'scope':           self.scope,
            'ts':              self.ts,
            'type':            self.type,
            'source':          self.source,
            'content':         self.content,
            'idempotency_key': self.idempotency_key,
        }
        if self.metadata is not None:
            d['metadata'] = self.metadata
        return d

    def to_jsonl(self) -> str:
        """One canonical-JSON line (no trailing newline). The caller
        is responsible for appending '\\n' when writing to a JSONL
        file.
        """
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'MemoryEvent':
        return cls(
            event_id=d['event_id'],
            schema_version=d['schema_version'],
            scope=d['scope'],
            ts=d['ts'],
            type=d['type'],
            source=d['source'],
            content=d['content'],
            idempotency_key=d['idempotency_key'],
            metadata=d.get('metadata'),
        )


def make_event(
    *,
    type: str,
    source: str,
    scope: str,
    content: Dict[str, Any],
    idempotency_key: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> MemoryEvent:
    """Factory with sensible defaults — uuid for `event_id`,
    `time.time()` for `ts`, auto-generated `idempotency_key` if
    not supplied.
    """
    if type not in EVENT_TYPES:
        raise ValueError(
            f'unknown event type: {type!r}; allowed: {sorted(EVENT_TYPES)}'
        )
    return MemoryEvent(
        event_id=uuid.uuid4().hex,
        schema_version=SCHEMA_VERSION,
        scope=scope,
        ts=time.time(),
        type=type,
        source=source,
        content=content,
        idempotency_key=(
            idempotency_key
            if idempotency_key is not None
            else make_idempotency_key(scope, type, content)
        ),
        metadata=metadata,
    )


# --------------------------------------------------------------------- #
# MemoryEventLog                                                        #
# --------------------------------------------------------------------- #

class MemoryEventLog:
    """Per-scope append-only JSONL log.

    Phase 2.1 contract:
      - `append(event)` writes the event to the underlying file;
        Python-level buffering is permitted (no per-event fsync).
      - `flush()` makes everything appended so far visible to a
        fresh reader. Phase 2.2 calls this once per request.
      - `close()` flushes then closes the file handle.
      - `read_all()` opens the file fresh and returns the full
        sequence of events in append order. Used by tests and
        offline inspection — the bus does NOT call this.

    Phase 6.4 addition:
      - Optional `legacy_paths`: extra read-only paths consulted
        in addition to the primary `path`. The default-scope
        resolver uses this to surface Phase-2.x events that were
        written under the legacy data/events/<scope>/events.jsonl
        layout. Writes always go to the primary `path`.
    """

    def __init__(
        self,
        path: Path,
        *,
        legacy_paths: Optional[List[Path]] = None,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Append mode so re-opening preserves prior events
        # (lifecycle: stop+persist+resume must continue the log).
        self._fp = self._path.open('a', encoding='utf-8')
        self._closed = False
        self._legacy_paths: List[Path] = [Path(p) for p in (legacy_paths or [])]

    @property
    def path(self) -> Path:
        return self._path

    @property
    def legacy_paths(self) -> List[Path]:
        return list(self._legacy_paths)

    def append(self, event: MemoryEvent) -> None:
        if self._closed:
            raise RuntimeError(f'append after close: {self._path}')
        self._fp.write(event.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed:
            return
        self._fp.flush()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._fp.flush()
        finally:
            self._fp.close()
            self._closed = True

    def _read_one(self, path: Path) -> List[MemoryEvent]:
        if not path.exists():
            return []
        events: List[MemoryEvent] = []
        with path.open('r', encoding='utf-8') as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError as e:
                    logger.warning(
                        f'skipping malformed line in {path}: {e}'
                    )
                    continue
                events.append(MemoryEvent.from_dict(d))
        return events

    def read_all(self) -> List[MemoryEvent]:
        """Re-read the log from disk. Reads legacy paths first
        (chronologically older), then the primary path. Always
        opens files fresh so callers do not race against writers.
        """
        events: List[MemoryEvent] = []
        for p in self._legacy_paths:
            events.extend(self._read_one(p))
        events.extend(self._read_one(self._path))
        return events


# --------------------------------------------------------------------- #
# MemoryEventBus                                                        #
# --------------------------------------------------------------------- #

class MemoryEventBus:
    """In-process pubsub bus for MemoryEvents.

    Phase 2.x:
      - zero subscribers; the bus is observed only via the
        attached log
      - emit() is sync; persistence is whatever the log's
        buffering policy provides
      - flush() and detach_log() are the only durability hooks
        callers need

    Phase 3+ will add subscriber registration; the public surface
    here is intentionally minimal so future additions don't break
    existing callers.
    """

    def __init__(self) -> None:
        self._log: Optional[MemoryEventLog] = None

    # ----- log binding -----

    def attach_log(self, log: MemoryEventLog) -> None:
        if self._log is not None and self._log is not log:
            logger.warning(
                'attach_log: replacing existing log %s with %s',
                self._log.path, log.path,
            )
            self._log.close()
        self._log = log

    def detach_log(self) -> None:
        if self._log is None:
            return
        try:
            self._log.close()
        finally:
            self._log = None

    @property
    def has_log(self) -> bool:
        return self._log is not None

    # ----- emit / flush -----

    def emit(self, event: MemoryEvent) -> None:
        """Append to the bound log. Without a log, the event is
        silently dropped (logged at DEBUG). The lifecycle ensures
        production code paths only emit between attach_state() and
        stop(), so the no-log branch should fire only during
        teardown races.

        Side-effect: ``INGEST`` / ``INGEST_TURN`` events trigger
        an idempotent auto-pin of the scope's embedding_model
        (closes Phase 7 D3 silent-corruption window). Failures
        in the pin path are swallowed at DEBUG — bookkeeping
        must NEVER turn a successful emit into a failure.
        """
        # Run auto-pin before the log append: even if append
        # later fails, we still recorded the operator's
        # current embedding_model as the pin value. Reading
        # globals._auto_pin_embedding_for_scope dynamically so
        # tests can monkeypatch the helper to inject failures.
        if event.type in _AUTO_PIN_TRIGGERS:
            try:
                import sys
                module = sys.modules[__name__]
                module._auto_pin_embedding_for_scope(event.scope)
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    'memory_events: auto-pin failed for scope=%s: %s',
                    event.scope, e,
                )

        if self._log is None:
            logger.debug(
                'memory_events: emit before attach_log; event dropped: %s',
                event.event_id,
            )
            return
        try:
            self._log.append(event)
        except Exception as e:  # noqa: BLE001
            logger.warning(f'memory_events: append failed for {event.event_id}: {e}')

    def flush(self) -> None:
        if self._log is None:
            return
        try:
            self._log.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'memory_events: flush failed: {e}')
