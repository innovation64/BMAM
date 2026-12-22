"""Hard-delete cascade — apply phase contract tests.

Covers the must-have list from the design's v1 stop condition:

  - deletes rewriteable rows/files for memory_id
  - event_id tombstone-only path
  - rerun is idempotent
  - partial failure emits failure tombstone (ended_with_failure=True)
  - append-only logs are not rewritten
  - backups/cache/replay excluded
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Dict, List

import pytest


from src.coordination.hard_delete import (
    ACTION_DELETE_ROW,
    ACTION_FILTER_JSON,
    ACTION_LEAVE_INTACT,
    ACTION_TOMBSTONE,
    HardDeletePlan,
    HardDeleteResult,
    HardDeleteSurfaceResult,
    HardDeleteTarget,
    SURFACE_APPEND_ONLY,
    SURFACE_REWRITEABLE,
    apply_hard_delete,
    plan_hard_delete,
)
from src.coordination.memory_events import MemoryEventLog


# --------------------------------------------------------------------- #
# Fixture helpers — copy of the planner-test helpers, kept local to     #
# avoid cross-test coupling.                                            #
# --------------------------------------------------------------------- #

def _make_brain_memory_db(scope: Path, *, ids: List[str]) -> None:
    p = scope / 'memory' / 'brain_memory.db'
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute('CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)')
        for mid in ids:
            conn.execute(
                'INSERT INTO memories VALUES (?, ?)',
                (mid, f'content for {mid}'),
            )
        conn.commit()
    finally:
        conn.close()


def _make_temporal_db(scope: Path, *, memory_ids: List[str]) -> None:
    p = scope / 'temporal' / 'temporal_lobe.db'
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute(
            'CREATE TABLE facts (fact_id TEXT PRIMARY KEY, '
            'memory_id TEXT, text TEXT)'
        )
        for i, mid in enumerate(memory_ids):
            conn.execute(
                'INSERT INTO facts VALUES (?, ?, ?)',
                (f'fact_{i}', mid, f'fact for {mid}'),
            )
        conn.commit()
    finally:
        conn.close()


def _make_kv_db_no_memory_id_col(scope: Path) -> None:
    p = scope / 'kv' / 'kv_value_store.db'
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute('CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)')
        conn.execute('INSERT INTO kv VALUES (?, ?)', ('foo', 'bar'))
        conn.commit()
    finally:
        conn.close()


def _make_hippocampus_state(scope: Path, *, ids: List[str]) -> None:
    p = scope / 'state' / 'hippocampus_state.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        'format_version': '1.0.0',
        'agent_id': 'hippocampus',
        'memories': [{'id': i, 'content': f'c {i}'} for i in ids],
    }), encoding='utf-8')


def _make_events_jsonl(scope: Path, *, events: List[Dict]) -> None:
    p = scope / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as fp:
        for e in events:
            fp.write(json.dumps(e) + '\n')


def _make_append_only_log(scope: Path, sub: str, day: str = '2026-05-08') -> Path:
    """Create traces.jsonl / route_plans.jsonl / manifests.jsonl
    (whichever sub is) under <scope>/<sub>/<day>/ with one line."""
    if sub == 'traces':
        fname, payload = 'traces.jsonl', {'request_id': 'r1'}
    elif sub == 'route_plans':
        fname, payload = 'route_plans.jsonl', {'plan_id': 'p1'}
    elif sub == 'memory_snapshots':
        fname, payload = 'manifests.jsonl', {'manifest_id': 'm1'}
    else:
        raise AssertionError(f'unknown sub: {sub}')
    p = scope / sub / day / fname
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload) + '\n', encoding='utf-8')
    return p


def _open_event_log(scope: Path) -> MemoryEventLog:
    """Open the canonical events.jsonl log for the scope."""
    p = scope / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    return MemoryEventLog(p)


def _result_for(
    res: HardDeleteResult, surface: str,
) -> HardDeleteSurfaceResult:
    matches = [r for r in res.results if r.surface == surface]
    assert matches, f'no result for surface {surface!r}'
    assert len(matches) == 1
    return matches[0]


# --------------------------------------------------------------------- #
# 1. memory_id full cascade                                             #
# --------------------------------------------------------------------- #

class TestApplyMemoryIdCascade:
    def test_brain_memory_row_deleted(self, tmp_path: Path) -> None:
        scope = tmp_path / 'sa1'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_keep', 'mem_kill'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='mem_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(
                scope, plan, event_log=log, operator_reason='unit test',
            )
            r = _result_for(res, 'brain_memory.db (memories)')
            assert r.ok is True
            assert r.deleted == 1
            # On disk: row gone, sibling intact.
            conn = sqlite3.connect(scope / 'memory' / 'brain_memory.db')
            try:
                rows = {
                    row[0] for row in conn.execute(
                        'SELECT id FROM memories',
                    )
                }
            finally:
                conn.close()
            assert rows == {'mem_keep'}
        finally:
            log.close()

    def test_temporal_db_rows_deleted(self, tmp_path: Path) -> None:
        scope = tmp_path / 'sa2'
        scope.mkdir()
        _make_temporal_db(scope, memory_ids=['mem_kill', 'mem_kill', 'mem_keep'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='mem_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            r = _result_for(res, 'temporal_lobe.db')
            assert r.ok is True
            assert r.deleted == 2
            # Sibling untouched.
            conn = sqlite3.connect(scope / 'temporal' / 'temporal_lobe.db')
            try:
                ids = sorted(
                    row[0] for row in conn.execute(
                        'SELECT memory_id FROM facts',
                    )
                )
            finally:
                conn.close()
            assert ids == ['mem_keep']
        finally:
            log.close()

    def test_hippocampus_state_filtered(self, tmp_path: Path) -> None:
        scope = tmp_path / 'sa3'
        scope.mkdir()
        _make_hippocampus_state(scope, ids=['m1', 'm_kill', 'm3'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            r = _result_for(res, 'hippocampus_state.json')
            assert r.ok is True
            assert r.deleted == 1
            # File on disk: target gone, others kept.
            d = json.loads((
                scope / 'state' / 'hippocampus_state.json'
            ).read_text(encoding='utf-8'))
            ids = {m['id'] for m in d['memories']}
            assert ids == {'m1', 'm3'}
        finally:
            log.close()

    def test_kv_no_memory_id_col_is_clean_zero(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'sa4'
        scope.mkdir()
        _make_kv_db_no_memory_id_col(scope)
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='whatever')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            r = _result_for(res, 'kv_value_store.db')
            assert r.ok is True
            assert r.deleted == 0
            # KV row untouched.
            conn = sqlite3.connect(scope / 'kv' / 'kv_value_store.db')
            try:
                rows = list(conn.execute('SELECT k, v FROM kv'))
            finally:
                conn.close()
            assert rows == [('foo', 'bar')]
        finally:
            log.close()

    def test_tombstone_event_lands_in_events_jsonl(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'sa5'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['m_kill'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(
                scope, plan, event_log=log, operator_reason='gdpr-test',
            )
            log.flush()
            # Tombstone event_id surfaced on the result.
            assert res.tombstone_event_id is not None
            assert isinstance(res.tombstone_event_id, str)
            # Read events.jsonl directly — confirm a
            # DELETE_TOMBSTONE line landed with the locked
            # payload shape.
            evp = scope / 'events' / 'events.jsonl'
            assert evp.is_file()
            tombstones = []
            for line in evp.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                d = json.loads(line)
                if d.get('type') == 'DELETE_TOMBSTONE':
                    tombstones.append(d)
            assert len(tombstones) == 1
            t = tombstones[0]
            content = t['content']
            # locked top-level keys
            for key in (
                'target', 'actions', 'deleted_total', 'skipped_count',
                'failure_count', 'failures', 'operator_reason',
                'ended_with_failure', 'timestamp',
            ):
                assert key in content, f'missing {key!r}'
            assert content['target'] == {
                'kind': 'memory_id', 'id': 'm_kill',
            }
            assert content['operator_reason'] == 'gdpr-test'
            assert content['ended_with_failure'] is False
            assert content['deleted_total'] == 1
            assert content['failure_count'] == 0
            assert content['skipped_count'] == 3
        finally:
            log.close()


# --------------------------------------------------------------------- #
# 2. event_id tombstone-only path                                       #
# --------------------------------------------------------------------- #

class TestApplyEventIdTombstoneOnly:
    def test_event_id_target_no_rewriteable_touched(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'se1'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_a'])
        _make_hippocampus_state(scope, ids=['mem_a'])
        # Capture pre-state mtimes / sizes for rewriteable files.
        bm = scope / 'memory' / 'brain_memory.db'
        hs = scope / 'state' / 'hippocampus_state.json'
        pre_bm = (bm.stat().st_size, bm.stat().st_mtime_ns)
        pre_hs = (hs.stat().st_size, hs.stat().st_mtime_ns)

        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='event_id', id='evt_xyz')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            log.flush()
            # Every rewriteable surface must report deleted=0
            # (event_id targets don't drive the SQLite/JSON
            # cascade in v1).
            for surface in (
                'brain_memory.db (memories)',
                'temporal_lobe.db',
                'kv_value_store.db',
                'hippocampus_state.json',
            ):
                r = _result_for(res, surface)
                assert r.deleted == 0
                assert r.ok is True
            # Tombstone DID emit.
            assert res.tombstone_event_id is not None
            # Files on disk truly unchanged.
            assert (bm.stat().st_size, bm.stat().st_mtime_ns) == pre_bm
            assert (hs.stat().st_size, hs.stat().st_mtime_ns) == pre_hs
        finally:
            log.close()

    def test_events_jsonl_not_rewritten_only_appended(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'se2'
        scope.mkdir()
        _make_events_jsonl(scope, events=[
            {'event_id': 'evt_seed', 'type': 'INGEST', 'content': {}},
        ])
        evp = scope / 'events' / 'events.jsonl'
        pre_lines = evp.read_text(encoding='utf-8').count('\n')
        assert pre_lines == 1

        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='event_id', id='evt_seed')
            plan = plan_hard_delete(scope, target)
            apply_hard_delete(scope, plan, event_log=log)
            log.flush()
            post_text = evp.read_text(encoding='utf-8')
            post_lines = post_text.count('\n')
            # File grew by exactly one line (the tombstone
            # appended). The original event_id line is still on
            # disk verbatim — append-only contract.
            assert post_lines == 2
            assert 'evt_seed' in post_text  # original survived
            assert 'DELETE_TOMBSTONE' in post_text  # tombstone added
        finally:
            log.close()


# --------------------------------------------------------------------- #
# 3. Idempotency                                                        #
# --------------------------------------------------------------------- #

class TestApplyIdempotent:
    def test_second_apply_is_zero_cascade(self, tmp_path: Path) -> None:
        scope = tmp_path / 'si1'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['m_kill'])
        _make_hippocampus_state(scope, ids=['m_kill'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan1 = plan_hard_delete(scope, target)
            r1 = apply_hard_delete(scope, plan1, event_log=log)
            assert r1.ended_with_failure is False
            assert _result_for(r1, 'brain_memory.db (memories)').deleted == 1
            assert _result_for(r1, 'hippocampus_state.json').deleted == 1
            # Re-plan (planner is read-only); apply again.
            plan2 = plan_hard_delete(scope, target)
            r2 = apply_hard_delete(scope, plan2, event_log=log)
            assert r2.ended_with_failure is False
            assert _result_for(r2, 'brain_memory.db (memories)').deleted == 0
            assert _result_for(r2, 'hippocampus_state.json').deleted == 0
            # Two distinct tombstones on the audit trail.
            assert r1.tombstone_event_id != r2.tombstone_event_id
            log.flush()
            content = (
                scope / 'events' / 'events.jsonl'
            ).read_text(encoding='utf-8')
            tombstone_count = content.count('"DELETE_TOMBSTONE"')
            assert tombstone_count == 2
        finally:
            log.close()


# --------------------------------------------------------------------- #
# 4. Partial failure                                                    #
# --------------------------------------------------------------------- #

class TestApplyPartialFailure:
    def test_corrupt_brain_memory_db_yields_failure_tombstone(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'sf1'
        scope.mkdir()
        # Plant a non-SQLite file at the brain_memory.db path so
        # the DELETE step fails with sqlite3.DatabaseError. Other
        # surfaces stay healthy.
        bm = scope / 'memory' / 'brain_memory.db'
        bm.parent.mkdir(parents=True, exist_ok=True)
        bm.write_bytes(b'NOT-A-SQLITE-DB')
        # Hippocampus state is healthy and contains target.
        _make_hippocampus_state(scope, ids=['m_kill'])

        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(
                scope, plan, event_log=log,
                operator_reason='partial-failure-test',
            )
            log.flush()
            # The failed surface must report ok=False with an
            # error message.
            r_bm = _result_for(res, 'brain_memory.db (memories)')
            assert r_bm.ok is False
            assert r_bm.error and 'sqlite' in r_bm.error.lower()
            # The healthy surface must still apply.
            r_hs = _result_for(res, 'hippocampus_state.json')
            assert r_hs.ok is True
            assert r_hs.deleted == 1
            # Failure tombstone — emit succeeded but flagged.
            assert res.tombstone_event_id is not None
            assert res.ended_with_failure is True
            content = json.loads([
                line for line in (
                    scope / 'events' / 'events.jsonl'
                ).read_text(encoding='utf-8').splitlines()
                if '"DELETE_TOMBSTONE"' in line
            ][0])['content']
            assert content['ended_with_failure'] is True
            assert content['failure_count'] >= 1
            assert any(
                'brain_memory.db' in f['surface']
                for f in content['failures']
            )
        finally:
            log.close()


# --------------------------------------------------------------------- #
# 5. Append-only logs not rewritten                                     #
# --------------------------------------------------------------------- #

class TestAppendOnlyLogsLeftIntact:
    def test_traces_route_plans_snapshots_unchanged(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'sao1'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['m_kill'])
        traces = _make_append_only_log(scope, 'traces')
        plans = _make_append_only_log(scope, 'route_plans')
        snaps = _make_append_only_log(scope, 'memory_snapshots')
        before = {
            p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in (traces, plans, snaps)
        }

        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            apply_hard_delete(scope, plan, event_log=log)
            log.flush()
        finally:
            log.close()

        after = {
            p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in (traces, plans, snaps)
        }
        assert after == before, (
            'append-only logs were modified — must be left intact'
        )


# --------------------------------------------------------------------- #
# 6. Skipped surfaces (backups / cache / replay) excluded               #
# --------------------------------------------------------------------- #

class TestSkippedSurfacesNotTouched:
    def test_backups_cache_replay_dirs_unchanged(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'ssk_scope'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['m_kill'])

        # Plant decoys at ABSOLUTE paths the apply layer must
        # never reach. They live OUTSIDE scope_root so the apply
        # has no business near them.
        backups = tmp_path / 'backups'
        cache = tmp_path / 'data' / 'cache' / 'embedding'
        replay = tmp_path / 'data' / '_replay_DEAD0001'
        for d in (backups, cache, replay):
            d.mkdir(parents=True)
        decoys = []
        for d, name, payload in (
            (backups, 'bmam_scope_x.tar.gz', b'fake-tarball'),
            (cache, 'embeddings.json', b'{"fake": []}'),
            (replay, 'sentinel.txt', b'replay artifact'),
        ):
            p = d / name
            p.write_bytes(payload)
            decoys.append((p, p.stat().st_size, p.stat().st_mtime_ns))

        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            log.flush()
            # Result.skipped reflects the planner's locked list.
            labels = {entry['surface'] for entry in res.skipped}
            assert 'data/cache/embedding/embeddings.json' in labels
            assert 'backups/*.tar.gz' in labels
            assert 'data/_replay_<rid8>/' in labels
        finally:
            log.close()

        # All decoys byte-identical: apply did NOT walk into
        # them, even though they live in the test tmp_path.
        for p, pre_size, pre_mtime in decoys:
            assert (p.stat().st_size, p.stat().st_mtime_ns) == \
                (pre_size, pre_mtime), f'decoy modified: {p}'

    def test_skipped_surfaces_NOT_in_results_list(
        self, tmp_path: Path,
    ) -> None:
        # Defense in depth: the result.results list should never
        # contain a row whose surface label matches the
        # skipped-list labels — even if a future planner bug
        # adds them, apply must not act on them.
        scope = tmp_path / 'ssk_isolate'
        scope.mkdir()
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m')
            plan = plan_hard_delete(scope, target)
            res = apply_hard_delete(scope, plan, event_log=log)
            result_surfaces = {r.surface for r in res.results}
            for label in (
                'data/cache/embedding/embeddings.json',
                'backups/*.tar.gz',
                'data/_replay_<rid8>/',
            ):
                assert label not in result_surfaces
        finally:
            log.close()


# --------------------------------------------------------------------- #
# 7. Tombstone payload shape                                            #
# --------------------------------------------------------------------- #

class TestTombstonePayloadShape:
    def test_payload_keys_locked_and_flat(self, tmp_path: Path) -> None:
        scope = tmp_path / 'sts'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['m_kill'])
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m_kill')
            plan = plan_hard_delete(scope, target)
            apply_hard_delete(
                scope, plan, event_log=log, operator_reason='r',
            )
            log.flush()
        finally:
            log.close()
        line = [
            l for l in (
                scope / 'events' / 'events.jsonl'
            ).read_text(encoding='utf-8').splitlines()
            if '"DELETE_TOMBSTONE"' in l
        ][0]
        c = json.loads(line)['content']
        # Locked keys — adding a key is a contract change.
        assert set(c.keys()) == {
            'target', 'actions', 'deleted_total', 'skipped_count',
            'failure_count', 'failures', 'operator_reason',
            'ended_with_failure', 'timestamp',
        }
        # `actions` is a flat list of plain dicts (no nested
        # objects beyond strings/ints/bools/None).
        assert isinstance(c['actions'], list)
        for a in c['actions']:
            assert isinstance(a, dict)
            assert {'surface', 'classification', 'action',
                    'deleted', 'ok', 'error'}.issubset(a.keys())

    def test_timestamp_is_float_epoch(self, tmp_path: Path) -> None:
        scope = tmp_path / 'sts2'
        scope.mkdir()
        log = _open_event_log(scope)
        try:
            target = HardDeleteTarget(kind='memory_id', id='m')
            plan = plan_hard_delete(scope, target)
            apply_hard_delete(scope, plan, event_log=log)
            log.flush()
        finally:
            log.close()
        c = json.loads([
            l for l in (
                scope / 'events' / 'events.jsonl'
            ).read_text(encoding='utf-8').splitlines()
            if '"DELETE_TOMBSTONE"' in l
        ][0])['content']
        assert isinstance(c['timestamp'], (int, float))
        assert c['timestamp'] > 1_700_000_000  # post-2023
