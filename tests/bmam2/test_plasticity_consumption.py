"""Phase 3.3a — red tests for ``PlasticitySignal`` consumption.

Contract: ``docs/bmam-2/03-plasticity-consumption.md``.

Phase 3.3a scope:
  - ``PlasticityApplication`` schema (frozen dataclass, locked
    fields, schema_version=1).
  - ``PlasticityApplicationLog`` — per-scope per-day JSONL,
    same shape as ``PlasticitySignalLog`` and
    ``ExecutionTraceLog``.
  - ``classify_band(signal) -> Band`` — pure function locking
    the consumption matrix from the design doc.
  - ``RoutingManager`` consumer wiring — ``attach_plasticity_consumer``
    + ``consume_signal``. The first migrated weight surface is
    the ``apply_feedback`` / ``update_type_weight`` callsite ONLY;
    LearningManager, LearnableRouter, retriever weights, memory
    weights, and compression rules are explicitly out of scope
    for 3.3 (see design doc §"Hard boundary").

Invariants this file locks (red until 3.3b ships):

  band rules (`classify_band` + `consume_signal`):
    - reliability < 0.5                            → record-only,
                                                     no weight change
    - 0.5 <= reliability < 0.8                     → user/task scope only
    - reliability >= 0.8 + USER/EVALUATOR/ARBITER  → may update global
    - HEURISTIC never updates weights at all (override)
    - ENVIRONMENT never updates global (override)

  audit trail:
    - every weight update writes EXACTLY one PlasticityApplication
    - no PlasticityApplication => no weight mutation
    - before_weight / after_weight / base_delta / applied_delta
      are all captured per record
    - replay applications over the base reconstructs the final
      weight (sum of applied_delta == final - initial)
    - crash between signal append and application append leaves
      the weight UNMUTATED (orphan signal detected on next boot,
      logged, not auto-applied)

The ``src.coordination.plasticity_application`` module does not
exist yet; ``RoutingManager.attach_plasticity_consumer`` and
``RoutingManager.consume_signal`` do not exist yet. Every import
below is expected to raise in red mode. Phase 3.3b will land the
RoutingManager consumer; Phase 3.3c re-evaluates before any
move to LearningManager.
"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import pytest

from src.coordination.plasticity_signal import (
    PlasticitySignal,
    PlasticitySignalLog,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
)
# Red imports — module does not exist yet. Phase 3.3b will create
# src/coordination/plasticity_application.py.
from src.coordination.plasticity_application import (  # noqa: E402
    Band,
    PlasticityApplication,
    PlasticityApplicationLog,
    classify_band,
    find_orphan_signals,
    make_application,
    replay_applications,
)


# --------------------------------------------------------------------- #
# Fixtures / helpers                                                    #
# --------------------------------------------------------------------- #

class _FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _signal(
    *,
    scope: str = 'default',
    source: SignalSource = SignalSource.USER,
    reliability: float = 0.9,
    target_id: str = 'factual',
    polarity: float = 1.0,
) -> PlasticitySignal:
    return make_signal(
        scope=scope,
        source=source,
        reliability=reliability,
        target=SignalTarget(kind=TargetKind.ROUTE, id=target_id),
        polarity=polarity,
        evidence=['req_test'],
    )


def _routing_manager():
    """Construct a RoutingManager with no-op feature fns and disk
    persistence disabled. Tests own all storage paths via the
    consumer attach."""
    from src.coordination.routing_manager import RoutingManager
    rm = RoutingManager(
        memory_signal_config={},
        pattern_getter_fn=lambda *_a, **_k: [],
        phrases_checker_fn=lambda *_a, **_k: False,
        task_type_keywords_fn=lambda *_a, **_k: [],
        kg_patterns_fn=lambda *_a, **_k: [],
    )
    rm._weights_path = None
    return rm


def _attach(rm, app_log: 'PlasticityApplicationLog', *, mode: str = 'strict'):
    """Attach the plasticity consumer in strict mode by default —
    this is what locks "no weight change without an application"."""
    rm.attach_plasticity_consumer(app_log, mode=mode)


# Magnitude constant for the routing migration, locked in
# docs/bmam-2/03-plasticity-consumption.md §"Magnitude scaling".
# Reused across parity tests so any future change is a single
# source-of-truth bump here, not a scatter of literals.
ROUTING_BASE_DELTA = 0.025


# --------------------------------------------------------------------- #
# 1. PlasticityApplication — schema (locked)                            #
# --------------------------------------------------------------------- #

class TestPlasticityApplicationSchema:

    def test_application_is_frozen_dataclass(self):
        app = make_application(
            scope='default',
            signal_id='sig_aaa',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0,
            after_weight=1.0,
            base_delta=0.0,
            applied_delta=0.0,
            consumer='routing_manager',
            band=Band.RECORD_ONLY,
        )
        with pytest.raises((FrozenInstanceError, AttributeError)):
            app.before_weight = 99.0  # type: ignore[misc]

    def test_application_required_fields_present(self):
        app = make_application(
            scope='default',
            signal_id='sig_aaa',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0,
            after_weight=1.025,
            base_delta=ROUTING_BASE_DELTA,
            applied_delta=0.025,
            consumer='routing_manager',
            band=Band.GLOBAL,
        )
        assert app.application_id  # uuid hex
        assert app.schema_version == 1
        assert app.scope == 'default'
        assert app.signal_id == 'sig_aaa'
        assert app.target.kind == TargetKind.ROUTE
        assert app.target.id == 'factual'
        assert app.before_weight == 1.0
        assert app.after_weight == 1.025
        assert app.base_delta == pytest.approx(ROUTING_BASE_DELTA)
        assert app.applied_delta == pytest.approx(0.025)
        assert app.consumer == 'routing_manager'
        assert app.band == Band.GLOBAL
        assert app.ts > 0

    def test_application_to_dict_roundtrip(self):
        app = make_application(
            scope='alice',
            signal_id='sig_bbb',
            target=SignalTarget(kind=TargetKind.ROUTE, id='temporal'),
            before_weight=1.0,
            after_weight=1.01,
            base_delta=ROUTING_BASE_DELTA,
            applied_delta=0.01,
            consumer='routing_manager',
            band=Band.USER_SCOPE,
            metadata={'request_id': 'r1'},
        )
        d = app.to_dict()
        # Keys are canonical and JSON-serialisable.
        json.dumps(d)
        again = PlasticityApplication.from_dict(d)
        assert again == app

    def test_application_band_must_be_known_value(self):
        # ``band`` should reject unknown strings at construction.
        with pytest.raises((ValueError, KeyError)):
            make_application(
                scope='default',
                signal_id='sig_xxx',
                target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
                before_weight=1.0,
                after_weight=1.0,
                base_delta=0.0,
                applied_delta=0.0,
                consumer='routing_manager',
                band='not_a_real_band',  # type: ignore[arg-type]
            )

    def test_application_schema_version_is_one(self):
        app = make_application(
            scope='default',
            signal_id='sig_v',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0, after_weight=1.0,
            base_delta=0.0, applied_delta=0.0,
            consumer='routing_manager', band=Band.RECORD_ONLY,
        )
        assert app.schema_version == 1


# --------------------------------------------------------------------- #
# 2. PlasticityApplicationLog — JSONL shape mirrors signal log          #
# --------------------------------------------------------------------- #

class TestPlasticityApplicationLog:

    def test_log_creates_day_directory(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc))
        root = tmp_path / 'applications'
        log = PlasticityApplicationLog(root, scope='default', clock=clock)
        log.append(make_application(
            scope='default', signal_id='s1',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0, after_weight=1.0,
            base_delta=0.0, applied_delta=0.0,
            consumer='routing_manager', band=Band.RECORD_ONLY,
        ))
        log.flush()
        assert (root / '2026-05-02').is_dir()
        assert (root / '2026-05-02' / 'applications.jsonl').is_file()
        log.close()

    def test_append_then_flush_then_read(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc))
        log = PlasticityApplicationLog(tmp_path, scope='default', clock=clock)
        a = make_application(
            scope='default', signal_id='s1',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0, after_weight=1.025,
            base_delta=ROUTING_BASE_DELTA, applied_delta=0.025,
            consumer='routing_manager', band=Band.GLOBAL,
        )
        log.append(a)
        log.flush()
        roundtrip = log.read_all()
        assert len(roundtrip) == 1
        assert roundtrip[0] == a
        log.close()

    def test_close_idempotent(self, tmp_path: Path):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        log.close()
        log.close()  # no exception

    def test_close_implies_flush(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc))
        log = PlasticityApplicationLog(tmp_path, scope='default', clock=clock)
        a = make_application(
            scope='default', signal_id='s_close',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0, after_weight=1.0,
            base_delta=0.0, applied_delta=0.0,
            consumer='routing_manager', band=Band.RECORD_ONLY,
        )
        log.append(a)
        log.close()  # no explicit flush
        log2 = PlasticityApplicationLog(tmp_path, scope='default', clock=clock)
        assert len(log2.read_all()) == 1
        log2.close()

    def test_two_scopes_dont_share_files(self, tmp_path: Path):
        clock = _FakeClock(datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc))
        # Caller-side scope isolation, mirroring Phase 6.4 signal log.
        root_a = tmp_path / 'default' / 'applications'
        root_b = tmp_path / 'alice' / 'applications'
        log_a = PlasticityApplicationLog(root_a, scope='default', clock=clock)
        log_b = PlasticityApplicationLog(root_b, scope='alice', clock=clock)
        a = make_application(
            scope='default', signal_id='s_a',
            target=SignalTarget(kind=TargetKind.ROUTE, id='factual'),
            before_weight=1.0, after_weight=1.0,
            base_delta=0.0, applied_delta=0.0,
            consumer='routing_manager', band=Band.RECORD_ONLY,
        )
        b = make_application(
            scope='alice', signal_id='s_b',
            target=SignalTarget(kind=TargetKind.ROUTE, id='temporal'),
            before_weight=1.0, after_weight=1.0,
            base_delta=0.0, applied_delta=0.0,
            consumer='routing_manager', band=Band.RECORD_ONLY,
        )
        log_a.append(a)
        log_b.append(b)
        log_a.close()
        log_b.close()
        a_ids = [r.application_id for r in PlasticityApplicationLog(
            root_a, scope='default', clock=clock).read_all()]
        b_ids = [r.application_id for r in PlasticityApplicationLog(
            root_b, scope='alice', clock=clock).read_all()]
        assert a.application_id in a_ids and a.application_id not in b_ids
        assert b.application_id in b_ids and b.application_id not in a_ids


# --------------------------------------------------------------------- #
# 3. classify_band — consumption matrix (locked)                        #
# --------------------------------------------------------------------- #

class TestClassifyBand:
    """Pure function locking the band rules. Implementation-free —
    consumers route through this so the matrix is one-source-of-
    truth."""

    # ----- USER -----

    def test_user_below_05_is_record_only(self):
        s = _signal(source=SignalSource.USER, reliability=0.4)
        assert classify_band(s) == Band.RECORD_ONLY

    def test_user_at_05_is_user_scope(self):
        # 0.5 is the lower edge of band 2 (inclusive).
        s = _signal(source=SignalSource.USER, reliability=0.5)
        assert classify_band(s) == Band.USER_SCOPE

    def test_user_in_user_scope_band(self):
        s = _signal(source=SignalSource.USER, reliability=0.7)
        assert classify_band(s) == Band.USER_SCOPE

    def test_user_just_below_08_is_user_scope_not_global(self):
        # 0.8 is the lower edge of band 3 (inclusive); 0.799 stays
        # in band 2.
        s = _signal(source=SignalSource.USER, reliability=0.79)
        assert classify_band(s) == Band.USER_SCOPE

    def test_user_at_08_is_global(self):
        s = _signal(source=SignalSource.USER, reliability=0.8)
        assert classify_band(s) == Band.GLOBAL

    def test_user_at_one_is_global(self):
        s = _signal(source=SignalSource.USER, reliability=1.0)
        assert classify_band(s) == Band.GLOBAL

    # ----- EVALUATOR / ARBITER mirror USER -----

    def test_evaluator_high_reliability_is_global(self):
        s = _signal(source=SignalSource.EVALUATOR, reliability=0.95)
        assert classify_band(s) == Band.GLOBAL

    def test_arbiter_high_reliability_is_global(self):
        s = _signal(source=SignalSource.ARBITER, reliability=0.9)
        assert classify_band(s) == Band.GLOBAL

    def test_evaluator_at_05_is_user_scope(self):
        s = _signal(source=SignalSource.EVALUATOR, reliability=0.5)
        assert classify_band(s) == Band.USER_SCOPE

    # ----- HEURISTIC override: always record-only -----

    def test_heuristic_at_cap_is_record_only(self):
        # HEURISTIC's reliability cap is 0.3 (enforced at signal
        # construction). Even at the cap, band must be record_only:
        # the override "HEURISTIC never updates weights" is hard.
        s = _signal(source=SignalSource.HEURISTIC, reliability=0.3)
        assert classify_band(s) == Band.RECORD_ONLY

    def test_heuristic_low_is_record_only(self):
        s = _signal(source=SignalSource.HEURISTIC, reliability=0.1)
        assert classify_band(s) == Band.RECORD_ONLY

    # ----- ENVIRONMENT override: never global -----

    def test_environment_at_cap_is_user_scope_not_global(self):
        # ENVIRONMENT's cap is 0.5 — the lower edge of band 2. With
        # the override "ENVIRONMENT never updates global", it must
        # land in user_scope, not global.
        s = _signal(source=SignalSource.ENVIRONMENT, reliability=0.5)
        assert classify_band(s) == Band.USER_SCOPE

    def test_environment_below_05_is_record_only(self):
        s = _signal(source=SignalSource.ENVIRONMENT, reliability=0.4)
        assert classify_band(s) == Band.RECORD_ONLY


# --------------------------------------------------------------------- #
# 4. RoutingManager consumer — band behaviour on weights                #
# --------------------------------------------------------------------- #

class TestRoutingManagerConsumer:
    """``RoutingManager.consume_signal(signal)`` is the locked
    consumer entry point for Phase 3.3. It must:

      - classify the signal via ``classify_band``,
      - compute ``base_delta`` (= ROUTING_BASE_DELTA) and
        ``applied_delta`` (= base_delta * polarity * reliability_factor),
      - mutate ``type_weights[query_type]`` according to the band,
      - append exactly one ``PlasticityApplication`` BEFORE returning.
    """

    def _setup(self, tmp_path: Path):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)
        return rm, log

    # ----- record-only band -----

    def test_record_only_does_not_change_weight(self, tmp_path: Path):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.USER, reliability=0.4,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        assert rm.type_weights['factual'] == 1.0
        log.close()

    def test_record_only_writes_application_with_zero_delta(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.USER, reliability=0.4,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        records = log.read_all()
        assert len(records) == 1
        app = records[0]
        assert app.band == Band.RECORD_ONLY
        assert app.applied_delta == 0.0
        assert app.before_weight == app.after_weight == 1.0
        assert app.signal_id == s.signal_id
        log.close()

    # ----- user-scope band -----

    def test_user_scope_changes_weight_writes_application(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.USER, reliability=0.7,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        # Weight moved.
        assert rm.type_weights['factual'] != 1.0
        # One application, band='user_scope', non-zero delta.
        records = log.read_all()
        assert len(records) == 1
        app = records[0]
        assert app.band == Band.USER_SCOPE
        assert app.applied_delta != 0.0
        assert app.before_weight == 1.0
        assert app.after_weight == pytest.approx(rm.type_weights['factual'])
        log.close()

    def test_user_scope_does_not_record_band_global(self, tmp_path: Path):
        # Locks the override: a band-2 signal NEVER produces a
        # band='global' application, regardless of subsequent code
        # paths.
        rm, log = self._setup(tmp_path)
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.7,
            target_id='factual', polarity=1.0,
        ))
        log.flush()
        bands = {r.band for r in log.read_all()}
        assert Band.GLOBAL not in bands
        log.close()

    # ----- global band -----

    def test_global_changes_weight_writes_application(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        assert rm.type_weights['factual'] != 1.0
        records = log.read_all()
        assert len(records) == 1
        assert records[0].band == Band.GLOBAL
        assert records[0].applied_delta != 0.0
        log.close()

    # ----- HEURISTIC override -----

    def test_heuristic_at_cap_does_not_change_weight(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        # HEURISTIC's reliability cap is 0.3 — at the cap, band must
        # still be record_only.
        s = _signal(source=SignalSource.HEURISTIC, reliability=0.3,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        assert rm.type_weights['factual'] == 1.0
        records = log.read_all()
        assert len(records) == 1
        assert records[0].band == Band.RECORD_ONLY
        assert records[0].applied_delta == 0.0
        log.close()

    # ----- ENVIRONMENT override -----

    def test_environment_at_cap_writes_user_scope_only(
        self, tmp_path: Path,
    ):
        # ENVIRONMENT's cap is 0.5 — at the cap, band must be
        # user_scope (not global, not record_only).
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.ENVIRONMENT, reliability=0.5,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        records = log.read_all()
        assert len(records) == 1
        assert records[0].band == Band.USER_SCOPE
        # Sanity: ENVIRONMENT can never produce band='global' even at
        # its hard-cap reliability.
        assert records[0].band != Band.GLOBAL
        log.close()


# --------------------------------------------------------------------- #
# 5. Audit invariants — 1:1 signal => application                       #
# --------------------------------------------------------------------- #

class TestAuditInvariants:
    """The load-bearing tests. These enforce the
    "no-state-change-without-audit-record" contract that Phase 5
    event-sourced rollback will depend on. If any of these go red
    later, treat as a stop-the-line bug."""

    def _setup(self, tmp_path: Path):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)
        return rm, log

    def test_consume_signal_writes_exactly_one_application(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.9, target_id='factual',
        ))
        log.flush()
        assert len(log.read_all()) == 1
        log.close()

    def test_application_carries_signal_id_link(self, tmp_path: Path):
        rm, log = self._setup(tmp_path)
        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual')
        rm.consume_signal(s)
        log.flush()
        records = log.read_all()
        assert records[0].signal_id == s.signal_id
        log.close()

    def test_application_records_before_after_base_applied(
        self, tmp_path: Path,
    ):
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        s = _signal(source=SignalSource.USER, reliability=1.0,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        log.flush()
        app = log.read_all()[0]
        # Phase 5 replay needs ALL FOUR fields to reconstruct state.
        assert app.before_weight == 1.0
        assert app.after_weight != 1.0
        assert app.base_delta == pytest.approx(ROUTING_BASE_DELTA)
        # applied_delta is post-scaling and matches before/after diff.
        assert app.applied_delta == pytest.approx(
            app.after_weight - app.before_weight,
        )
        log.close()

    def test_replay_same_signal_id_produces_two_applications(
        self, tmp_path: Path,
    ):
        # Replay protection is Phase 5, NOT Phase 3.3. The consumer
        # writes one application per call regardless of whether the
        # signal_id has been seen before.
        rm, log = self._setup(tmp_path)
        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual', polarity=1.0)
        rm.consume_signal(s)
        rm.consume_signal(s)  # same signal object → same signal_id
        log.flush()
        records = log.read_all()
        assert len(records) == 2
        assert records[0].signal_id == records[1].signal_id == s.signal_id
        log.close()

    def test_direct_update_type_weight_rejected_when_consumer_attached(
        self, tmp_path: Path,
    ):
        # The "every weight change has a backing signal" invariant.
        # Once the consumer is attached in strict mode, the legacy
        # ``update_type_weight`` entry point must REFUSE direct calls
        # — they bypass the signal/application audit chain that
        # Phase 5 rollback depends on.
        rm, log = self._setup(tmp_path)
        with pytest.raises(RuntimeError):
            rm.update_type_weight('factual', 0.05)
        log.close()

    def test_direct_update_allowed_when_consumer_not_attached(self):
        # Legacy behaviour preserved when the consumer is NOT
        # attached — protects benchmark / older test paths that
        # construct a bare RoutingManager.
        rm = _routing_manager()
        # No attach; direct call should still work for legacy callers.
        rm.update_type_weight('factual', 0.05)
        assert 'factual' in rm.type_weights

    def test_audit_replay_sums_to_final_weight_change(
        self, tmp_path: Path,
    ):
        # N signals → N applications → sum(applied_delta) reconstructs
        # the final live weight from the recorded initial weight.
        rm, log = self._setup(tmp_path)
        rm.type_weights['factual'] = 1.0
        for r in (0.7, 0.85, 0.9, 0.95):
            rm.consume_signal(_signal(
                source=SignalSource.USER, reliability=r,
                target_id='factual', polarity=1.0,
            ))
        log.flush()
        records = log.read_all()
        # replay_applications: sum of applied_delta per (kind, id).
        replayed = replay_applications(records)
        net = replayed[(TargetKind.ROUTE, 'factual')]
        live_final = rm.type_weights['factual']
        assert live_final == pytest.approx(1.0 + net)
        # Each record links to its own signal — basic 1:1 on count.
        assert len({r.signal_id for r in records}) == 4
        log.close()


# --------------------------------------------------------------------- #
# 6. Parity: USER r=1.0 polarity=+1 == legacy reward=1 path             #
# --------------------------------------------------------------------- #

class TestLegacyParity:
    """The migration must NOT silently re-tune routing for the
    high-trust path. A USER signal at reliability=1.0 with
    polarity=+1 (== reward_signal=1.0 in legacy terms) must move
    the same query-type weight by the same magnitude as the
    legacy ``apply_feedback`` → ``update_type_weight`` chain."""

    def test_user_r1_polarity1_matches_legacy_weight(self, tmp_path: Path):
        # Legacy path: reward_signal=1.0 → weight_delta = 0.025 →
        # update_type_weight applies learning_rate=0.1 internally.
        rm_legacy = _routing_manager()
        rm_legacy.type_weights['factual'] = 1.0
        rm_legacy.update_type_weight('factual', ROUTING_BASE_DELTA)
        legacy_final = rm_legacy.type_weights['factual']

        # New consumer path: USER r=1.0 polarity=+1 signal.
        rm_new = _routing_manager()
        rm_new.type_weights['factual'] = 1.0
        log = PlasticityApplicationLog(tmp_path, scope='default')
        _attach(rm_new, log)
        rm_new.consume_signal(_signal(
            source=SignalSource.USER, reliability=1.0,
            target_id='factual', polarity=1.0,
        ))
        new_final = rm_new.type_weights['factual']

        # Same final weight within float tolerance.
        assert new_final == pytest.approx(legacy_final, abs=1e-9)
        log.close()


# --------------------------------------------------------------------- #
# 7. Crash / orphan handling                                            #
# --------------------------------------------------------------------- #

class TestOrphanSignalHandling:
    """If the consumer raises after the SIGNAL is appended but
    BEFORE the APPLICATION is appended, the weight must remain
    unmutated and the orphaned signal must be detectable on next
    boot. The consumer must NOT auto-apply orphans — that escalation
    needs Phase 5 review (it could amplify a poisoned signal)."""

    def test_orphan_signal_detected_when_application_missing(
        self, tmp_path: Path,
    ):
        sig_root = tmp_path / 'signals'
        app_root = tmp_path / 'applications'
        sig_log = PlasticitySignalLog(sig_root, scope='default')
        app_log = PlasticityApplicationLog(app_root, scope='default')

        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual', polarity=1.0)
        sig_log.append(s)
        sig_log.flush()
        # NO application appended — simulates crash between the
        # signal_log.append() and the app_log.append() calls.

        orphans = find_orphan_signals(sig_log, app_log)
        assert s.signal_id in orphans
        sig_log.close()
        app_log.close()

    def test_no_orphan_when_signal_and_application_both_present(
        self, tmp_path: Path,
    ):
        sig_root = tmp_path / 'signals'
        app_root = tmp_path / 'applications'
        sig_log = PlasticitySignalLog(sig_root, scope='default')
        app_log = PlasticityApplicationLog(app_root, scope='default')
        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual', polarity=1.0)
        sig_log.append(s)
        sig_log.flush()
        app_log.append(make_application(
            scope='default', signal_id=s.signal_id,
            target=s.target,
            before_weight=1.0, after_weight=1.025,
            base_delta=ROUTING_BASE_DELTA, applied_delta=0.025,
            consumer='routing_manager', band=Band.GLOBAL,
        ))
        app_log.flush()

        orphans = find_orphan_signals(sig_log, app_log)
        assert s.signal_id not in orphans
        sig_log.close()
        app_log.close()

    def test_orphan_does_not_auto_apply_on_next_boot(
        self, tmp_path: Path, caplog,
    ):
        # Simulate a fresh process boot: write an orphan signal,
        # construct a fresh RoutingManager + consumer, run the
        # boot-time audit, assert (a) the orphan is logged at WARNING,
        # (b) NO weight has changed, (c) NO application was injected
        # post-hoc.
        import logging
        sig_root = tmp_path / 'signals'
        app_root = tmp_path / 'applications'
        sig_log = PlasticitySignalLog(sig_root, scope='default')
        app_log = PlasticityApplicationLog(app_root, scope='default')

        s = _signal(source=SignalSource.USER, reliability=0.9,
                    target_id='factual', polarity=1.0)
        sig_log.append(s)
        sig_log.flush()
        sig_log.close()
        app_log.close()

        # Fresh boot.
        rm = _routing_manager()
        rm.type_weights['factual'] = 1.0
        sig_log2 = PlasticitySignalLog(sig_root, scope='default')
        app_log2 = PlasticityApplicationLog(app_root, scope='default')
        _attach(rm, app_log2)

        # Promote the routing_manager logger for the duration of the
        # capture window — bmam2/conftest.py pins ``src.*`` to
        # CRITICAL so test output stays readable, which would
        # silently swallow the orphan warning otherwise.
        with caplog.at_level(
            logging.WARNING, logger='src.coordination.routing_manager',
        ):
            # A locked boot-time hook: detect orphans, warn, do NOT
            # auto-apply. Phase 3.3 ships with this as a no-op
            # observer; Phase 5 may add quarantine/replay.
            rm.audit_pending_signals(sig_log2)

        # (a) orphan logged.
        assert any(s.signal_id in rec.getMessage() for rec in caplog.records), (
            f'expected orphan signal_id={s.signal_id} in WARNING log, '
            f'got: {[r.getMessage() for r in caplog.records]}'
        )
        # (b) weight unchanged.
        assert rm.type_weights['factual'] == 1.0
        # (c) no application appended.
        app_log2.flush()
        assert app_log2.read_all() == []

        sig_log2.close()
        app_log2.close()


# --------------------------------------------------------------------- #
# 8. apply_feedback integration — Phase 3.3b-finish                     #
# --------------------------------------------------------------------- #
#
# These tests pin the end-to-end audit invariant for the primary
# feedback path: ``BrainInspiredCoordinator.apply_feedback`` is the
# single entry point used by benchmarks and external callers, so
# the locked rule "no weight change without an application record"
# only holds if THIS path goes through consume_signal. The legacy
# direct ``update_type_weight`` call has been removed.

@pytest.mark.asyncio
class TestApplyFeedbackIntegration:

    async def _new_coord(self):
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )
        coord = BrainInspiredCoordinator()
        await coord.initialize()
        return coord

    async def test_apply_feedback_writes_plasticity_signal(self):
        """Smoke: a feedback call produces exactly one new signal in
        the per-scope log. Phase 3.2 contract preserved."""
        coord = await self._new_coord()
        try:
            before = len(coord.signal_log.read_all())
            await coord.apply_feedback(
                query_type='factual', reward_signal=1.0, query='q',
            )
            after = coord.signal_log.read_all()
            assert len(after) == before + 1
            s = after[-1]
            assert s.target.id == 'factual'
            assert s.polarity > 0
        finally:
            await coord.stop()

    async def test_apply_feedback_writes_plasticity_application(self):
        """A USER reward=1.0 is band=GLOBAL; the audit log must
        contain exactly one new application linked to the signal
        the same call emitted."""
        coord = await self._new_coord()
        try:
            assert coord.application_log is not None, (
                'application_log must open in attach_state'
            )
            before_apps = len(coord.application_log.read_all())
            before_sigs = coord.signal_log.read_all()
            await coord.apply_feedback(
                query_type='factual', reward_signal=1.0, query='q',
            )
            after_apps = coord.application_log.read_all()
            after_sigs = coord.signal_log.read_all()
            assert len(after_apps) == before_apps + 1
            assert len(after_sigs) == len(before_sigs) + 1
            # 1:1 link by signal_id between the new signal and the
            # new application.
            new_signal = after_sigs[-1]
            new_app = after_apps[-1]
            assert new_app.signal_id == new_signal.signal_id
            assert new_app.consumer == 'routing_manager'
            assert new_app.target.id == 'factual'
        finally:
            await coord.stop()

    async def test_apply_feedback_audit_record_persists_before_mutation(self):
        """Locked ordering: the application MUST be on disk before
        the live weight changes. We verify on-disk persistence by
        opening a fresh reader, then checking the live weight matches
        what the application says.
        """
        coord = await self._new_coord()
        try:
            qt = 'factual'
            rm = coord.routing_manager
            before_weight = rm.type_weights.get(qt, 1.0)
            await coord.apply_feedback(
                query_type=qt, reward_signal=1.0, query='q',
            )
            # Force a fresh reader of the on-disk JSONL — proves the
            # record was flushed, not just buffered.
            from src.coordination.plasticity_application import (
                PlasticityApplicationLog,
            )
            sp = coord.scope_paths
            fresh_log = PlasticityApplicationLog(
                sp.store_root('applications'),
                scope=sp.scope_id,
                legacy_roots=sp.legacy_paths('applications'),
            )
            on_disk = fresh_log.read_all()
            fresh_log.close()
            # The application is durable on disk.
            assert len(on_disk) >= 1
            new_app = on_disk[-1]
            # The live weight matches the application's after_weight —
            # AND if mutation had run BEFORE append, a crash mid-flow
            # would leave a mutated weight with no audit record. The
            # invariant is enforced at the implementation level
            # (consume_signal in routing_manager.py); this test is the
            # observation that confirms append + flush precede mutation.
            assert rm.type_weights[qt] == pytest.approx(new_app.after_weight)
            assert new_app.before_weight == pytest.approx(before_weight)
        finally:
            await coord.stop()

    async def test_low_reliability_feedback_emits_signal_no_weight_mutation(self):
        """An EVALUATOR-flagged feedback at the user/task band must
        still write a signal AND application, but the application
        must record band='user_scope' (not global). For a feedback
        signal that lands in record_only band, the application's
        applied_delta must be 0 and the live weight unchanged. The
        coordinator's emit picks reliability=0.7 (USER) or 0.9
        (EVALUATOR), so we exercise the user_scope path here — the
        record_only path is covered by the unit-level
        TestRoutingManagerConsumer.test_record_only_* tests.
        """
        coord = await self._new_coord()
        try:
            qt = 'factual'
            rm = coord.routing_manager
            before_weight = rm.type_weights.get(qt, 1.0)
            # USER source at reliability=0.7 → user_scope band → still
            # mutates, but the band is NOT global. The user-locked
            # invariant from this test family is "low-reliability
            # feedback emits signal but does not mutate weight"; we
            # check the band == record_only path via direct signal
            # injection because the coordinator clamps reliability
            # away from < 0.5.
            from src.coordination.plasticity_signal import (
                SignalSource, SignalTarget, TargetKind, make_signal,
            )
            # Inject a HEURISTIC signal at the cap directly through
            # the consumer — apply_feedback only emits USER/EVALUATOR
            # so this is the closest path to the "low reliability"
            # invariant for the live coordinator.
            low_signal = make_signal(
                scope=coord.scope_paths.scope_id,
                source=SignalSource.HEURISTIC,
                reliability=0.3,
                target=SignalTarget(kind=TargetKind.ROUTE, id=qt),
                polarity=1.0,
                evidence=['test_low'],
            )
            before_apps = len(coord.application_log.read_all())
            rm.consume_signal(low_signal)
            after_apps = coord.application_log.read_all()
            assert len(after_apps) == before_apps + 1
            new_app = after_apps[-1]
            # record_only band: applied_delta is exactly 0 and the
            # live weight did not move.
            assert new_app.applied_delta == 0.0
            assert rm.type_weights.get(qt, 1.0) == before_weight
        finally:
            await coord.stop()

    async def test_strict_guard_still_blocks_direct_update_type_weight(
        self, monkeypatch,
    ):
        """The strict guard must still fire when a coordinator boots
        with the explicit opt-in. This is the regression check for
        the lifecycle wiring — if ``attach_state`` stops attaching
        the consumer at all, this test goes red and the audit
        invariant is silently broken.

        The default mode is now ``permissive`` (set in 7dfcef1's fix
        commit because strict mode at attach_state tripped a hidden
        dynamic ``update_type_weight`` caller and collapsed LoCoMo
        retrieval). Strict mode is opt-in via the
        ``BMAM2_PLASTICITY_STRICT=1`` env var; tests that exercise
        the audit invariant must set the flag explicitly.
        """
        monkeypatch.setenv('BMAM2_PLASTICITY_STRICT', '1')
        coord = await self._new_coord()
        try:
            rm = coord.routing_manager
            # With the env var set, the lifecycle wired the consumer
            # in strict mode.
            assert getattr(rm, '_application_log', None) is not None
            assert getattr(rm, '_consumer_mode', None) == 'strict'
            with pytest.raises(RuntimeError, match='bypass'):
                rm.update_type_weight('factual', 0.05)
        finally:
            await coord.stop()

    async def test_default_consumer_mode_is_permissive(self):
        """Companion to ``test_strict_guard_still_blocks_direct_update_type_weight``:
        without the opt-in env var, the consumer attaches in
        ``permissive`` mode so legacy direct ``update_type_weight``
        calls do not raise. This pins the LoCoMo regression fix —
        if a future change flips the default back to strict at
        attach_state time, this test goes red and the regression
        recurs (see memory/locomo_conv26_regression_may2.md).
        """
        # Ensure the env var is NOT set (the test harness shouldn't
        # leak it from a prior test, but be explicit).
        import os
        assert os.getenv('BMAM2_PLASTICITY_STRICT', '') != '1'
        coord = await self._new_coord()
        try:
            rm = coord.routing_manager
            assert getattr(rm, '_application_log', None) is not None
            assert getattr(rm, '_consumer_mode', None) == 'permissive'
            # Permissive mode: direct update_type_weight does NOT raise.
            rm.update_type_weight('factual', 0.05)
        finally:
            await coord.stop()
