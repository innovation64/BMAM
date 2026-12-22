"""Tombstone reader + filter for ``events.jsonl``.

Pure helpers. No I/O beyond reading the events log; no CLI;
no event-log writes.

Phase: hard-delete cascade design §What is the privacy contract
after a target is tombstoned. Default reads exclude tombstoned
targets; audit/operator paths opt in via
``include_deleted=True``.

Two key invariants this module enforces:

  1. ``DELETE_TOMBSTONE`` events themselves are NEVER suppressed
     by the tombstone filter. They ARE the audit record — hiding
     them would defeat the purpose. (They're typically excluded
     from interaction-recall queries by the *metadata* filter
     anyway, which doesn't match tombstone payload shape.)

  2. ``memory_id`` tombstones filter events whose payload carries
     a ``content.memory_id`` link. v1 production events do NOT
     carry that link (drilled in the Phase 2 design — events
     don't persist the memory primary key). So ``memory_id``
     tombstones are effectively a no-op for today's
     interaction-recall path. They still load into the
     TombstonedTargets set so future readers / future event
     shapes pick them up automatically.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set


logger = logging.getLogger(__name__)


# Locked event type — must match memory_events.EVENT_TYPES.
TOMBSTONE_TYPE: str = 'DELETE_TOMBSTONE'


# --------------------------------------------------------------------- #
# Result type                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class TombstonedTargets:
    """Set of target ids that have been tombstoned in a scope's
    events.jsonl. Frozen so callers can pass it around as a
    snapshot."""
    event_ids:  FrozenSet[str] = field(default_factory=frozenset)
    memory_ids: FrozenSet[str] = field(default_factory=frozenset)

    @property
    def is_empty(self) -> bool:
        return not self.event_ids and not self.memory_ids


# --------------------------------------------------------------------- #
# Reader                                                                #
# --------------------------------------------------------------------- #

def read_tombstones_from_events(
    events_path_or_root: Path,
) -> TombstonedTargets:
    """Scan ``events.jsonl`` and return the union of tombstoned
    targets.

    Accepts EITHER the events root directory (e.g.
    ``data/<scope>/events/``) or a direct file path. Missing
    file / dir → empty result.

    Defensive against:
      - malformed JSON lines (skip + warn at debug level so a
        single bad write doesn't poison the rest)
      - tombstone events with malformed ``content.target`` (skip
        + warn)
      - tombstone events with unknown ``target.kind`` (skip)
    """
    p = Path(events_path_or_root)
    if p.is_dir():
        p = p / 'events.jsonl'
    if not p.is_file():
        return TombstonedTargets()

    event_ids: Set[str] = set()
    memory_ids: Set[str] = set()
    try:
        with p.open('r', encoding='utf-8') as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(
                        f'tombstone reader: skipping malformed line in {p}'
                    )
                    continue
                if d.get('type') != TOMBSTONE_TYPE:
                    continue
                content = d.get('content') or {}
                if not isinstance(content, dict):
                    logger.warning(
                        f'tombstone {d.get("event_id")!r} has non-dict '
                        f'content; skipping'
                    )
                    continue
                target = content.get('target') or {}
                if not isinstance(target, dict):
                    logger.warning(
                        f'tombstone {d.get("event_id")!r} has malformed '
                        f'target (not a dict); skipping'
                    )
                    continue
                kind = target.get('kind')
                tid = target.get('id')
                if not isinstance(tid, str) or not tid:
                    logger.warning(
                        f'tombstone {d.get("event_id")!r} missing valid '
                        f'target.id; skipping'
                    )
                    continue
                if kind == 'event_id':
                    event_ids.add(tid)
                elif kind == 'memory_id':
                    memory_ids.add(tid)
                else:
                    logger.warning(
                        f'tombstone {d.get("event_id")!r} has unknown '
                        f'target.kind={kind!r}; skipping'
                    )
                    continue
    except OSError as e:
        logger.warning(
            f'tombstone reader: failed to open {p}: {e}; '
            f'returning empty TombstonedTargets'
        )
        return TombstonedTargets()

    return TombstonedTargets(
        event_ids=frozenset(event_ids),
        memory_ids=frozenset(memory_ids),
    )


# --------------------------------------------------------------------- #
# Filter                                                                #
# --------------------------------------------------------------------- #

def is_event_tombstoned(
    event: Dict[str, Any],
    tombstoned: TombstonedTargets,
) -> bool:
    """Return True iff this event should be hidden from default
    reads. Operator audit reads should pass ``include_deleted=True``
    upstream rather than calling this with an empty set.

    Locked rules:
      - ``DELETE_TOMBSTONE`` events themselves are NEVER hidden
        (they ARE the audit record).
      - Otherwise hide when ``event.event_id`` is in
        ``tombstoned.event_ids``.
      - Otherwise hide when ``event.content.memory_id`` (if
        present on the payload) is in ``tombstoned.memory_ids``.
        Today's events don't persist this link; future event
        types may.
    """
    if event.get('type') == TOMBSTONE_TYPE:
        return False
    if tombstoned.is_empty:
        return False
    eid = event.get('event_id')
    if isinstance(eid, str) and eid in tombstoned.event_ids:
        return True
    content = event.get('content')
    if isinstance(content, dict):
        mid = content.get('memory_id')
        if isinstance(mid, str) and mid in tombstoned.memory_ids:
            return True
    return False


def filter_tombstoned(
    events: Iterable[Dict[str, Any]],
    tombstoned: TombstonedTargets,
) -> List[Dict[str, Any]]:
    """Convenience: return only events that survive the tombstone
    filter. Pure; events are not mutated.
    """
    if tombstoned.is_empty:
        return [e for e in events]
    return [e for e in events if not is_event_tombstoned(e, tombstoned)]
