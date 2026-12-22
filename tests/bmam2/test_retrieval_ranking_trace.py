"""Phase 4.6-a — RetrievalRankingTrace schema + log contract tests.

Schema-only tests for the per-retrieval-call ranking trace. No
hook into ``BrainInspiredRetrieval`` (4.6-b), no comparator
(4.6-c), no diagnostic run (4.6-d).

Locked vocabulary per
``docs/bmam-2/04-retrieval-ranking-trace.md`` §2, §4, §5, §6:

  - ``CandidateRecord`` carries opaque per-memory ranking
    metadata only — ``memory_id``, ``source``, scores,
    ``rank_position`` (>= 0), ``selected`` (bool),
    ``tie_break_key`` (optional). No memory text.

  - ``RetrievalRankingTrace`` carries per-call shape:
    ``request_id`` / ``plan_id`` link back to the existing
    Phase 3.1 + 4.1 logs; ``query_sha256`` is exactly 16 chars
    (locked truncation per design §5); ``k_requested`` and
    ``k_returned`` are non-negative; ``candidates`` is capped
    at 50 (``CANDIDATE_CAP``); ``selected_top_k`` only
    references memory_ids that appear in ``candidates``;
    ``rerank_used`` is bool; ``fast_path`` is bool.

  - **Privacy contract**: no field stores raw query text or
    memory content. Pinned by an explicit field-set assertion.

  - Env gate ``BMAM2_RETRIEVAL_TRACE`` mirrors the
    ``BMAM2_PLASTICITY_STRICT`` / ``BMAM2_PIN_EMBEDDING_CACHE``
    convention: only literal ``'1'`` after ``.strip()`` enables.

  - Log layout::

        <root>/<YYYY-MM-DD>/retrieval_traces.jsonl

    where ``<root>`` is the per-scope retrieval_traces dir.
    Same per-day mirroring as ``RoutePlanLog`` /
    ``ExecutionTraceLog``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest


from src.coordination.retrieval_ranking_trace import (   # red until 4.6-a ships
    CANDIDATE_CAP,
    QUERY_SHA256_TRUNCATE,
    RETRIEVAL_TRACE_ENV,
    RETRIEVAL_TRACE_SCHEMA_VERSION,
    CandidateRecord,
    RetrievalRankingTrace,
    RetrievalRankingTraceLog,
    is_retrieval_trace_enabled,
    truncate_query_sha256,
)


# --------------------------------------------------------------------- #
# Helpers / fixtures                                                    #
# --------------------------------------------------------------------- #

class _FakeClock:
    def __init__(self, now: datetime):
        self._now = now

    def __call__(self) -> datetime:
        return self._now


_FIXED_DAY = datetime(2026, 5, 6, 12, 0, 0, tzinfo=timezone.utc)


def _candidate(
    *,
    memory_id: str = 'mem_1',
    source: str = 'semantic',
    rank_position: int = 0,
    raw_score: float = 0.9,
    normalized_score: float = 0.9,
    selected: bool = True,
    tie_break_key: str = 'mem_1',
) -> CandidateRecord:
    return CandidateRecord(
        memory_id=memory_id,
        source=source,
        rank_position=rank_position,
        raw_score=raw_score,
        normalized_score=normalized_score,
        selected=selected,
        tie_break_key=tie_break_key,
    )


def _trace(
    *,
    request_id: str = 'req_test_001',
    plan_id: str = 'plan_test_001',
    scope: str = 'default',
    captured_at: float = 1.0,
    query_sha256: str = 'abcdef0123456789',  # 16 chars
    k_requested: int = 5,
    k_returned: int = 5,
    fast_path: bool = False,
    rerank_used: bool = False,
    candidates: List[CandidateRecord] = None,
    selected_top_k: List[str] = None,
) -> RetrievalRankingTrace:
    if candidates is None:
        candidates = [
            _candidate(memory_id=f'mem_{i}',
                       rank_position=i, selected=(i < 3))
            for i in range(5)
        ]
    if selected_top_k is None:
        selected_top_k = [c.memory_id for c in candidates if c.selected]
    return RetrievalRankingTrace(
        schema_version=RETRIEVAL_TRACE_SCHEMA_VERSION,
        request_id=request_id,
        plan_id=plan_id,
        scope=scope,
        captured_at=captured_at,
        query_sha256=query_sha256,
        k_requested=k_requested,
        k_returned=k_returned,
        fast_path=fast_path,
        rerank_used=rerank_used,
        candidates=candidates,
        selected_top_k=selected_top_k,
    )


# --------------------------------------------------------------------- #
# 1. Constants                                                          #
# --------------------------------------------------------------------- #

class TestConstants:
    def test_env_var_name_locked(self) -> None:
        assert RETRIEVAL_TRACE_ENV == 'BMAM2_RETRIEVAL_TRACE'

    def test_candidate_cap_locked(self) -> None:
        # Per design §5: top-50 candidates per query.
        assert CANDIDATE_CAP == 50

    def test_query_sha256_truncate_locked(self) -> None:
        # Per design §5: 16-char prefix of sha256 — identity for
        # grouping, not reversible.
        assert QUERY_SHA256_TRUNCATE == 16

    def test_schema_version_is_one(self) -> None:
        assert RETRIEVAL_TRACE_SCHEMA_VERSION == 1


# --------------------------------------------------------------------- #
# 2. Env gate                                                           #
# --------------------------------------------------------------------- #

class TestEnvGate:
    def test_unset_disables(self, monkeypatch) -> None:
        monkeypatch.delenv(RETRIEVAL_TRACE_ENV, raising=False)
        assert is_retrieval_trace_enabled() is False

    def test_value_one_enables(self, monkeypatch) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, '1')
        assert is_retrieval_trace_enabled() is True

    @pytest.mark.parametrize('value', [
        '', '0', 'false', 'no', 'off',
        'true', 'yes', 'on', 'random',
    ])
    def test_only_strict_one_enables(
        self, monkeypatch, value: str,
    ) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, value)
        expected = value == '1'
        assert is_retrieval_trace_enabled() is expected

    def test_whitespace_stripped(self, monkeypatch) -> None:
        monkeypatch.setenv(RETRIEVAL_TRACE_ENV, ' 1 ')
        assert is_retrieval_trace_enabled() is True


# --------------------------------------------------------------------- #
# 3. truncate_query_sha256 helper                                       #
# --------------------------------------------------------------------- #

class TestTruncateQuerySha256:
    def test_returns_16_char_prefix_of_full_sha256(self) -> None:
        out = truncate_query_sha256('hello world')
        full = hashlib.sha256(b'hello world').hexdigest()
        assert out == full[:QUERY_SHA256_TRUNCATE]
        assert len(out) == 16

    def test_stable_across_calls(self) -> None:
        a = truncate_query_sha256('same query')
        b = truncate_query_sha256('same query')
        assert a == b

    def test_distinct_for_distinct_queries(self) -> None:
        a = truncate_query_sha256('alpha')
        b = truncate_query_sha256('beta')
        assert a != b

    def test_unicode_query_handled(self) -> None:
        # Whatever the encoding, the function must not raise on
        # non-ASCII; output is 16 lowercase-hex chars.
        out = truncate_query_sha256('你好世界')
        assert re.match(r'^[0-9a-f]{16}$', out)


# --------------------------------------------------------------------- #
# 4. CandidateRecord shape                                              #
# --------------------------------------------------------------------- #

class TestCandidateRecordShape:
    def test_locked_fields(self) -> None:
        c = _candidate()
        for k in ('memory_id', 'source', 'rank_position',
                  'raw_score', 'normalized_score', 'selected',
                  'tie_break_key'):
            assert hasattr(c, k), f'CandidateRecord missing field {k!r}'

    def test_frozen(self) -> None:
        c = _candidate()
        with pytest.raises(FrozenInstanceError):
            c.rank_position = 99  # type: ignore[misc]

    def test_memory_id_required_non_empty(self) -> None:
        with pytest.raises(ValueError):
            CandidateRecord(
                memory_id='',  # ← empty
                source='semantic',
                rank_position=0,
                raw_score=0.5,
                normalized_score=0.5,
                selected=False,
                tie_break_key=None,
            )

    def test_source_required_non_empty(self) -> None:
        with pytest.raises(ValueError):
            CandidateRecord(
                memory_id='mem_1',
                source='',  # ← empty
                rank_position=0,
                raw_score=0.5,
                normalized_score=0.5,
                selected=False,
                tie_break_key=None,
            )

    def test_rank_position_must_be_non_negative(self) -> None:
        with pytest.raises(ValueError):
            CandidateRecord(
                memory_id='mem_1',
                source='semantic',
                rank_position=-1,   # ← negative
                raw_score=0.5,
                normalized_score=0.5,
                selected=False,
                tie_break_key=None,
            )

    def test_scores_can_be_none(self) -> None:
        # Optional floats — useful for sources that don't expose a
        # comparable score (e.g. KG triple ⇒ no similarity).
        c = CandidateRecord(
            memory_id='mem_1',
            source='kg',
            rank_position=0,
            raw_score=None,
            normalized_score=None,
            selected=True,
            tie_break_key=None,
        )
        assert c.raw_score is None
        assert c.normalized_score is None

    def test_selected_must_be_bool(self) -> None:
        with pytest.raises((TypeError, ValueError)):
            CandidateRecord(
                memory_id='mem_1',
                source='semantic',
                rank_position=0,
                raw_score=0.5,
                normalized_score=0.5,
                selected='yes',  # ← str, not bool
                tie_break_key=None,
            )

    def test_tie_break_key_can_be_none(self) -> None:
        c = CandidateRecord(
            memory_id='mem_1', source='semantic',
            rank_position=0, raw_score=0.5,
            normalized_score=0.5, selected=False,
            tie_break_key=None,
        )
        assert c.tie_break_key is None

    def test_no_memory_text_field(self) -> None:
        # Privacy contract from design §6 — locked field set has
        # NO memory text or content. Future scope expansion that
        # adds such a field is an explicit privacy decision, not
        # a quiet schema bump.
        c = _candidate()
        forbidden = {'memory_text', 'content', 'text', 'body', 'snippet'}
        for f in forbidden:
            assert not hasattr(c, f), (
                f'CandidateRecord must NOT carry {f!r} (privacy contract)'
            )


# --------------------------------------------------------------------- #
# 5. RetrievalRankingTrace shape                                        #
# --------------------------------------------------------------------- #

class TestRetrievalRankingTraceShape:
    def test_locked_top_level_fields(self) -> None:
        r = _trace()
        for k in ('schema_version', 'request_id', 'plan_id',
                  'scope', 'captured_at', 'query_sha256',
                  'k_requested', 'k_returned', 'fast_path',
                  'rerank_used', 'candidates', 'selected_top_k'):
            assert hasattr(r, k), f'RetrievalRankingTrace missing field {k!r}'

    def test_frozen(self) -> None:
        r = _trace()
        with pytest.raises(FrozenInstanceError):
            r.k_requested = 99  # type: ignore[misc]

    def test_no_query_text_field(self) -> None:
        # Privacy: the query is NEVER stored as text, only as
        # the truncated sha256.
        r = _trace()
        forbidden = {'query', 'query_text', 'raw_query',
                     'memory_text', 'content'}
        for f in forbidden:
            assert not hasattr(r, f), (
                f'RetrievalRankingTrace must NOT carry {f!r} '
                f'(privacy contract)'
            )

    def test_query_sha256_must_be_exactly_16_chars(self) -> None:
        # Length is locked at QUERY_SHA256_TRUNCATE; longer or
        # shorter inputs are caller errors, not silently
        # truncated by the dataclass.
        with pytest.raises(ValueError):
            _trace(query_sha256='abc')             # too short
        with pytest.raises(ValueError):
            _trace(query_sha256='a' * 64)          # full sha256
        # Lowercase-hex only.
        with pytest.raises(ValueError):
            _trace(query_sha256='ZZZZZZZZZZZZZZZZ')

    def test_k_requested_non_negative(self) -> None:
        with pytest.raises(ValueError):
            _trace(k_requested=-1)

    def test_k_returned_non_negative(self) -> None:
        with pytest.raises(ValueError):
            _trace(k_returned=-1)

    def test_candidates_capped_at_50(self) -> None:
        # CANDIDATE_CAP enforced at construction. A caller that
        # somehow assembled 51 records gets a loud error — no
        # silent truncation.
        too_many = [
            _candidate(memory_id=f'mem_{i}', rank_position=i)
            for i in range(51)
        ]
        with pytest.raises(ValueError):
            _trace(candidates=too_many)

    def test_candidates_at_cap_boundary_ok(self) -> None:
        # Exactly 50 is fine; 51 is not.
        right_at_cap = [
            _candidate(memory_id=f'mem_{i}',
                       rank_position=i, selected=(i < 5))
            for i in range(CANDIDATE_CAP)
        ]
        r = _trace(candidates=right_at_cap,
                   selected_top_k=[f'mem_{i}' for i in range(5)])
        assert len(r.candidates) == CANDIDATE_CAP

    def test_selected_top_k_must_be_subset_of_candidates(self) -> None:
        # selected_top_k references a memory_id that's NOT in
        # candidates → ValueError. Pinning structural integrity.
        cs = [_candidate(memory_id=f'mem_{i}',
                         rank_position=i, selected=(i < 2))
              for i in range(3)]
        with pytest.raises(ValueError):
            _trace(
                candidates=cs,
                selected_top_k=['mem_0', 'mem_1', 'phantom'],
            )

    def test_selected_top_k_can_be_empty(self) -> None:
        # Fast-path or zero-result retrieval: candidates can be
        # populated with selected=False, and selected_top_k may
        # be empty. (k_returned is then 0.)
        cs = [_candidate(memory_id='mem_x', rank_position=0,
                         selected=False)]
        r = _trace(
            candidates=cs,
            selected_top_k=[],
            k_returned=0,
        )
        assert r.selected_top_k == []


# --------------------------------------------------------------------- #
# 6. JSON round-trip                                                    #
# --------------------------------------------------------------------- #

class TestJSONRoundTrip:
    def test_to_dict_round_trip(self) -> None:
        r = _trace()
        d = r.to_dict()
        r2 = RetrievalRankingTrace.from_dict(d)
        assert r2 == r

    def test_to_jsonl_canonical(self) -> None:
        r = _trace()
        line = r.to_jsonl()
        assert '\n' not in line
        parsed = json.loads(line)
        # Top-level keys sorted (canonical JSON).
        keys = list(parsed.keys())
        assert keys == sorted(keys)

    def test_to_jsonl_byte_stable(self) -> None:
        r = _trace()
        a = r.to_jsonl()
        b = r.to_jsonl()
        assert a == b

    def test_from_dict_handles_optional_score_none(self) -> None:
        r = _trace(candidates=[CandidateRecord(
            memory_id='mem_kg', source='kg', rank_position=0,
            raw_score=None, normalized_score=None,
            selected=False, tie_break_key=None,
        )], selected_top_k=[])
        line = r.to_jsonl()
        decoded = json.loads(line)
        recovered = RetrievalRankingTrace.from_dict(decoded)
        assert recovered.candidates[0].raw_score is None
        assert recovered.candidates[0].normalized_score is None
        assert recovered.candidates[0].tie_break_key is None


# --------------------------------------------------------------------- #
# 7. RetrievalRankingTraceLog                                           #
# --------------------------------------------------------------------- #

class TestRetrievalRankingTraceLog:
    def test_current_path_layout(self, tmp_path: Path) -> None:
        root = tmp_path / 'retrieval_traces'
        log = RetrievalRankingTraceLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        assert log.current_path() == (
            root / '2026-05-06' / 'retrieval_traces.jsonl'
        )

    def test_append_flush_close(self, tmp_path: Path) -> None:
        root = tmp_path / 'retrieval_traces'
        log = RetrievalRankingTraceLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        r = _trace()
        log.append(r)
        log.flush()
        log.close()

        assert not log.is_open
        path = root / '2026-05-06' / 'retrieval_traces.jsonl'
        assert path.is_file()
        lines = path.read_text(encoding='utf-8').splitlines()
        assert len(lines) == 1
        recovered = RetrievalRankingTrace.from_dict(
            json.loads(lines[0]),
        )
        assert recovered == r

    def test_close_idempotent(self, tmp_path: Path) -> None:
        log = RetrievalRankingTraceLog(
            tmp_path / 'retrieval_traces', scope='default',
            clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        log.close()  # must not raise

    def test_append_after_close_raises(self, tmp_path: Path) -> None:
        log = RetrievalRankingTraceLog(
            tmp_path / 'retrieval_traces', scope='default',
            clock=_FakeClock(_FIXED_DAY),
        )
        log.close()
        with pytest.raises(RuntimeError):
            log.append(_trace())

    def test_read_all_returns_appended_records(
        self, tmp_path: Path,
    ) -> None:
        root = tmp_path / 'retrieval_traces'
        log = RetrievalRankingTraceLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        log.append(_trace(request_id='r1', plan_id='p1'))
        log.append(_trace(request_id='r2', plan_id='p2'))
        log.flush()
        log.close()

        log2 = RetrievalRankingTraceLog(
            root, scope='default', clock=_FakeClock(_FIXED_DAY),
        )
        records = log2.read_all()
        assert len(records) == 2
        assert records[0].request_id == 'r1'
        assert records[1].request_id == 'r2'

    def test_malformed_line_skipped(self, tmp_path: Path) -> None:
        # Same defensive-read contract as RoutePlanLog: one bad
        # line shouldn't poison the rest.
        root = tmp_path / 'retrieval_traces' / '2026-05-06'
        root.mkdir(parents=True)
        f = root / 'retrieval_traces.jsonl'
        good = _trace(request_id='r_good', plan_id='p_good')
        f.write_text(
            good.to_jsonl() + '\n' + 'not-json-at-all\n',
            encoding='utf-8',
        )
        log = RetrievalRankingTraceLog(
            root.parent, scope='default',
            clock=_FakeClock(_FIXED_DAY),
        )
        records = log.read_all()
        assert len(records) == 1
        assert records[0].request_id == 'r_good'
