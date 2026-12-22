"""BMAM-2 Phase 4.6-a — RetrievalRankingTrace schema + log.

Schema-only foundation for Phase 4.6 retrieval ranking
diagnostics. No hook into ``BrainInspiredRetrieval`` (4.6-b),
no comparator (4.6-c), no diagnostic run (4.6-d).

Locked vocabulary per
``docs/bmam-2/04-retrieval-ranking-trace.md``:

  - **Privacy contract (§6)**: this trace records ranking
    metadata ONLY — memory_ids, scores, source tags, tie-break
    keys. NO raw query text. NO memory content. The query is
    stored as a 16-char SHA256 prefix, suitable for grouping
    but NOT reversible.

  - **Capacity cap (§5)**: ``CANDIDATE_CAP = 50`` candidates
    per record. The dataclass refuses construction beyond that
    — no silent truncation; loud caller error if violated.

  - **Env gate (§5)**: ``BMAM2_RETRIEVAL_TRACE``. Default OFF.
    Strict equality with ``'1'`` after ``.strip()`` — same
    convention as ``BMAM2_PLASTICITY_STRICT``,
    ``BMAM2_PIN_EMBEDDING_CACHE``.

  - **Log layout (§4)**: per-scope, per-day JSONL at
    ``<root>/<YYYY-MM-DD>/retrieval_traces.jsonl``. Mirrors
    Phase 4.1 ``RoutePlanLog``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


logger = logging.getLogger(__name__)


RETRIEVAL_TRACE_SCHEMA_VERSION: int = 1


# --------------------------------------------------------------------- #
# Constants                                                             #
# --------------------------------------------------------------------- #

# Env gate. Default OFF — see "Cost" lock in the design doc.
RETRIEVAL_TRACE_ENV: str = 'BMAM2_RETRIEVAL_TRACE'


# Per-record candidate cap. Beyond this, retrieval has already
# discarded them; tracing them is noise. The dataclass enforces
# the cap at construction time.
CANDIDATE_CAP: int = 50


# Truncation length for the query SHA256 stored on each trace.
# Identity-for-grouping; NOT reversible.
QUERY_SHA256_TRUNCATE: int = 16


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        default=str,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def is_retrieval_trace_enabled() -> bool:
    """Mirror of ``is_embedding_cache_pinning_enabled`` semantics:
    only the literal string ``'1'`` (after ``.strip()``) enables.
    """
    raw = os.getenv(RETRIEVAL_TRACE_ENV, '').strip()
    return raw == '1'


def truncate_query_sha256(query: str) -> str:
    """Compute a stable, non-reversible 16-char identity for a
    query string. Used by the 4.6-b hook when constructing a
    trace record.
    """
    full = hashlib.sha256(query.encode('utf-8')).hexdigest()
    return full[:QUERY_SHA256_TRUNCATE]


# --------------------------------------------------------------------- #
# Validation                                                            #
# --------------------------------------------------------------------- #

_QUERY_SHA256_RE = re.compile(
    r'^[0-9a-f]{' + str(QUERY_SHA256_TRUNCATE) + r'}$'
)


# --------------------------------------------------------------------- #
# CandidateRecord                                                       #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class CandidateRecord:
    """One candidate's ranking metadata.

    Locked field set (privacy contract — design §6):

      ``memory_id``        — opaque candidate id (required)
      ``source``           — retrieval-strategy tag (required)
      ``rank_position``    — 0-indexed position in the candidate
                              list (>= 0). Distinct from
                              "selected" — see ``selected``.
      ``raw_score``        — pre-norm similarity (Optional[float])
      ``normalized_score`` — post-norm similarity (Optional[float])
      ``selected``         — made it into the final top-k (bool)
      ``tie_break_key``    — secondary sort key when scores tie
                              (Optional[str])

    No memory content / text / snippet field exists. Adding one
    is a deliberate privacy decision, not a quiet schema bump.
    """
    memory_id:        str
    source:           str
    rank_position:    int
    raw_score:        Optional[float]
    normalized_score: Optional[float]
    selected:         bool
    tie_break_key:    Optional[str]

    def __post_init__(self) -> None:
        if not isinstance(self.memory_id, str) or not self.memory_id:
            raise ValueError(
                f'memory_id must be a non-empty str, got {self.memory_id!r}'
            )
        if not isinstance(self.source, str) or not self.source:
            raise ValueError(
                f'source must be a non-empty str, got {self.source!r}'
            )
        if not isinstance(self.rank_position, int) \
                or self.rank_position < 0:
            raise ValueError(
                f'rank_position must be a non-negative int, '
                f'got {self.rank_position!r}'
            )
        # bool is a subclass of int — exclude it from numeric check.
        for fname, fval in (
            ('raw_score', self.raw_score),
            ('normalized_score', self.normalized_score),
        ):
            if fval is None:
                continue
            if isinstance(fval, bool) or not isinstance(fval, (int, float)):
                raise ValueError(
                    f'{fname} must be a number or None, got {fval!r}'
                )
        # Strict bool check (not just truthy) — guards against
        # 'yes' / 1 / etc. silently accepted.
        if not isinstance(self.selected, bool):
            raise TypeError(
                f'selected must be bool, got {type(self.selected).__name__}'
            )
        if self.tie_break_key is not None and \
                not isinstance(self.tie_break_key, str):
            raise ValueError(
                f'tie_break_key must be str or None, got {self.tie_break_key!r}'
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            'memory_id':        self.memory_id,
            'normalized_score': self.normalized_score,
            'rank_position':    self.rank_position,
            'raw_score':        self.raw_score,
            'selected':         self.selected,
            'source':           self.source,
            'tie_break_key':    self.tie_break_key,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'CandidateRecord':
        return cls(
            memory_id=d['memory_id'],
            source=d['source'],
            rank_position=int(d['rank_position']),
            raw_score=(
                float(d['raw_score'])
                if d.get('raw_score') is not None else None
            ),
            normalized_score=(
                float(d['normalized_score'])
                if d.get('normalized_score') is not None else None
            ),
            selected=bool(d['selected']),
            tie_break_key=d.get('tie_break_key'),
        )


# --------------------------------------------------------------------- #
# RetrievalRankingTrace                                                 #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class RetrievalRankingTrace:
    """One trace per retrieval call. Records ranking metadata
    only — see CandidateRecord docstring for the privacy
    contract.

    Linked to the existing Phase 3.1 + 4.1 logs by ``request_id``
    AND ``plan_id`` so post-mortem queries can join either way.
    """
    schema_version:  int
    request_id:      str
    plan_id:         str
    scope:           str
    captured_at:     float
    query_sha256:    str          # exactly QUERY_SHA256_TRUNCATE chars
    k_requested:     int
    k_returned:      int
    fast_path:       bool
    rerank_used:     bool
    candidates:      List[CandidateRecord]
    selected_top_k:  List[str]    # ordered memory_ids; subset of candidates

    def __post_init__(self) -> None:
        for fname, fval in (
            ('request_id', self.request_id),
            ('plan_id',    self.plan_id),
            ('scope',      self.scope),
        ):
            if not isinstance(fval, str) or not fval:
                raise ValueError(
                    f'{fname} must be a non-empty str, got {fval!r}'
                )
        # Locked: query_sha256 is exactly QUERY_SHA256_TRUNCATE
        # lowercase hex chars. Longer or shorter is a caller bug.
        if not isinstance(self.query_sha256, str) \
                or not _QUERY_SHA256_RE.match(self.query_sha256):
            raise ValueError(
                f'query_sha256 must be {QUERY_SHA256_TRUNCATE}-char '
                f'lowercase hex, got {self.query_sha256!r}'
            )
        for fname, fval in (
            ('k_requested', self.k_requested),
            ('k_returned',  self.k_returned),
        ):
            if not isinstance(fval, int) or isinstance(fval, bool) \
                    or fval < 0:
                raise ValueError(
                    f'{fname} must be a non-negative int, got {fval!r}'
                )
        if not isinstance(self.fast_path, bool):
            raise TypeError(
                f'fast_path must be bool, got '
                f'{type(self.fast_path).__name__}'
            )
        if not isinstance(self.rerank_used, bool):
            raise TypeError(
                f'rerank_used must be bool, got '
                f'{type(self.rerank_used).__name__}'
            )
        if len(self.candidates) > CANDIDATE_CAP:
            raise ValueError(
                f'candidates exceeds CANDIDATE_CAP={CANDIDATE_CAP}; '
                f'got {len(self.candidates)}. Truncate caller-side.'
            )
        # Every memory_id in selected_top_k must reference a
        # candidate in the list. Pinning structural integrity so
        # 4.6-c's comparator can rely on the invariant.
        candidate_ids = {c.memory_id for c in self.candidates}
        for mid in self.selected_top_k:
            if not isinstance(mid, str) or not mid:
                raise ValueError(
                    f'selected_top_k entries must be non-empty str, '
                    f'got {mid!r}'
                )
            if mid not in candidate_ids:
                raise ValueError(
                    f'selected_top_k entry {mid!r} not in candidates'
                )

    def to_dict(self) -> Dict[str, Any]:
        return {
            'candidates':      [c.to_dict() for c in self.candidates],
            'captured_at':     self.captured_at,
            'fast_path':       self.fast_path,
            'k_requested':     self.k_requested,
            'k_returned':      self.k_returned,
            'plan_id':         self.plan_id,
            'query_sha256':    self.query_sha256,
            'request_id':      self.request_id,
            'rerank_used':     self.rerank_used,
            'schema_version':  self.schema_version,
            'scope':           self.scope,
            'selected_top_k':  list(self.selected_top_k),
        }

    def to_jsonl(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'RetrievalRankingTrace':
        candidates = [
            CandidateRecord.from_dict(c)
            for c in (d.get('candidates') or [])
        ]
        return cls(
            schema_version=int(d.get(
                'schema_version', RETRIEVAL_TRACE_SCHEMA_VERSION,
            )),
            request_id=str(d['request_id']),
            plan_id=str(d['plan_id']),
            scope=str(d['scope']),
            captured_at=float(d['captured_at']),
            query_sha256=str(d['query_sha256']),
            k_requested=int(d['k_requested']),
            k_returned=int(d['k_returned']),
            fast_path=bool(d['fast_path']),
            rerank_used=bool(d['rerank_used']),
            candidates=candidates,
            selected_top_k=list(d.get('selected_top_k') or []),
        )


# --------------------------------------------------------------------- #
# RetrievalRankingTraceLog                                              #
# --------------------------------------------------------------------- #

class RetrievalRankingTraceLog:
    """Per-scope, per-day append-only JSONL log. Mirrors
    ``RoutePlanLog`` / ``ExecutionTraceLog``.

    Layout::

        <root>/<YYYY-MM-DD>/retrieval_traces.jsonl

    where ``root`` is the per-scope retrieval_traces dir
    (``ScopePathResolver.store_root('retrieval_traces')``).
    """

    def __init__(
        self,
        root: Path,
        *,
        scope: str,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._root = Path(root)
        self._scope = scope
        self._clock = clock or _utc_now
        self._fp = None
        self._current_day: Optional[str] = None
        self._closed = False

    # ----- properties -----

    @property
    def root(self) -> Path:
        return self._root

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def is_open(self) -> bool:
        return not self._closed

    # ----- path resolution -----

    def _today(self) -> str:
        return self._clock().strftime('%Y-%m-%d')

    def current_path(self) -> Path:
        return self._root / self._today() / 'retrieval_traces.jsonl'

    def _ensure_handle_for_today(self) -> None:
        if self._closed:
            raise RuntimeError(
                f'append after close: scope={self._scope!r}'
            )
        today = self._today()
        if self._fp is not None and self._current_day == today:
            return
        if self._fp is not None:
            try:
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None
        path = self._root / today / 'retrieval_traces.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = path.open('a', encoding='utf-8')
        self._current_day = today

    # ----- append / flush / close -----

    def append(self, trace: RetrievalRankingTrace) -> None:
        self._ensure_handle_for_today()
        assert self._fp is not None
        self._fp.write(trace.to_jsonl() + '\n')

    def flush(self) -> None:
        if self._closed or self._fp is None:
            return
        try:
            self._fp.flush()
        except Exception as e:  # noqa: BLE001
            logger.warning(f'retrieval_trace: flush failed: {e}')

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._fp is not None:
                try:
                    self._fp.flush()
                finally:
                    self._fp.close()
        finally:
            self._fp = None
            self._closed = True

    # ----- read -----

    def read_all(self) -> List[RetrievalRankingTrace]:
        if not self._root.exists():
            return []
        out: List[RetrievalRankingTrace] = []
        for day_dir in sorted(
            p for p in self._root.iterdir() if p.is_dir()
        ):
            f = day_dir / 'retrieval_traces.jsonl'
            if not f.is_file():
                continue
            with f.open('r', encoding='utf-8') as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            f'retrieval_trace: skipping malformed '
                            f'line in {f}: {e}'
                        )
                        continue
                    try:
                        out.append(
                            RetrievalRankingTrace.from_dict(d)
                        )
                    except ValueError as e:
                        logger.warning(
                            f'retrieval_trace: skipping invalid '
                            f'record in {f}: {e}'
                        )
                        continue
        return out
