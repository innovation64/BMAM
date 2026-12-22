"""DELETE /v1/memories/{id}?hard=true contract tests.

Locks the contract from the slice scope:
  - soft delete unchanged (hard=false / absent)
  - hard delete without reason → 400
  - hard delete without env gate → 403
  - hard delete with reason + env gate + matching memory →
    200 + structured CLI-shaped body + tombstone in events.jsonl
  - hard delete on no-match → 404 + structured body
  - response shape mirrors the CLI's apply output
"""

from __future__ import annotations

import json
import sqlite3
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


def _seed_brain_memory(scope_root: Path, ids):
    p = scope_root / 'memory' / 'brain_memory.db'
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute(
            'CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)'
        )
        for mid in ids:
            conn.execute(
                'INSERT INTO memories VALUES (?, ?)',
                (mid, f'content for {mid}'),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_hippocampus(scope_root: Path, ids):
    p = scope_root / 'state' / 'hippocampus_state.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        'format_version': '1.0.0',
        'agent_id': 'hippocampus',
        'memories': [{'id': i, 'content': f'c {i}'} for i in ids],
    }), encoding='utf-8')


def _setup_scope(tmp_path: Path, scope: str) -> Path:
    """Create data_root/<scope>/ with seeded brain_memory + hippocampus."""
    data_root = tmp_path / 'data'
    scope_root = data_root / scope
    scope_root.mkdir(parents=True)
    _seed_brain_memory(scope_root, ['mem_kill', 'mem_keep'])
    _seed_hippocampus(scope_root, ['mem_kill'])
    return data_root


def _client_for(monkeypatch, tmp_path: Path, *,
                enable_hard_delete: bool = True,
                with_api_key_scope: bool = False,
                scope: str = 'default') -> TestClient:
    """Build a TestClient with the right env. Seeds data/<scope>/
    matching whatever scope the auth resolution will land on."""
    data_root = _setup_scope(tmp_path, scope)
    monkeypatch.setenv('BMAM_DATA_ROOT', str(data_root))
    if enable_hard_delete:
        monkeypatch.setenv('BMAM_ENABLE_HARD_DELETE_API', '1')
    else:
        monkeypatch.delenv('BMAM_ENABLE_HARD_DELETE_API', raising=False)
    if with_api_key_scope:
        monkeypatch.setenv(
            'BMAM_API_KEY_SCOPES', '{"alice-key": "alice"}',
        )
    else:
        monkeypatch.delenv('BMAM_API_KEY_SCOPES', raising=False)
    monkeypatch.delenv('BMAM_API_KEY', raising=False)
    api_config._settings = None
    app = create_app()
    return TestClient(app)


def _delete(client: TestClient, mem_id: str, *, hard=False, reason='',
            api_key=None) -> 'requests.Response':
    params = {}
    if hard:
        params['hard'] = 'true'
    if reason:
        params['reason'] = reason
    headers = {'X-API-Key': api_key} if api_key else {}
    return client.delete(
        f'/v1/memories/{mem_id}',
        params=params,
        headers=headers,
    )


# --------------------------------------------------------------------- #
# 1. Soft delete unchanged                                              #
# --------------------------------------------------------------------- #

class TestSoftDeleteUnchanged:
    def test_soft_delete_no_hard_param_no_tombstone(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        """Without ?hard=true, the soft-delete branch runs and the
        hard-delete cascade is NOT invoked: no tombstone is
        appended to events.jsonl regardless of adapter outcome."""
        from unittest.mock import AsyncMock, MagicMock

        from src.api.dependencies import set_adapter

        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=False,
        )
        # Install a stub adapter so the legacy adapter.delete()
        # path doesn't crash. Returns False → 404 in the existing
        # contract.
        stub = MagicMock()
        stub.delete = AsyncMock(return_value=False)
        set_adapter(stub)

        r = _delete(client, 'mem_kill')
        assert r.status_code == 404, r.text
        # adapter.delete WAS called — proves we hit the soft branch.
        stub.delete.assert_awaited_once_with('mem_kill')
        # No tombstone was emitted on the scope.
        scope_root = (
            Path(api_config.get_api_settings().data_root) / 'default'
        )
        evp = scope_root / 'events' / 'events.jsonl'
        assert (
            not evp.is_file()
            or 'DELETE_TOMBSTONE' not in evp.read_text(encoding='utf-8')
        )


# --------------------------------------------------------------------- #
# 2. Hard delete without reason → 400                                   #
# --------------------------------------------------------------------- #

class TestHardDeleteValidation:
    def test_hard_no_reason_rejected_400(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=True,
        )
        r = _delete(client, 'mem_kill', hard=True)  # missing reason
        assert r.status_code == 400, r.text
        assert 'reason' in r.json()['detail'].lower()

    def test_hard_empty_reason_rejected_400(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=True,
        )
        r = _delete(client, 'mem_kill', hard=True, reason='   ')
        assert r.status_code == 400, r.text


# --------------------------------------------------------------------- #
# 3. Hard delete blocked when env flag missing → 403                    #
# --------------------------------------------------------------------- #

class TestHardDeleteAuthorization:
    def test_disabled_env_returns_403(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=False,
        )
        r = _delete(
            client, 'mem_kill', hard=True, reason='gdpr-test',
        )
        assert r.status_code == 403, r.text
        body = r.json()
        # Error message points at the env flag AND the CLI
        # alternative.
        detail = body['detail'].lower()
        assert 'enable_hard_delete_api' in detail
        assert 'hard_delete.py' in detail

    def test_403_takes_precedence_over_reason_check(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Don't leak "reason missing" details when the operator
        # isn't even authorized — let the 403 land first.
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=False,
        )
        r = _delete(client, 'mem_kill', hard=True)  # no reason
        assert r.status_code == 403, r.text


# --------------------------------------------------------------------- #
# 4. Hard delete success path                                           #
# --------------------------------------------------------------------- #

class TestHardDeleteHappyPath:
    def test_hard_delete_cascades_and_emits_tombstone(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=True,
        )
        r = _delete(
            client, 'mem_kill', hard=True,
            reason='gdpr ticket #42',
        )
        assert r.status_code == 200, r.text
        body = r.json()
        # Locked top-level keys.
        for k in ('mode', 'scope', 'target', 'operator_reason',
                  'results', 'tombstone_event_id',
                  'ended_with_failure', 'skipped', 'deleted_total'):
            assert k in body, f'response missing {k!r}'
        assert body['mode'] == 'apply'
        assert body['target'] == {'kind': 'memory_id', 'id': 'mem_kill'}
        assert body['operator_reason'] == 'gdpr ticket #42'
        assert body['ended_with_failure'] is False
        assert body['deleted_total'] >= 1
        assert body['tombstone_event_id'] is not None

        # On-disk: brain_memory row gone, sibling intact.
        data_root = Path(api_config.get_api_settings().data_root)
        conn = sqlite3.connect(
            data_root / 'default' / 'memory' / 'brain_memory.db',
        )
        try:
            rows = {
                row[0] for row in conn.execute('SELECT id FROM memories')
            }
        finally:
            conn.close()
        assert rows == {'mem_keep'}

        # Tombstone landed in events.jsonl.
        evp = data_root / 'default' / 'events' / 'events.jsonl'
        assert evp.is_file()
        types = []
        for line in evp.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            types.append(json.loads(line).get('type'))
        assert types.count('DELETE_TOMBSTONE') == 1


# --------------------------------------------------------------------- #
# 5. No-match → 404 + structured body                                   #
# --------------------------------------------------------------------- #

class TestHardDeleteNoMatch:
    def test_unknown_memory_id_returns_404_with_audit_body(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=True,
        )
        r = _delete(
            client, 'ghost_id', hard=True,
            reason='cleanup attempt',
        )
        assert r.status_code == 404, r.text
        body = r.json()
        # Even on no-match, the structured body is returned —
        # operator can confirm the audit tombstone was emitted.
        assert body['mode'] == 'apply'
        assert body['target'] == {
            'kind': 'memory_id', 'id': 'ghost_id',
        }
        assert body['deleted_total'] == 0
        assert body['tombstone_event_id'] is not None
        # Tombstone is on disk despite the 404.
        data_root = Path(api_config.get_api_settings().data_root)
        evp = data_root / 'default' / 'events' / 'events.jsonl'
        assert 'DELETE_TOMBSTONE' in evp.read_text(encoding='utf-8')


# --------------------------------------------------------------------- #
# 6. Response shape matches CLI                                         #
# --------------------------------------------------------------------- #

class TestHardDeleteResponseShape:
    def test_per_result_keys_match_cli(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        client = _client_for(
            monkeypatch, tmp_path, enable_hard_delete=True,
        )
        r = _delete(
            client, 'mem_kill', hard=True, reason='shape-check',
        )
        assert r.status_code == 200, r.text
        body = r.json()
        for row in body['results']:
            for sk in ('surface', 'classification', 'action',
                       'deleted', 'ok', 'error', 'detail'):
                assert sk in row, f'result row missing {sk!r}'
        # Skipped list mirrors the design's locked deferred set.
        labels = {s['surface'] for s in body['skipped']}
        assert 'data/cache/embedding/embeddings.json' in labels
        assert 'backups/*.tar.gz' in labels
        assert 'data/_replay_<rid8>/' in labels


# --------------------------------------------------------------------- #
# 7. Tenant scope enforcement (with API key → scope mapping)            #
# --------------------------------------------------------------------- #

class TestHardDeleteRespectsTenantScope:
    def test_hard_delete_runs_against_keys_scope(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # When BMAM_API_KEY_SCOPES maps 'alice-key' → 'alice',
        # the hard-delete handler MUST operate on data/alice/,
        # not on /<unrelated>/.
        client = _client_for(
            monkeypatch, tmp_path,
            enable_hard_delete=True,
            with_api_key_scope=True,
            scope='alice',
        )
        r = _delete(
            client, 'mem_kill',
            hard=True, reason='tenant-scope-test',
            api_key='alice-key',
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['scope'] == 'alice'
        assert body['deleted_total'] >= 1
