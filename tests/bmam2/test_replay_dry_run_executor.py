"""Phase 4.2-b — ReplayDryRunExecutor + utility-level tests.

This file ships in two waves:

  - Phase 4.2-b1: pure-utility tests for the filesystem snapshot
    / replay-scope / scope-copy helpers. No coordinator
    instantiated. (Sections: TestSnapshotDirectory,
    TestCompareSnapshots, TestDeriveReplayScopeId,
    TestCopyScopeSubtrees.)
  - Phase 4.2-b2: end-to-end ``ReplayDryRunExecutor`` tests using
    a fake coordinator (most invariants), plus one integration
    smoke against a real lifecycle. (Sections: TestReplayLoadFromDisk
    onward.)

Locked utility contracts (from
``docs/bmam-2/04-replay-dry-run-design.md`` §3):

  - ``snapshot_directory(root)`` returns
    ``{relpath: (size, sha256_hex)}`` over every regular file.
    Returns ``{}`` for missing roots — a missing directory is a
    valid empty-snapshot baseline.
  - ``compare_snapshots(before, after)`` returns
    ``{'added': [...], 'removed': [...], 'modified': [...]}``,
    each list sorted. ``modified`` covers any change in
    ``(size, sha256_hex)`` for a relpath present in both
    snapshots.
  - ``derive_replay_scope_id(request_id)`` returns
    ``_replay_<request_id[:8]>`` and raises ``ValueError`` for
    short / non-string inputs. The result must satisfy
    ``ScopePathResolver`` allowlist.
  - ``copy_scope_subtrees(source_scope_root, dest_scope_root,
    subtrees=('memory','vector','state'))`` copies each named
    subtree from source to dest if present, returns the list of
    subtrees actually copied (skipped subtrees are silently
    omitted), and never overwrites an existing dest subtree
    (raises FileExistsError instead).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Dict, Tuple

import pytest

# Red imports — module does not exist yet.
from src.coordination.replay_executor import (  # noqa: E402
    compare_snapshots,
    copy_scope_subtrees,
    derive_replay_scope_id,
    snapshot_directory,
)
from src.coordination.scope_paths import (
    ScopePathResolver,
    validate_scope_id,
)


# --------------------------------------------------------------------- #
# snapshot_directory                                                    #
# --------------------------------------------------------------------- #

class TestSnapshotDirectory:
    def test_missing_root_returns_empty(self, tmp_path: Path) -> None:
        missing = tmp_path / 'never_created'
        snap = snapshot_directory(missing)
        assert snap == {}

    def test_empty_root_returns_empty(self, tmp_path: Path) -> None:
        empty = tmp_path / 'empty'
        empty.mkdir()
        assert snapshot_directory(empty) == {}

    def test_records_size_and_sha256(self, tmp_path: Path) -> None:
        root = tmp_path / 'scope'
        root.mkdir()
        f = root / 'a.txt'
        payload = b'hello replay'
        f.write_bytes(payload)

        snap = snapshot_directory(root)
        assert set(snap.keys()) == {'a.txt'}
        size, digest = snap['a.txt']
        assert size == len(payload)
        assert digest == hashlib.sha256(payload).hexdigest()

    def test_relpaths_are_posix_style(self, tmp_path: Path) -> None:
        root = tmp_path / 'scope'
        (root / 'memory' / 'inner').mkdir(parents=True)
        (root / 'memory' / 'inner' / 'b.bin').write_bytes(b'\x00\x01\x02')
        snap = snapshot_directory(root)
        # Cross-platform-stable: relpaths use forward slashes so
        # snapshots compare cleanly across OSes.
        assert 'memory/inner/b.bin' in snap

    def test_recursive_capture(self, tmp_path: Path) -> None:
        root = tmp_path / 'scope'
        (root / 'sub1').mkdir(parents=True)
        (root / 'sub2' / 'deeper').mkdir(parents=True)
        (root / 'top.txt').write_bytes(b'top')
        (root / 'sub1' / 'one.txt').write_bytes(b'1')
        (root / 'sub2' / 'deeper' / 'two.bin').write_bytes(b'22')

        snap = snapshot_directory(root)
        assert set(snap.keys()) == {
            'top.txt',
            'sub1/one.txt',
            'sub2/deeper/two.bin',
        }
        assert snap['top.txt'][0] == 3
        assert snap['sub1/one.txt'][0] == 1
        assert snap['sub2/deeper/two.bin'][0] == 2

    def test_skips_directories_only_records_files(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / 'scope'
        (root / 'a' / 'b').mkdir(parents=True)
        # No regular files anywhere — empty snapshot.
        assert snapshot_directory(root) == {}


# --------------------------------------------------------------------- #
# compare_snapshots                                                     #
# --------------------------------------------------------------------- #

class TestCompareSnapshots:
    def _snap(self, *items: Tuple[str, int, str]) -> Dict[str, Tuple[int, str]]:
        return {rel: (size, digest) for rel, size, digest in items}

    def test_identical_snapshots_have_no_changes(self) -> None:
        snap = self._snap(('a', 1, 'aa'), ('b', 2, 'bb'))
        diff = compare_snapshots(snap, snap)
        assert diff == {'added': [], 'removed': [], 'modified': []}

    def test_added_file_appears_in_added(self) -> None:
        before = self._snap(('a', 1, 'aa'))
        after = self._snap(('a', 1, 'aa'), ('b', 2, 'bb'))
        diff = compare_snapshots(before, after)
        assert diff['added'] == ['b']
        assert diff['removed'] == []
        assert diff['modified'] == []

    def test_removed_file_appears_in_removed(self) -> None:
        before = self._snap(('a', 1, 'aa'), ('b', 2, 'bb'))
        after = self._snap(('a', 1, 'aa'))
        diff = compare_snapshots(before, after)
        assert diff['removed'] == ['b']
        assert diff['added'] == []
        assert diff['modified'] == []

    def test_size_change_marks_modified(self) -> None:
        before = self._snap(('a', 1, 'aa'))
        after = self._snap(('a', 2, 'aa'))
        diff = compare_snapshots(before, after)
        assert diff['modified'] == ['a']

    def test_digest_change_marks_modified(self) -> None:
        before = self._snap(('a', 1, 'aa'))
        after = self._snap(('a', 1, 'cc'))
        diff = compare_snapshots(before, after)
        assert diff['modified'] == ['a']

    def test_lists_are_sorted(self) -> None:
        before = self._snap(('z', 1, 'zz'), ('a', 1, 'aa'))
        after = self._snap(('z', 2, 'zz'), ('a', 2, 'aa'),
                           ('m', 1, 'mm'), ('b', 1, 'bb'))
        diff = compare_snapshots(before, after)
        assert diff['added'] == sorted(['m', 'b'])
        assert diff['modified'] == sorted(['z', 'a'])

    def test_combined_added_removed_modified(self) -> None:
        before = self._snap(('keep', 1, 'kk'),
                            ('change', 1, 'c1'),
                            ('drop', 1, 'dd'))
        after = self._snap(('keep', 1, 'kk'),
                           ('change', 1, 'c2'),
                           ('new', 1, 'nn'))
        diff = compare_snapshots(before, after)
        assert diff['added'] == ['new']
        assert diff['removed'] == ['drop']
        assert diff['modified'] == ['change']


# --------------------------------------------------------------------- #
# derive_replay_scope_id                                                #
# --------------------------------------------------------------------- #

class TestDeriveReplayScopeId:
    def test_returns_underscore_replay_prefix_first8(self) -> None:
        rid = 'abcdef0123456789' * 2  # 32 hex chars
        scope = derive_replay_scope_id(rid)
        assert scope == '_replay_abcdef01'

    def test_passes_scope_path_resolver_validation(self) -> None:
        rid = 'abcdef0123456789' * 2
        scope = derive_replay_scope_id(rid)
        # Must not raise.
        validate_scope_id(scope)

    def test_resolver_accepts_replay_scope(self, tmp_path: Path) -> None:
        rid = 'feedfacecafebeef' * 2
        scope = derive_replay_scope_id(rid)
        # Must construct cleanly and produce a disjoint scope_root.
        resolver = ScopePathResolver(root=tmp_path, scope=scope)
        assert resolver.scope_id == scope
        assert resolver.scope_root == tmp_path / scope
        assert not resolver.is_default_scope

    def test_short_request_id_raises(self) -> None:
        with pytest.raises(ValueError):
            derive_replay_scope_id('short')  # < 8 chars

    def test_empty_request_id_raises(self) -> None:
        with pytest.raises(ValueError):
            derive_replay_scope_id('')

    def test_non_string_request_id_raises(self) -> None:
        with pytest.raises((ValueError, TypeError)):
            derive_replay_scope_id(12345)  # type: ignore[arg-type]

    def test_disjoint_from_original_scope(self, tmp_path: Path) -> None:
        rid = 'a1b2c3d4e5f60718' * 2
        original = ScopePathResolver(root=tmp_path, scope='default')
        replay_scope = derive_replay_scope_id(rid)
        replay = ScopePathResolver(root=tmp_path, scope=replay_scope)
        # Byte-disjoint subtrees.
        assert replay.scope_root != original.scope_root
        assert replay.scope_root.name.startswith('_replay_')


# --------------------------------------------------------------------- #
# copy_scope_subtrees                                                   #
# --------------------------------------------------------------------- #

class TestCopyScopeSubtrees:
    def _seed(self, scope_root: Path) -> None:
        scope_root.mkdir(parents=True)
        (scope_root / 'memory').mkdir()
        (scope_root / 'memory' / 'm.bin').write_bytes(b'M')
        (scope_root / 'vector').mkdir()
        (scope_root / 'vector' / 'v.bin').write_bytes(b'V')
        (scope_root / 'state').mkdir()
        (scope_root / 'state' / 's.json').write_text('{}')
        # Subtrees that should NOT be copied by default.
        (scope_root / 'route_plans').mkdir()
        (scope_root / 'route_plans' / 'p.jsonl').write_text('{}\n')

    def test_copies_default_subtrees(self, tmp_path: Path) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        self._seed(src)

        copied = copy_scope_subtrees(src, dst)
        assert sorted(copied) == sorted(['memory', 'vector', 'state'])
        assert (dst / 'memory' / 'm.bin').read_bytes() == b'M'
        assert (dst / 'vector' / 'v.bin').read_bytes() == b'V'
        assert (dst / 'state' / 's.json').read_text() == '{}'

    def test_does_not_copy_unlisted_subtrees(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        self._seed(src)

        copy_scope_subtrees(src, dst)
        # route_plans / traces / signals MUST NOT be copied — replay
        # must build its own per-scope logs from scratch.
        assert not (dst / 'route_plans').exists()

    def test_skips_missing_subtrees_silently(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        src.mkdir()
        # Only 'memory' present.
        (src / 'memory').mkdir()
        (src / 'memory' / 'm.bin').write_bytes(b'M')

        copied = copy_scope_subtrees(src, dst)
        assert copied == ['memory']
        assert (dst / 'memory' / 'm.bin').read_bytes() == b'M'
        assert not (dst / 'vector').exists()
        assert not (dst / 'state').exists()

    def test_custom_subtree_list(self, tmp_path: Path) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        self._seed(src)

        copied = copy_scope_subtrees(
            src, dst, subtrees=('memory',)
        )
        assert copied == ['memory']
        assert (dst / 'memory' / 'm.bin').read_bytes() == b'M'
        assert not (dst / 'vector').exists()
        assert not (dst / 'state').exists()

    def test_does_not_overwrite_existing_dest_subtree(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        self._seed(src)

        # Pre-create a memory subtree under dest.
        (dst / 'memory').mkdir(parents=True)
        (dst / 'memory' / 'preexisting.bin').write_bytes(b'X')

        with pytest.raises(FileExistsError):
            copy_scope_subtrees(src, dst)
        # Pre-existing file is untouched.
        assert (dst / 'memory' / 'preexisting.bin').read_bytes() == b'X'

    def test_copy_does_not_mutate_source(self, tmp_path: Path) -> None:
        src = tmp_path / 'orig'
        dst = tmp_path / 'replay'
        self._seed(src)

        before = snapshot_directory(src)
        copy_scope_subtrees(src, dst)
        after = snapshot_directory(src)
        assert before == after, (
            'copy_scope_subtrees must not mutate source scope'
        )

    def test_missing_source_root_returns_empty_list(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / 'never_created'
        dst = tmp_path / 'replay'
        copied = copy_scope_subtrees(src, dst)
        assert copied == []
        # Dest root is not auto-created when nothing to copy.
        assert not dst.exists()


# ===================================================================== #
# Phase 4.2-b2: ReplayDryRunExecutor                                    #
# ===================================================================== #

import asyncio

from src.coordination.replay_executor import (  # noqa: E402
    ReplayDryRunExecutor,
    ReplayDryRunResult,
)
from src.coordination.replay_diff import ReplayDiff
from src.coordination.execution_trace import (
    ExecutionTrace,
    ExecutionTraceLog,
    TraceStatus,
    make_trace,
)
from src.coordination.route_plan import (
    RoutePlanLog,
    SchedulerPlan,
    make_plan,
)


# --------------------------------------------------------------------- #
# Test helpers — seed plan/trace into a per-scope layout                #
# --------------------------------------------------------------------- #

def _seed_plan_and_trace(
    snapshot_root: Path,
    *,
    scope: str,
    plan_id: str,
    request_id: str,
    query: str = 'pinned query',
    final_answer: str = 'pinned answer',
    confidence: float = 0.7,
    agents_involved=None,
    retrieved_memory_ids=None,
    fallbacks_used=None,
) -> Tuple[SchedulerPlan, ExecutionTrace]:
    """Mirror of the Phase 4.1 + 6.4 layout: plans + traces under
    ``data/<scope>/{route_plans,traces}/<YYYY-MM-DD>/...jsonl``.
    """
    plan_root = snapshot_root / scope / 'route_plans'
    trace_root = snapshot_root / scope / 'traces'
    plan_log = RoutePlanLog(plan_root, scope=scope)
    trace_log = ExecutionTraceLog(trace_root, scope=scope)
    plan = make_plan(
        plan_id=plan_id,
        request_id=request_id,
        scope=scope,
        started_at=1.0,
        ended_at=2.0,
    )
    trace = make_trace(
        request_id=request_id,
        scope=scope,
        query=query,
        started_at=1.0,
        ended_at=2.0,
        status=TraceStatus.SUCCESS,
        agents_involved=list(agents_involved or ['hippocampus', 'temporal_lobe']),
        retrieved_memory_ids=list(retrieved_memory_ids or []),
        strategies_used=[],
        fallbacks_used=list(fallbacks_used or []),
        errors=[],
        final_answer=final_answer,
        confidence=confidence,
    )
    plan_log.append(plan)
    plan_log.flush()
    plan_log.close()
    trace_log.append(trace)
    trace_log.flush()
    trace_log.close()
    return plan, trace


def _seed_readonly_subtrees(snapshot_root: Path, scope: str) -> None:
    """Seed memory/vector/state subtrees under the original scope so
    the executor's copy step has something to do."""
    base = snapshot_root / scope
    (base / 'memory').mkdir(parents=True, exist_ok=True)
    (base / 'memory' / 'm.bin').write_bytes(b'memory-payload')
    (base / 'vector').mkdir(parents=True, exist_ok=True)
    (base / 'vector' / 'v.bin').write_bytes(b'vector-payload')
    (base / 'state').mkdir(parents=True, exist_ok=True)
    (base / 'state' / 's.json').write_text('{"weight": 1.0}')


# --------------------------------------------------------------------- #
# FakeRoutingManager / FakeCoordinator                                  #
# --------------------------------------------------------------------- #

class FakeRoutingManager:
    """Bare-bones stub for the executor's _weights_path suppression
    test. The real RoutingManager has many more attributes; the
    executor only touches ``_weights_path``."""

    def __init__(self, weights_path: Optional[Path] = None) -> None:
        self._weights_path: Optional[Path] = weights_path


class FakeCoordinator:
    """Minimal coordinator fake.

    Drives:
      - ``attach_state(scope)`` records the scope; opens a
        plan_log + trace_log under that scope so the executor can
        read replay-side records back.
      - ``process_user_input(query)`` writes one plan + one trace
        into the attached scope. Optional flags simulate replay
        failure modes for the test matrix.
      - ``stop()`` closes the open logs.

    Attributes touched by the executor:
      - ``routing_manager`` (optional). If set, the executor will
        flip ``_weights_path = None`` to suppress global writes.
    """

    def __init__(
        self,
        snapshot_root: Path,
        *,
        replay_request_id: str = 'rep_req_001',
        replay_plan_id: str = 'rep_plan_001',
        replay_status: TraceStatus = TraceStatus.SUCCESS,
        replay_agents=None,
        replay_final_answer: str = 'pinned answer',
        replay_confidence: float = 0.7,
        mutate_original_scope: Optional[str] = None,
        raise_on_input: bool = False,
        routing_manager: Optional[FakeRoutingManager] = None,
    ) -> None:
        self._snapshot_root = Path(snapshot_root)
        self._replay_rid = replay_request_id
        self._replay_pid = replay_plan_id
        self._replay_status = replay_status
        self._replay_agents = list(replay_agents or ['hippocampus', 'temporal_lobe'])
        self._replay_final = replay_final_answer
        self._replay_conf = replay_confidence
        self._mutate_original = mutate_original_scope
        self._raise_on_input = raise_on_input
        self.routing_manager = routing_manager
        # Recorded calls — asserted on by tests.
        self.attached_scope: Optional[str] = None
        self.processed_queries: List[str] = []
        self.stop_count: int = 0

    async def attach_state(self, scope: str) -> None:
        self.attached_scope = scope

    async def process_user_input(self, query: str):
        self.processed_queries.append(query)
        if self._raise_on_input:
            raise RuntimeError('fake-coord deliberate failure')
        if self._mutate_original is not None:
            tampered = (
                self._snapshot_root
                / self._mutate_original
                / 'memory'
                / 'tampered.bin'
            )
            tampered.parent.mkdir(parents=True, exist_ok=True)
            tampered.write_bytes(b'TAMPER')
        # Emit one plan + one trace into the attached replay scope.
        assert self.attached_scope is not None
        _seed_plan_and_trace(
            self._snapshot_root,
            scope=self.attached_scope,
            plan_id=self._replay_pid,
            request_id=self._replay_rid,
            query=query,
            final_answer=self._replay_final,
            confidence=self._replay_conf,
            agents_involved=self._replay_agents,
        )
        return None

    async def stop(self) -> None:
        self.stop_count += 1


# --------------------------------------------------------------------- #
# Common fixture: snapshot_root with one seeded original plan/trace     #
# --------------------------------------------------------------------- #

_ORIGINAL_SCOPE = 'default'
_ORIGINAL_RID = 'origrid01beefcafefeed00000000000000000000'  # ≥ 8 chars
_ORIGINAL_PID = 'origpid001'


@pytest.fixture
def seeded_snapshot(tmp_path: Path):
    """Produces a snapshot_root pre-populated with:
      - an original plan + trace under ``default``
      - read-only memory/vector/state subtrees under ``default``
    """
    root = tmp_path / 'data'
    root.mkdir()
    plan, trace = _seed_plan_and_trace(
        root,
        scope=_ORIGINAL_SCOPE,
        plan_id=_ORIGINAL_PID,
        request_id=_ORIGINAL_RID,
        query='what did we agree on?',
    )
    _seed_readonly_subtrees(root, _ORIGINAL_SCOPE)
    return {
        'root': root,
        'scope': _ORIGINAL_SCOPE,
        'plan': plan,
        'trace': trace,
    }


def _run(coro):
    # A fresh loop per call: the bmam2 conftest provides a per-test
    # event loop fixture, but these synchronous tests don't take
    # that fixture. ``asyncio.get_event_loop()`` would return the
    # previous test's closed loop in the full suite, so we always
    # open a clean one and tear it down on exit.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# --------------------------------------------------------------------- #
# Load from disk                                                        #
# --------------------------------------------------------------------- #

class TestReplayLoadFromDisk:
    def test_loads_original_plan_and_trace_by_plan_id(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        assert isinstance(result, ReplayDryRunResult)
        assert result.original_scope == _ORIGINAL_SCOPE
        assert result.original_plan.plan_id == _ORIGINAL_PID
        assert result.original_trace.request_id == _ORIGINAL_RID
        assert result.original_trace.query == 'what did we agree on?'

    def test_unknown_plan_id_raises(self, seeded_snapshot) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        with pytest.raises(LookupError):
            _run(executor.replay('plan_does_not_exist'))


# --------------------------------------------------------------------- #
# Replay scope lifecycle                                                #
# --------------------------------------------------------------------- #

class TestAsyncCoordinatorFactory:
    def test_async_factory_returning_coroutine_is_awaited(
        self, seeded_snapshot
    ) -> None:
        """The real ``BrainInspiredCoordinator`` requires ``await
        initialize()`` before ``attach_state``. On Python 3.13,
        a sync factory that wraps that with
        ``new_event_loop().run_until_complete`` raises
        ``RuntimeError: Cannot run the event loop while another
        loop is running``. The executor must accept async
        factories so the real-coordinator CLI path works.
        """
        async def async_factory():
            return FakeCoordinator(seeded_snapshot['root'])

        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=async_factory,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        # The async factory was awaited (otherwise no replay
        # plan/trace would have been produced).
        assert result.replay_plan is not None
        assert result.replay_trace is not None


class TestReplayScopeLifecycle:
    def test_creates_derived_replay_scope(self, seeded_snapshot) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        assert result.replay_scope.startswith('_replay_')
        assert result.replay_scope == f'_replay_{_ORIGINAL_RID[:8]}'
        # The fake's attach_state recorded the scope.
        assert coord.attached_scope == result.replay_scope

    def test_copies_default_subtrees_into_replay_scope_pre_attach(
        self, seeded_snapshot
    ) -> None:
        # Capture the snapshot root content immediately before
        # process_user_input fires. We do it by intercepting via a
        # custom fake whose attach_state asserts the subtrees exist.
        captured: Dict[str, Any] = {}

        class _CapturingCoord(FakeCoordinator):
            async def attach_state(self, scope: str) -> None:
                await super().attach_state(scope)
                base = self._snapshot_root / scope
                captured['memory_exists'] = (base / 'memory' / 'm.bin').is_file()
                captured['vector_exists'] = (base / 'vector' / 'v.bin').is_file()
                captured['state_exists'] = (base / 'state' / 's.json').is_file()

        coord = _CapturingCoord(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        _run(executor.replay(_ORIGINAL_PID))
        assert captured == {
            'memory_exists': True,
            'vector_exists': True,
            'state_exists': True,
        }

    def test_factory_called_once_and_stop_called(
        self, seeded_snapshot
    ) -> None:
        coords: List[FakeCoordinator] = []

        def factory() -> FakeCoordinator:
            c = FakeCoordinator(seeded_snapshot['root'])
            coords.append(c)
            return c

        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=factory,
        )
        _run(executor.replay(_ORIGINAL_PID))
        assert len(coords) == 1
        assert coords[0].stop_count == 1

    def test_process_user_input_called_with_original_query(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        _run(executor.replay(_ORIGINAL_PID))
        assert coord.processed_queries == ['what did we agree on?']


# --------------------------------------------------------------------- #
# routing_manager._weights_path suppression                             #
# --------------------------------------------------------------------- #

class TestWeightsPathSuppression:
    def test_sets_weights_path_to_none_before_replay(
        self, seeded_snapshot, tmp_path: Path
    ) -> None:
        rm = FakeRoutingManager(weights_path=tmp_path / 'weights.json')
        coord = FakeCoordinator(
            seeded_snapshot['root'],
            routing_manager=rm,
        )
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        _run(executor.replay(_ORIGINAL_PID))
        # Suppression was applied — fake never wrote to weights.json
        # because the executor flipped the path to None.
        assert rm._weights_path is None

    def test_no_routing_manager_attribute_is_safe(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(
            seeded_snapshot['root'],
            routing_manager=None,
        )
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        # Must not raise even though routing_manager is None.
        _run(executor.replay(_ORIGINAL_PID))


# --------------------------------------------------------------------- #
# Diff computation                                                      #
# --------------------------------------------------------------------- #

class TestDiffComputation:
    def test_returns_replay_diff_with_skipped_for_empty_optional_fields(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        diff = result.diff
        assert isinstance(diff, ReplayDiff)
        # Optional plan structures default to {}/[] in 4.1, so the
        # comparator must record them as skipped, NOT mismatched.
        skipped_fields = {e.field for e in diff.skipped}
        assert 'route_decision.recommended_strategy' in skipped_fields
        assert 'learnable_route.selected_agents' in skipped_fields
        assert 'agent_dispatch' in skipped_fields
        assert 'llm_call_summary' in skipped_fields

    def test_no_exact_mismatches_caused_by_empty_plan_fields(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        # The empty optionals must skip, NOT fail. The only fields
        # we expect to differ are request_id (fresh each run) and
        # plan_id (fresh each run); both are recorded as exact_mismatch
        # — that's the executor's signal that replay produced a new
        # request_id, not a bug. Tests assert the structure, not pass.
        empty_optional_fields = {
            'route_decision.recommended_strategy',
            'learnable_route.selected_agents',
            'agent_dispatch',
            'llm_call_summary',
        }
        for entry in result.diff.exact_mismatches:
            assert entry.field not in empty_optional_fields, (
                f'empty plan field {entry.field} must skip, not mismatch'
            )


# --------------------------------------------------------------------- #
# Mutation guard                                                        #
# --------------------------------------------------------------------- #

class TestMutationGuard:
    def test_original_scope_byte_identical_after_replay(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        before = snapshot_directory(
            seeded_snapshot['root'] / _ORIGINAL_SCOPE
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        after = snapshot_directory(
            seeded_snapshot['root'] / _ORIGINAL_SCOPE
        )
        assert before == after
        assert result.original_unchanged is True
        assert result.snapshot_changes == {
            'added': [], 'removed': [], 'modified': []
        }

    def test_detects_mutation_when_replay_writes_to_original(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(
            seeded_snapshot['root'],
            mutate_original_scope=_ORIGINAL_SCOPE,
        )
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        assert result.original_unchanged is False
        assert 'memory/tampered.bin' in result.snapshot_changes['added']


# --------------------------------------------------------------------- #
# Cleanup                                                               #
# --------------------------------------------------------------------- #

class TestCleanup:
    def test_successful_replay_deletes_replay_scope_by_default(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        replay_dir = seeded_snapshot['root'] / result.replay_scope
        assert result.cleanup_performed is True
        assert not replay_dir.exists()

    def test_keep_replay_data_true_keeps_scope_on_success(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(
            _ORIGINAL_PID, keep_replay_data=True
        ))
        replay_dir = seeded_snapshot['root'] / result.replay_scope
        assert result.cleanup_performed is False
        assert replay_dir.exists()

    def test_failure_keeps_replay_scope(self, seeded_snapshot) -> None:
        # Mutation guard tripping is one form of "failure". The
        # replay scope must survive for inspection.
        coord = FakeCoordinator(
            seeded_snapshot['root'],
            mutate_original_scope=_ORIGINAL_SCOPE,
        )
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        replay_dir = seeded_snapshot['root'] / result.replay_scope
        assert result.cleanup_performed is False
        assert replay_dir.exists()

    def test_exception_during_replay_keeps_replay_scope(
        self, seeded_snapshot
    ) -> None:
        coord = FakeCoordinator(
            seeded_snapshot['root'],
            raise_on_input=True,
        )
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        replay_dir = seeded_snapshot['root'] / result.replay_scope
        assert result.error is not None
        assert 'fake-coord deliberate failure' in result.error
        assert result.cleanup_performed is False
        assert replay_dir.exists()
        # stop() must still have been called for resource cleanup.
        assert coord.stop_count == 1


# --------------------------------------------------------------------- #
# Result shape                                                          #
# --------------------------------------------------------------------- #

class TestResultShape:
    def test_result_carries_required_fields(self, seeded_snapshot) -> None:
        coord = FakeCoordinator(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))
        # Per design refresh §"Acceptance" point 4 + b2 spec:
        # the returned dataclass must surface scope, diff,
        # mutation-guard verdict, and cleanup verdict.
        assert isinstance(result, ReplayDryRunResult)
        assert isinstance(result.replay_scope, str)
        assert isinstance(result.diff, ReplayDiff)
        assert isinstance(result.original_unchanged, bool)
        assert isinstance(result.cleanup_performed, bool)
        assert isinstance(result.snapshot_changes, dict)
        assert set(result.snapshot_changes.keys()) == {
            'added', 'removed', 'modified'
        }


# --------------------------------------------------------------------- #
# Integration smoke — minimal real-coord lifecycle                      #
# --------------------------------------------------------------------- #
#
# Per b2 spec: one smoke that proves the executor's lifecycle hooks
# fit a coordinator that follows the BMAM-2 contract (attach_state /
# process_user_input / stop). We use a coordinator stand-in that
# mirrors the real protocol shape but does no heavy I/O — running
# the actual BrainInspiredCoordinator here would push the suite
# over a minute. The b2 spec explicitly says "lightweight
# coordinator" is acceptable for this smoke.
# --------------------------------------------------------------------- #

class TestRealLifecycleSmoke:
    def test_lightweight_coordinator_smoke(
        self, seeded_snapshot
    ) -> None:
        # Minimal coordinator that walks the same lifecycle calls
        # the executor relies on, with a routing_manager attribute
        # like the real one. No fake-helper subclass — this is the
        # contract the executor commits to.
        class _MinimalCoord:
            def __init__(self, snapshot_root: Path) -> None:
                self._snapshot_root = snapshot_root
                self.routing_manager = FakeRoutingManager(
                    weights_path=Path('/never/written/weights.json')
                )
                self._scope: Optional[str] = None
                self.stopped = False

            async def attach_state(self, scope: str) -> None:
                self._scope = scope

            async def process_user_input(self, query: str):
                assert self._scope is not None
                _seed_plan_and_trace(
                    self._snapshot_root,
                    scope=self._scope,
                    plan_id='replay_smoke_plan',
                    request_id='replay_smoke_rid_' + 'x' * 16,
                    query=query,
                )

            async def stop(self) -> None:
                self.stopped = True

        coord = _MinimalCoord(seeded_snapshot['root'])
        executor = ReplayDryRunExecutor(
            snapshot_root=seeded_snapshot['root'],
            coordinator_factory=lambda: coord,
        )
        result = _run(executor.replay(_ORIGINAL_PID))

        assert coord.stopped is True
        assert coord.routing_manager._weights_path is None
        assert result.original_unchanged is True
        # Empty plan optionals → skipped, not mismatched.
        skipped_fields = {e.field for e in result.diff.skipped}
        assert {
            'route_decision.recommended_strategy',
            'learnable_route.selected_agents',
            'agent_dispatch',
            'llm_call_summary',
        }.issubset(skipped_fields)
        empty_optional_fields = {
            'route_decision.recommended_strategy',
            'learnable_route.selected_agents',
            'agent_dispatch',
            'llm_call_summary',
        }
        for entry in result.diff.exact_mismatches:
            assert entry.field not in empty_optional_fields
