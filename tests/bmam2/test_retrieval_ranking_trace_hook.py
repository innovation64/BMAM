"""Phase 4.6-b — BrainInspiredRetrieval ranking-trace hook contract.

Hook is **strictly env-gated** (``BMAM2_RETRIEVAL_TRACE``) and
**passive** — emitting / failing-to-emit a trace MUST NOT
change retrieval behaviour, ranking, or the returned
``BrainRetrievalResult``.

Coverage (mirrors user lock list for 4.6-b):

  - env off  → no trace appended, retrieval result unchanged
  - env on   → exactly one trace appended per ``retrieve`` call
  - request_id / plan_id pulled from
    ``src.coordination.request_context`` ContextVars when set,
    deterministic fallback when not
  - query is hashed via ``truncate_query_sha256`` only — raw
    query text is never logged
  - candidate records carry memory_id / source / scores /
    rank_position / selected
  - ``selected_top_k`` matches the candidates marked ``selected``
  - if upstream produces > CANDIDATE_CAP candidates, the schema's
    loud ValueError is caught by the hook → trace suppressed +
    warning logged → ``retrieve`` still returns the result
  - any exception in append/flush is swallowed → retrieval
    result unchanged
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

# Schema (Phase 4.6-a — already shipped).
from src.coordination.retrieval_ranking_trace import (
    CANDIDATE_CAP,
    QUERY_SHA256_TRUNCATE,
    RETRIEVAL_TRACE_ENV,
    RetrievalRankingTrace,
    RetrievalRankingTraceLog,
    truncate_query_sha256,
)

# Phase 4.6-b: hook + context (red until implementation lands).
from src.coordination.request_context import (    # noqa: E402
    current_plan_id,
    current_request_id,
    request_scope,
)
from src.coordination.brain_retrieval_integration import (  # noqa: E402
    BrainInspiredRetrieval,
    BrainRetrievalResult,
)


# ---------------------------------------------------------------------- #
# Helpers / fixtures                                                     #
# ---------------------------------------------------------------------- #

class _FakeMemoryCoordinator:
    """Returns a fixed memory list from cross_region_retrieval. The
    BrainInspiredRetrieval slow path does NOT call this directly when
    we monkeypatch _slow_path_retrieval to bypass the LLM rerank, but
    we still keep it real so attribute access doesn't blow up.
    """
    def __init__(self, memories: List[Dict[str, Any]]):
        self._memories = memories

    async def cross_region_retrieval(self, query, top_k, activation_plan=None):
        return list(self._memories)


def _make_memories(n: int) -> List[Dict[str, Any]]:
    return [
        {
            'id': f'mem_{i}',
            'content': f'memory body {i}',
            'score': 0.95 - 0.01 * i,
            'relevance': 0.95 - 0.01 * i,
            'retrieval_strategy': ('semantic' if i % 2 == 0 else 'keyword'),
            '_rerank_score': 0.9 - 0.01 * i,
            'source': 'hippocampus',
        }
        for i in range(n)
    ]


def _make_result(memories: List[Dict[str, Any]],
                 path_type: str = 'slow') -> BrainRetrievalResult:
    return BrainRetrievalResult(
        memories=memories,
        path_type=path_type,
        iterations=1,
        gaps_detected=[],
        confidence=0.8,
        retrieval_time_ms=0.0,
        debug_info={},
    )


def _make_retriever() -> BrainInspiredRetrieval:
    """Build a BrainInspiredRetrieval with retrieve() short-circuited
    to a stubbed result. We patch the path methods so no real LLM /
    memory_coordinator traffic runs.
    """
    coord = _FakeMemoryCoordinator(_make_memories(5))
    r = BrainInspiredRetrieval(
        memory_coordinator=coord,
        llm_client=None,
        enable_fast_path=False,
        enable_iterative=False,
        max_iterations=1,
    )
    return r


def _patch_paths(retriever: BrainInspiredRetrieval,
                 result_memories: List[Dict[str, Any]],
                 path_type: str = 'slow') -> None:
    """Skip the heavy slow / fast path machinery — return a fixed
    BrainRetrievalResult straight away. Keeps the trace-hook
    machinery intact while removing every external dependency."""
    async def _fake_slow(query, k, context, activation_plan):
        return _make_result(result_memories, path_type=path_type)

    async def _fake_fast(query, k, context, activation_plan):
        if path_type == 'fast':
            return _make_result(result_memories, path_type='fast')
        return None

    retriever._slow_path_retrieval = _fake_slow  # type: ignore[assignment]
    retriever._try_fast_path = _fake_fast        # type: ignore[assignment]


def _open_log(tmp_path: Path) -> RetrievalRankingTraceLog:
    return RetrievalRankingTraceLog(
        tmp_path / 'retrieval_traces', scope='default',
    )


def _read_records(
    log_root: Path,
) -> List[RetrievalRankingTrace]:
    log = RetrievalRankingTraceLog(log_root, scope='default')
    return log.read_all()


# ---------------------------------------------------------------------- #
# 1. Env gate                                                            #
# ---------------------------------------------------------------------- #

class TestEnvGate:
    @pytest.mark.asyncio
    async def test_env_off_no_trace_emitted(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.delenv(RETRIEVAL_TRACE_ENV, raising=False)
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(3), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        result = await retriever.retrieve(query='hello', k=3)

        assert result is not None
        assert len(result.memories) == 3
        log.flush(); log.close()
        assert _read_records(tmp_path / 'retrieval_traces') == []

    @pytest.mark.asyncio
    async def test_env_on_emits_one_trace_per_call(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(4), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='hello', k=3)
        await retriever.retrieve(query='world', k=3)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 2
        # Distinct query_sha256 because distinct queries.
        assert records[0].query_sha256 != records[1].query_sha256

    @pytest.mark.asyncio
    async def test_env_on_no_log_attached_no_emit(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Env enabled but log not attached → emit must be a no-op,
        # not a crash. Mirrors the route_plan_log mid-construct
        # / post-stop contract.
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        result = await retriever.retrieve(query='hello', k=2)
        assert len(result.memories) == 2  # retrieval still works


# ---------------------------------------------------------------------- #
# 2. Request / plan id wiring                                            #
# ---------------------------------------------------------------------- #

class TestRequestPlanIdContext:
    @pytest.mark.asyncio
    async def test_pulled_from_contextvars(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        with request_scope(request_id='req_ctx_001',
                           plan_id='plan_ctx_001'):
            await retriever.retrieve(query='hello', k=2)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        assert records[0].request_id == 'req_ctx_001'
        assert records[0].plan_id == 'plan_ctx_001'

    @pytest.mark.asyncio
    async def test_fallback_when_context_unset(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # No request_scope() wrapper → contextvars are None.
        # Hook must pick stable, non-empty fallback values so the
        # schema (which requires non-empty strings) accepts the
        # record.
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        # Make sure there's no leftover context from another test.
        assert current_request_id.get() is None
        assert current_plan_id.get() is None

        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='hello', k=2)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        assert isinstance(records[0].request_id, str)
        assert records[0].request_id          # non-empty
        assert isinstance(records[0].plan_id, str)
        assert records[0].plan_id             # non-empty

    @pytest.mark.asyncio
    async def test_request_scope_resets_after_block(self) -> None:
        # Sanity for the contextmanager: tokens must be reset on
        # exit so subsequent retrieval calls see None again.
        assert current_request_id.get() is None
        with request_scope(request_id='req_x', plan_id='plan_x'):
            assert current_request_id.get() == 'req_x'
            assert current_plan_id.get() == 'plan_x'
        assert current_request_id.get() is None
        assert current_plan_id.get() is None


# ---------------------------------------------------------------------- #
# 3. Query privacy                                                       #
# ---------------------------------------------------------------------- #

class TestQueryPrivacy:
    @pytest.mark.asyncio
    async def test_query_sha256_is_truncated_hash(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='hello world', k=2)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        expected = truncate_query_sha256('hello world')
        assert records[0].query_sha256 == expected
        assert len(records[0].query_sha256) == QUERY_SHA256_TRUNCATE
        assert re.match(r'^[0-9a-f]{16}$', records[0].query_sha256)

    @pytest.mark.asyncio
    async def test_raw_query_not_in_serialized_record(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Pin: even on disk, the raw query text never lands in the
        # JSONL line. Privacy-by-construction.
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        secret = 'super_secret_query_text_xyz123'
        await retriever.retrieve(query=secret, k=2)
        log.flush(); log.close()

        # Read raw bytes from the JSONL and assert the query text
        # appears nowhere.
        for p in (tmp_path / 'retrieval_traces').rglob(
            'retrieval_traces.jsonl'
        ):
            text = p.read_text(encoding='utf-8')
            assert secret not in text, (
                f'raw query leaked into trace file {p}'
            )


# ---------------------------------------------------------------------- #
# 4. Candidate fields                                                    #
# ---------------------------------------------------------------------- #

class TestCandidateFields:
    @pytest.mark.asyncio
    async def test_candidate_records_carry_expected_fields(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        memories = _make_memories(5)
        _patch_paths(retriever, memories, path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='hello', k=3)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        rec = records[0]
        assert len(rec.candidates) == len(memories)

        for i, c in enumerate(rec.candidates):
            assert c.memory_id == f'mem_{i}'
            assert c.source                  # non-empty
            assert c.rank_position == i
            assert c.raw_score is not None
            assert c.normalized_score is not None
            assert isinstance(c.selected, bool)

    @pytest.mark.asyncio
    async def test_source_falls_back_when_strategy_missing(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        # Memories without retrieval_strategy or source must still
        # produce a non-empty source string (schema requires it).
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        memories = [
            {'id': 'm1', 'content': 'x', 'score': 0.5},
        ]
        _patch_paths(retriever, memories, path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='q', k=1)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        c = records[0].candidates[0]
        assert isinstance(c.source, str) and c.source

    @pytest.mark.asyncio
    async def test_fast_path_flag(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        retriever.enable_fast_path = True
        memories = _make_memories(2)
        _patch_paths(retriever, memories, path_type='fast')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        await retriever.retrieve(query='q', k=2)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        assert records[0].fast_path is True


# ---------------------------------------------------------------------- #
# 5. selected_top_k matches selected candidates                          #
# ---------------------------------------------------------------------- #

class TestSelectedTopK:
    @pytest.mark.asyncio
    async def test_selected_top_k_matches_selected(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        memories = _make_memories(5)
        _patch_paths(retriever, memories, path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        # k=3 requested → top 3 should be selected.
        await retriever.retrieve(query='q', k=3)
        log.flush(); log.close()

        records = _read_records(tmp_path / 'retrieval_traces')
        assert len(records) == 1
        rec = records[0]
        selected_ids = [c.memory_id for c in rec.candidates if c.selected]
        assert rec.selected_top_k == selected_ids
        assert len(selected_ids) == 3
        assert rec.k_requested == 3
        assert rec.k_returned == len(memories)


# ---------------------------------------------------------------------- #
# 6. Cap overflow                                                        #
# ---------------------------------------------------------------------- #

class TestCapOverflow:
    @pytest.mark.asyncio
    async def test_too_many_candidates_suppresses_trace_only(
        self, monkeypatch, tmp_path: Path, caplog,
    ) -> None:
        # 51 candidates → schema raises → hook must catch + warn.
        # Retrieval result must still come back unmodified.
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        memories = _make_memories(CANDIDATE_CAP + 1)
        _patch_paths(retriever, memories, path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)

        # bmam2/conftest.py pins the 'src' logger to CRITICAL to keep
        # pytest output quiet. Override for this specific logger so
        # caplog can see the suppression warning we expect.
        with caplog.at_level(
            logging.WARNING,
            logger='src.coordination.brain_retrieval_integration',
        ):
            result = await retriever.retrieve(query='q', k=10)

        assert result is not None
        assert len(result.memories) == CANDIDATE_CAP + 1
        log.flush(); log.close()

        # No trace landed on disk because the schema rejected.
        records = _read_records(tmp_path / 'retrieval_traces')
        assert records == []

        # And the suppression was warned, not silent.
        assert any(
            'retrieval_ranking_trace' in r.getMessage().lower()
            or 'candidate_cap' in r.getMessage().lower()
            or 'cap' in r.getMessage().lower()
            for r in caplog.records if r.levelno >= logging.WARNING
        )


# ---------------------------------------------------------------------- #
# 7. Append failure swallowed                                            #
# ---------------------------------------------------------------------- #

class TestAppendFailureSwallowed:
    @pytest.mark.asyncio
    async def test_log_append_exception_does_not_break_retrieval(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        memories = _make_memories(3)
        _patch_paths(retriever, memories, path_type='slow')

        log = _open_log(tmp_path)
        # Force append() to blow up.
        def _boom(_trace):
            raise IOError('disk on fire')
        log.append = _boom  # type: ignore[assignment]
        retriever.attach_ranking_trace_log(log)

        # Retrieval still succeeds.
        result = await retriever.retrieve(query='q', k=2)
        assert len(result.memories) == 3


# ---------------------------------------------------------------------- #
# 8. Attach / detach                                                     #
# ---------------------------------------------------------------------- #

class TestAttachDetach:
    def test_detach_clears_log(self, tmp_path: Path) -> None:
        retriever = _make_retriever()
        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)
        assert getattr(retriever, '_ranking_trace_log', None) is log
        retriever.detach_ranking_trace_log()
        assert getattr(retriever, '_ranking_trace_log', None) is None

    @pytest.mark.asyncio
    async def test_post_detach_no_trace_emitted(
        self, monkeypatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        retriever = _make_retriever()
        _patch_paths(retriever, _make_memories(2), path_type='slow')

        log = _open_log(tmp_path)
        retriever.attach_ranking_trace_log(log)
        retriever.detach_ranking_trace_log()
        log.close()

        await retriever.retrieve(query='q', k=2)

        # Log was detached BEFORE retrieve, nothing should be on disk.
        assert _read_records(tmp_path / 'retrieval_traces') == []
