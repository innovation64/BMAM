# Phase 3 — `ExecutionTrace` + `PlasticitySignal` (design)

> Status: design  •  Branch: `bmam-2`
> Predecessors: `00-rfc.md`, `01-lifecycle.md`, `02-memory-event.md`

This document is the contract that Phase 3 tests assert against.
If implementation diverges, update the document — do not let the
contract drift implicitly.

## Goal

Phase 2 established a unified write stream. Phase 3 establishes a
unified **request stream**: every user request emits a structured
trace recording what plan was chosen, what agents were activated,
what memories were retrieved, what answer was produced.

Phase 3 also introduces `PlasticitySignal` — a typed envelope for
plasticity updates that distinguishes the source (user feedback
vs evaluator label vs internal heuristic) and the reliability of
the signal. **Phase 3 only emits plasticity events; it does NOT
let them drive any weight update.** That comes in Phase 3.3.

## Hard boundary — "trace first, plasticity later"

This is the core risk-control principle for Phase 3. State it
explicitly so no later iteration drifts.

```
Phase 3.1: ExecutionTrace passive emission        — observe only
Phase 3.2: PlasticitySignal schema + passive emit — observe only
Phase 3.3: legacy plasticity paths CONSUME signals — first
                                                       behavioural
                                                       change
```

Phases 3.1 and 3.2 do NOT change:
  - routing weights
  - prefrontal feedback weights
  - persona memory updates
  - any retrieval / answer-shaping behaviour

If a test for "no behavioural change" fails during 3.1 or 3.2,
the implementation is wrong, not the test.

## Phase split

  - **3.0 — docs + red tests**
    This document, plus the test files asserting trace schema,
    storage path, request_id propagation, and emit-failure
    swallowing. Tests fail at collection because the trace module
    doesn't exist yet.

  - **3.1 — `ExecutionTrace` passive emission**
    `src/coordination/execution_trace.py` defines the schema and
    the per-request collector. The coordinator's
    `process_user_input` opens a trace at entry, threads it
    through the request via a contextvar, and writes one
    completed trace to the scoped JSONL log on return. No
    behavioural change.

  - **3.2 — `PlasticitySignal` schema + passive emission**
    Same module gains the `PlasticitySignal` dataclass, source
    enum, reliability scaling, and a passive emit surface. The
    existing plasticity sites (LearnableRouter feedback,
    PrefrontalFeedbackSystem, LearningManager.record_*) emit
    `PlasticitySignal` events alongside their existing weight
    updates. Weight updates remain unchanged; signals are
    observation only.

  - **3.3 — legacy plasticity paths CONSUME signals**
    The first behavioural change of Phase 3. Existing plasticity
    paths read `PlasticitySignal` instead of raw confidence /
    heuristic values; the consumer scales delta by `reliability`.
    HEURISTIC-source signals (default, ≤0.3 reliability) produce
    smaller updates than USER- or EVALUATOR-source signals
    (≥0.8). Acceptance: the existing self-eval-driven weight
    drift quiets down measurably; pre-set USER/EVALUATOR signals
    in tests reproduce the prior weight-update magnitude.

## Locked decisions

The following are committed before any code lands. Future tweaks
to these require a design-doc amendment, not an implementation
PR.

  - **request_id**: `uuid4().hex` generated at the entry of
    `process_user_input` (the public API). NOT generated deeper —
    that would split traces across calls.

  - **request_id propagation**: a `contextvars.ContextVar` named
    `_request_trace`. Coroutines spawned during a request
    inherit the same context, so `asyncio.create_task` and
    `asyncio.gather` keep the trace bound. Cross-task spawns
    that escape the request scope (e.g. background loops) do
    NOT inherit a trace — by design.

  - **trace storage**: scoped JSONL —
    `data/traces/<scope>/<YYYY-MM-DD>/traces.jsonl`. One file per
    scope per day. Rotation by day keeps files inspectable
    without extra tooling. Schema versioning permits future
    SQLite migration in Phase 5 without changing the contract
    here.

  - **Phase 3.1 records request-level only**: the trace captures
    one record per request — query, scope, request_id, start/end
    times, chosen path, retrieved memory ids, agents involved,
    final answer, confidence, errors. It does NOT record every
    LLM token, every prompt, every intermediate sub-call. Those
    are Phase 5 territory if ever; Phase 3 prioritises the
    minimum needed for replay (Phase 4).

  - **trace emit failure is swallowed**: if writing the trace
    raises, the request still succeeds and returns its answer.
    A failed emit is logged at WARN; never propagated. Same
    contract as `MemoryEventBus.emit` in Phase 2.

  - **PlasticitySignal default source = HEURISTIC,
    reliability ≤ 0.3**. Internal self-evaluations (current
    confidence-based feedback) are HEURISTIC. The cap of 0.3
    means existing self-eval signals contribute weakly to weight
    updates once Phase 3.3 lands — exactly where the design
    review §6 said they should be.

  - **High reliability requires named source**: a signal can only
    carry reliability > 0.5 when its source is one of `USER`,
    `EVALUATOR`, or `ARBITER`. Setting reliability > 0.5 with
    source `HEURISTIC` is a contract violation; the schema
    rejects it.

  - **Phase 3.1/3.2 do NOT change routing weights or any
    plasticity output.** Only Phase 3.3 introduces the consumer
    that scales updates by reliability.

## Q1 — `SchedulerPlan` minimum fields

`SchedulerPlan` records the *intended* routing decision before
execution. Phase 3 emits one plan per request.

```text
SchedulerPlan {
  request_id:           str            # matches the trace's request_id
  scope:                str
  query:                str            # the user input verbatim
  ts:                   float          # plan-decision time
  selected_path:        str            # from _determine_answer_path:
                                       #   'temporal' | 'reasoning_chain' |
                                       #   'orchestrator' | 'conversation'
  selected_agents:      list[str]      # from learnable_router top-k, may be empty
  capability_plan:      list[str]      # capability names if orchestrator path
  retrieval_plan: {
    strategy:           str            # from RoutingManager.recommended_strategy
    k:                  int            # context-aware k applied
  }
  time_budget_seconds:  float          # request_timeout from config
  fallback_plan:        str | null     # which path fires if primary fails
}
```

Best-effort: if a field cannot be determined at plan-emit time,
emit `null`. Phase 4 replay tolerates missing fields by skipping
that branch of the deterministic comparison.

## Q2 — `ExecutionTrace` minimum fields

Emitted at request end. References the plan via `request_id`.

```text
ExecutionTrace {
  request_id:           str            # matches plan
  scope:                str
  start_time:           float          # entry of process_user_input
  end_time:             float
  total_latency:        float          # end - start
  plan_id:              str | null     # plan event_id if a plan was emitted

  # what actually ran
  agents_involved:      list[str]      # populated via _trace_agent calls
  retrieved_memory_ids: list[str]      # ids of memories that reached the answer
  llm_call_count:       int            # number of LLM round-trips made

  # outcome
  final_answer:         str
  confidence:           float | null
  selected_path_actual: str            # the path the answer was taken from
  used_fallback:        bool
  errors:               list[str]      # captured exceptions, empty on success
}
```

Phase 3.1 populates these on a best-effort basis. Fields that
require deeper instrumentation (e.g. `llm_call_count`) MAY be 0
in 3.1 if the existing code doesn't emit a counter — they'll be
filled in 3.2/3.3 as needed. The schema version stays at 1; new
fields are additive.

## Q3 — `PlasticitySignal` schema

Defined in 3.2; consumed in 3.3.

```text
PlasticitySignal {
  signal_id:            str            # uuid4
  request_id:           str | null     # signal often originates inside a request
  scope:                str
  ts:                   float
  source:               enum           # USER | EVALUATOR | ENVIRONMENT |
                                       # ARBITER | HEURISTIC
  reliability:          float (0..1)
  reward:               float          # signed; magnitude is implementation-defined
  target: {
    kind:               enum           # AGENT | ROUTE | RETRIEVER | MEMORY |
                                       # COMPRESSION_RULE | CONFIDENCE_CALIBRATION
    id:                 str            # the specific target name
  }
  evidence:             str | null     # request_id or memory_event_id this signal
                                       # is derived from
  scope_layer:          enum           # GLOBAL | USER | TASK
  schema_version:       int (=1)
}
```

Source ↔ reliability constraint:

```text
HEURISTIC          : reliability ≤ 0.3  (cap; default 0.2)
ENVIRONMENT        : reliability ≤ 0.6
ARBITER            : reliability ≤ 0.9
USER, EVALUATOR    : reliability ≤ 1.0
```

The schema constructor enforces this — passing
`source=HEURISTIC, reliability=0.9` raises.

## Q4 — request_id threading via contextvars

```python
import contextvars

_request_trace: contextvars.ContextVar[Optional[ExecutionTraceCollector]] = (
    contextvars.ContextVar('_request_trace', default=None)
)
```

  - `process_user_input(query, context)` is the only place that
    sets the contextvar.
  - On entry: create `collector = ExecutionTraceCollector(...)`,
    `token = _request_trace.set(collector)`.
  - During execution: callsites inside the request use
    `_request_trace.get()` to append events. The contextvar
    propagates automatically through `await`, `asyncio.gather`,
    and `asyncio.create_task` (because the new Task copies the
    current context).
  - On exit (try/finally): emit the completed trace,
    `_request_trace.reset(token)`.

This pattern is borrowed verbatim from the audit-instrumentation
branch's `_request_agent_trace`, which proved correct under
production-shaped concurrent requests.

## Q5 — what to record in 3.1 vs later

Recorded in Phase 3.1:

```text
✓ query                       (from process_user_input arg)
✓ scope                       (coordinator._scope at request start)
✓ request_id                  (uuid generated at entry)
✓ start_time / end_time       (process_user_input wrapper)
✓ selected_path               (from _determine_answer_path)
✓ retrieved_memory_ids        (from existing memory_id fields where present)
✓ agents_involved             (via _trace_agent at major dispatch branches —
                                 reusing the contextvar pattern from the
                                 audit branch)
✓ final_answer                (return value of _process_user_input_impl)
✓ confidence                  (from result.confidence if set)
✓ errors / fallbacks          (caught exceptions during the request)
```

Deferred (Phase 3.2 or 3.3):

```text
- per-LLM-call latency / tokens
- per-agent latency
- prompt and response text for each LLM call
- memory retrieval scores per candidate (these live in the
   audit-branch probes; not coming back to bmam-2 unless we
   cherry-pick)
```

## Q6 — trace emit failure handling

Failure of `trace_log.write(trace)` MUST NOT break the request.
Implementation:

```python
async def process_user_input(self, query, context=None):
    collector = ExecutionTraceCollector(...)
    token = _request_trace.set(collector)
    try:
        result = await self._process_user_input_impl(query, context)
        return result
    finally:
        try:
            collector.complete(end_ts=time.time())
            self._trace_log.write(collector.to_trace())
        except Exception as e:  # noqa: BLE001
            logger.warning(f'trace emit failed: {e}')
        _request_trace.reset(token)
```

Same try/except shape as the Phase 2 `event_bus.flush()` finally.

## Q7 — when may PlasticitySignal be consumed?

  - **Never in 3.1**. Schema doesn't even exist yet.
  - **Never in 3.2**. Schema exists; the existing plasticity
    sites *additionally* emit signals, but consumers continue
    using the old raw values for their actual updates. Tests
    assert: weight values after a request are byte-identical
    to a control run with PlasticitySignal emission disabled.
  - **Yes in 3.3**. Existing plasticity consumers switch to
    reading `PlasticitySignal` and scale their delta by
    `reliability`. Test assertions:
      - HEURISTIC-source signals (which is what current self-
        eval emits, default reliability 0.2) produce delta
        magnitude ≤ 0.2 × old_delta.
      - A test with a synthetic USER-source signal at
        reliability 0.95 reproduces the original delta to
        within tolerance.
      - The drift in routing weights observed across long-running
        sessions should measurably decrease — quantified in
        Phase 3.3's acceptance gate.

## Q8 — source / reliability defaults

```text
source           default reliability   notes
─────────────────────────────────────────────
HEURISTIC        0.2                   cap 0.3; current self-eval lives here
ENVIRONMENT      0.5                   cap 0.6; reserved for env feedback
ARBITER          0.7                   cap 0.9; for system-level adjudication
USER             0.9                   thumbs-up/down style signals
EVALUATOR        0.8                   benchmark gold-truth
```

Whoever creates a signal must specify `source` explicitly. The
`reliability` argument is optional and defaults per the table
above when omitted. Setting reliability above the cap for the
chosen source raises `ValueError`.

## Q9 — Phase 3 vs Phase 4 boundary

Stated explicitly so the boundary doesn't drift:

```text
Phase 3 outputs   trace files: SchedulerPlan + ExecutionTrace per
                   request, on disk

Phase 4 inputs    those trace files
Phase 4 outputs   replay verdicts: bit-identical answer? if not,
                   where did execution diverge from the plan?

Phase 5 inputs    MemoryEvent log (Phase 2) + trace files (Phase 3)
Phase 5 outputs   undo / time-travel / event-sourced state
                   reconstruction
```

Phase 3 does NOT replay anything. Phase 3 does NOT validate that
the plan was actually executed. It only writes the plan and the
trace; consumers come later. Same passive-observer discipline as
Phase 2.

## Lifecycle integration

Trace log + plasticity log follow the same lifecycle hooks as the
Phase 2 MemoryEventBus:

```text
construct        no log handles
wire             create ExecutionTraceLog instance (no file open yet)
                 create PlasticitySignalLog (3.2+)
initialize_resources    mkdir -p data/traces/, data/plasticity/
attach_state(scope)     open scoped log files
start            no change
stop             close log files
persist          no-op (already durable per request via finally)
```

The classes live in `src/coordination/execution_trace.py` and
`src/coordination/plasticity_signal.py`. Same module-shape as
`memory_events.py` from Phase 2 — keep the bmam-2 layer
recognisable.

## Storage layout

```text
data/
├── events/<scope>/events.jsonl              (Phase 2 MemoryEvents)
├── traces/<scope>/<YYYY-MM-DD>/traces.jsonl (Phase 3.1)
└── plasticity/<scope>/<YYYY-MM-DD>/signals.jsonl  (Phase 3.2)
```

Day-rotation for traces and signals (events are not rotated yet
because their volume per scope is lower per Phase 2.x usage).
Rotation logic is a one-line `datetime.utcnow().date().isoformat()`
in the file path; full rotation policy is a Phase 5 concern.

## Acceptance gates

Per the revised philosophy in `00-rfc.md` §Acceptance philosophy:

### Phase 3.0 (this commit)

  - This document committed.
  - Three test files exist under `tests/bmam2/` and fail at
    collection because the trace module is absent (intended
    red).

### Phase 3.1

  - `pytest tests/bmam2/test_execution_trace_*` green:
    request_id propagation, trace schema, scoped log path,
    emit-failure swallowing, contextvar isolation across
    concurrent requests.
  - Existing `tests/bmam2/` suite (lifecycle + memory_events)
    still 69 passed.
  - Smoke (legacy + new chain): both reach RUNNING; one
    `process_user_input` call produces exactly one trace line
    in the day's JSONL.
  - LoCoMo conv-26 single-sample: smoke (per the revised
    philosophy). Score within historical envelope (73-79%) is
    accepted.

### Phase 3.2

  - `pytest tests/bmam2/test_plasticity_signal_*` green:
    schema, source-reliability cap enforcement, default
    reliability table, scope_layer field semantics.
  - Existing plasticity weight values are byte-identical
    before and after the change (passive emission only).
  - LoCoMo conv-26 single-sample: smoke.

### Phase 3.3

  - Existing plasticity tests still pass.
  - New tests verify reliability scaling: HEURISTIC-source
    signals produce delta proportional to ≤ 0.2 of the old
    raw-value path; injected USER-source signals at 0.95
    reliability reproduce historical delta.
  - LoCoMo conv-26 single-sample: smoke.
  - Long-running stability test (multi-session pilot, scope
    of work TBD in 3.3 design refinement): routing weight
    drift bounded under self-eval-only signals.

## Order of work

  1. This file. (3.0)
  2. `tests/bmam2/test_execution_trace_schema.py` (red)
  3. `tests/bmam2/test_execution_trace_log.py` (red)
  4. `tests/bmam2/test_request_trace_lifecycle.py` (red)
  5. Implement `src/coordination/execution_trace.py` →
     `ExecutionTrace`, `ExecutionTraceCollector`,
     `ExecutionTraceLog`. Wire into coordinator's
     `process_user_input`. Phase 3.1 acceptance.
  6. `tests/bmam2/test_plasticity_signal_schema.py` (red)
  7. `tests/bmam2/test_plasticity_signal_emission.py` (red)
  8. Implement `src/coordination/plasticity_signal.py`. Add
     passive emit at existing plasticity sites
     (LearnableRouter, PrefrontalFeedbackSystem,
     LearningManager). Phase 3.2 acceptance.
  9. Phase 3.3 design pass — confirm consumer migration
     strategy, then implement. (Will warrant its own short
     doc; not pre-committed here because the consumer surface
     is large.)

Stop after this commit (3.0). Wait for confirmation before any
of (2)-(9).
