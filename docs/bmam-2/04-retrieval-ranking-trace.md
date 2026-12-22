# Phase 4.6 — retrieval ranking trace

> Status: design  •  Branch: `bmam-2`
> Predecessors: `04-replay-gate-fourth-run.md`,
> `04-embedding-cache-pinning.md`, `99-checkpoint-review.md`.
> Purpose: lock 8 decisions before any 4.6 code lands. Short by
> design — the surrounding substrate (Phase 4 gate, Phase 6
> isolation) is settled, so 4.6 only adds passive
> instrumentation.

## Why this phase exists

Phase 4.5-d (run 5) closed Phase 4 with the gate passing at
the 0.10 divergence threshold under file + cache pinning. But
the depth metric `jaccard_mean = 0.67` revealed a residual:
8 of 10 plans land in the 0.5-0.85 Jaccard band with 1-3 IDs
differing per replay. With memory + cache pinned, those deltas
cannot be explained by store drift. They have to come from
retrieval ranking — score ties, ordering, or the LLM reranker.

Phase 4.6 instruments the retrieval pipeline so we can answer:
**given two replays of the same query against pinned state,
what's actually different in the ranking?**

This is **diagnostic instrumentation, not architecture**. The
substrate stays untouched.

## Eight locks

### 1. Target

What 4.6 explains: **why `retrieved_memory_ids` differs across
replays of the same plan when source memory + embedding cache
are pinned**.

Out of scope:
  - Why the LLM reranker picks different ordering across calls
    (LLM-bounded — Phase 4.6 records the divergence as a
    classification, doesn't try to fix it).
  - Why answer synthesis differs (Phase 5+ concern; orthogonal).
  - Performance tuning of retrieval (orthogonal).

### 2. Trace scope — locked record fields

Per-request, per-retrieval-call, one structured record:

```python
RetrievalRankingTrace:
    request_id:        str       # links to ExecutionTrace
    plan_id:           str       # links to SchedulerPlan
    scope:             str
    captured_at:       float
    query_sha256:      str       # NOT the raw query; just identity
    k_requested:       int       # the k= param
    k_returned:        int       # actual top-k size
    fast_path:         bool      # FastPathDetector verdict
    candidates:        List[CandidateRecord]
    selected_top_k:    List[str]  # memory_ids in final order
    rerank_used:       bool       # did LLM rerank fire?

CandidateRecord:
    memory_id:        str        # candidate's id
    source:           str        # 'semantic' | 'keyword' | 'temporal'
                                 # | 'kg' | etc — retrieval_strategy tag
    raw_score:        float      # pre-norm similarity
    normalized_score: float      # post any scaling
    tie_break_key:    str        # the secondary sort key — see §3
    selected:         bool       # made it into top_k
    rank_position:    int        # 0-indexed final position; -1 if dropped
```

**Capacity cap (§5)**: `candidates` truncated to top-50 by
``raw_score`` to bound disk + memory cost.

### 3. Hook points — v1 locks ONE

Surveyed:
  - `BrainInspiredCoordinator.brain_retrieve` — top-level entry
    from `_process_user_input_impl`.
  - `BrainInspiredCoordinator.smart_retrieve` — fallback path.
  - `BrainInspiredRetrieval.retrieve` — public entry of the
    brain-inspired pipeline (line ~881 in
    `brain_retrieval_integration.py`).
  - `BrainInspiredRetrieval._slow_path_retrieval` — production
    slow path. Sees full candidate set.
  - `BrainInspiredRetrieval._enhanced_initial_retrieval` —
    multi-strategy combiner; tags each memory with
    ``retrieval_strategy``.
  - `BrainInspiredRetrieval._llm_rerank` — LLM-bounded; do NOT
    instrument inside (it's the classification target, not
    the ranking decision we're tracing).

**v1 hook (locked): `BrainInspiredRetrieval.retrieve`.**

Why:
  - It's the public entry that returns the final ranked list
    used by the coordinator.
  - Inside it, both `_enhanced_initial_retrieval` (candidates)
    and `_slow_path_retrieval` (rerank-or-not) are reachable.
  - One hook captures both pre-rerank candidates AND
    post-rerank selection in a single record.
  - The fast-path branch (FastPathDetector) is also visible at
    this level — important because fast-path skips most of
    ranking, and we want to know which path fired.

`brain_retrieve` is too high (wraps fallbacks);
`_slow_path_retrieval` is too low (misses fast-path). The
public `retrieve` entry is the right granularity.

**4.6-b instruments only this one method.** No other hooks
ship in v1. If `_llm_rerank` needs separate accounting later,
that's a 4.6+ extension.

### 4. Storage layout

Per-scope, per-day JSONL — same shape as every other Phase
3/4 log:

```
data/<scope>/retrieval_traces/<YYYY-MM-DD>/retrieval_traces.jsonl
```

`request_id` AND `plan_id` are both on the record so:
  - Replay tooling can join on `request_id` (matches trace +
    plan).
  - Per-plan diagnostic queries can filter by `plan_id` directly.

The log opens in `attach_state` alongside the other logs;
closes in `stop()`. Same passive-observer contract as the
trace / signal / application logs from Phase 3 — emit failure
swallowed, never breaks the request.

### 5. Cost — env-gated, capped, capped, capped

**Env gate (locked)**: `BMAM2_RETRIEVAL_TRACE`. Default OFF.
Strict equality with `'1'` after `.strip()` — same convention
as `BMAM2_PLASTICITY_STRICT` (Phase 3.3) and
`BMAM2_PIN_EMBEDDING_CACHE` (Phase 4.5).

Why opt-in:
  - Per-request capture writes ~50 candidate records ≈ a few
    KB. At 100 req/day that's ~MB/day — small. But default-on
    instrumentation has a way of becoming unmaintained
    instrumentation.
  - Phase 4.5's cache pin is also opt-in; this matches the
    pattern.

**Caps (locked)**:
  - `CANDIDATE_CAP = 50` — only the top-50-by-raw-score
    candidates make it into the record. Beyond that, retrieval
    has already discarded them; tracing them is noise.
  - `QUERY_SHA256_TRUNCATE = 16` — store only the first 16
    chars of the query hash. Identity for grouping; not
    reversible.
  - **No latency cap.** Capture inside `retrieve` is in-memory
    list manipulation — microseconds. If the cap ever matters,
    that's a different bug.

### 6. Privacy / size

**Memory text is NOT recorded by default.** The record carries:
  - `memory_id` — opaque identifier
  - `score` (raw + normalized)
  - `source` (strategy tag)
  - `tie_break_key`

NOT recorded:
  - Memory content (could contain PII)
  - Query text (the sha256 prefix is enough for grouping)
  - User identifiers (trace already has those if needed)

Why: the trace's job is to explain ranking divergence, not to
preserve content for content-level analysis. If a future phase
needs content (e.g. content-aware reranking analysis), that's
a deliberate scope expansion with separate consent.

### 7. Replay comparator

Per-request comparison between original and replay's
`RetrievalRankingTrace` records. Output: `RankingDiff` (Phase
4.6-c), structurally similar to ReplayDiff but ranking-specific.

Locked vocabulary:

  - **`candidate_overlap`**: `|orig_candidates ∩ replay_candidates| /
    |orig_candidates ∪ replay_candidates|`. Set-Jaccard over
    the candidate ID set. **If this is 1.0, retrieval saw the
    same memories**; any divergence below means store-pinning
    is incomplete OR the retriever's pre-rerank candidate
    selection is non-deterministic.
  - **`score_delta`**: per-shared-candidate, `|orig_score -
    replay_score|`. Mean and max. **If the same memory has
    different raw_scores, embedding pin is incomplete OR
    similarity computation has float-noise.**
  - **`tie_break_divergence`**: count of candidates whose final
    `rank_position` differs but `normalized_score` is within
    `1e-6` of another candidate's. **These are score-tie cases;
    deterministic tie-break would close them.**
  - **`selected_top_k_divergence`**: ordered-list edit distance
    between `orig.selected_top_k` and `replay.selected_top_k`.
    **The metric replay-gate already measures (Jaccard at
    Phase 4.4-e) is derived from this — but here we see the
    full ranking, not just the membership set.**

The comparator surfaces all four; the diagnosis flow (§8) tells
you which to act on.

### 8. Stop-condition / diagnosis flow

Read the `RankingDiff` and classify:

  - **`tie_break_divergence` dominates** → fix tie-break
    determinism in the retrieval ranker (sort by `(-score,
    memory_id)` instead of relying on sort stability over
    a Python list whose construction order varies). One-line
    code change in 4.6+ if confirmed.
  - **`candidate_overlap` < 0.95 AND `score_delta` ~ 0** →
    candidate selection is non-deterministic (e.g. iteration
    order of a dict). 4.6+ traces the candidate-collection
    code paths.
  - **`score_delta` > epsilon despite candidates matching** →
    embedding pin is incomplete OR the similarity function has
    float-non-determinism. Inspect 4.5-c override for missed
    paths.
  - **`selected_top_k_divergence` > 0 with `rerank_used=True`
    AND the above three are clean** → **classify as LLM-bounded
    non-determinism**. The LLM reranker is the cliff Phase 4
    explicitly didn't gate on. Don't fix in 4.6.

If all four classifications fire on different plans, the
honest summary is: "the residual is heterogeneous; pick one
class and address that one." That's a Phase 4.7 question, not
4.6.

## Implementation order — locked

```
4.6-a  src/coordination/retrieval_trace.py   schema + log
       tests/bmam2/test_retrieval_trace_schema.py
       Mirror RoutePlanLog shape; no hook yet.

4.6-b  Hook BrainInspiredRetrieval.retrieve   passive — env-gated
       env-gated capture                       capture; emit on
                                               attach_state-bound log.
                                               Tests pin emit-on-call,
                                               no-op when env unset.

4.6-c  ranking_diff(original, replay) -> RankingDiff
       tests pin: candidate_overlap,
                  score_delta mean/max,
                  tie_break_divergence,
                  selected_top_k_divergence.
       NO executor integration in 4.6-c — comparator is a pure
       function over two on-disk traces.

4.6-d  rerun replay gate cohort with
       BMAM2_RETRIEVAL_TRACE=1; produce one diagnostic note
       (docs/bmam-2/04-retrieval-ranking-first-run.md) that
       runs the four-class diagnosis on the bottom-tail plans.
```

## Acceptance — structural, not behavioural

A 4.6-a commit is acceptable when:

  1. `RetrievalRankingTrace` + `CandidateRecord` dataclasses
     ship with JSONL round-trip.
  2. `RetrievalRankingTraceLog` mirrors RoutePlanLog shape.
  3. No coordinator changes.

A 4.6-b commit:

  4. `BrainInspiredRetrieval.retrieve` emits one trace per call
     when `BMAM2_RETRIEVAL_TRACE=1`. No-op when unset.
  5. Coordinator opens the log in `attach_state`, closes in
     `stop()`. Failure swallowed.

A 4.6-c commit:

  6. `ranking_diff(orig_record, replay_record) -> RankingDiff`
     is a pure function. Tests over hand-crafted records.
  7. The four locked metrics are populated correctly; tests
     pin each independently.

A 4.6-d run:

  8. The cohort that produced `04-replay-gate-fourth-run.md` is
     re-run with the trace env enabled. Per-plan classification
     across the four diagnostic categories goes into the new
     run note. Stop-condition fires per §8.

## Decision gate before opening 4.6-a

Stop and re-evaluate if:

  - `BrainInspiredRetrieval.retrieve`'s candidate-list shape is
    not stable across the production call sites (e.g. the dict
    keys differ between fast and slow paths). If so, the v1
    hook may need to be `_enhanced_initial_retrieval` instead;
    re-pick before any code lands.
  - The candidate count per query routinely exceeds 50 in
    production (`CANDIDATE_CAP` is silently cutting off real
    signal). Audit live traffic first if uncertain.
  - The privacy contract (no memory text) blocks downstream
    diagnosis. If the four diagnostic categories require
    content, re-decide §6 with explicit reasoning.

## Non-goals — explicit

  - **Fix any ranking divergence in 4.6.** This phase only
    explains. The fix (deterministic tie-break, missed cache
    paths, etc.) lands in a follow-up if and only if the
    classification points to one.
  - **Trace LLM rerank internals.** The LLM call is the cliff;
    we record `rerank_used: bool` and that's it.
  - **Trace answer synthesis.** Different concern.
  - **Performance optimization.** Capture is microseconds; if
    it ever becomes measurable, that's a separate phase.
  - **Enable by default.** Stays opt-in. The trace's value is
    diagnostic, not continuous.

## Strategic anchor

Phase 4 closed with the gate passing but with a measured
residual the substrate can't explain on its own. Phase 4.6
adds passive instrumentation to identify which class of
divergence drives the residual — the only remaining question
the bmam-2 substrate work has left.

Phase 5.6 (more views), Phase 3.4 (LearnableRouter), and
larger product work all stay parked per the checkpoint
review's stop-condition discipline.
