"""Hard-delete cascade — pure planner contract tests.

Pins the per-surface action table from
``docs/bmam-2/hard-delete-cascade-design.md``. The planner is
read-only; these tests verify it (a) reports correct counts on
seeded scope trees, (b) classifies each surface correctly, (c)
explicitly skips the locked-deferred set (backups, embedding
cache, replay scopes), and (d) does NOT mutate any file.

No CLI yet, no apply yet, no tombstone emit yet.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

import pytest


from src.coordination.hard_delete import (   # red until the module lands
    ACTION_DELETE_ROW,
    ACTION_FILTER_JSON,
    ACTION_LEAVE_INTACT,
    ACTION_REMOVE_FROM_INDEX,
    ACTION_TOMBSTONE,
    HardDeletePlan,
    HardDeleteSurfaceAction,
    HardDeleteTarget,
    SURFACE_APPEND_ONLY,
    SURFACE_REWRITEABLE,
    WOULD_MATCH_RUNTIME_DEFERRED,
    plan_hard_delete,
)


# --------------------------------------------------------------------- #
# Fixture helpers — build a fake scope tree without touching real data  #
# --------------------------------------------------------------------- #

def _make_brain_memory_db(scope: Path, *, ids: List[str]) -> None:
    db_path = scope / 'memory' / 'brain_memory.db'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)')
        for mid in ids:
            conn.execute(
                'INSERT INTO memories (id, content) VALUES (?, ?)',
                (mid, f'content for {mid}'),
            )
        conn.commit()
    finally:
        conn.close()


def _make_temporal_db_with_memory_id_col(
    scope: Path, *, memory_ids: List[str],
) -> None:
    db_path = scope / 'temporal' / 'temporal_lobe.db'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            'CREATE TABLE facts (fact_id TEXT PRIMARY KEY, '
            'memory_id TEXT, text TEXT)'
        )
        for i, mid in enumerate(memory_ids):
            conn.execute(
                'INSERT INTO facts VALUES (?, ?, ?)',
                (f'fact_{i}', mid, f'fact text for {mid}'),
            )
        conn.commit()
    finally:
        conn.close()


def _make_kv_db_with_no_memory_id_col(scope: Path) -> None:
    db_path = scope / 'kv' / 'kv_value_store.db'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)')
        conn.execute('INSERT INTO kv VALUES (?, ?)', ('foo', 'bar'))
        conn.commit()
    finally:
        conn.close()


def _make_hippocampus_state(scope: Path, *, ids: List[str]) -> None:
    p = scope / 'state' / 'hippocampus_state.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({
            'format_version': '1.0.0',
            'agent_id': 'hippocampus',
            'memories': [{'id': i, 'content': f'c {i}'} for i in ids],
        }),
        encoding='utf-8',
    )


def _make_faiss_dir(scope: Path, *, with_files: bool) -> None:
    d = scope / 'vector'
    d.mkdir(parents=True, exist_ok=True)
    if with_files:
        (d / 'memory_vectors.index').write_bytes(b'FAKE-FAISS-INDEX')


def _make_events_jsonl(
    scope: Path, *, events: List[Dict],
) -> None:
    p = scope / 'events' / 'events.jsonl'
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as fp:
        for e in events:
            fp.write(json.dumps(e) + '\n')


def _action_for(plan: HardDeletePlan, surface: str) -> HardDeleteSurfaceAction:
    matches = [a for a in plan.actions if a.surface == surface]
    assert matches, f'no action found for surface {surface!r}'
    assert len(matches) == 1, (
        f'multiple actions for surface {surface!r}: {matches}'
    )
    return matches[0]


# --------------------------------------------------------------------- #
# 1. HardDeleteTarget validation                                        #
# --------------------------------------------------------------------- #

class TestHardDeleteTarget:
    def test_valid_memory_id(self) -> None:
        t = HardDeleteTarget(kind='memory_id', id='abc')
        assert t.kind == 'memory_id'
        assert t.id == 'abc'

    def test_valid_event_id(self) -> None:
        t = HardDeleteTarget(kind='event_id', id='evt_123')
        assert t.kind == 'event_id'

    @pytest.mark.parametrize('kind', [
        'request_id',  # deferred per design v1
        '',
        'foo',
    ])
    def test_unknown_kind_rejected(self, kind: str) -> None:
        with pytest.raises(ValueError):
            HardDeleteTarget(kind=kind, id='abc')

    @pytest.mark.parametrize('id_value', ['', None, 0])
    def test_empty_id_rejected(self, id_value) -> None:
        with pytest.raises((ValueError, TypeError)):
            HardDeleteTarget(kind='memory_id', id=id_value)

    def test_target_is_frozen(self) -> None:
        from dataclasses import FrozenInstanceError
        t = HardDeleteTarget(kind='memory_id', id='abc')
        with pytest.raises(FrozenInstanceError):
            t.id = 'x'  # type: ignore[misc]


# --------------------------------------------------------------------- #
# 2. memory_id target — full cascade plan                               #
# --------------------------------------------------------------------- #

class TestPlanMemoryIdTarget:
    def test_brain_memory_db_match_reported(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_a'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_1', 'mem_2'])
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        a = _action_for(plan, 'brain_memory.db (memories)')
        assert a.classification == SURFACE_REWRITEABLE
        assert a.action == ACTION_DELETE_ROW
        assert a.would_match == 1

    def test_brain_memory_db_no_match(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_b'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_1'])
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='nonexistent'),
        )
        a = _action_for(plan, 'brain_memory.db (memories)')
        assert a.would_match == 0

    def test_temporal_db_match_via_memory_id_column(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_c'
        scope.mkdir()
        _make_temporal_db_with_memory_id_col(
            scope, memory_ids=['mem_1', 'mem_1', 'mem_2'],
        )
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        a = _action_for(plan, 'temporal_lobe.db')
        assert a.would_match == 2
        assert a.action == ACTION_DELETE_ROW

    def test_kv_db_no_memory_id_column(self, tmp_path: Path) -> None:
        # KV db without a memory_id column reports 0 with detail.
        scope = tmp_path / 'scope_d'
        scope.mkdir()
        _make_kv_db_with_no_memory_id_col(scope)
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='whatever'),
        )
        a = _action_for(plan, 'kv_value_store.db')
        assert a.would_match == 0
        assert a.detail and 'no memory_id columns' in a.detail

    def test_hippocampus_state_match_reported(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_e'
        scope.mkdir()
        _make_hippocampus_state(scope, ids=['mem_1', 'mem_2'])
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        a = _action_for(plan, 'hippocampus_state.json')
        assert a.action == ACTION_FILTER_JSON
        assert a.would_match == 1

    def test_faiss_present_returns_runtime_deferred(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_f'
        scope.mkdir()
        _make_faiss_dir(scope, with_files=True)
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        a = _action_for(plan, 'faiss_index')
        assert a.action == ACTION_REMOVE_FROM_INDEX
        assert a.would_match == WOULD_MATCH_RUNTIME_DEFERRED
        assert a.detail and 'deferred to apply' in a.detail

    def test_faiss_dir_empty_zero_match(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_g'
        scope.mkdir()
        _make_faiss_dir(scope, with_files=False)
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        a = _action_for(plan, 'faiss_index')
        assert a.would_match == 0


# --------------------------------------------------------------------- #
# 3. event_id target                                                    #
# --------------------------------------------------------------------- #

class TestPlanEventIdTarget:
    def test_events_jsonl_match_reported(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_e1'
        scope.mkdir()
        _make_events_jsonl(scope, events=[
            {'event_id': 'evt_aaa', 'type': 'INGEST',
             'content': {'text': 'x'}},
            {'event_id': 'evt_bbb', 'type': 'INGEST',
             'content': {'text': 'y'}},
        ])
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='event_id', id='evt_aaa'),
        )
        a = _action_for(plan, 'events.jsonl')
        # Append-only — file NOT rewritten — but count is informational.
        assert a.classification == SURFACE_APPEND_ONLY
        assert a.action == ACTION_LEAVE_INTACT
        assert a.would_match == 1

    def test_event_id_target_brain_memory_db_zero(
        self, tmp_path: Path,
    ) -> None:
        # event_id target: rewriteable surfaces report 0
        # (those columns key on memory_id, not event_id).
        scope = tmp_path / 'scope_e2'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_1'])
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='event_id', id='evt_x'),
        )
        a = _action_for(plan, 'brain_memory.db (memories)')
        assert a.would_match == 0
        assert a.detail and 'not memory_id' in a.detail

    def test_event_id_target_no_events_file(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_e3'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='event_id', id='evt_x'),
        )
        a = _action_for(plan, 'events.jsonl')
        assert a.would_match == 0
        assert a.detail == 'file missing'

    def test_event_id_target_malformed_lines_skipped(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_e4'
        scope.mkdir()
        evp = scope / 'events' / 'events.jsonl'
        evp.parent.mkdir(parents=True)
        evp.write_text(
            'not-json\n'
            + json.dumps({'event_id': 'evt_x', 'type': 'INGEST'}) + '\n'
            + '{truncated\n',
            encoding='utf-8',
        )
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='event_id', id='evt_x'),
        )
        a = _action_for(plan, 'events.jsonl')
        assert a.would_match == 1


# --------------------------------------------------------------------- #
# 4. Empty scope — no matches anywhere                                  #
# --------------------------------------------------------------------- #

class TestPlanNoMatches:
    def test_empty_scope_all_zero_except_tombstone(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'empty'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='ghost'),
        )
        # All non-tombstone actions report would_match == 0.
        non_tombstone = [
            a for a in plan.actions if a.action != ACTION_TOMBSTONE
        ]
        for a in non_tombstone:
            assert a.would_match == 0, (
                f'expected 0 on empty scope for {a.surface!r}, '
                f'got {a.would_match}'
            )
        # Tombstone is always 1 (we always emit one on apply).
        ts = [a for a in plan.actions if a.action == ACTION_TOMBSTONE]
        assert len(ts) == 1
        assert ts[0].would_match == 1


# --------------------------------------------------------------------- #
# 5. Append-only surfaces — leave_intact + dedicated tombstone          #
# --------------------------------------------------------------------- #

class TestAppendOnlySurfaces:
    def test_traces_classified_append_only_leave_intact(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_ao1'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        a = _action_for(plan, 'traces.jsonl')
        assert a.classification == SURFACE_APPEND_ONLY
        assert a.action == ACTION_LEAVE_INTACT

    def test_route_plans_classified_append_only_leave_intact(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_ao2'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        a = _action_for(plan, 'route_plans.jsonl')
        assert a.classification == SURFACE_APPEND_ONLY
        assert a.action == ACTION_LEAVE_INTACT

    def test_snapshots_classified_append_only_leave_intact(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_ao3'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        a = _action_for(plan, 'memory_snapshots/manifests.jsonl + blobs')
        assert a.classification == SURFACE_APPEND_ONLY
        assert a.action == ACTION_LEAVE_INTACT
        # The detail should explicitly cite Phase 4.4 replay invariant
        # so a future maintainer knows the constraint.
        assert a.detail and 'Phase 4.4' in a.detail

    def test_dedicated_tombstone_action_present(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_ts'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        ts = [a for a in plan.actions if a.action == ACTION_TOMBSTONE]
        assert len(ts) == 1
        assert ts[0].surface == 'events.jsonl (DELETE_TOMBSTONE)'
        assert ts[0].would_match == 1

    def test_events_jsonl_and_tombstone_are_distinct_surfaces(
        self, tmp_path: Path,
    ) -> None:
        # The plan must expose BOTH 'events.jsonl' (existing log
        # left intact) AND 'events.jsonl (DELETE_TOMBSTONE)' (new
        # event we will append). Conflating them would lose the
        # audit boundary.
        scope = tmp_path / 'scope_dual'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        surfaces = {a.surface for a in plan.actions}
        assert 'events.jsonl' in surfaces
        assert 'events.jsonl (DELETE_TOMBSTONE)' in surfaces


# --------------------------------------------------------------------- #
# 6. Skipped surfaces                                                   #
# --------------------------------------------------------------------- #

class TestSkippedSurfaces:
    def test_skipped_list_locked(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_sk'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        labels = {entry['surface'] for entry in plan.skipped}
        assert 'data/cache/embedding/embeddings.json' in labels
        assert 'backups/*.tar.gz' in labels
        assert 'data/_replay_<rid8>/' in labels
        # Each entry must carry a non-empty 'reason' so an operator
        # reading the dry-run output understands why it's skipped.
        for entry in plan.skipped:
            assert 'surface' in entry and entry['surface']
            assert 'reason' in entry and entry['reason']

    def test_skipped_surfaces_are_NOT_in_actions_list(
        self, tmp_path: Path,
    ) -> None:
        # The deferred-list surfaces must never appear in
        # plan.actions — they're enumerated only in plan.skipped
        # so the apply phase can't accidentally touch them.
        scope = tmp_path / 'scope_isolate'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        action_surfaces = {a.surface for a in plan.actions}
        for label in (
            'data/cache/embedding/embeddings.json',
            'backups/*.tar.gz',
            'data/_replay_<rid8>/',
        ):
            assert label not in action_surfaces

    def test_warnings_carry_backup_caveat(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_w'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        joined = ' || '.join(plan.warnings).lower()
        assert 'backup' in joined and 'restor' in joined


# --------------------------------------------------------------------- #
# 7. No mutation                                                        #
# --------------------------------------------------------------------- #

class TestPlannerDoesNotMutate:
    def test_files_unchanged_after_planning(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_nomut'
        scope.mkdir()
        _make_brain_memory_db(scope, ids=['mem_1'])
        _make_temporal_db_with_memory_id_col(scope, memory_ids=['mem_1'])
        _make_hippocampus_state(scope, ids=['mem_1'])
        _make_faiss_dir(scope, with_files=True)
        _make_events_jsonl(scope, events=[
            {'event_id': 'evt_1', 'type': 'INGEST', 'content': {}},
        ])

        # Capture mtime + size for every file under scope.
        before = {
            p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in scope.rglob('*') if p.is_file()
        }

        plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='mem_1'),
        )
        plan_hard_delete(
            scope, HardDeleteTarget(kind='event_id', id='evt_1'),
        )

        after = {
            p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in scope.rglob('*') if p.is_file()
        }
        assert before == after, (
            'planner mutated files — must be read-only'
        )


# --------------------------------------------------------------------- #
# 8. Plan is a frozen / serialisable contract                           #
# --------------------------------------------------------------------- #

class TestPlanShape:
    def test_plan_carries_target_back(self, tmp_path: Path) -> None:
        scope = tmp_path / 'scope_p'
        scope.mkdir()
        target = HardDeleteTarget(kind='memory_id', id='m_x')
        plan = plan_hard_delete(scope, target)
        assert plan.target == target

    def test_plan_linked_is_empty_in_v1(self, tmp_path: Path) -> None:
        # v1 punts on memory_id ↔ event_id resolution.
        scope = tmp_path / 'scope_p2'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m_y'),
        )
        assert plan.linked == {}

    def test_action_classifications_are_locked(
        self, tmp_path: Path,
    ) -> None:
        scope = tmp_path / 'scope_p3'
        scope.mkdir()
        plan = plan_hard_delete(
            scope, HardDeleteTarget(kind='memory_id', id='m'),
        )
        # Every action must use one of the locked classification
        # constants — drift here breaks downstream apply-phase
        # dispatch.
        valid = {SURFACE_REWRITEABLE, SURFACE_APPEND_ONLY}
        for a in plan.actions:
            assert a.classification in valid, (
                f'unknown classification {a.classification!r} on '
                f'surface {a.surface!r}'
            )
