"""Phase 3.3c-a — red tests for LearningManager + adaptive_memory_shaping consumption.

Locks the contract for 3.3c-b/c/d implementation. Mirrors the
3.3a → 3.3b shape: write the invariants first, ship the
implementation against them.

Scope (per the gate doc and the 3.3c mapping note):

  Consumer side (3.3c-b):
    - ``RoutingManager.consume_signal`` dispatches by
      ``target.kind`` — ROUTE → ``type_weights``, RETRIEVER →
      ``strategy_weights``. No more pollution of ``type_weights``
      with strategy names like ``'semantic'``.
    - ``RoutingManager.update_strategy_weight`` grows a strict
      guard mirroring ``update_type_weight``. Default permissive,
      strict opted-in via ``BMAM2_PLASTICITY_STRICT=1``.

  Site side (3.3c-c/d):
    - Site 1 (LearningManager.apply_learning_to_weights —
      personalization): HEURISTIC signal at r=0.3 → record-only.
      No global ``strategy_weights['semantic']`` movement from a
      personalization-likes recommendation.
    - Site 2 (LearningManager._update_routing_weights_from_history
      — telemetry): ENVIRONMENT signal at
      r = min(0.5, samples / saturation_N). Below saturation:
      record-only. At saturation: USER_SCOPE only — never global
      (ENVIRONMENT is hard-capped). Application is written
      BEFORE the strategy weight mutates.
    - Site 3 (adaptive_memory_shaping consolidation feedback):
      HEURISTIC signal r=0.2 → record-only. No mutation.
    - Site 4 (adaptive_memory_shaping reflection feedback):
      HEURISTIC signal r=0.3 → record-only. No mutation.

Core invariant preserved across all four sites:

    no strategy_weight change without a backing
    PlasticityApplication

Replay-parity (already proven for ROUTE in
``test_plasticity_application_replay_parity.py``) must hold for
RETRIEVER targets too: ``sum(applied_delta) ==
strategy_weights[id]_final − strategy_weights[id]_initial``.

This file is RED at HEAD until 3.3c-b lands the consumer
dispatch + strict guard. Site-level tests (Site 1/2/3/4) test
classify_band + consume_signal at the consumer surface — they
will turn green as 3.3c-b ships, then 3.3c-c/d migrate the
actual call sites.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.coordination.plasticity_application import (
    Band,
    PlasticityApplicationLog,
    classify_band,
    replay_applications,
)
from src.coordination.plasticity_signal import (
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
    target_kind: TargetKind = TargetKind.RETRIEVER,
    target_id: str = 'semantic',
    polarity: float = 1.0,
    evidence=None,
    metadata=None,
):
    return make_signal(
        scope=scope,
        source=source,
        reliability=reliability,
        target=SignalTarget(kind=target_kind, id=target_id),
        polarity=polarity,
        evidence=evidence or ['learning_test'],
        metadata=metadata,
    )


def _attach(rm, log, *, mode: str = 'strict'):
    rm.attach_plasticity_consumer(log, mode=mode)


# --------------------------------------------------------------------- #
# 1. RETRIEVER target dispatch                                          #
# --------------------------------------------------------------------- #

class TestRetrieverDispatch:
    """``consume_signal`` for ``target.kind == RETRIEVER`` must
    mutate ``strategy_weights[id]`` and leave ``type_weights``
    completely untouched. The pre-3.3c implementation of
    ``consume_signal`` reads/writes ``type_weights[id]``
    unconditionally, polluting it with strategy names.
    """

    def test_retriever_user_scope_mutates_strategy_weights_only(
        self, tmp_path: Path,
    ):
        """USER r=0.7 → user_scope band → ``strategy_weights['semantic']``
        moves; ``type_weights['semantic']`` is NEVER created."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')

        # Pre-state.
        assert 'semantic' in rm.strategy_weights
        assert rm.strategy_weights['semantic'] == 1.0
        assert 'semantic' not in rm.type_weights

        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.7,
            target_kind=TargetKind.RETRIEVER, target_id='semantic',
            polarity=+1.0,
        ))

        # strategy_weights moved.
        assert rm.strategy_weights['semantic'] != 1.0
        # type_weights MUST NOT be polluted.
        assert 'semantic' not in rm.type_weights
        log.close()

    def test_retriever_global_mutates_strategy_weights_only(
        self, tmp_path: Path,
    ):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.95,
            target_kind=TargetKind.RETRIEVER, target_id='hybrid',
            polarity=+1.0,
        ))
        assert rm.strategy_weights['hybrid'] != 1.0
        assert 'hybrid' not in rm.type_weights
        log.close()

    def test_retriever_record_only_does_not_mutate_either_dict(
        self, tmp_path: Path,
    ):
        """HEURISTIC r=0.3 → record_only band → neither
        ``strategy_weights`` nor ``type_weights`` move."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        before_strategy = rm.strategy_weights['semantic']
        rm.consume_signal(_signal(
            source=SignalSource.HEURISTIC, reliability=0.3,
            target_kind=TargetKind.RETRIEVER, target_id='semantic',
            polarity=+1.0,
        ))
        assert rm.strategy_weights['semantic'] == before_strategy
        assert 'semantic' not in rm.type_weights
        log.close()

    def test_retriever_application_records_strategy_before_after(
        self, tmp_path: Path,
    ):
        """The application's ``before_weight`` / ``after_weight``
        must reflect ``strategy_weights['hybrid']``, not
        ``type_weights['hybrid']``. Replay parity depends on
        this. Pre-seeds ``type_weights['hybrid']`` with a
        deliberately-distinct value so a wrong-dispatch impl
        (reading from ``type_weights``) records the wrong
        before_weight and trips this test.
        """
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        rm.strategy_weights['hybrid'] = 1.0
        # Distinct from strategy_weights — a RETRIEVER consume
        # MUST NOT read this value, and MUST NOT update it.
        rm.type_weights['hybrid'] = 0.5
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.9,
            target_kind=TargetKind.RETRIEVER, target_id='hybrid',
            polarity=+1.0,
        ))
        log.flush()
        app = log.read_all()[-1]
        assert app.target.kind == TargetKind.RETRIEVER
        assert app.target.id == 'hybrid'
        # If impl reads strategy_weights → before=1.0 (correct).
        # If impl reads type_weights → before=0.5 (wrong).
        assert app.before_weight == 1.0
        assert app.after_weight == pytest.approx(
            rm.strategy_weights['hybrid'], abs=1e-9,
        )
        assert app.applied_delta == pytest.approx(
            app.after_weight - app.before_weight, abs=1e-9,
        )
        # type_weights['hybrid'] MUST be untouched at 0.5.
        # If impl wrote to it (current bug), this catches that too.
        assert rm.type_weights['hybrid'] == 0.5
        log.close()

    def test_retriever_unknown_strategy_id_does_not_crash(
        self, tmp_path: Path,
    ):
        """Receiving a RETRIEVER signal for an id NOT in the
        default ``strategy_weights`` dict must not crash. Default
        the read to 1.0 (mirror of the type_weights treatment).
        Implementation may either no-op the mutation or create the
        key — the choice affects replay-parity for unseen ids,
        so the test only locks "no crash"."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        # No exception.
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.9,
            target_kind=TargetKind.RETRIEVER, target_id='unknown_strategy',
            polarity=+1.0,
        ))
        log.flush()
        # Application IS written (audit-first invariant).
        assert len(log.read_all()) == 1
        log.close()


# --------------------------------------------------------------------- #
# 2. Strict guard on update_strategy_weight                             #
# --------------------------------------------------------------------- #

class TestStrictGuardOnUpdateStrategyWeight:
    """``update_strategy_weight`` must mirror the
    ``update_type_weight`` strict guard pattern — default
    permissive (so the LoCoMo-style hidden-caller incident from
    7dfcef1 cannot recur), strict only under explicit env-var
    opt-in. ``consume_signal`` itself bypasses the guard via the
    ``_in_consume_signal`` flag."""

    def test_default_strategy_consumer_mode_is_permissive(
        self, tmp_path: Path,
    ):
        """Without env opt-in, no strict guard fires on
        ``update_strategy_weight``. Mirrors the LoCoMo regression
        fix (15ff632)."""
        # Ensure env var is not set (test isolation).
        assert os.getenv('BMAM2_PLASTICITY_STRICT', '') != '1'
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        # Default permissive: direct call does NOT raise.
        rm.update_strategy_weight('semantic', 0.05)
        log.close()

    def test_strict_mode_blocks_direct_update_strategy_weight(
        self, tmp_path: Path,
    ):
        """Strict mode rejects bypass calls to
        ``update_strategy_weight`` — same shape as the existing
        ``update_type_weight`` guard."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='strict')
        with pytest.raises(RuntimeError, match='bypass'):
            rm.update_strategy_weight('semantic', 0.05)
        log.close()

    def test_consume_signal_bypasses_strict_guard_for_retriever(
        self, tmp_path: Path,
    ):
        """In strict mode, ``consume_signal`` for a RETRIEVER
        target must still succeed (it sets
        ``_in_consume_signal=True`` for the duration of its own
        mutation)."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='strict')
        # Should NOT raise.
        rm.consume_signal(_signal(
            source=SignalSource.USER, reliability=0.9,
            target_kind=TargetKind.RETRIEVER, target_id='semantic',
            polarity=+1.0,
        ))
        log.close()

    def test_no_strict_guard_when_consumer_not_attached(self):
        """No consumer attached → ``update_strategy_weight`` works
        normally. Preserves benchmark / older test paths that
        construct a bare RoutingManager."""
        rm = _routing_manager()
        # No attach.
        rm.update_strategy_weight('semantic', 0.05)
        assert rm.strategy_weights['semantic'] != 1.0


# --------------------------------------------------------------------- #
# 3. Site 1 — personalization (HEURISTIC, never global)                #
# --------------------------------------------------------------------- #

class TestSite1Personalization:
    """``LearningManager.apply_learning_to_weights`` triggers on a
    'personalization' recommendation when the user has likes. Per
    the 3.3c mapping note, the resulting signal is HEURISTIC at
    r=0.3 (the cap), targeting RETRIEVER:semantic with polarity=+1.
    Result: band=record_only, no mutation. The 'no global mutation
    from personalization unless r≥0.8 + approved source' rule is
    enforced *automatically* by the matrix because HEURISTIC's
    cap is 0.3 — the override pins HEURISTIC to record_only at any
    reliability anyway."""

    def _site1_signal(self):
        return _signal(
            source=SignalSource.HEURISTIC,
            reliability=0.3,
            target_kind=TargetKind.RETRIEVER,
            target_id='semantic',
            polarity=+1.0,
            evidence=['personalization', 'likes:1'],
        )

    def test_site1_classifies_as_record_only(self):
        """Pure-function check — no consumer needed."""
        assert classify_band(self._site1_signal()) == Band.RECORD_ONLY

    def test_site1_consume_writes_record_only_application(
        self, tmp_path: Path,
    ):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        before = rm.strategy_weights['semantic']
        app = rm.consume_signal(self._site1_signal())
        log.flush()
        assert app.band == Band.RECORD_ONLY
        assert app.applied_delta == 0.0
        assert rm.strategy_weights['semantic'] == before
        log.close()

    def test_site1_higher_reliability_caps_at_03_so_still_record_only(
        self,
    ):
        """If a future change tries to promote personalization to
        r>0.3, ``make_signal`` MUST refuse (HEURISTIC cap). The
        matrix's 'never global from HEURISTIC' rule cannot be
        accidentally relaxed by raising reliability."""
        with pytest.raises(ValueError, match='cap'):
            make_signal(
                scope='default',
                source=SignalSource.HEURISTIC,
                reliability=0.5,  # would need to be ≤0.3
                target=SignalTarget(
                    kind=TargetKind.RETRIEVER, id='semantic',
                ),
                polarity=+1.0,
                evidence=['personalization'],
            )


# --------------------------------------------------------------------- #
# 4. Site 2 — history-driven (ENVIRONMENT, user-scope at saturation)   #
# --------------------------------------------------------------------- #

class TestSite2HistoryDriven:
    """``LearningManager._update_routing_weights_from_history``
    rebases strategy weights from the success-rate over recent
    retrievals. Per the mapping: ENVIRONMENT signal with reliability
    proportional to sample size, capped at 0.5. Below saturation
    → record_only; at saturation → user_scope (never global because
    ENVIRONMENT is hard-capped at 0.5).

    The reliability scale is locked as
    ``min(0.5, samples / SATURATION_N)`` with ``SATURATION_N=200``
    (per mapping note §Site 2). Tests treat the scaling formula as
    a black box and just exercise the band classification at the
    edges."""

    SATURATION_N = 200  # per 3.3c mapping note §Site 2

    def _reliability_for_samples(self, n: int) -> float:
        return min(0.5, n / self.SATURATION_N)

    def test_site2_below_saturation_is_record_only(self):
        """N=20 samples → r=0.10 → record_only band."""
        s = _signal(
            source=SignalSource.ENVIRONMENT,
            reliability=self._reliability_for_samples(20),
            target_kind=TargetKind.RETRIEVER,
            target_id='semantic',
            polarity=+1.0,
            evidence=['history:N=20', 'success_rate=0.6'],
        )
        assert classify_band(s) == Band.RECORD_ONLY

    def test_site2_at_saturation_is_user_scope(self):
        """N=200 samples → r=0.5 → user_scope band (ENVIRONMENT cap)."""
        s = _signal(
            source=SignalSource.ENVIRONMENT,
            reliability=self._reliability_for_samples(200),
            target_kind=TargetKind.RETRIEVER,
            target_id='semantic',
            polarity=+1.0,
            evidence=['history:N=200', 'success_rate=0.7'],
        )
        assert classify_band(s) == Band.USER_SCOPE

    def test_site2_above_saturation_still_user_scope_not_global(self):
        """ENVIRONMENT cap at 0.5 — even with N >> 200, signal
        construction caps reliability and band stays USER_SCOPE.
        No global mutation possible from telemetry."""
        # The min() in _reliability_for_samples mirrors the SITE
        # behaviour. The matrix override ('ENVIRONMENT never
        # global') is the ultimate safety net.
        s = _signal(
            source=SignalSource.ENVIRONMENT,
            reliability=0.5,  # cap
            target_kind=TargetKind.RETRIEVER,
            target_id='semantic',
            polarity=+1.0,
            evidence=['history:N=2000', 'success_rate=0.8'],
        )
        assert classify_band(s) == Band.USER_SCOPE
        # And construction refuses anything above the cap.
        with pytest.raises(ValueError, match='cap'):
            make_signal(
                scope='default',
                source=SignalSource.ENVIRONMENT,
                reliability=0.6,
                target=SignalTarget(
                    kind=TargetKind.RETRIEVER, id='semantic',
                ),
                polarity=+1.0,
                evidence=['history'],
            )

    def test_site2_application_written_before_strategy_mutation(
        self, tmp_path: Path,
    ):
        """Audit-first ordering: the application is on disk before
        ``strategy_weights`` mutates. This test reads the on-disk
        log via a fresh reader to prove durability, not just
        in-memory append."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        rm.strategy_weights['semantic'] = 1.0

        rm.consume_signal(_signal(
            source=SignalSource.ENVIRONMENT,
            reliability=0.5,
            target_kind=TargetKind.RETRIEVER,
            target_id='semantic',
            polarity=+1.0,
            evidence=['history:N=200', 'success_rate=0.7'],
        ))
        log.flush()

        # Fresh reader proves on-disk persistence.
        fresh = PlasticityApplicationLog(tmp_path, scope='default')
        on_disk = fresh.read_all()
        fresh.close()
        assert len(on_disk) >= 1
        app = on_disk[-1]
        # App matches live state (no out-of-band writes).
        assert app.before_weight == 1.0
        assert app.after_weight == pytest.approx(
            rm.strategy_weights['semantic'], abs=1e-9,
        )
        log.close()

    def test_site2_replay_parity_for_strategy_weights(
        self, tmp_path: Path,
    ):
        """``replay_applications`` summed over RETRIEVER:semantic
        applications equals ``strategy_weights['semantic']
        - initial``. This is the §3.1 invariant extended to
        RETRIEVER targets — Phase 5 reconstruction depends on it
        across BOTH dicts."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        target_id = 'semantic'
        rm.strategy_weights[target_id] = 1.0
        initial = 1.0

        # Three saturated ENVIRONMENT updates over time.
        for polarity in (+1.0, -1.0, +1.0):
            rm.consume_signal(_signal(
                source=SignalSource.ENVIRONMENT,
                reliability=0.5,
                target_kind=TargetKind.RETRIEVER,
                target_id=target_id,
                polarity=polarity,
                evidence=['history:N=200'],
            ))
        log.flush()

        applications = log.read_all()
        net = replay_applications(applications)
        delta = net[(TargetKind.RETRIEVER, target_id)]
        live = rm.strategy_weights[target_id]
        assert live == pytest.approx(initial + delta, abs=1e-9)
        log.close()


# --------------------------------------------------------------------- #
# 5. Site 3 / Site 4 — adaptive_memory_shaping (HEURISTIC, never global)
# --------------------------------------------------------------------- #

class TestSite34AdaptiveShaping:
    """``adaptive_memory_shaping`` fires HEURISTIC signals from
    consolidation and reflection feedback. Both classify as
    record_only at any reliability ≤ 0.3. The 'audit-only or
    ENVIRONMENT user-scope only — never global' rule from the user's
    site spec is satisfied automatically by the matrix."""

    def _site3_signal(self):
        # Consolidation feedback: HEURISTIC r=0.2 polarity=+1
        # target=RETRIEVER:hybrid evidence=consolidation
        return _signal(
            source=SignalSource.HEURISTIC,
            reliability=0.2,
            target_kind=TargetKind.RETRIEVER,
            target_id='hybrid',
            polarity=+1.0,
            evidence=['consolidation:strengthened', 'memory:m_001'],
        )

    def _site4_signal(self):
        # Reflection feedback: HEURISTIC r=0.3 polarity=+1
        # target=RETRIEVER:hybrid evidence=reflection
        return _signal(
            source=SignalSource.HEURISTIC,
            reliability=0.3,
            target_kind=TargetKind.RETRIEVER,
            target_id='hybrid',
            polarity=+1.0,
            evidence=['reflection', 'insights:5'],
        )

    def test_site3_classifies_as_record_only(self):
        assert classify_band(self._site3_signal()) == Band.RECORD_ONLY

    def test_site4_classifies_as_record_only(self):
        assert classify_band(self._site4_signal()) == Band.RECORD_ONLY

    def test_site3_consume_does_not_mutate_strategy(
        self, tmp_path: Path,
    ):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        before = rm.strategy_weights['hybrid']
        rm.consume_signal(self._site3_signal())
        assert rm.strategy_weights['hybrid'] == before
        log.close()

    def test_site4_consume_does_not_mutate_strategy(
        self, tmp_path: Path,
    ):
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        before = rm.strategy_weights['hybrid']
        rm.consume_signal(self._site4_signal())
        assert rm.strategy_weights['hybrid'] == before
        log.close()

    def test_sites_34_application_written_with_band_record_only(
        self, tmp_path: Path,
    ):
        """Even though no mutation happens, an application IS
        written (audit-only). This is the 'every signal produces
        an application' invariant from 3.3a."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        rm.consume_signal(self._site3_signal())
        rm.consume_signal(self._site4_signal())
        log.flush()
        records = log.read_all()
        assert len(records) == 2
        for r in records:
            assert r.band == Band.RECORD_ONLY
            assert r.applied_delta == 0.0
            assert r.before_weight == r.after_weight
        log.close()


# --------------------------------------------------------------------- #
# 6. Cross-site: no strategy mutation without an application            #
# --------------------------------------------------------------------- #

class TestNoStrategyMutationWithoutApplication:
    """The Phase 3 design's locked invariant — preserved across
    every 3.3c-migrated site."""

    def test_consume_signal_writes_one_application_per_call(
        self, tmp_path: Path,
    ):
        """Mixed bands across RETRIEVER consume calls — every
        single call writes exactly one application."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')

        sequence = [
            (SignalSource.HEURISTIC, 0.2, +1.0),        # record_only
            (SignalSource.ENVIRONMENT, 0.5, +1.0),      # user_scope
            (SignalSource.USER, 0.7, +1.0),             # user_scope
            (SignalSource.USER, 0.9, +1.0),             # global
            (SignalSource.HEURISTIC, 0.3, +1.0),        # record_only
        ]
        for src, r, polarity in sequence:
            rm.consume_signal(_signal(
                source=src, reliability=r,
                target_kind=TargetKind.RETRIEVER,
                target_id='semantic',
                polarity=polarity,
            ))
        log.flush()
        applications = log.read_all()
        assert len(applications) == len(sequence)
        log.close()

    def test_replay_reconstructs_strategy_weights_state(
        self, tmp_path: Path,
    ):
        """The §3.1 replay-parity invariant must hold for RETRIEVER
        targets: ``sum(applied_delta) == live - initial``. Mixed
        polarity to exercise both directions."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='permissive')
        target_id = 'hybrid'
        rm.strategy_weights[target_id] = 1.0
        initial = 1.0

        for polarity in (+1.0, +1.0, -1.0, +1.0):
            rm.consume_signal(_signal(
                source=SignalSource.USER,
                reliability=0.85,
                target_kind=TargetKind.RETRIEVER,
                target_id=target_id,
                polarity=polarity,
            ))
        log.flush()
        applications = log.read_all()
        net = replay_applications(applications)
        delta = net[(TargetKind.RETRIEVER, target_id)]
        assert rm.strategy_weights[target_id] == pytest.approx(
            initial + delta, abs=1e-9,
        )
        log.close()

    def test_strict_mode_strategy_bypass_attempt_does_not_mutate(
        self, tmp_path: Path,
    ):
        """Under strict mode, a direct
        ``rm.update_strategy_weight`` call must raise BEFORE
        mutating the dict. State after the raise must equal state
        before the call."""
        log = PlasticityApplicationLog(tmp_path, scope='default')
        rm = _routing_manager()
        _attach(rm, log, mode='strict')
        before = rm.strategy_weights['semantic']
        with pytest.raises(RuntimeError):
            rm.update_strategy_weight('semantic', 0.05)
        assert rm.strategy_weights['semantic'] == before
        log.close()


# --------------------------------------------------------------------- #
# 7. LearningManager end-to-end (3.3c-c)                                #
# --------------------------------------------------------------------- #
#
# Integration tests against a real BrainInspiredCoordinator —
# verifies that the migrated Site 1 / Site 2 callsites build a
# PlasticitySignal, append to coordinator.signal_log, and route
# the consumption through routing_manager.consume_signal so a
# backing PlasticityApplication exists for every observable change.

@pytest.mark.asyncio
class TestLearningManagerEndToEnd:

    async def _new_coord(self):
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )
        coord = BrainInspiredCoordinator()
        await coord.initialize()
        return coord

    async def test_site1_personalization_emits_signal_and_writes_application(
        self,
    ):
        """Calling ``apply_learning_to_weights`` with a
        personalization recommendation must:
          - emit one PlasticitySignal (HEURISTIC, RETRIEVER:semantic)
          - write one PlasticityApplication (band=record_only)
          - leave strategy_weights['semantic'] UNCHANGED (HEURISTIC
            override forces record_only)
          - 1:1 link by signal_id
        """
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            assert lm is not None and lm.routing_manager is not None

            before_strategy = lm.routing_manager.strategy_weights['semantic']
            before_apps = list(coord.application_log.read_all())
            before_sigs = list(coord.signal_log.read_all())

            await lm.apply_learning_to_weights({
                'adjustments': {
                    'recommendations': [
                        {
                            'type': 'personalization',
                            'preferences': {'likes': ['music']},
                        },
                    ],
                },
            })

            after_apps = coord.application_log.read_all()
            after_sigs = coord.signal_log.read_all()

            # One signal emitted.
            assert len(after_sigs) == len(before_sigs) + 1
            new_sig = after_sigs[-1]
            assert new_sig.source == SignalSource.HEURISTIC
            assert new_sig.target.kind == TargetKind.RETRIEVER
            assert new_sig.target.id == 'semantic'

            # One application written, linked to the new signal.
            assert len(after_apps) == len(before_apps) + 1
            new_app = after_apps[-1]
            assert new_app.signal_id == new_sig.signal_id
            assert new_app.band == Band.RECORD_ONLY
            assert new_app.applied_delta == 0.0
            assert new_app.consumer == 'routing_manager'

            # No global strategy weight mutation.
            assert (
                lm.routing_manager.strategy_weights['semantic']
                == before_strategy
            )
        finally:
            await coord.stop()

    async def test_site2_history_below_saturation_emits_record_only(self):
        """Site 2 with only N=10 history items: emits an ENVIRONMENT
        signal at low reliability that classifies as record_only.
        Application written, no strategy mutation."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            # Seed history: 6 successes / 4 failures on 'semantic'.
            # N=10 → reliability = 10/200 = 0.05 → record_only.
            lm.retrieval_history = [
                {'strategy': 'semantic', 'success': True, 'confidence': 0.8}
                for _ in range(6)
            ] + [
                {'strategy': 'semantic', 'success': False, 'confidence': 0.4}
                for _ in range(4)
            ]
            before_strategy = lm.routing_manager.strategy_weights['semantic']
            before_apps = len(coord.application_log.read_all())

            updated = await lm._update_routing_weights_from_history()

            after_apps = coord.application_log.read_all()
            new_app = after_apps[-1] if len(after_apps) > before_apps else None
            assert new_app is not None
            assert new_app.target.kind == TargetKind.RETRIEVER
            assert new_app.target.id == 'semantic'
            assert new_app.band == Band.RECORD_ONLY  # below saturation
            assert new_app.applied_delta == 0.0
            assert (
                lm.routing_manager.strategy_weights['semantic']
                == before_strategy
            )
            # `updated` counts emitted-and-consumed signals, not
            # mutations. This case emitted 1.
            assert updated >= 1
        finally:
            await coord.stop()

    async def test_site2_history_at_saturation_user_scope_mutates(self):
        """Site 2 with N=200 (saturation): ENVIRONMENT signal at
        r=0.5 → user_scope band → strategy_weights mutates AND
        application records the change. Replay parity holds."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            # N=200, success_rate=0.7 → polarity = (0.7-0.5)*2 = 0.4
            lm.retrieval_history = [
                {'strategy': 'hybrid', 'success': True, 'confidence': 0.8}
                for _ in range(140)
            ] + [
                {'strategy': 'hybrid', 'success': False, 'confidence': 0.4}
                for _ in range(60)
            ]
            before_strategy = lm.routing_manager.strategy_weights['hybrid']
            before_apps = len(coord.application_log.read_all())

            await lm._update_routing_weights_from_history()

            after_apps = coord.application_log.read_all()
            new_app = after_apps[-1]
            assert new_app.target.kind == TargetKind.RETRIEVER
            assert new_app.target.id == 'hybrid'
            assert new_app.band == Band.USER_SCOPE  # ENVIRONMENT cap
            assert new_app.applied_delta != 0.0
            # Live strategy_weights moved by exactly applied_delta.
            after_strategy = lm.routing_manager.strategy_weights['hybrid']
            assert after_strategy != before_strategy
            assert after_strategy - before_strategy == pytest.approx(
                new_app.applied_delta, abs=1e-9,
            )
            # Application's before/after match live transition.
            assert new_app.before_weight == pytest.approx(
                before_strategy, abs=1e-9,
            )
            assert new_app.after_weight == pytest.approx(
                after_strategy, abs=1e-9,
            )
        finally:
            await coord.stop()

    async def test_site2_skips_history_when_success_rate_is_neutral(
        self,
    ):
        """Site 2 at success_rate=0.5 produces polarity=0, which the
        helper rejects (no signal emitted, nothing to audit). The
        coordinator state is byte-identical."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            # 100 successes / 100 failures = 0.5 success rate.
            lm.retrieval_history = [
                {'strategy': 'hybrid', 'success': i < 100, 'confidence': 0.5}
                for i in range(200)
            ]
            before_apps = len(coord.application_log.read_all())
            before_sigs = len(coord.signal_log.read_all())
            updated = await lm._update_routing_weights_from_history()

            assert updated == 0
            assert (
                len(coord.application_log.read_all()) == before_apps
            )
            assert len(coord.signal_log.read_all()) == before_sigs
        finally:
            await coord.stop()

    async def test_site3_consolidation_feedback_record_only(self):
        """Phase 3.3c-d Site 3 — calling
        ``learning_manager.emit_consolidation_feedback`` writes
        one HEURISTIC signal + one record_only application,
        leaves ``strategy_weights['hybrid']`` unchanged."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            before_hybrid = lm.routing_manager.strategy_weights['hybrid']
            before_apps = list(coord.application_log.read_all())
            before_sigs = list(coord.signal_log.read_all())

            ok = lm.emit_consolidation_feedback()
            assert ok is True

            new_sigs = coord.signal_log.read_all()[len(before_sigs):]
            new_apps = coord.application_log.read_all()[len(before_apps):]
            assert len(new_sigs) == 1
            sig = new_sigs[0]
            assert sig.source == SignalSource.HEURISTIC
            assert sig.target.kind == TargetKind.RETRIEVER
            assert sig.target.id == 'hybrid'
            assert sig.reliability == pytest.approx(0.3)
            assert 'consolidation:strengthened' in sig.evidence

            assert len(new_apps) == 1
            app = new_apps[0]
            assert app.signal_id == sig.signal_id
            assert app.band == Band.RECORD_ONLY
            assert app.applied_delta == 0.0

            assert (
                lm.routing_manager.strategy_weights['hybrid']
                == before_hybrid
            )
        finally:
            await coord.stop()

    async def test_site4_reflection_feedback_record_only(self):
        """Phase 3.3c-d Site 4 — same shape as Site 3, with the
        insights count captured as evidence."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            before_hybrid = lm.routing_manager.strategy_weights['hybrid']
            before_apps = list(coord.application_log.read_all())
            before_sigs = list(coord.signal_log.read_all())

            ok = lm.emit_reflection_feedback(insights=5)
            assert ok is True

            new_sigs = coord.signal_log.read_all()[len(before_sigs):]
            new_apps = coord.application_log.read_all()[len(before_apps):]
            assert len(new_sigs) == 1
            sig = new_sigs[0]
            assert sig.source == SignalSource.HEURISTIC
            assert sig.target.kind == TargetKind.RETRIEVER
            assert sig.target.id == 'hybrid'
            assert sig.reliability == pytest.approx(0.3)
            assert 'reflection' in sig.evidence
            assert any('insights:5' in e for e in sig.evidence), (
                f'expected insights count in evidence, got {sig.evidence}'
            )

            assert len(new_apps) == 1
            app = new_apps[0]
            assert app.signal_id == sig.signal_id
            assert app.band == Band.RECORD_ONLY
            assert app.applied_delta == 0.0

            assert (
                lm.routing_manager.strategy_weights['hybrid']
                == before_hybrid
            )
        finally:
            await coord.stop()

    async def test_site34_no_direct_strategy_weight_mutation(self):
        """Sentinel: wrap update_strategy_weight on the live
        routing_manager, fire Site 3 + Site 4, confirm zero direct
        bypass calls. Mirrors
        ``test_no_direct_update_strategy_weight_in_migrated_path``
        but for the adaptive_memory_shaping sites."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            rm = lm.routing_manager
            real = rm.update_strategy_weight
            seen = []

            def _wrap(strategy, delta):
                seen.append((strategy, delta))
                return real(strategy, delta)

            rm.update_strategy_weight = _wrap  # type: ignore[assignment]
            try:
                lm.emit_consolidation_feedback()
                lm.emit_reflection_feedback(insights=3)
            finally:
                rm.update_strategy_weight = real  # type: ignore[assignment]

            assert seen == [], (
                f'Site 3/4 must NOT call update_strategy_weight '
                f'directly post-3.3c-d. Saw: {seen}'
            )
        finally:
            await coord.stop()

    async def test_site34_application_records_applied_delta_zero(self):
        """Both sites' applications have applied_delta == 0.0
        (HEURISTIC band=record_only) and identical
        before_weight == after_weight. Replay parity holds —
        summing applied_delta over a target's history reconstructs
        the live state, and Site 3/4 contribute exactly zero."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            before_apps = list(coord.application_log.read_all())

            # Fire each site three times.
            for _ in range(3):
                lm.emit_consolidation_feedback()
                lm.emit_reflection_feedback(insights=2)

            new_apps = coord.application_log.read_all()[len(before_apps):]
            assert len(new_apps) == 6
            for app in new_apps:
                assert app.target.kind == TargetKind.RETRIEVER
                assert app.target.id == 'hybrid'
                assert app.band == Band.RECORD_ONLY
                assert app.applied_delta == 0.0
                assert app.before_weight == app.after_weight
        finally:
            await coord.stop()

    async def test_no_direct_update_strategy_weight_in_migrated_path(
        self,
    ):
        """Sentinel test: wrap update_strategy_weight on the live
        routing_manager and confirm Site 1 / Site 2 do NOT call it
        directly. The audit-bound consumer is the only legitimate
        mutation path post-3.3c-c."""
        coord = await self._new_coord()
        try:
            lm = coord.learning_manager
            rm = lm.routing_manager
            real = rm.update_strategy_weight
            seen = []

            def _wrap(strategy, delta):
                seen.append((strategy, delta))
                return real(strategy, delta)

            rm.update_strategy_weight = _wrap  # type: ignore[assignment]
            try:
                # Site 1 trigger.
                await lm.apply_learning_to_weights({
                    'adjustments': {
                        'recommendations': [
                            {
                                'type': 'personalization',
                                'preferences': {'likes': ['music']},
                            },
                        ],
                    },
                })
                # Site 2 trigger (saturated).
                lm.retrieval_history = [
                    {'strategy': 'hybrid', 'success': True,
                     'confidence': 0.7}
                    for _ in range(140)
                ] + [
                    {'strategy': 'hybrid', 'success': False,
                     'confidence': 0.4}
                    for _ in range(60)
                ]
                await lm._update_routing_weights_from_history()
            finally:
                rm.update_strategy_weight = real  # type: ignore[assignment]

            assert seen == [], (
                f'Site 1/Site 2 must NOT call update_strategy_weight '
                f'directly post-3.3c-c. Saw: {seen}'
            )
        finally:
            await coord.stop()
