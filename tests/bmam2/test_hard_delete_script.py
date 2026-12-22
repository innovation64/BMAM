"""Operator CLI for hard-delete cascade — subprocess tests.

Mirrors test_scope_ops_script.py shape: spawn the script as a
subprocess against a tmp_path scope, parse stdout JSON, assert
exit code + content.

Locks the contract from the slice scope:
  - dry-run default
  - --apply opt-in
  - --memory-id / --event-id mutually exclusive, exactly one required
  - --scope required
  - --reason required when --apply
  - structured JSON on stdout
  - exit codes:
      0 = found target / actions planned (dry-run) or apply success
      1 = no matching target / no actions
      2 = invalid args / missing scope dir / apply partial failure
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Dict, List


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / 'scripts' / 'bmam2' / 'hard_delete.py'


def _run(args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=60,
    )


def _json(stdout: str) -> Dict:
    return json.loads(stdout)


# --------------------------------------------------------------------- #
# Fixture helpers                                                       #
# --------------------------------------------------------------------- #

def _seed_brain_memory(scope_root: Path, ids: List[str]) -> None:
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


def _seed_hippocampus(scope_root: Path, ids: List[str]) -> None:
    p = scope_root / 'state' / 'hippocampus_state.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        'format_version': '1.0.0',
        'agent_id': 'hippocampus',
        'memories': [{'id': i, 'content': f'c {i}'} for i in ids],
    }), encoding='utf-8')


def _seed_event(
    scope_root: Path, *, event_id: str, ts: float = 1700000000.0,
) -> None:
    p = scope_root / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({
        'event_id': event_id,
        'schema_version': 1,
        'scope': scope_root.name,
        'ts': ts,
        'type': 'INGEST',
        'source': 'test',
        'idempotency_key': event_id,
        'content': {'text': 'hi', 'metadata': {'type': 'interaction'}},
    })
    with p.open('a', encoding='utf-8') as fp:
        fp.write(line + '\n')


def _make_scope(tmp_path: Path, scope: str = 'alice') -> Path:
    """Create scope dir so --scope passes the existence check."""
    p = tmp_path / 'data' / scope
    p.mkdir(parents=True)
    return p


# --------------------------------------------------------------------- #
# 1. Dry-run default                                                    #
# --------------------------------------------------------------------- #

class TestDryRunDefault:
    def test_dry_run_with_matching_memory_id_exits_0(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_brain_memory(scope_root, ['mem_kill', 'mem_keep'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 0, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['mode'] == 'dry-run'
        assert out['target'] == {'kind': 'memory_id', 'id': 'mem_kill'}
        # brain_memory action present and would_match=1
        bm = [
            a for a in out['actions']
            if a['surface'].startswith('brain_memory.db')
        ][0]
        assert bm['would_match'] == 1
        # Dry-run does NOT write — events.jsonl absent.
        assert not (scope_root / 'events' / 'events.jsonl').is_file()

    def test_dry_run_no_matches_exits_1(self, tmp_path: Path) -> None:
        # Empty scope, target does not exist → exit 1.
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'ghost',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 1, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['mode'] == 'dry-run'
        # Plan still contains the locked surface list, just all zero.
        for a in out['actions']:
            if a['classification'] == 'rewriteable':
                assert a['would_match'] in (0, -1)

    def test_dry_run_event_id_match_exits_0(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_event(scope_root, event_id='evt_aaa')
        r = _run([
            '--scope', 'alice',
            '--event-id', 'evt_aaa',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 0, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['target'] == {'kind': 'event_id', 'id': 'evt_aaa'}
        events_action = [
            a for a in out['actions']
            if a['surface'] == 'events.jsonl'
        ][0]
        assert events_action['would_match'] == 1

    def test_dry_run_event_id_no_match_exits_1(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_event(scope_root, event_id='evt_other')
        r = _run([
            '--scope', 'alice',
            '--event-id', 'evt_missing',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 1, r.stderr or r.stdout

    def test_dry_run_skipped_list_present(self, tmp_path: Path) -> None:
        # Always populated regardless of target match status.
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'ghost',
            '--data-root', str(tmp_path / 'data'),
        ])
        out = _json(r.stdout)
        labels = {s['surface'] for s in out['skipped']}
        assert 'data/cache/embedding/embeddings.json' in labels
        assert 'backups/*.tar.gz' in labels
        assert 'data/_replay_<rid8>/' in labels


# --------------------------------------------------------------------- #
# 2. --apply path                                                       #
# --------------------------------------------------------------------- #

class TestApplyMode:
    def test_apply_requires_reason(self, tmp_path: Path) -> None:
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_x',
            '--data-root', str(tmp_path / 'data'),
            '--apply',
        ])
        assert r.returncode == 2, r.stdout
        # Error JSON on stderr, mentions --reason.
        err = json.loads(r.stderr.splitlines()[0])
        assert 'reason' in err['error'].lower()

    def test_apply_deletes_memory_and_emits_tombstone(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_brain_memory(scope_root, ['mem_kill', 'mem_keep'])
        _seed_hippocampus(scope_root, ['mem_kill'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'gdpr-test',
            '--apply',
        ])
        assert r.returncode == 0, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['mode'] == 'apply'
        assert out['operator_reason'] == 'gdpr-test'
        assert out['ended_with_failure'] is False
        assert out['deleted_total'] >= 1
        assert out['tombstone_event_id'] is not None
        # Verify on disk: the row is gone, sibling intact.
        conn = sqlite3.connect(scope_root / 'memory' / 'brain_memory.db')
        try:
            rows = {
                row[0] for row in conn.execute('SELECT id FROM memories')
            }
        finally:
            conn.close()
        assert rows == {'mem_keep'}
        # Tombstone landed in events.jsonl.
        evp = scope_root / 'events' / 'events.jsonl'
        assert evp.is_file()
        types = []
        for line in evp.read_text(encoding='utf-8').splitlines():
            if line.strip():
                types.append(json.loads(line).get('type'))
        assert types.count('DELETE_TOMBSTONE') == 1

    def test_apply_no_matching_target_exits_1(
        self, tmp_path: Path,
    ) -> None:
        # Target doesn't exist anywhere → tombstone still emits but
        # no rewriteable surface had a match → exit 1 ("nothing to do").
        scope_root = _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'ghost',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'cleanup-noop',
            '--apply',
        ])
        assert r.returncode == 1, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['ended_with_failure'] is False
        assert out['deleted_total'] == 0
        # Tombstone still emitted (the audit record).
        assert out['tombstone_event_id'] is not None

    def test_apply_partial_failure_exits_2(
        self, tmp_path: Path,
    ) -> None:
        # Plant a corrupt SQLite file at brain_memory.db; healthy
        # hippocampus contains the target. apply should partially
        # fail → ended_with_failure=True → exit 2.
        scope_root = _make_scope(tmp_path)
        bm = scope_root / 'memory' / 'brain_memory.db'
        bm.parent.mkdir(parents=True, exist_ok=True)
        bm.write_bytes(b'NOT-A-SQLITE-DB')
        _seed_hippocampus(scope_root, ['mem_kill'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'partial-failure',
            '--apply',
        ])
        assert r.returncode == 2, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['ended_with_failure'] is True
        # The hippocampus delete still applied.
        hs = [
            r for r in out['results']
            if r['surface'] == 'hippocampus_state.json'
        ][0]
        assert hs['ok'] is True
        assert hs['deleted'] == 1
        # The brain_memory delete failed.
        bm_r = [
            r for r in out['results']
            if r['surface'].startswith('brain_memory.db')
        ][0]
        assert bm_r['ok'] is False
        assert bm_r['error']

    def test_apply_event_id_tombstone_only_exits_0(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_event(scope_root, event_id='evt_aaa')
        r = _run([
            '--scope', 'alice',
            '--event-id', 'evt_aaa',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'event-tombstone',
            '--apply',
        ])
        assert r.returncode == 0, r.stderr or r.stdout
        out = _json(r.stdout)
        assert out['target'] == {'kind': 'event_id', 'id': 'evt_aaa'}
        assert out['tombstone_event_id'] is not None
        # No rewriteable deletes (event_id targets don't drive cascade).
        assert out['deleted_total'] == 0


# --------------------------------------------------------------------- #
# 3. Argument validation                                                #
# --------------------------------------------------------------------- #

class TestArgValidation:
    def test_missing_target_exits_2(self, tmp_path: Path) -> None:
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 2, r.stdout

    def test_both_targets_exits_2(self, tmp_path: Path) -> None:
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'm',
            '--event-id', 'e',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 2, r.stdout

    def test_missing_scope_exits_2(self) -> None:
        r = _run([
            '--memory-id', 'm',
            '--data-root', '/nonexistent/data',
        ])
        assert r.returncode == 2, r.stdout

    def test_scope_dir_missing_exits_2(self, tmp_path: Path) -> None:
        # --scope passed but directory doesn't exist.
        (tmp_path / 'data').mkdir()
        r = _run([
            '--scope', 'no_such_scope',
            '--memory-id', 'm',
            '--data-root', str(tmp_path / 'data'),
        ])
        assert r.returncode == 2, r.stdout
        assert 'scope dir not found' in r.stderr.lower()

    def test_explicit_dry_run_flag_works(
        self, tmp_path: Path,
    ) -> None:
        # --dry-run is the default but should be acceptable as an
        # explicit flag.
        scope_root = _make_scope(tmp_path)
        _seed_brain_memory(scope_root, ['mem_kill'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
            '--dry-run',
        ])
        assert r.returncode == 0, r.stderr or r.stdout
        assert _json(r.stdout)['mode'] == 'dry-run'


# --------------------------------------------------------------------- #
# 4. Output shape                                                       #
# --------------------------------------------------------------------- #

class TestOutputShape:
    def test_dry_run_top_level_keys(self, tmp_path: Path) -> None:
        _make_scope(tmp_path)
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'm',
            '--data-root', str(tmp_path / 'data'),
        ])
        out = _json(r.stdout)
        for k in ('mode', 'scope', 'data_root', 'target',
                  'linked', 'actions', 'skipped', 'warnings'):
            assert k in out, f'dry-run output missing {k!r}'

    def test_apply_top_level_keys(self, tmp_path: Path) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_brain_memory(scope_root, ['mem_kill'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'r',
            '--apply',
        ])
        out = _json(r.stdout)
        for k in ('mode', 'scope', 'data_root', 'target',
                  'operator_reason', 'results', 'tombstone_event_id',
                  'ended_with_failure', 'skipped', 'deleted_total'):
            assert k in out, f'apply output missing {k!r}'
        # Each result row has the locked sub-keys.
        for r in out['results']:
            for sk in ('surface', 'classification', 'action',
                       'deleted', 'ok', 'error', 'detail'):
                assert sk in r

    def test_apply_emits_stderr_reminders(
        self, tmp_path: Path,
    ) -> None:
        scope_root = _make_scope(tmp_path)
        _seed_brain_memory(scope_root, ['mem_kill'])
        r = _run([
            '--scope', 'alice',
            '--memory-id', 'mem_kill',
            '--data-root', str(tmp_path / 'data'),
            '--reason', 'r',
            '--apply',
        ])
        # Reminders go to stderr so stdout stays parseable.
        assert 'append-only' in r.stderr.lower()
        assert 'backup' in r.stderr.lower()
        # stdout is still valid JSON.
        _json(r.stdout)
