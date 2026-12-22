"""Pure-module tests for the event-backed memory browse reader.

Locks the must-have list from the slice scope:

  - missing log → empty result
  - INGEST conversation event becomes card-shaped item
  - greeting metadata.type=interaction preserved
  - INGEST_TURN fixture based on actual observed shape
    (captured 2026-05-08 from data/default/events/events.jsonl)
  - DELETE_TOMBSTONE excluded from list output
  - tombstoned event_id hidden BEFORE pagination so total
    reflects post-filter count
  - malformed JSON line skipped, not fatal
  - limit clamps to the locked v1 max (100)
  - metadata.source forced to "event" even if the event payload
    tries to claim "database" (locked-key overwrite)

Plus the smallest set of edges directly implied by the design
doc (so slice c green-tests don't drift): empty file, non-INGEST
type silent skip, total = post-filter / pre-slice.

The reader is `src.api.event_memory_reader.list_event_memories`
returning a frozen `EventMemoryPage(items, total, page,
page_size)`. The reader is pure: no FastAPI imports, no settings
reads, no env access — just the scope_root path + kwargs.

These tests are RED: the module does not exist yet. The follow-up
slice (c) implements the reader to turn them green.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

# Reader is the subject under test. Import is at top-level so a
# missing module fails the *entire* file with a clear ImportError
# during the red commit, instead of producing a per-test red mess.
from src.api.event_memory_reader import (  # noqa: E402
    EventMemoryPage,
    list_event_memories,
)


# --------------------------------------------------------------------- #
# Fixtures + helpers                                                    #
# --------------------------------------------------------------------- #


def _scope(tmp_path: Path) -> Path:
    """Return a writeable scope root with no events.jsonl yet.

    Mirrors the on-disk layout the endpoint will pass: a per-tenant
    directory like ``data/<scope>/`` whose ``events/events.jsonl``
    holds the append-only log.
    """
    root = tmp_path / 'scope'
    root.mkdir()
    return root


def _write_events(scope_root: Path, lines):
    """Write ``lines`` (list of dicts or pre-encoded strings) into
    events.jsonl. Pre-encoded strings let tests inject malformed
    JSON cleanly."""
    p = scope_root / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as fp:
        for ln in lines:
            if isinstance(ln, str):
                fp.write(ln)
                if not ln.endswith('\n'):
                    fp.write('\n')
            else:
                fp.write(
                    json.dumps(ln, ensure_ascii=False, sort_keys=True)
                )
                fp.write('\n')


# Minimal INGEST event matching the live payload shape captured on
# 2026-05-08. Real example came from data/_replay_*/events/events.jsonl
# and from data/default/events/events.jsonl.
def _ingest(
    *,
    event_id: str = 'ingest-1',
    text: str = 'User: hi\nAssistant: hello',
    metadata_type: str = 'conversation',
    importance: float = 0.5,
    ts: float = 1778060286.5,
    scope: str = 'rehearsal',
    extra_metadata: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    md: Dict[str, Any] = {
        'importance': importance,
        'timestamp': '2026-05-06T09:38:06.493726',
        'type': metadata_type,
    }
    if extra_metadata:
        md.update(extra_metadata)
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': scope,
        'ts': ts,
        'type': 'INGEST',
        'source': 'store_memory_if_needed',
        'idempotency_key': f'idem-{event_id}',
        'metadata': {'provenance_tier': 1},
        'content': {
            'text': text,
            'metadata': md,
            'legacy_result': {'stored': True},
        },
    }


# INGEST_TURN matches the live payload captured from
# data/default/events/events.jsonl on 2026-05-08. Crucially:
#   - content.metadata has speaker / user_id but NO 'type' field
#   - content.legacy_result.memory_id is present (NOT
#     content.memory_id — the existing tombstone helper looks at
#     content.memory_id only, so this nested memory_id is invisible
#     to memory_id tombstones, by design today)
def _ingest_turn(
    *,
    event_id: str = 'turn-1',
    text: str = 'phase 2.2 ingest_turn smoke test fact',
    speaker: str = 'User',
    ts: float = 1778066555.4,
    scope: str = 'rehearsal',
    legacy_memory_id: str = '126885c6e6b948a5bb43ee7e8664361a',
) -> Dict[str, Any]:
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': scope,
        'ts': ts,
        'type': 'INGEST_TURN',
        'source': 'store_memory_if_needed',
        'idempotency_key': f'idem-{event_id}',
        'metadata': {'provenance_tier': 1},
        'content': {
            'text': text,
            'metadata': {
                'importance': 0.5,
                'inherited_event_time': None,
                'speaker': speaker,
                'timestamp': '2026-05-08T04:02:35.418813',
                'user_id': 'default',
            },
            'legacy_result': {
                'chunks_created': 1,
                'dispatched_regions': {
                    'amygdala': [],
                    'basal_ganglia': [],
                    'prefrontal': [],
                },
                'memories_created': None,
                'memory_id': legacy_memory_id,
                'storage_strategy': None,
                'story_arc_event_id': '20260508_general_0949120e',
            },
        },
    }


def _delete_tombstone(
    *,
    event_id: str = 'tomb-1',
    target_kind: str = 'event_id',
    target_id: str,
    operator_reason: str = 'gdpr',
    ts: float = 1778080000.0,
    scope: str = 'rehearsal',
) -> Dict[str, Any]:
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': scope,
        'ts': ts,
        'type': 'DELETE_TOMBSTONE',
        'source': 'hard_delete',
        'idempotency_key': f'idem-{event_id}',
        'metadata': {'provenance_tier': 1},
        'content': {
            'target': {'kind': target_kind, 'id': target_id},
            'operator_reason': operator_reason,
            'deleted_total': 1,
            'actions': [],
            'failures': [],
            'skipped_count': 0,
            'failure_count': 0,
            'ended_with_failure': False,
            'timestamp': ts,
        },
    }


# --------------------------------------------------------------------- #
# 1. Missing / empty log                                                #
# --------------------------------------------------------------------- #


class TestMissingOrEmpty:
    def test_missing_events_jsonl_returns_empty_page(
        self, tmp_path: Path,
    ) -> None:
        # No events.jsonl file at all — reader must NOT 500 and
        # must NOT create the file as a side-effect.
        scope_root = _scope(tmp_path)
        page = list_event_memories(scope_root, limit=50, offset=0)
        assert isinstance(page, EventMemoryPage)
        assert page.items == []
        assert page.total == 0
        assert page.page == 1
        assert page.page_size == 50
        assert not (scope_root / 'events' / 'events.jsonl').exists()

    def test_empty_events_jsonl_returns_empty_page(
        self, tmp_path: Path,
    ) -> None:
        # File present but zero bytes — same response as "missing".
        scope_root = _scope(tmp_path)
        (scope_root / 'events').mkdir()
        (scope_root / 'events' / 'events.jsonl').write_text(
            '', encoding='utf-8'
        )
        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.items == []
        assert page.total == 0


# --------------------------------------------------------------------- #
# 2. INGEST conversation surfaces as a card-shaped item                #
# --------------------------------------------------------------------- #


class TestIngestSurfacing:
    def test_ingest_conversation_becomes_card_shape(
        self, tmp_path: Path,
    ) -> None:
        # One INGEST event (the dominant shape today) — the reader
        # projects it onto the MemoryResponse-compatible dict shape
        # the UI's MemoryCard / MemoryRow already render.
        scope_root = _scope(tmp_path)
        ev = _ingest(event_id='ingest-A', text='User: a\nAssistant: b')
        _write_events(scope_root, [ev])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 1
        assert len(page.items) == 1
        item = page.items[0]

        # Locked field set per design §3.
        assert item['id'] == 'ingest-A'
        assert item['content'] == 'User: a\nAssistant: b'
        assert item['memory_type'] == 'episodic'
        assert item['importance'] == 0.5
        assert item['brain_region'] == 'hippocampus'
        assert item['consolidation_level'] == 0
        assert item['access_frequency'] == 0
        # ts → ISO 8601 string.
        assert isinstance(item['timestamp'], str)
        assert 'T' in item['timestamp']
        # metadata: union of event content.metadata + locked keys.
        md = item['metadata']
        assert md['importance'] == 0.5
        assert md['type'] == 'conversation'
        assert md['source'] == 'event'
        assert md['event_id'] == 'ingest-A'
        assert md['event_type'] == 'INGEST'
        # event_seq is the line index of the event in events.jsonl.
        assert md['event_seq'] == 0

    def test_greeting_metadata_type_interaction_preserved(
        self, tmp_path: Path,
    ) -> None:
        # Greetings ride through INGEST with metadata.type=interaction
        # (set by the greeting fast-path). The reader must preserve
        # this so the UI's LayerChip + layer filter keep working.
        scope_root = _scope(tmp_path)
        ev = _ingest(
            event_id='greet-1',
            text='User: hi\nAssistant: hello!',
            metadata_type='interaction',
            extra_metadata={'interaction_type': 'greeting'},
        )
        _write_events(scope_root, [ev])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 1
        md = page.items[0]['metadata']
        assert md['type'] == 'interaction'
        assert md['interaction_type'] == 'greeting'
        # Locked overwrite still wins.
        assert md['source'] == 'event'

    def test_ingest_turn_real_observed_shape_surfaced(
        self, tmp_path: Path,
    ) -> None:
        # Fixture matches the actual shape captured on 2026-05-08
        # from data/default/events/events.jsonl. The reader treats
        # INGEST_TURN identically to INGEST: prefer content.text
        # for the card body. content.metadata fields ride through
        # (speaker / user_id) — even though INGEST_TURN's metadata
        # has NO 'type' field, that is not an error.
        scope_root = _scope(tmp_path)
        ev = _ingest_turn(
            event_id='turn-A',
            text='phase 2.2 ingest_turn smoke test fact',
            speaker='User',
        )
        _write_events(scope_root, [ev])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 1
        item = page.items[0]
        assert item['id'] == 'turn-A'
        assert item['content'] == \
            'phase 2.2 ingest_turn smoke test fact'
        md = item['metadata']
        assert md['speaker'] == 'User'
        assert md['user_id'] == 'default'
        # No fabricated 'type' — INGEST_TURN's metadata didn't have
        # one, and the reader does NOT invent one.
        assert 'type' not in md
        # Locked keys still injected.
        assert md['source'] == 'event'
        assert md['event_id'] == 'turn-A'
        assert md['event_type'] == 'INGEST_TURN'


# --------------------------------------------------------------------- #
# 3. Type filter — DELETE_TOMBSTONE never user-visible                  #
# --------------------------------------------------------------------- #


class TestTypeFilter:
    def test_delete_tombstone_event_is_excluded_from_list(
        self, tmp_path: Path,
    ) -> None:
        # A scope with one INGEST and one DELETE_TOMBSTONE that
        # references SOMETHING ELSE (so it isn't a hide-the-INGEST
        # tombstone). The tombstone itself must not appear as a
        # user-visible memory; the INGEST should.
        scope_root = _scope(tmp_path)
        _write_events(scope_root, [
            _ingest(event_id='visible-1'),
            _delete_tombstone(
                event_id='tomb-A',
                target_kind='memory_id',
                target_id='unrelated-mem',
            ),
        ])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 1
        ids = {it['id'] for it in page.items}
        assert ids == {'visible-1'}

    def test_non_ingest_types_silently_skipped(
        self, tmp_path: Path,
    ) -> None:
        # EXTRACT_FACT / EXTRACT_PREF / KG_TRIPLE are NOT user-list
        # material in v1. The reader must skip them silently — not
        # 500, not warn-loud.
        scope_root = _scope(tmp_path)
        # Build an EXTRACT_FACT-like event by hand (don't bother
        # validating against EVENT_TYPES — the reader is filter-
        # only, it doesn't validate).
        unrelated = {
            'event_id': 'fact-1',
            'schema_version': 1,
            'scope': 'rehearsal',
            'ts': 1778060000.0,
            'type': 'EXTRACT_FACT',
            'source': 'extractor',
            'idempotency_key': 'idem-fact-1',
            'content': {'fact_id': 'f1', 'text': 'sky is blue'},
        }
        _write_events(scope_root, [
            _ingest(event_id='visible-1'),
            unrelated,
            _ingest(event_id='visible-2'),
        ])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 2
        ids = [it['id'] for it in page.items]
        assert ids == ['visible-1', 'visible-2']


# --------------------------------------------------------------------- #
# 4. Tombstone filter runs BEFORE pagination                            #
# --------------------------------------------------------------------- #


class TestTombstoneFilter:
    def test_tombstoned_event_id_hidden_before_pagination(
        self, tmp_path: Path,
    ) -> None:
        # Three INGEST events; a DELETE_TOMBSTONE targeting the
        # middle one by event_id. Reader must:
        #   - drop the tombstoned INGEST,
        #   - drop the DELETE_TOMBSTONE itself,
        #   - report total=2 (NOT 3, NOT 4),
        #   - return the two survivors in file order.
        scope_root = _scope(tmp_path)
        _write_events(scope_root, [
            _ingest(event_id='alpha', ts=1.0),
            _ingest(event_id='bravo', ts=2.0),
            _ingest(event_id='charlie', ts=3.0),
            _delete_tombstone(
                event_id='tomb-bravo',
                target_kind='event_id',
                target_id='bravo',
            ),
        ])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 2
        ids = [it['id'] for it in page.items]
        assert ids == ['alpha', 'charlie']

    def test_total_is_post_filter_pre_slice(
        self, tmp_path: Path,
    ) -> None:
        # 5 INGEST + 1 DELETE_TOMBSTONE for one of them → 4 visible.
        # With limit=2 offset=0, total MUST be 4 (post-filter,
        # pre-slice) so the UI pagination renders correctly.
        scope_root = _scope(tmp_path)
        _write_events(scope_root, [
            _ingest(event_id=f'e{i}', ts=float(i)) for i in range(5)
        ] + [
            _delete_tombstone(
                event_id='tomb', target_kind='event_id',
                target_id='e2',
            ),
        ])
        page = list_event_memories(scope_root, limit=2, offset=0)
        assert page.total == 4
        assert len(page.items) == 2
        # Survivors in file order, e2 dropped.
        assert [it['id'] for it in page.items] == ['e0', 'e1']


# --------------------------------------------------------------------- #
# 5. Malformed line tolerance                                           #
# --------------------------------------------------------------------- #


class TestMalformedTolerance:
    def test_malformed_json_line_is_skipped_not_fatal(
        self, tmp_path: Path,
    ) -> None:
        # A garbage line between two valid INGEST events must NOT
        # break the read. Both surrounding events still surface;
        # the garbage line consumes an event_seq slot but doesn't
        # appear as an item.
        scope_root = _scope(tmp_path)
        _write_events(scope_root, [
            _ingest(event_id='before-bad'),
            '{this is not valid json',
            _ingest(event_id='after-bad'),
        ])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 2
        ids = [it['id'] for it in page.items]
        assert ids == ['before-bad', 'after-bad']


# --------------------------------------------------------------------- #
# 6. Pagination clamp — limit ceiling                                   #
# --------------------------------------------------------------------- #


class TestLimitClamp:
    def test_limit_above_100_clamps_to_100(
        self, tmp_path: Path,
    ) -> None:
        # 120 INGEST events; ask for limit=500 — reader clamps
        # to 100, returns first 100, total reports the underlying
        # count of 120.
        scope_root = _scope(tmp_path)
        _write_events(scope_root, [
            _ingest(event_id=f'e{i:03d}', ts=float(i))
            for i in range(120)
        ])
        page = list_event_memories(scope_root, limit=500, offset=0)
        assert page.total == 120
        assert len(page.items) == 100
        assert page.page_size == 100  # clamp is reflected in echo
        # First 100 in file order.
        assert page.items[0]['id'] == 'e000'
        assert page.items[99]['id'] == 'e099'


# --------------------------------------------------------------------- #
# 7. metadata.source overwrite — defeat impersonation                   #
# --------------------------------------------------------------------- #


class TestMetadataSourceOverwrite:
    def test_event_metadata_source_database_is_overwritten_to_event(
        self, tmp_path: Path,
    ) -> None:
        # Adversarial: an INGEST event whose payload metadata
        # already carries source='database' must NOT survive the
        # locked-key overwrite. The badge must always read 'event'
        # so the UI can trust it as a provenance signal.
        scope_root = _scope(tmp_path)
        ev = _ingest(
            event_id='evil-1',
            extra_metadata={'source': 'database'},
        )
        _write_events(scope_root, [ev])

        page = list_event_memories(scope_root, limit=50, offset=0)
        assert page.total == 1
        md = page.items[0]['metadata']
        assert md['source'] == 'event'
        # The other locked keys are also locked.
        assert md['event_id'] == 'evil-1'
        assert md['event_type'] == 'INGEST'
