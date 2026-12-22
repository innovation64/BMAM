"""Pure reader for the event-backed memory browse view.

Locked v1 contract — see
``docs/bmam-2/event-backed-memory-browse-design.md`` for the
authoritative version. Summary:

  - Reads ``<scope_root>/events/events.jsonl`` line-by-line.
  - Surfaces only ``INGEST`` and ``INGEST_TURN`` events.
  - Excludes events tombstoned by ``event_id`` (and by
    ``memory_id`` when the link is present on the payload —
    today's events don't carry that link, so it's a documented
    no-op for now).
  - Excludes ``DELETE_TOMBSTONE`` events themselves from the
    user-facing list.
  - Tolerates malformed JSON lines (skip + log at WARNING).
  - Clamps ``limit`` to ``[1, 100]`` and ``offset`` to
    ``[0, ∞)``.
  - Computes ``total`` AFTER all filters but BEFORE the
    ``limit`` / ``offset`` slice so the UI's pagination renders
    correctly.

Pure: no FastAPI imports, no settings reads, no env access. The
caller (the route handler in slice e) is responsible for
resolving ``scope_root`` from the auth context.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

from src.coordination.event_tombstones import (
    is_event_tombstoned,
    read_tombstones_from_events,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Locked v1 vocabulary — keep in sync with the design doc               #
# --------------------------------------------------------------------- #

# §1: only these event types are surfaced to the user list. Other
# types (EXTRACT_FACT / EXTRACT_PREF / KG_TRIPLE / DELETE_TOMBSTONE
# / unknowns) are silently skipped — never raise.
SURFACED_EVENT_TYPES: frozenset = frozenset({'INGEST', 'INGEST_TURN'})

# §2: pagination clamps. Values outside the bounds are silently
# coerced; the (clamped) limit is echoed back as ``page_size`` so
# callers see what was actually applied.
LIMIT_MAX:  int = 100
LIMIT_MIN:  int = 1
OFFSET_MIN: int = 0


# --------------------------------------------------------------------- #
# Result type                                                           #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class EventMemoryPage:
    """One page of event-backed memories.

    Frozen so callers can pass it around as an immutable
    snapshot.

      - ``items``: list of ``MemoryResponse``-compatible dicts.
        The route handler validates them against the Pydantic
        model before returning to the wire.
      - ``total``: count of items AFTER type + tombstone filters,
        BEFORE the limit/offset slice. The UI's page count comes
        from this.
      - ``page``: 1-based page number derived from offset/limit.
      - ``page_size``: the (clamped) limit echoed back so callers
        see what was actually used.
    """
    items:     List[Dict[str, Any]] = field(default_factory=list)
    total:     int                  = 0
    page:      int                  = 1
    page_size: int                  = 50


# --------------------------------------------------------------------- #
# Public entry point                                                    #
# --------------------------------------------------------------------- #

def list_event_memories(
    scope_root: Path,
    *,
    limit:  int,
    offset: int,
) -> EventMemoryPage:
    """Read, filter, project, slice. See module docstring for the
    locked contract.

    Missing events.jsonl returns an empty page WITHOUT creating
    the file or the directory — this is a read-only operation.
    """
    # 1. Clamp pagination args. Per design §2: values outside the
    #    bounds are silently coerced rather than rejected, so the
    #    UI never sees a 400 from a clamp issue.
    limit = max(LIMIT_MIN, min(int(limit), LIMIT_MAX))
    offset = max(OFFSET_MIN, int(offset))

    page_size = limit
    page_no = offset // limit + 1

    events_path = Path(scope_root) / 'events' / 'events.jsonl'

    # 2. Missing file → empty page with NO side effects (must not
    #    create the dir or the file).
    if not events_path.is_file():
        return EventMemoryPage(
            items=[], total=0,
            page=page_no, page_size=page_size,
        )

    # 3. Tombstones loaded once, used as the filter pre-pass. The
    #    helper handles its own malformed-line tolerance and
    #    missing-file fallback.
    tombstoned = read_tombstones_from_events(events_path)

    # 4. Read every line, tolerating malformed JSON. ``event_seq``
    #    is the line index in events.jsonl (design §3) — it
    #    increments even on skipped lines so the seq numbering is
    #    stable across replays.
    parsed: List[Tuple[int, Dict[str, Any]]] = []
    try:
        with events_path.open('r', encoding='utf-8') as fp:
            for seq, raw in enumerate(fp):
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError:
                    logger.warning(
                        'event_memory_reader: skipping malformed JSON '
                        'line at seq=%d in %s', seq, events_path,
                    )
                    continue
                if not isinstance(ev, dict):
                    # JSON arrays / scalars at top level are valid
                    # JSON but not events — skip silently.
                    continue
                parsed.append((seq, ev))
    except OSError as e:
        # Race against concurrent rotation, permission flap, etc.
        # Match the tombstone reader's defensive shape.
        logger.warning(
            'event_memory_reader: failed to read %s: %s; '
            'returning empty page', events_path, e,
        )
        return EventMemoryPage(
            items=[], total=0,
            page=page_no, page_size=page_size,
        )

    # 5. Filter. Tombstone helper hides tombstoned targets but
    #    NEVER hides DELETE_TOMBSTONE events themselves (those are
    #    the audit record). Our type whitelist keeps them out of
    #    the user list anyway.
    survivors: List[Tuple[int, Dict[str, Any]]] = []
    for seq, ev in parsed:
        if is_event_tombstoned(ev, tombstoned):
            continue
        if ev.get('type') not in SURFACED_EVENT_TYPES:
            continue
        survivors.append((seq, ev))

    # 6. Total reflects post-filter / pre-slice (design §3).
    total = len(survivors)

    # 7. Slice with the clamped offset/limit.
    sliced = survivors[offset: offset + limit]

    # 8. Project each survivor into the card-shaped dict.
    items = [_project(seq, ev) for seq, ev in sliced]

    return EventMemoryPage(
        items=items,
        total=total,
        page=page_no,
        page_size=page_size,
    )


# --------------------------------------------------------------------- #
# Projection                                                            #
# --------------------------------------------------------------------- #

def _project(event_seq: int, ev: Dict[str, Any]) -> Dict[str, Any]:
    """Project one event onto the locked ``MemoryResponse``-shaped
    dict (design §3).

    The four locked metadata keys (``source``, ``event_id``,
    ``event_type``, ``event_seq``) are written AFTER the payload
    metadata is unioned in, so a malicious event payload cannot
    impersonate the badge or shadow the event_id.
    """
    content = ev.get('content')
    if not isinstance(content, dict):
        content = {}

    # ``content.text`` is the canonical body field for both
    # INGEST and INGEST_TURN today. If it's missing or non-string,
    # fall back to a compact JSON of the whole content so the row
    # is never empty (vs. raising and 500-ing the page).
    text = content.get('text')
    if not isinstance(text, str):
        try:
            text = json.dumps(
                content,
                sort_keys=True,
                separators=(',', ':'),
                ensure_ascii=False,
                default=str,
            )
        except (TypeError, ValueError):
            text = ''

    payload_md = content.get('metadata')
    if not isinstance(payload_md, dict):
        payload_md = {}

    importance_raw = payload_md.get('importance')
    if (
        isinstance(importance_raw, (int, float))
        and not isinstance(importance_raw, bool)
        and 0.0 <= float(importance_raw) <= 1.0
    ):
        importance = float(importance_raw)
    else:
        importance = 0.5

    timestamp = _ts_to_iso(ev.get('ts'))

    # Metadata: union of payload metadata + the four locked keys.
    # Locked keys overwrite anything the payload tried to set
    # (defeats source='database' impersonation — see test 12).
    metadata: Dict[str, Any] = dict(payload_md)
    metadata['source']     = 'event'
    metadata['event_id']   = ev.get('event_id')
    metadata['event_type'] = ev.get('type')
    metadata['event_seq']  = event_seq

    return {
        'id':                  ev.get('event_id'),
        'content':             text,
        'memory_type':         'episodic',
        'importance':          importance,
        'brain_region':        'hippocampus',
        'consolidation_level': 0,
        'access_frequency':    0,
        'timestamp':           timestamp,
        'emotion_tags':        [],
        'context_tags':        [],
        'metadata':            metadata,
    }


def _ts_to_iso(ts_raw: Any) -> Any:
    """Convert a numeric epoch timestamp to ISO 8601 UTC. Returns
    None for non-numeric / out-of-range values rather than
    raising — the row still surfaces, just with a null timestamp.
    """
    if not isinstance(ts_raw, (int, float)) or isinstance(ts_raw, bool):
        return None
    try:
        return datetime.fromtimestamp(
            float(ts_raw), tz=timezone.utc
        ).isoformat()
    except (OverflowError, OSError, ValueError):
        return None
