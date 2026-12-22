"""GET /v1/memories/events contract tests.

Locks the contract from the slice scope:

  - 200 with empty page when events.jsonl is missing (no
    side-effect file/dir creation)
  - 200 with event-backed items from a seeded log; each item
    carries metadata.source='event'
  - limit + offset honored on the wire
  - limit > 100 clamps to 100; page_size echoes the clamp
  - reads the AUTHENTICATED scope, not 'default' — proven by
    seeding two scopes and verifying the wrong one is silent
  - tombstoned event hidden BEFORE pagination so total is
    post-filter
  - response item field set is MemoryResponse-compatible so
    the existing MemoryPage cards/rows render unchanged

These tests are RED: the route does not exist yet. With the
existing ``GET /v1/memories/{memory_id}`` catching the path,
unimplemented requests resolve to that handler, return 404
(adapter sees no memory id 'events'), and the assertions fail
on the status line. Slice e adds the route and turns them green.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.api.config as api_config
from src.api.app import create_app


# --------------------------------------------------------------------- #
# Fixtures                                                              #
# --------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _reset_api_settings():
    api_config._settings = None
    try:
        yield
    finally:
        api_config._settings = None


# --------------------------------------------------------------------- #
# Event fixture builders — same shapes as the reader's red tests, kept #
# local rather than imported so this file is self-contained.            #
# --------------------------------------------------------------------- #

def _ingest(
    *,
    event_id: str,
    text: str = 'User: hi\nAssistant: hello',
    metadata_type: str = 'conversation',
    ts: float = 1778060286.5,
) -> dict:
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': 'rehearsal',
        'ts': ts,
        'type': 'INGEST',
        'source': 'store_memory_if_needed',
        'idempotency_key': f'idem-{event_id}',
        'metadata': {'provenance_tier': 1},
        'content': {
            'text': text,
            'metadata': {
                'importance': 0.5,
                'timestamp': '2026-05-06T09:38:06.493726',
                'type': metadata_type,
            },
            'legacy_result': {'stored': True},
        },
    }


def _delete_tombstone(
    *,
    event_id: str,
    target_id: str,
    ts: float = 1778080000.0,
) -> dict:
    return {
        'event_id': event_id,
        'schema_version': 1,
        'scope': 'rehearsal',
        'ts': ts,
        'type': 'DELETE_TOMBSTONE',
        'source': 'hard_delete',
        'idempotency_key': f'idem-{event_id}',
        'metadata': {'provenance_tier': 1},
        'content': {
            'target': {'kind': 'event_id', 'id': target_id},
            'operator_reason': 'gdpr',
            'deleted_total': 1,
            'actions': [],
            'failures': [],
            'skipped_count': 0,
            'failure_count': 0,
            'ended_with_failure': False,
            'timestamp': ts,
        },
    }


def _write_events(scope_root: Path, events) -> None:
    p = scope_root / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as fp:
        for ev in events:
            fp.write(json.dumps(ev, sort_keys=True))
            fp.write('\n')


def _client_for(
    monkeypatch,
    tmp_path: Path,
    *,
    scope: str = 'default',
    with_api_key_scope: bool = False,
):
    """Build a TestClient with the right env. Returns
    ``(client, scope_root, data_root)`` so tests can seed events
    in the *active* scope and (for the leakage test) sibling
    scopes."""
    data_root = tmp_path / 'data'
    scope_root = data_root / scope
    scope_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('BMAM_DATA_ROOT', str(data_root))
    if with_api_key_scope:
        monkeypatch.setenv(
            'BMAM_API_KEY_SCOPES', '{"alice-key": "alice"}',
        )
    else:
        monkeypatch.delenv('BMAM_API_KEY_SCOPES', raising=False)
    monkeypatch.delenv('BMAM_API_KEY', raising=False)
    api_config._settings = None
    app = create_app()
    return TestClient(app), scope_root, data_root


# --------------------------------------------------------------------- #
# 1. Missing events.jsonl → 200 empty                                   #
# --------------------------------------------------------------------- #

class TestMissingEventsLog:
    def test_missing_log_returns_200_empty_page(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Scope dir exists, events.jsonl does not. Endpoint must
        # NOT 500, NOT create the file, and return an empty page.
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)

        r = client.get('/v1/memories/events')
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['memories'] == []
        assert body['total'] == 0
        # No side-effect file/dir creation.
        assert not (scope_root / 'events' / 'events.jsonl').exists()


# --------------------------------------------------------------------- #
# 2. Seeded events surface — happy path                                 #
# --------------------------------------------------------------------- #

class TestSeededEvents:
    def test_seeded_ingest_events_appear_with_event_source_badge(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)
        _write_events(scope_root, [
            _ingest(event_id='e0', text='hello world'),
            _ingest(event_id='e1', text='second turn'),
        ])

        r = client.get('/v1/memories/events')
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['total'] == 2
        ids = [m['id'] for m in body['memories']]
        assert ids == ['e0', 'e1']
        # Each item is badged as event-sourced so the UI can
        # tell it apart from DB-backed rows.
        for m in body['memories']:
            assert m['metadata']['source'] == 'event'
            assert m['metadata']['event_type'] == 'INGEST'


# --------------------------------------------------------------------- #
# 3. limit + offset round-trip                                          #
# --------------------------------------------------------------------- #

class TestPagination:
    def test_limit_and_offset_honored_on_the_wire(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # 5 events. ?limit=2&offset=1 → items=[e1, e2], total=5.
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)
        _write_events(scope_root, [
            _ingest(event_id=f'e{i}', ts=float(i)) for i in range(5)
        ])

        r = client.get('/v1/memories/events?limit=2&offset=1')
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['total'] == 5
        ids = [m['id'] for m in body['memories']]
        assert ids == ['e1', 'e2']
        assert body['page_size'] == 2
        # 1-based page = offset // limit + 1 = 1 // 2 + 1 = 1.
        assert body['page'] == 1


# --------------------------------------------------------------------- #
# 4. limit clamp on the wire                                            #
# --------------------------------------------------------------------- #

class TestLimitClamp:
    def test_limit_above_100_clamps_to_100_on_the_wire(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)
        _write_events(scope_root, [
            _ingest(event_id=f'e{i:03d}', ts=float(i))
            for i in range(120)
        ])

        r = client.get('/v1/memories/events?limit=500')
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['total'] == 120
        assert len(body['memories']) == 100
        assert body['page_size'] == 100


# --------------------------------------------------------------------- #
# 5. Tenant scope routing — auth context wins, no leakage               #
# --------------------------------------------------------------------- #

class TestTenantScopeRouting:
    def test_reads_authenticated_scope_not_default(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # alice-key → alice scope. Seed alice with one event.
        # Also seed default with a different event. The endpoint
        # MUST return alice's event only, never default's.
        client, alice_root, data_root = _client_for(
            monkeypatch, tmp_path,
            scope='alice', with_api_key_scope=True,
        )
        _write_events(alice_root, [
            _ingest(event_id='for-alice', text='alice content'),
        ])
        default_root = data_root / 'default'
        default_root.mkdir(parents=True, exist_ok=True)
        _write_events(default_root, [
            _ingest(event_id='for-default', text='default content'),
        ])

        r = client.get(
            '/v1/memories/events',
            headers={'X-API-Key': 'alice-key'},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        ids = [m['id'] for m in body['memories']]
        # Strict equality — leakage from default scope is a hard
        # failure (data exposure across tenants).
        assert ids == ['for-alice']
        # And critically NOT the default-scope event.
        assert 'for-default' not in ids


# --------------------------------------------------------------------- #
# 6. Tombstone filter — hard-deleted target hidden                      #
# --------------------------------------------------------------------- #

class TestTombstoneFilter:
    def test_tombstoned_event_id_hidden_through_endpoint(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)
        _write_events(scope_root, [
            _ingest(event_id='alpha'),
            _ingest(event_id='bravo'),
            _ingest(event_id='charlie'),
            _delete_tombstone(event_id='tomb', target_id='bravo'),
        ])

        r = client.get('/v1/memories/events')
        assert r.status_code == 200, r.text
        body = r.json()
        # total reflects the post-tombstone-filter count, NOT the
        # raw event count of 4.
        assert body['total'] == 2
        ids = [m['id'] for m in body['memories']]
        assert ids == ['alpha', 'charlie']
        # And the DELETE_TOMBSTONE event itself never surfaces as
        # a user-visible memory.
        assert 'tomb' not in ids


# --------------------------------------------------------------------- #
# 7. MemoryPage card-shape compatibility                                #
# --------------------------------------------------------------------- #

class TestResponseShape:
    def test_items_carry_memorypage_card_field_set(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # The Stored tab today renders MemoryResponse-shaped dicts
        # via MemoryCard / MemoryRow. The Events tab in slice f
        # will render the same components, so each item the
        # endpoint returns MUST satisfy the same field set.
        client, scope_root, _ = _client_for(monkeypatch, tmp_path)
        _write_events(scope_root, [
            _ingest(
                event_id='shape-1',
                text='shape check turn',
                metadata_type='conversation',
            ),
        ])

        r = client.get('/v1/memories/events')
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body['memories']) == 1
        item = body['memories'][0]

        for k in (
            'id', 'content', 'memory_type', 'importance',
            'brain_region', 'consolidation_level',
            'access_frequency', 'timestamp',
            'emotion_tags', 'context_tags', 'metadata',
        ):
            assert k in item, f'response item missing {k!r}'

        # Locked field values per design §3.
        assert item['memory_type'] == 'episodic'
        assert item['brain_region'] == 'hippocampus'
        assert item['consolidation_level'] == 0
        assert item['access_frequency'] == 0
        assert item['emotion_tags'] == []
        assert item['context_tags'] == []

        md = item['metadata']
        for k in ('source', 'event_id', 'event_type', 'event_seq'):
            assert k in md, f'metadata missing locked key {k!r}'
        assert md['source'] == 'event'
        assert md['event_id'] == 'shape-1'
        assert md['event_type'] == 'INGEST'
        # event_seq is a non-negative integer (line index).
        assert isinstance(md['event_seq'], int) and md['event_seq'] >= 0
        # And the payload's metadata.type rides through, so the
        # UI's existing layer filter keeps working.
        assert md['type'] == 'conversation'
