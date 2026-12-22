"""Phase 3.3c gate §3.1 — replay-parity contract for PlasticityApplication.

This test pins the load-bearing invariant for the Phase 3.3c gate:
**given a known initial weight state and a sequence of
``PlasticityApplication`` records on disk, the audit log must
reconstruct the live weight state exactly**. Phase 5's eventual
event-sourced replay executor depends on it. The manual rollback
script (Phase 3.3c gate §3.2) depends on it. If replay parity is
broken, no audit-based rollback can be trusted.

Locked invariants (one test per row):

  1. **Replay reconstruction.** For a given target, summing
     ``applied_delta`` over all applications on that target equals
     ``live_weight − initial_weight`` (within float tolerance).
     Holds even when the [0.5, 2.0] clamp fires inside
     ``consume_signal``, because ``applied_delta`` is the
     *post-clamp* delta (= ``after_weight − before_weight``).
  2. **Scope + target preservation.** A
     ``PlasticityApplication`` round-trips ``scope``,
     ``target.kind``, ``target.id`` — so a Phase 5 replay tool can
     bucket per-scope and per-target without ambiguity.
  3. **Per-record rollback.** ``before_weight`` and
     ``after_weight`` together let a rollback executor restore the
     exact prior live state for any single application
     (``after_weight − applied_delta == before_weight``).
  4. **Orphan tolerance.** A ``PlasticitySignal`` written to the
     signal log without a backing ``PlasticityApplication`` does
     **not** contribute to replay — it shows up in
     ``find_orphan_signals(signal_log, application_log)``
     instead. The audit log is the single source of truth for
     "what state mutation actually happened."

The goal is *not* full Phase 5 replay machinery — just proof that
the 3.3b primitives are sufficient for the gate §3.2 manual
rollback script.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.coordination.plasticity_application import (
    PlasticityApplicationLog,
    find_orphan_signals,
    replay_applications,
)
from src.coordination.plasticity_signal import (
    PlasticitySignalLog,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
)
from src.coordination.routing_manager import RoutingManager


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _routing_manager():
    """Construct a RoutingManager with no-op feature fns and disk
    persistence disabled so tests own all state."""
    rm = RoutingManager(
        memory_signal_config={},
        pattern_getter_fn=lambda *_a, **_k: [],
        phrases_checker_fn=lambda *_a, **_k: False,
        task_type_keywords_fn=lambda *_a, **_k: [],
        kg_patterns_fn=lambda *_a, **_k: [],
    )
    rm._weights_path = None
    return rm


def _signal(
    *,
    scope: str = 'default',
    source: SignalSource = SignalSource.USER,
    reliability: float = 0.9,
    target_id: str = 'factual',
    polarity: float = 1.0,
):
    return make_signal(
        scope=scope,
        source=source,
        reliability=reliability,
        target=SignalTarget(kind=TargetKind.ROUTE, id=target_id),
        polarity=polarity,
        evidence=['replay_parity_test'],
    )


def _attach(rm, log):
    """Attach the consumer in permissive mode — these tests don't
    care about the strict guard, only the audit-record-first
    ordering inside consume_signal."""
    rm.attach_plasticity_consumer(log, mode='permissive')


# --------------------------------------------------------------------- #
# 1. Replay reconstruction                                              #
# --------------------------------------------------------------------- #

class TestReplayReconstruction:
    """Sum of applied_delta over a target's application history
    equals live - initial. The Phase 5 rebuild story depends on
    this holding under every band, polarity, and scope."""

    def test_replay_applications_reconstructs_final_route_weights(
        self, tmp_path: Path,
    ):
        """Headline invariant. Given a known initial weight and
        N applications on a target, replay reconstructs the live
        weight exactly. Mixed bands (USER_SCOPE + GLOBAL) and
        signed polarity to cover the typical adjustment shape."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)

        target_id = 'factual'
        initial = 1.0
        rm.type_weights[target_id] = initial

        # Mixed reliability bands and polarities, no extreme values
        # so the [0.5, 2.0] clamp does NOT fire — verifies the
        # additive invariant in the unclamped regime first.
        sequence = [
            (SignalSource.USER, 0.7, +1.0),  # user_scope, positive
            (SignalSource.USER, 0.85, +1.0),  # global, positive
            (SignalSource.USER, 0.7, -1.0),  # user_scope, negative
            (SignalSource.EVALUATOR, 0.9, +1.0),  # global, positive
            (SignalSource.USER, 0.6, +1.0),  # user_scope, positive
        ]
        for src, r, polarity in sequence:
            rm.consume_signal(_signal(
                source=src, reliability=r, polarity=polarity,
                target_id=target_id,
            ))
        log.flush()

        # Replay over the on-disk audit log.
        applications = log.read_all()
        assert len(applications) == len(sequence)
        net = replay_applications(applications)
        delta = net[(TargetKind.ROUTE, target_id)]

        # Live state must match initial + replay sum exactly.
        live = rm.type_weights[target_id]
        assert live == pytest.approx(initial + delta, abs=1e-9), (
            f'replay sum {delta:+.6f} from {initial} should reach '
            f'{live}, got {initial + delta}'
        )
        log.close()

    def test_replay_holds_when_clamp_fires(self, tmp_path: Path):
        """The [0.5, 2.0] clamp inside consume_signal can short-
        change a delta. ``applied_delta`` is recorded as the
        *actual* (post-clamp) change, so replay still reconstructs
        live exactly even when one of the steps was clamped.
        """
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)

        target_id = 'factual'
        # Pre-load near the clamp ceiling so the next positive
        # update gets clipped.
        rm.type_weights[target_id] = 1.99
        initial = 1.99

        # USER r=1.0 polarity=+1: raw_delta = 0.025 * 1.0 * 1.0,
        # candidate after = clamp(1.99 + 0.025*0.1, 0.5, 2.0)
        # = clamp(1.9925, ...) = 1.9925. Doesn't actually clip —
        # try a much larger raw_delta by repeated calls.
        # Easier: drive past the ceiling with a sequence.
        for _ in range(20):
            rm.consume_signal(_signal(
                source=SignalSource.USER, reliability=1.0,
                polarity=+1.0, target_id=target_id,
            ))
        log.flush()

        applications = log.read_all()
        net = replay_applications(applications)
        delta = net[(TargetKind.ROUTE, target_id)]
        live = rm.type_weights[target_id]
        # Even with clamping somewhere in the sequence, the
        # invariant holds: live == initial + sum(applied_delta).
        assert live == pytest.approx(initial + delta, abs=1e-9)
        # And live is bounded by the clamp ceiling.
        assert live <= 2.0 + 1e-9
        log.close()


# --------------------------------------------------------------------- #
# 2. Scope + target preservation                                        #
# --------------------------------------------------------------------- #

class TestReplayPreservesScopeAndTarget:
    """A Phase 5 replay tool must be able to bucket applications
    per scope and per (target.kind, target.id) without ambiguity.
    These fields round-trip through the JSONL log."""

    def test_replay_preserves_scope_and_target(self, tmp_path: Path):
        """Run two consume_signal sequences on the same RoutingManager
        but spanning two different target ids. Replay produces a
        dict keyed by (kind, id) with the right sums for each."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)

        rm.type_weights['factual'] = 1.0
        rm.type_weights['temporal'] = 1.0

        # 2 applications for 'factual', 3 for 'temporal' — uneven
        # so a target-key bug can't pass by accident.
        for _ in range(2):
            rm.consume_signal(_signal(
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id='factual',
            ))
        for _ in range(3):
            rm.consume_signal(_signal(
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id='temporal',
            ))
        log.flush()

        applications = log.read_all()
        # Targets preserved on every record.
        target_pairs = {(a.target.kind, a.target.id) for a in applications}
        assert target_pairs == {
            (TargetKind.ROUTE, 'factual'),
            (TargetKind.ROUTE, 'temporal'),
        }
        # Scope preserved on every record (signal.scope == 'default').
        assert {a.scope for a in applications} == {'default'}

        net = replay_applications(applications)
        # Reconstruction holds for each target independently.
        for target_id in ('factual', 'temporal'):
            live = rm.type_weights[target_id]
            delta = net[(TargetKind.ROUTE, target_id)]
            assert live == pytest.approx(1.0 + delta, abs=1e-9), (
                f'{target_id}: live={live} vs '
                f'reconstructed={1.0 + delta}'
            )
        log.close()

    def test_replay_buckets_two_scopes_independently(
        self, tmp_path: Path,
    ):
        """If the same target id ('factual') gets updates under two
        different scopes (default + alice), each scope's
        application log is its own root. Reading one scope's log
        and replaying it must NOT pull in the other scope's
        deltas — that's the namespace boundary every Phase 5
        replay needs.
        """
        # Two scopes get their own per-scope log root.
        log_default = PlasticityApplicationLog(
            tmp_path / 'default' / 'applications', scope='default',
        )
        log_alice = PlasticityApplicationLog(
            tmp_path / 'alice' / 'applications', scope='alice',
        )

        rm_default = _routing_manager()
        rm_alice = _routing_manager()
        _attach(rm_default, log_default)
        _attach(rm_alice, log_alice)

        rm_default.type_weights['factual'] = 1.0
        rm_alice.type_weights['factual'] = 1.0

        for _ in range(4):  # default scope: 4 ups
            rm_default.consume_signal(_signal(
                scope='default',
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id='factual',
            ))
        for _ in range(7):  # alice scope: 7 ups
            rm_alice.consume_signal(_signal(
                scope='alice',
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id='factual',
            ))
        log_default.flush()
        log_alice.flush()

        # Each scope's replay sees ONLY its own applications.
        apps_default = log_default.read_all()
        apps_alice = log_alice.read_all()
        assert len(apps_default) == 4
        assert len(apps_alice) == 7
        assert {a.scope for a in apps_default} == {'default'}
        assert {a.scope for a in apps_alice} == {'alice'}

        # Reconstruction is per-scope.
        d_net = replay_applications(apps_default)
        a_net = replay_applications(apps_alice)
        assert rm_default.type_weights['factual'] == pytest.approx(
            1.0 + d_net[(TargetKind.ROUTE, 'factual')], abs=1e-9,
        )
        assert rm_alice.type_weights['factual'] == pytest.approx(
            1.0 + a_net[(TargetKind.ROUTE, 'factual')], abs=1e-9,
        )
        log_default.close()
        log_alice.close()


# --------------------------------------------------------------------- #
# 3. Per-record rollback                                                #
# --------------------------------------------------------------------- #

class TestRollback:
    """The §3.2 manual rollback script reverses one or more
    applications. The fundamental operation is per-record:
    ``after_weight − applied_delta == before_weight``. If that
    doesn't hold, the rollback script's diff math is wrong from
    step one."""

    def test_rollback_last_application_restores_before_weight(
        self, tmp_path: Path,
    ):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)

        rm.type_weights['factual'] = 1.0
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.9,
            polarity=+1.0, target_id='factual',
        ))
        log.flush()

        app = log.read_all()[-1]
        # Both halves of the rollback math:
        # (a) reversing the per-record delta restores before_weight.
        assert app.after_weight - app.applied_delta == pytest.approx(
            app.before_weight, abs=1e-9,
        )
        # (b) live state matches the application's after_weight
        # (no out-of-band writes in this test).
        assert rm.type_weights['factual'] == pytest.approx(
            app.after_weight, abs=1e-9,
        )
        # (c) "manual rollback" semantics: applying the inverse
        # delta to the live weight returns it to before_weight.
        rolled_back = rm.type_weights['factual'] - app.applied_delta
        assert rolled_back == pytest.approx(
            app.before_weight, abs=1e-9,
        )
        log.close()

    def test_rollback_chain_restores_initial(self, tmp_path: Path):
        """Walking the application list backward, subtracting each
        applied_delta, returns the live weight to the initial
        pre-history value. This is the multi-step shape the
        manual rollback script uses."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log)

        target_id = 'factual'
        initial = 1.0
        rm.type_weights[target_id] = initial
        for r in (0.7, 0.85, 0.9, 0.95):
            rm.consume_signal(_signal(
                source=SignalSource.USER, reliability=r,
                polarity=+1.0, target_id=target_id,
            ))
        log.flush()

        applications = log.read_all()
        # Walk backward, subtracting each applied_delta.
        weight = rm.type_weights[target_id]
        for app in reversed(applications):
            weight -= app.applied_delta
        assert weight == pytest.approx(initial, abs=1e-9)
        log.close()


# --------------------------------------------------------------------- #
# 4. Orphan tolerance                                                   #
# --------------------------------------------------------------------- #

class TestOrphanTolerance:
    """A signal that lacks a backing application is, by definition,
    not applied. Replay must NOT count it. ``find_orphan_signals``
    is the discoverer of these — Phase 3.3b ships orphan
    *detection* (no auto-apply), so the rollback script needs to
    know orphans exist but not erase or fabricate state for them.
    """

    def test_orphan_signal_without_application_does_not_change_replay(
        self, tmp_path: Path,
    ):
        sig_root = tmp_path / 'signals'
        app_root = tmp_path / 'applications'
        sig_log = PlasticitySignalLog(sig_root, scope='default')
        app_log = PlasticityApplicationLog(app_root, scope='default')
        rm = _routing_manager()
        _attach(rm, app_log)

        target_id = 'factual'
        rm.type_weights[target_id] = 1.0

        # Two consumed signals (these end up in BOTH logs).
        consumed_ids = []
        for _ in range(2):
            s = _signal(
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id=target_id,
            )
            sig_log.append(s)
            rm.consume_signal(s)
            consumed_ids.append(s.signal_id)

        # One ORPHAN signal: written to signal_log only, never
        # consumed. This is the "crash between signal append and
        # application append" case from the 3.3 design.
        orphan = _signal(
            source=SignalSource.USER, reliability=0.9,
            polarity=+1.0, target_id=target_id,
        )
        sig_log.append(orphan)

        sig_log.flush()
        app_log.flush()

        applications = app_log.read_all()
        # Replay only sees the two consumed signals.
        assert len(applications) == 2
        assert {a.signal_id for a in applications} == set(consumed_ids)

        # Reconstruction matches the live weight — orphan didn't
        # mutate anything, and replay didn't fabricate a delta for it.
        net = replay_applications(applications)
        live = rm.type_weights[target_id]
        assert live == pytest.approx(
            1.0 + net[(TargetKind.ROUTE, target_id)], abs=1e-9,
        )

        # find_orphan_signals surfaces the orphan but excludes the
        # two consumed.
        orphans = find_orphan_signals(sig_log, app_log)
        assert orphan.signal_id in orphans
        for sid in consumed_ids:
            assert sid not in orphans

        sig_log.close()
        app_log.close()

    def test_orphan_only_log_replays_to_zero(self, tmp_path: Path):
        """A signal log with only orphans (zero applications) must
        replay to an empty mutation set. This pins that an
        application-less audit history cannot accidentally produce
        weight movement during a Phase 5 reconstruction.
        """
        sig_root = tmp_path / 'signals'
        app_root = tmp_path / 'applications'
        sig_log = PlasticitySignalLog(sig_root, scope='default')
        app_log = PlasticityApplicationLog(app_root, scope='default')

        # Three orphans, no consume_signal ever runs.
        for _ in range(3):
            sig_log.append(_signal(
                source=SignalSource.USER, reliability=0.9,
                polarity=+1.0, target_id='factual',
            ))
        sig_log.flush()
        app_log.flush()

        # Application log is empty → replay yields empty dict.
        applications = app_log.read_all()
        assert applications == []
        assert replay_applications(applications) == {}

        # All three signals show up as orphans.
        orphans = find_orphan_signals(sig_log, app_log)
        assert len(orphans) == 3

        sig_log.close()
        app_log.close()
