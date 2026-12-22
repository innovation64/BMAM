"""
Learning Manager Module
Handles continuous learning loops, plasticity management, and weight optimization
"""

import asyncio
from typing import Dict, Any, List, Optional
from datetime import datetime

from ..utils.config import get_logger

# BMAM-2 Phase 3.3c-c: Site 1 (personalization) and Site 2
# (history-driven) emit PlasticitySignals and delegate consumption
# to RoutingManager.consume_signal — no more direct
# update_strategy_weight calls. See
# docs/bmam-2/03-plasticity-consumption-3.3c-mapping.md.
from .plasticity_signal import (
    PlasticitySignal,
    SignalSource,
    SignalTarget,
    TargetKind,
    make_signal,
)


# Phase 3.3c-c — saturation threshold for Site 2 history-driven
# signals. ENVIRONMENT cap is 0.5; we ramp reliability linearly with
# sample count up to that cap. Below saturation the signal classifies
# as record_only; at saturation it is user_scope (the matrix already
# bars ENVIRONMENT from global). Mapping note §Site 2 picks 200 as
# the saturation count based on the existing recent-history window.
_HISTORY_SATURATION_N = 200


logger = get_logger(__name__)


class LearningManager:
    """Manages continuous learning, plasticity, and system optimization"""

    def __init__(self, continuous_learner, conflict_detector,
                 brain_network=None, hippocampus=None, routing_manager=None, coordinator=None):
        """
        Initialize Learning Manager

        Args:
            continuous_learner: Continuous learner instance
            conflict_detector: Conflict detector instance
            brain_network: Optional brain network for routing optimization
            hippocampus: Hippocampus agent instance for memory access
            routing_manager: RoutingManager for strategy weight updates
            coordinator: BrainInspiredCoordinator for accessing memory systems
        """
        self.continuous_learner = continuous_learner
        self.conflict_detector = conflict_detector
        # Off by default: see _resolve_conflict_automatically, Strategy 1.
        self.supersede_temporal_conflicts = False
        self.brain_network = brain_network
        self.hippocampus = hippocampus
        self.routing_manager = routing_manager  # 🔥 NEW
        self._coordinator = coordinator  # 🔥 2025-12-15: 用于访问 adaptive_shaping 等

        self._learning_loop_task = None
        self._learning_loop_interval = 1800  # 30 minutes default
        self._last_learning_cycle: Optional[datetime] = None
        self.is_running = False

        # 🔥 NEW: Track retrieval outcomes for learning
        self.retrieval_history: List[Dict[str, Any]] = []
        self._max_history_size = 1000


    # ----- Phase 3.3c-c: PlasticitySignal emission helpers ------------ #

    def _current_scope_id(self) -> str:
        """Return the active scope_id, or 'default' if no coordinator
        attached / no scope bound yet. Mirrors the logic the
        coordinator's _build_feedback_signal uses."""
        coord = self._coordinator
        if coord is None:
            return 'default'
        try:
            sp = getattr(coord, '_scope_paths', None)
            if sp is not None:
                return sp.scope_id
        except Exception:  # noqa: BLE001
            pass
        return 'default'

    def _build_personalization_signal(
        self, *, strategy: str, polarity: float = +1.0,
    ) -> Optional[PlasticitySignal]:
        """Site 1 — HEURISTIC personalization-likes signal.

        Per the 3.3c mapping (§Site 1), personalization is a
        derived rule from a preferences feature. Reliability is
        pinned at the HEURISTIC cap (0.3). The matrix override
        forces band=record_only at any reliability ≤ 0.3, so this
        signal NEVER produces a global mutation by construction.
        """
        try:
            return make_signal(
                scope=self._current_scope_id(),
                source=SignalSource.HEURISTIC,
                reliability=0.3,
                target=SignalTarget(kind=TargetKind.RETRIEVER, id=strategy),
                polarity=polarity,
                evidence=['personalization', 'likes'],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"_build_personalization_signal: {e}")
            return None

    def _build_history_signal(
        self,
        *,
        strategy: str,
        sample_count: int,
        success_rate: float,
        avg_confidence: float,
    ) -> Optional[PlasticitySignal]:
        """Site 2 — ENVIRONMENT history-driven signal.

        Per the 3.3c mapping (§Site 2):
          reliability = min(0.5, sample_count / SATURATION_N)
          polarity    = sign(success_rate - 0.5) clamped to [-1, +1]

        ENVIRONMENT cap is 0.5 (matrix). Below saturation the
        signal classifies as record_only (audit-only). At
        saturation it's user_scope. The matrix bars ENVIRONMENT
        from global at any reliability, so no telemetry signal can
        ever drive a global routing-weight mutation.
        """
        reliability = min(0.5, sample_count / float(_HISTORY_SATURATION_N))
        rate_delta = success_rate - 0.5
        # Map [-0.5, +0.5] → [-1, +1]; clamp defensively.
        polarity = max(-1.0, min(1.0, rate_delta * 2.0))
        # Avoid polarity=0 producing a never-applied audit record
        # that's indistinguishable from the eligible-but-zero case.
        # If success_rate is exactly 0.5, skip emitting altogether
        # (caller handles None).
        if abs(polarity) < 1e-9:
            return None
        try:
            return make_signal(
                scope=self._current_scope_id(),
                source=SignalSource.ENVIRONMENT,
                reliability=reliability,
                target=SignalTarget(kind=TargetKind.RETRIEVER, id=strategy),
                polarity=polarity,
                evidence=[
                    f'history:N={sample_count}',
                    f'success_rate={success_rate:.2f}',
                    f'avg_conf={avg_confidence:.2f}',
                ],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"_build_history_signal: {e}")
            return None

    def emit_consolidation_feedback(self) -> bool:
        """Phase 3.3c-d Site 3 — public hook for
        ``adaptive_memory_shaping`` consolidation feedback.

        Builds a HEURISTIC PlasticitySignal at r=0.3 (the cap)
        targeting ``RETRIEVER:hybrid`` with positive polarity and
        routes through the audit-bound consumer. The matrix
        override forces band=record_only at any HEURISTIC
        reliability — consolidation feedback can NEVER produce a
        global strategy mutation by construction.

        Called from ``adaptive_memory_shaping`` when a memory was
        strengthened during a consolidation cycle. Single-shot
        per consolidation. Returns True if consumed, False if
        consumer is unavailable.
        """
        try:
            signal = make_signal(
                scope=self._current_scope_id(),
                source=SignalSource.HEURISTIC,
                reliability=0.3,
                target=SignalTarget(
                    kind=TargetKind.RETRIEVER, id='hybrid',
                ),
                polarity=+1.0,
                evidence=['consolidation:strengthened'],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f'emit_consolidation_feedback build: {e}')
            return False
        return self._emit_and_consume(signal)

    def emit_reflection_feedback(self, *, insights: int) -> bool:
        """Phase 3.3c-d Site 4 — public hook for
        ``adaptive_memory_shaping`` reflection feedback.

        Builds a HEURISTIC PlasticitySignal at r=0.3 targeting
        ``RETRIEVER:hybrid`` with positive polarity. The
        ``insights`` count is captured as evidence for audit
        purposes. Same record-only behaviour as Site 3:
        HEURISTIC override forces band=record_only at any
        reliability.

        Called from ``adaptive_memory_shaping`` when a reflection
        cycle produces ``insights > 0``.
        """
        try:
            signal = make_signal(
                scope=self._current_scope_id(),
                source=SignalSource.HEURISTIC,
                reliability=0.3,
                target=SignalTarget(
                    kind=TargetKind.RETRIEVER, id='hybrid',
                ),
                polarity=+1.0,
                evidence=['reflection', f'insights:{int(insights)}'],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f'emit_reflection_feedback build: {e}')
            return False
        return self._emit_and_consume(signal)

    def _emit_and_consume(self, signal: PlasticitySignal) -> bool:
        """Append the signal to coordinator.signal_log (best-effort
        observation), then delegate to ``routing_manager.consume_signal``
        so a backing PlasticityApplication is persisted before any
        weight mutation.

        Ownership rules (3.3c-c):
          - Coordinator owns the logs.
          - RoutingManager consumes signals.
          - LearningManager emits + delegates.

        Returns True if consume_signal succeeded, False otherwise
        (consumer not attached, raise during consume, etc). Missing
        consumer is a WARNING + skip — NEVER fall back to a direct
        update_strategy_weight call (that would re-introduce the
        audit gap 3.3c is designed to close).
        """
        # Best-effort: append to the scoped signal log.
        coord = self._coordinator
        if coord is not None:
            sig_log = getattr(coord, 'signal_log', None)
            if sig_log is not None:
                try:
                    sig_log.append(signal)
                    sig_log.flush()
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        f'LearningManager: signal_log.append swallowed: {e}'
                    )

        # Required: delegate to the routing consumer.
        rm = self.routing_manager
        if rm is None:
            logger.warning(
                'LearningManager: no routing_manager attached; '
                f'skipping {signal.target.kind.value}:{signal.target.id} '
                'strategy weight update (audit invariant).'
            )
            return False
        if getattr(rm, '_application_log', None) is None:
            logger.warning(
                'LearningManager: no PlasticityApplicationLog attached '
                'on routing_manager; skipping '
                f'{signal.target.kind.value}:{signal.target.id} '
                'strategy weight update (audit invariant).'
            )
            return False
        try:
            rm.consume_signal(signal)
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f'LearningManager.consume_signal swallowed: {e}'
            )
            return False

    async def start_continuous_learning_loop(self, interval_seconds: int = None):
        """
        Start continuous learning loop

        Args:
            interval_seconds: Learning cycle interval (default: 1800s = 30min)
        """
        if interval_seconds:
            self._learning_loop_interval = interval_seconds

        if self._learning_loop_task is None:
            if not self.continuous_learner:
                logger.warning("⚠️ Continuous learner not available, skipping learning loop startup")
                return
            self.is_running = True
            self._learning_loop_task = asyncio.create_task(self._continuous_learning_loop())

    async def stop_continuous_learning_loop(self):
        """Stop continuous learning loop"""
        self.is_running = False

        if self._learning_loop_task:
            self._learning_loop_task.cancel()
            try:
                await self._learning_loop_task
            except asyncio.CancelledError:
                pass
            self._learning_loop_task = None

    async def run_continuous_learning_cycle(self, hippocampus) -> Dict[str, Any]:
        """
        Execute one continuous learning cycle

        Args:
            hippocampus: Hippocampus agent instance for memory access

        Returns:
            Learning cycle result dict
        """
        if not self.continuous_learner or not hippocampus:
            return {
                'cycle_complete': False,
                'error': 'missing_continuous_learner_or_hippocampus'
            }
        try:
            # the cycle is pure CPU over every memory of the scope (~130 s on a big scope).
            # Run on the event loop it froze the whole API (healthz, recall, writes) each time, so:
            # snapshot the list here, do the work in a worker thread; the GIL still lets the loop
            # run between slices. Conflict detection already happens inside reflect(), so it is
            # not repeated (it used to run twice per cycle).
            memories = list(hippocampus.memories)
            interactions = []  # 可以从日志或历史中提取
            learner = self.continuous_learner

            def _cycle_sync():
                memory_dicts = [hippocampus._memory_to_dict(m) for m in memories]
                reflection = asyncio.run(learner.reflect(memory_dicts, interactions))
                adjustments = learner.adjust(reflection)
                optimization = learner.optimize(adjustments)
                return reflection, adjustments, optimization

            reflection, adjustments, optimization = await asyncio.to_thread(_cycle_sync)
            conflicts = reflection.get('conflicts', [])

            result = {
                'cycle_complete': True,
                'timestamp': datetime.now().isoformat(),
                'reflection': reflection,
                'adjustments': adjustments,
                'optimization': optimization
            }

            logger.info(f"✅ Learning cycle complete: "
                       f"{len(adjustments.get('recommendations', []))} adjustments, "
                       f"{len(conflicts)} conflicts detected")

            return result

        except (asyncio.CancelledError, asyncio.TimeoutError) as e:
            logger.error(f"❌ Continuous learning cycle failed: {e}", exc_info=True)
            return {
                'cycle_complete': False,
                'error': str(e)
            }

    async def _continuous_learning_loop(self):
        """
        持续学习循环后台任务
        定期执行反思-调整-优化循环，并将结果写回权重
        """
        logger.info("🔄 Continuous learning loop started")

        while self.is_running:
            try:
                # 等待指定间隔
                await asyncio.sleep(self._learning_loop_interval)

                if not self.is_running:
                    break

                # 检查是否有 hippocampus 可用
                if self.hippocampus is None:
                    logger.warning("⚠️ Hippocampus not available, skipping learning cycle")
                    continue

                # 检查是否有 continuous_learner 可用
                if self.continuous_learner is None:
                    logger.warning("⚠️ ContinuousLearner not available, skipping learning cycle")
                    continue

                # 🔥 真正执行学习循环
                logger.info("🧠 Running continuous learning cycle...")
                result = await self.run_continuous_learning_cycle(self.hippocampus)

                if result.get('cycle_complete'):
                    self._last_learning_cycle = datetime.now()

                    # 应用学习结果到权重
                    await self.apply_learning_to_weights(result)

                    logger.info(f"✅ Learning cycle completed at {self._last_learning_cycle}")
                else:
                    logger.warning(f"⚠️ Learning cycle incomplete: {result.get('error', 'unknown')}")

            except asyncio.CancelledError:
                logger.info("🛑 Continuous learning loop cancelled")
                break
            except Exception as e:
                logger.error(f"❌ Error in continuous learning loop: {e}", exc_info=True)
                # 继续运行，不因单次错误而停止
                await asyncio.sleep(60)  # 错误后等待1分钟再试

        logger.info("🔄 Continuous learning loop stopped")

    def record_retrieval_outcome(
        self,
        strategy: str,
        query: str,
        success: bool,
        confidence: float,
        memory_count: int = 0
    ) -> None:
        """
        Record retrieval outcome for learning feedback
        记录检索结果用于学习反馈

        This should be called after each retrieval to track strategy effectiveness.

        Args:
            strategy: Strategy used for retrieval
            query: The query text
            success: Whether retrieval was successful (e.g., confidence > threshold)
            confidence: Confidence score of the result
            memory_count: Number of memories retrieved
        """
        outcome = {
            'strategy': strategy,
            'query': query[:100],  # Truncate for storage
            'success': success,
            'confidence': confidence,
            'memory_count': memory_count,
            'timestamp': datetime.now().isoformat()
        }

        self.retrieval_history.append(outcome)

        # Trim history if too large
        if len(self.retrieval_history) > self._max_history_size:
            self.retrieval_history = self.retrieval_history[-self._max_history_size:]

        # 🔥 Also record in RoutingManager for immediate tracking
        if self.routing_manager:
            self.routing_manager.record_strategy_outcome(strategy, success, confidence)

    async def apply_learning_to_weights(self, learning_result: Dict[str, Any]):
        """
        应用学习结果到权重系统

        将持续学习循环的优化结果应用到:
        1. BrainNetwork - 脑区激活路由权重
        2. RoutingManager - 检索策略权重
        3. 触发巩固/冲突解决

        Args:
            learning_result: run_continuous_learning_cycle 的返回结果
        """
        try:
            adjustments = learning_result.get('adjustments', {})
            recommendations = adjustments.get('recommendations', [])

            weights_updated = 0
            optimizations_applied = []

            # 🔥 NEW: Apply learning to RoutingManager strategy weights
            if self.routing_manager and self.retrieval_history:
                weights_updated = await self._update_routing_weights_from_history()

            # 🔥 2025-12-15: 实际应用优化建议 (不再是simulated)
            for rec in recommendations:
                rec_type = rec.get('type', '')
                priority = rec.get('priority', 'low')

                if rec_type == 'confidence_improvement':
                    # 低置信度 → 触发记忆巩固
                    # 通过 AdaptiveMemoryShaping 或直接调用 consolidation
                    if hasattr(self, '_coordinator') and self._coordinator:
                        try:
                            # 使用 AdaptiveShaping 触发巩固
                            if hasattr(self._coordinator, 'adaptive_shaping') and self._coordinator.adaptive_shaping:
                                await self._coordinator.adaptive_shaping.trigger_adaptive_consolidation(
                                    trigger_type='low_confidence',
                                    confidence=learning_result.get('reflection', {}).get('average_confidence', 0.4)
                                )
                                optimizations_applied.append({
                                    'type': rec_type,
                                    'action': 'triggered_consolidation',
                                    'status': 'applied'
                                })
                                logger.info(f"🧠 Applied confidence_improvement: triggered consolidation")
                            elif hasattr(self._coordinator, 'memory_coordinator'):
                                # Fallback: 直接触发巩固
                                await self._coordinator.memory_coordinator.trigger_consolidation(
                                    strategy='batch', batch_size=30
                                )
                                optimizations_applied.append({
                                    'type': rec_type,
                                    'action': 'triggered_batch_consolidation',
                                    'status': 'applied'
                                })
                                logger.info(f"🧠 Applied confidence_improvement: batch consolidation")
                        except Exception as e:
                            logger.warning(f"⚠️ confidence_improvement failed: {e}")
                            optimizations_applied.append({
                                'type': rec_type,
                                'action': rec.get('action'),
                                'status': 'failed',
                                'error': str(e)
                            })

                elif rec_type == 'conflict_resolution':
                    # 检测到冲突 → 尝试自动解决
                    conflicts = rec.get('conflicts', [])
                    if conflicts and self.conflict_detector:
                        try:
                            resolved_count = 0
                            for conflict in conflicts[:5]:  # 最多处理5个冲突
                                conflict_desc = conflict.get('description', 'Unknown conflict')
                                logger.warning(f"⚠️ Memory conflict: {conflict_desc}")

                                # 尝试自动解决冲突
                                resolution = await self._resolve_conflict_automatically(conflict)
                                if resolution.get('resolved'):
                                    resolved_count += 1
                                    logger.info(f"✅ Conflict resolved: {resolution.get('action')}")

                            optimizations_applied.append({
                                'type': rec_type,
                                'action': 'conflicts_resolved',
                                'conflict_count': len(conflicts),
                                'resolved_count': resolved_count,
                                'status': 'applied' if resolved_count > 0 else 'partial'
                            })
                        except Exception as e:
                            logger.warning(f"⚠️ conflict_resolution failed: {e}")

                elif rec_type == 'personalization':
                    # 偏好调整 → 路由权重
                    # Phase 3.3c-c (Site 1): emit a HEURISTIC
                    # PlasticitySignal targeting RETRIEVER:semantic
                    # and delegate consumption to RoutingManager.
                    # The matrix override forces band=record_only
                    # for HEURISTIC at any reliability — no global
                    # mutation can result from a personalization
                    # recommendation, by design. The legacy direct
                    # update_strategy_weight call has been removed.
                    preferences = rec.get('preferences', {})
                    if preferences and self.routing_manager:
                        try:
                            likes = preferences.get('likes', [])
                            if likes:
                                signal = self._build_personalization_signal(
                                    strategy='semantic', polarity=+1.0,
                                )
                                if signal is not None:
                                    self._emit_and_consume(signal)
                            optimizations_applied.append({
                                'type': rec_type,
                                'action': 'routing_weights_adjusted',
                                'status': 'applied'
                            })
                        except Exception as e:
                            logger.warning(f"⚠️ personalization failed: {e}")

                elif rec_type == 'routing_optimization':
                    # 路由优化 - 记录到日志，实际优化由 RoutingManager 处理
                    agents = rec.get('agents') or rec.get('suggested_agents') or []
                    if agents:
                        logger.debug(f"Routing optimization suggested agents: {agents}")

            # Extract routing optimizations
            routing_optimizations = [
                rec for rec in recommendations
                if rec.get('type') == 'routing_optimization'
            ]

            # Apply routing optimization to BrainNetwork
            if routing_optimizations and self.brain_network:
                await self.optimize_brain_network_routing(routing_optimizations)

            # 统计应用结果
            applied_count = sum(1 for opt in optimizations_applied if opt.get('status') == 'applied')
            partial_count = sum(1 for opt in optimizations_applied if opt.get('status') == 'partial')
            failed_count = sum(1 for opt in optimizations_applied if opt.get('status') == 'failed')

            logger.info(
                f"✅ Learning applied: {len(recommendations)} recommendations, "
                f"{weights_updated} strategy weights updated, "
                f"{applied_count} applied, {partial_count} partial, {failed_count} failed"
            )

        except Exception as e:
            logger.error(f"❌ Failed to apply learning to weights: {e}", exc_info=True)

    async def _update_routing_weights_from_history(self) -> int:
        """
        Update RoutingManager weights based on retrieval history
        基于检索历史更新路由权重

        Returns:
            Number of weights updated
        """
        if not self.routing_manager:
            return 0

        # Calculate success rate per strategy from recent history
        recent_history = self.retrieval_history[-200:]  # Last 200 retrievals
        strategy_stats: Dict[str, Dict[str, Any]] = {}

        for outcome in recent_history:
            strategy = outcome.get('strategy', 'unknown')
            if strategy not in strategy_stats:
                strategy_stats[strategy] = {
                    'success': 0,
                    'failure': 0,
                    'total_confidence': 0.0
                }

            if outcome.get('success'):
                strategy_stats[strategy]['success'] += 1
            else:
                strategy_stats[strategy]['failure'] += 1
            strategy_stats[strategy]['total_confidence'] += outcome.get('confidence', 0)

        # Phase 3.3c-c (Site 2): emit ENVIRONMENT PlasticitySignals
        # with reliability scaled by sample count. Below saturation
        # the signal classifies as record_only (audit-only). At
        # saturation it's user_scope (ENVIRONMENT cap = 0.5; matrix
        # bars ENVIRONMENT from global at any reliability).
        # ``weights_updated`` now counts emitted signals, not direct
        # mutations — applications.jsonl is the source of truth for
        # what actually changed.
        weights_updated = 0
        for strategy, stats in strategy_stats.items():
            total = stats['success'] + stats['failure']
            if total < 5:  # Need at least 5 samples
                continue

            success_rate = stats['success'] / total
            avg_confidence = stats['total_confidence'] / total

            signal = self._build_history_signal(
                strategy=strategy,
                sample_count=total,
                success_rate=success_rate,
                avg_confidence=avg_confidence,
            )
            if signal is None:
                # success_rate ≈ 0.5 (zero polarity) — nothing
                # meaningful to emit.
                continue
            if self._emit_and_consume(signal):
                weights_updated += 1
                logger.debug(
                    f"Strategy '{strategy}': success_rate={success_rate:.2f}, "
                    f"avg_conf={avg_confidence:.2f}, "
                    f"signal r={signal.reliability:.2f} pol={signal.polarity:+.2f}"
                )

        return weights_updated

    async def optimize_brain_network_routing(self, optimizations: List[Dict[str, Any]]):
        """
        根据学习结果优化 BrainNetwork 路由策略

        Args:
            optimizations: 路由优化建议列表
        """
        if not self.brain_network:
            logger.warning("BrainNetwork not available for routing optimization")
            return

        try:
            # 从反思中提取性能指标
            # Note: This would need access to learning logger
            # Placeholder implementation
            pass

        except (asyncio.CancelledError, asyncio.TimeoutError) as e:
            logger.error(f"❌ Failed to optimize routing: {e}", exc_info=True)

    def get_learning_status(self) -> Dict[str, Any]:
        """
        Get current learning system status

        Returns:
            Status dict with learning metrics
        """
        return {
            'is_running': self.is_running,
            'interval_seconds': self._learning_loop_interval,
            'last_cycle': self._last_learning_cycle.isoformat() if self._last_learning_cycle else None,
            'task_active': self._learning_loop_task is not None and not self._learning_loop_task.done()
        }

    async def _resolve_conflict_automatically(self, conflict: Dict[str, Any]) -> Dict[str, Any]:
        """
        Automatically resolve a memory conflict using heuristics or LLM

        Args:
            conflict: Conflict description dict with keys:
                - memory_ids: List of conflicting memory IDs
                - description: Human-readable conflict description
                - type: Conflict type (temporal, factual, source_confusion)

        Returns:
            Resolution result dict with keys:
                - resolved: Whether conflict was resolved
                - action: Action taken
                - details: Additional details
        """
        conflict_type = conflict.get('type', 'unknown')
        memory_ids = conflict.get('memory_ids', [])
        description = conflict.get('description', '')

        # Strategy 1: Temporal conflicts - keep the most recent.
        # Off (2026-10-12): the only temporal "conflicts" were different events in the same hour, and
        # superseding them would bury real memories. Enable only with a detector that finds contradictions.
        if conflict_type == 'temporal' and len(memory_ids) >= 2 and self.supersede_temporal_conflicts:
            try:
                # Get memory timestamps and keep the most recent
                if self.hippocampus and hasattr(self.hippocampus, 'get_memory'):
                    memories = []
                    for mid in memory_ids:
                        mem = await self.hippocampus.get_memory(mid)
                        if mem:
                            memories.append(mem)

                    if len(memories) >= 2:
                        # Sort by timestamp, keep newest
                        memories.sort(
                            key=lambda m: m.get('timestamp', ''),
                            reverse=True
                        )
                        # Mark older memories as superseded
                        for old_mem in memories[1:]:
                            old_id = old_mem.get('id')
                            if old_id and hasattr(self.hippocampus, 'update_memory'):
                                await self.hippocampus.update_memory(
                                    old_id,
                                    {'superseded_by': memories[0].get('id')}
                                )
                        return {
                            'resolved': True,
                            'action': 'kept_most_recent',
                            'kept_id': memories[0].get('id'),
                            'superseded_ids': [m.get('id') for m in memories[1:]]
                        }
            except Exception as e:
                logger.warning(f"Temporal conflict resolution failed: {e}")

        # Strategy 2: Factual conflicts - use importance/confidence scores
        if conflict_type == 'factual' and len(memory_ids) >= 2:
            try:
                if self.hippocampus and hasattr(self.hippocampus, 'get_memory'):
                    memories = []
                    for mid in memory_ids:
                        mem = await self.hippocampus.get_memory(mid)
                        if mem:
                            memories.append(mem)

                    if len(memories) >= 2:
                        # Keep the one with highest importance
                        memories.sort(
                            key=lambda m: m.get('importance', 0.5),
                            reverse=True
                        )
                        return {
                            'resolved': True,
                            'action': 'kept_highest_importance',
                            'kept_id': memories[0].get('id'),
                            'importance': memories[0].get('importance', 0.5)
                        }
            except Exception as e:
                logger.warning(f"Factual conflict resolution failed: {e}")

        # Strategy 3: Log unresolved conflicts for manual review
        logger.info(f"Conflict logged for review: {description}")
        return {
            'resolved': False,
            'action': 'logged_for_review',
            'conflict_type': conflict_type,
            'description': description
        }
