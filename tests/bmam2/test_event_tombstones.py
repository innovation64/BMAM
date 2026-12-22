"""Tombstone reader + filter — pure helpers + integrated
``query_event_log`` filter behaviour.

Covers the must-have list from the slice scope:

  - interaction recall ignores a greeting event after its
    event_id is tombstoned
  - include_deleted=True still sees the tombstoned event
  - memory_id tombstone filters payloads that DO carry the link;
    today's events do not, so it is a documented no-op
  - tombstone events themselves remain visible to audit reads
  - malformed tombstones do not break reads (skipped)
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

import pytest


from src.coordination.event_tombstones import (
    TOMBSTONE_TYPE,
    TombstonedTargets,
    filter_tombstoned,
    is_event_tombstoned,
    read_tombstones_from_events,
)
from src.coordination.interaction_recall import query_event_log


# --------------------------------------------------------------------- #
# Fixture helpers                                                       #
# --------------------------------------------------------------------- #

def _ingest_event(
    *,
    event_id: str,
    ts: float,
    text: str = 'User: hi',
    md_type: str = 'interaction',
    interaction_type: str = 'greeting',
    extra_content: Dict = None,
) -> Dict:
    content = {
        'text': text,
        'metadata': {
            'type': md_type,
            'interaction_type': interaction_type,
            'importance': 0.2,
            'timestamp': datetime.fromtimestamp(
                ts, tz=timezone.utc,
            ).isoformat(),
        },
    }
    if extra_content:
        content.update(extra_content)
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': 'test',
        'ts': ts,
        'type': 'INGEST',
        'source': 'test',
        'idempotency_key': event_id,
        'content': content,
    }


def _tombstone_event(
    *,
    event_id: str,
    ts: float,
    target_kind: str,
    target_id: str,
    operator_reason: str = 'test',
    extra_content: Dict = None,
) -> Dict:
    content = {
        'target': {'kind': target_kind, 'id': target_id},
        'actions': [],
        'deleted_total': 0,
        'skipped_count': 0,
        'failure_count': 0,
        'failures': [],
        'operator_reason': operator_reason,
        'ended_with_failure': False,
        'timestamp': ts,
    }
    if extra_content:
        content.update(extra_content)
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': 'test',
        'ts': ts,
        'type': TOMBSTONE_TYPE,
        'source': 'hard_delete',
        'idempotency_key': event_id,
        'content': content,
    }


def _seed(tmp_path: Path, lines: List[Dict]) -> Path:
    events_root = tmp_path / 'events'
    events_root.mkdir(parents=True)
    f = events_root / 'events.jsonl'
    with f.open('w', encoding='utf-8') as fp:
        for d in lines:
            fp.write(json.dumps(d) + '\n')
    return events_root


# --------------------------------------------------------------------- #
# 1. read_tombstones_from_events                                        #
# --------------------------------------------------------------------- #

class TestReadTombstones:
    def test_no_events_file_returns_empty(self, tmp_path: Path) -> None:
        t = read_tombstones_from_events(tmp_path / 'nope')
        assert t == TombstonedTargets()
        assert t.is_empty is True

    def test_empty_events_file_returns_empty(
        self, tmp_path: Path,
    ) -> None:
        events_root = _seed(tmp_path, [])
        t = read_tombstones_from_events(events_root)
        assert t.is_empty is True

    def test_no_tombstones_returns_empty(self, tmp_path: Path) -> None:
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='e1', ts=1700000000.0),
            _ingest_event(event_id='e2', ts=1700000001.0),
        ])
        t = read_tombstones_from_events(events_root)
        assert t.is_empty is True

    def test_event_id_tombstone_loaded(self, tmp_path: Path) -> None:
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='e1', ts=1700000000.0),
            _tombstone_event(
                event_id='ts1', ts=1700000010.0,
                target_kind='event_id', target_id='e1',
            ),
        ])
        t = read_tombstones_from_events(events_root)
        assert t.event_ids == frozenset({'e1'})
        assert t.memory_ids == frozenset()

    def test_memory_id_tombstone_loaded(self, tmp_path: Path) -> None:
        events_root = _seed(tmp_path, [
            _tombstone_event(
                event_id='ts1', ts=1700000010.0,
                target_kind='memory_id', target_id='m_kill',
            ),
        ])
        t = read_tombstones_from_events(events_root)
        assert t.memory_ids == frozenset({'m_kill'})
        assert t.event_ids == frozenset()

    def test_accepts_file_path_or_dir(self, tmp_path: Path) -> None:
        events_root = _seed(tmp_path, [
            _tombstone_event(
                event_id='ts1', ts=1700000010.0,
                target_kind='event_id', target_id='e_x',
            ),
        ])
        # Directory form (canonical):
        a = read_tombstones_from_events(events_root)
        # File form (also accepted):
        b = read_tombstones_from_events(events_root / 'events.jsonl')
        assert a == b

    def test_malformed_lines_skipped(
        self, tmp_path: Path, caplog,
    ) -> None:
        events_root = tmp_path / 'events'
        events_root.mkdir()
        f = events_root / 'events.jsonl'
        f.write_text(
            'not-json-at-all\n'
            + json.dumps(_tombstone_event(
                event_id='ts1', ts=1700000010.0,
                target_kind='event_id', target_id='e_real',
            )) + '\n'
            + '{truncated...\n',
            encoding='utf-8',
        )
        with caplog.at_level(
            logging.DEBUG,
            logger='src.coordination.event_tombstones',
        ):
            t = read_tombstones_from_events(events_root)
        # The valid tombstone in the middle still loads.
        assert t.event_ids == frozenset({'e_real'})

    def test_malformed_tombstone_skipped(self, tmp_path: Path) -> None:
        # Tombstone with non-dict content.
        events_root = tmp_path / 'events'
        events_root.mkdir()
        f = events_root / 'events.jsonl'
        broken = {
            'event_id': 'ts_bad',
            'schema_version': 1,
            'scope': 'test',
            'ts': 1700000010.0,
            'type': TOMBSTONE_TYPE,
            'source': 'hard_delete',
            'idempotency_key': 'ts_bad',
            'content': 'this should be a dict but is a string',
        }
        good = _tombstone_event(
            event_id='ts_good', ts=1700000020.0,
            target_kind='event_id', target_id='e_good',
        )
        with f.open('w', encoding='utf-8') as fp:
            fp.write(json.dumps(broken) + '\n')
            fp.write(json.dumps(good) + '\n')
        t = read_tombstones_from_events(events_root)
        # Broken one skipped; good one still loaded.
        assert t.event_ids == frozenset({'e_good'})

    def test_unknown_target_kind_skipped(self, tmp_path: Path) -> None:
        events_root = _seed(tmp_path, [
            _tombstone_event(
                event_id='ts_unknown', ts=1700000010.0,
                target_kind='request_id',  # deferred per design v1
                target_id='req_xyz',
            ),
        ])
        t = read_tombstones_from_events(events_root)
        assert t.is_empty is True

    def test_missing_target_id_skipped(self, tmp_path: Path) -> None:
        events_root = tmp_path / 'events'
        events_root.mkdir()
        f = events_root / 'events.jsonl'
        broken = _tombstone_event(
            event_id='ts_noid', ts=1700000010.0,
            target_kind='event_id', target_id='',
        )
        # Strip the 'id' key entirely.
        broken['content']['target'] = {'kind': 'event_id'}
        with f.open('w', encoding='utf-8') as fp:
            fp.write(json.dumps(broken) + '\n')
        t = read_tombstones_from_events(events_root)
        assert t.is_empty is True


# --------------------------------------------------------------------- #
# 2. is_event_tombstoned                                                #
# --------------------------------------------------------------------- #

class TestIsEventTombstoned:
    def test_tombstone_event_itself_never_hidden(self) -> None:
        # The tombstone IS the audit record. Even if its own
        # event_id appears in some target set (impossible in
        # practice — tombstones can't tombstone themselves —
        # but defensively), the filter returns False.
        ts = _tombstone_event(
            event_id='ts1', ts=1700000010.0,
            target_kind='event_id', target_id='ts1',
        )
        targets = TombstonedTargets(event_ids=frozenset({'ts1'}))
        assert is_event_tombstoned(ts, targets) is False

    def test_event_with_tombstoned_event_id_hidden(self) -> None:
        e = _ingest_event(event_id='e1', ts=1700000000.0)
        targets = TombstonedTargets(event_ids=frozenset({'e1'}))
        assert is_event_tombstoned(e, targets) is True

    def test_event_without_tombstoned_id_visible(self) -> None:
        e = _ingest_event(event_id='e1', ts=1700000000.0)
        targets = TombstonedTargets(event_ids=frozenset({'other'}))
        assert is_event_tombstoned(e, targets) is False

    def test_empty_targets_never_hides(self) -> None:
        e = _ingest_event(event_id='e1', ts=1700000000.0)
        assert is_event_tombstoned(e, TombstonedTargets()) is False

    def test_memory_id_link_in_payload_filters(self) -> None:
        # If a future event format does carry content.memory_id,
        # a memory_id tombstone applies. v1 events don't, so this
        # is forward-compat insurance.
        e = _ingest_event(
            event_id='e1', ts=1700000000.0,
            extra_content={'memory_id': 'm_kill'},
        )
        targets = TombstonedTargets(memory_ids=frozenset({'m_kill'}))
        assert is_event_tombstoned(e, targets) is True

    def test_memory_id_tombstone_no_op_on_unlinked_event(self) -> None:
        # v1 production events do NOT carry content.memory_id.
        # Memory-id tombstones cannot filter them at the
        # event-log layer. Documented no-op.
        e = _ingest_event(event_id='e1', ts=1700000000.0)
        targets = TombstonedTargets(memory_ids=frozenset({'m_kill'}))
        assert is_event_tombstoned(e, targets) is False


class TestFilterTombstonedHelper:
    def test_pass_through_when_targets_empty(self) -> None:
        events = [
            _ingest_event(event_id='e1', ts=1.0),
            _ingest_event(event_id='e2', ts=2.0),
        ]
        out = filter_tombstoned(events, TombstonedTargets())
        assert len(out) == 2

    def test_drops_tombstoned_keeps_rest(self) -> None:
        events = [
            _ingest_event(event_id='e1', ts=1.0),
            _ingest_event(event_id='e2', ts=2.0),
            _ingest_event(event_id='e3', ts=3.0),
        ]
        targets = TombstonedTargets(event_ids=frozenset({'e2'}))
        out = filter_tombstoned(events, targets)
        ids = [e['event_id'] for e in out]
        assert ids == ['e1', 'e3']


# --------------------------------------------------------------------- #
# 3. query_event_log integration                                        #
# --------------------------------------------------------------------- #

class TestQueryEventLogTombstoneIntegration:
    def test_recall_excludes_tombstoned_event_by_default(
        self, tmp_path: Path,
    ) -> None:
        # Two greetings, one of them tombstoned.
        events_root = _seed(tmp_path, [
            _ingest_event(
                event_id='greet_a', ts=1700000000.0,
                text='User: hi (early)',
            ),
            _ingest_event(
                event_id='greet_b', ts=1700000060.0,
                text='User: hi (later)',
            ),
            _tombstone_event(
                event_id='ts1', ts=1700000100.0,
                target_kind='event_id', target_id='greet_a',
            ),
        ])
        hits = query_event_log(events_root)
        ids = {h.event_id for h in hits}
        # greet_a was tombstoned → excluded by default.
        # greet_b survives.
        assert ids == {'greet_b'}

    def test_include_deleted_true_returns_tombstoned_event(
        self, tmp_path: Path,
    ) -> None:
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='greet_a', ts=1700000000.0),
            _tombstone_event(
                event_id='ts1', ts=1700000100.0,
                target_kind='event_id', target_id='greet_a',
            ),
        ])
        hits = query_event_log(events_root, include_deleted=True)
        ids = {h.event_id for h in hits}
        assert ids == {'greet_a'}

    def test_no_tombstones_baseline_unchanged(
        self, tmp_path: Path,
    ) -> None:
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='greet_a', ts=1700000000.0),
            _ingest_event(event_id='greet_b', ts=1700000060.0),
        ])
        hits = query_event_log(events_root)
        ids = {h.event_id for h in hits}
        assert ids == {'greet_a', 'greet_b'}

    def test_memory_id_tombstone_no_op_on_default_recall(
        self, tmp_path: Path,
    ) -> None:
        # Today's events.jsonl entries don't carry content.memory_id.
        # A memory_id tombstone therefore filters nothing in this
        # path. The tombstoned set still loads correctly (covered
        # by TestReadTombstones), so future readers / future event
        # shapes pick it up.
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='greet_a', ts=1700000000.0),
            _tombstone_event(
                event_id='ts1', ts=1700000100.0,
                target_kind='memory_id', target_id='m_kill',
            ),
        ])
        hits = query_event_log(events_root)
        ids = {h.event_id for h in hits}
        # Greeting NOT filtered: memory_id link not on payload.
        assert ids == {'greet_a'}

    def test_audit_read_sees_tombstone_events(
        self, tmp_path: Path,
    ) -> None:
        # An auditor doing metadata_type=None + include_deleted=True
        # MUST see the DELETE_TOMBSTONE event itself — it's the
        # canonical record of "X was deleted at time T by operator
        # for reason R".
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='greet_a', ts=1700000000.0),
            _tombstone_event(
                event_id='ts1', ts=1700000100.0,
                target_kind='event_id', target_id='greet_a',
            ),
        ])
        hits = query_event_log(
            events_root,
            metadata_type=None,
            include_deleted=True,
        )
        types = sorted({h.type for h in hits})
        # Both INGEST and DELETE_TOMBSTONE are visible.
        assert 'INGEST' in types
        assert TOMBSTONE_TYPE in types

    def test_default_recall_does_not_surface_tombstone_events(
        self, tmp_path: Path,
    ) -> None:
        # The default metadata_type='interaction' filter means
        # tombstone events (whose content has no metadata.type)
        # don't bubble up to recall consumers. They're only
        # visible to audit-style queries.
        events_root = _seed(tmp_path, [
            _ingest_event(event_id='greet_a', ts=1700000000.0),
            _tombstone_event(
                event_id='ts1', ts=1700000100.0,
                target_kind='event_id', target_id='other',
            ),
        ])
        hits = query_event_log(events_root)
        types = {h.type for h in hits}
        assert TOMBSTONE_TYPE not in types

    def test_malformed_tombstone_does_not_break_reads(
        self, tmp_path: Path, caplog,
    ) -> None:
        # A broken tombstone should be skipped without preventing
        # the rest of the events.jsonl from being parsed.
        events_root = tmp_path / 'events'
        events_root.mkdir()
        f = events_root / 'events.jsonl'
        broken = _tombstone_event(
            event_id='ts_bad', ts=1700000010.0,
            target_kind='event_id', target_id='greet_a',
        )
        broken['content']['target'] = 'not-a-dict'  # corrupt
        good_greeting = _ingest_event(
            event_id='greet_a', ts=1700000000.0,
        )
        with f.open('w', encoding='utf-8') as fp:
            fp.write(json.dumps(good_greeting) + '\n')
            fp.write(json.dumps(broken) + '\n')
        # Recall should still complete; greet_a survives because
        # the malformed tombstone yielded no targets.
        hits = query_event_log(events_root)
        assert {h.event_id for h in hits} == {'greet_a'}
