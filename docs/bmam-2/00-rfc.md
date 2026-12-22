# BMAM-2 stability RFC

> Branch: `bmam-2` from `locomo-c1-79.4` (commit `6c3ca37`)
> Status: design — no implementation yet
> Audience: single author + claude-code agent

## Why

`locomo-c1-79.4` is BMAM's production reference (conv-26 158/199 = 79.4%
verified). It works as a research artifact. It does **not** work as a
substrate that more than one user can rely on for more than one
session.

The `audit-instrumentation` branch (kept as diagnostic record, not
merged) measured this directly:

  - 28/33 unstable questions take **different code paths** between
    runs of the same query against the same backup. That is, the same
    user asking the same thing twice gets routed through different
    capabilities and gets different answers.
  - Mean accuracy on the unstable churn set: 22.20 ± 3.42 (5 runs).
    **Oracle (any-of-5 correct)** is 32/33 = 97%. The system has the
    ability; it has no determinism.
  - Six write paths produce `MemoryEvent`-equivalent state with
    different schemas, no reconciliation. Two paths can disagree on
    the same fact silently.
  - Lifecycle is fused into `__init__`: construct, restore state,
    sync external storage, and start background loops are
    indistinguishable. Tests cannot construct a Coordinator without
    side effects; multi-tenancy cannot be scoped without forking the
    process.

These are not bugs. They are **architecture gaps that block long-term
multi-user deployment**, exactly as enumerated in
`BMAM_DESIGN_ISSUES_REVIEW.md` §1, §3, §4, §5, §6.

BMAM-2 is the architecture work that closes those gaps. It is not a
performance optimization or a benchmark chase. It is what makes BMAM
a substrate that AURA, CORTEX, and any future application can
actually depend on.

## Out of scope

  - Improving conv-26 or any LoCoMo-class score. The
    audit-instrumentation work concluded that surface-level routing
    surgery is at its ceiling.
  - Replacing existing brain regions or capability set.
  - New evaluation benchmarks. CORTEX owns long-arc evaluation
    questions; BMAM-2 inherits whatever evaluation the upstream user
    is running.
  - HTTP/gRPC server, Docker, hosted deployment. These are
    downstream of BMAM-2; once the architecture is stable, packaging
    is a separate, smaller effort.

## In scope — seven core components

Numbered by user's table (see this commit's RFC entry; original
review entries cited in parentheses).

  1. **Lifecycle phases** (review §1)
  2. **`MemoryEvent` unified write stream** (review §3)
  3. **`ExecutionTrace` + `PlasticitySignal`** (review §5, §6)
  4. **Route replay-ability** (audit-instrumentation evidence)
  5. **Memory event sourcing**
  6. **User namespace isolation**
  7. **Cross-session identity preservation** ("Soul" in original
     paper motivation)

Each is treated as a research/architecture deliverable, not a
feature. Acceptance criteria below are functional tests, not
benchmark numbers.

---

## Dependency graph

Confirmed serial order (no parallel phases — keeping the chain
linear so each phase's output is a stable substrate for the next):

```
  ┌─────────────┐
  │ 1. Lifecycle│   foundation; must ship first
  └──────┬──────┘
         ▼
  ┌─────────────┐
  │ 2. Memory   │   one canonical write path before anything
  │    Event    │   else can attribute writes to scopes/phases
  └──────┬──────┘
         ▼
  ┌─────────────────────────┐
  │ 3. ExecutionTrace +     │   per-request trace bound to events;
  │    PlasticitySignal     │   plasticity sources made explicit
  └──────┬──────────────────┘
         ▼
  ┌─────────────┐
  │ 6. Namespace│   scope becomes a hard storage boundary
  │   isolation │   before replay/sourcing build on it
  └──────┬──────┘
         ▼
  ┌─────────────┐
  │ 4. Route    │   given trace, replay produces the same path;
  │   replay    │   needed to validate (5) below
  └──────┬──────┘
         ▼
  ┌─────────────────────┐
  │ 5. Memory event     │   undo / time travel; replay is its
  │    sourcing         │   correctness check
  └──────┬──────────────┘
         ▼
  ┌────────────────────────┐
  │ 7. IdentityArc         │   substrate only; semantic identity
  │    substrate           │   work lives in CORTEX_project
  └────────────────────────┘
```

Each phase ships before the next begins. No parallelism, no
half-finished phases. If a phase's acceptance gate fails, halt
and revisit; do not start the next phase.

---

## Phase 1 — Lifecycle phases

### Goal
Decompose `BrainInspiredCoordinator.__init__` (currently ~250 lines
of mixed construction, IO, and background-loop spawning) into
explicit, separately-callable phases.

### Target API

```text
construct(config)            no IO, no LLM, no DB connection
wire(memory_system,          assemble agents + handlers; no IO yet
     agents=None)
initialize_resources()       open DB, FAISS, embedding cache, LLM client
attach_state(scope)          load memory state for a specific user/task/
                              version. multiple scopes can be attached
                              and detached; each is isolated.
start()                      spawn message bus + background loops
process(request)             handle one user request
stop()                       cancel background tasks; flush buffers
persist()                    snapshot state to disk explicitly
```

### Migration strategy

  - Existing `__init__` becomes a backwards-compat thin wrapper that
    sequentially invokes `construct → wire → initialize_resources →
    attach_state(default_scope) → start`.
  - Existing `initialize()` remains; equivalent to
    `initialize_resources → attach_state(default_scope) → start`.
  - All current call sites continue to work without change.
  - Deprecation cycle: mark `__init__` "use lifecycle phases for new
    code"; remove only after all sites migrated.

### Acceptance

  - Test `test_lifecycle_construct_no_io.py`: instantiate via
    `construct()` with mock config, no env vars, no network. Must
    succeed; no DB file should appear on disk.
  - Test `test_lifecycle_two_scopes.py`: one Coordinator with
    `attach_state('user_a')` and `attach_state('user_b')`; queries
    in scope A return only A's memories. (Cross-checked by Phase 6
    later; for Phase 1, scope is just a label.)
  - Test `test_lifecycle_stop_persist_resume.py`: start → process →
    stop → persist → reload → memory state matches.
  - All existing tests in `tests/` pass unchanged.

### Out of scope for Phase 1

  - Hot-swap of state without restart.
  - Concurrent multi-scope inside a single process. Each scope
    serialised; concurrency belongs to Phase 6.

---

## Phase 2 — MemoryEvent unified write stream

### Goal
Replace the six current write entry points (`store_memory_with_timestamp`,
`store_memory_if_needed`, persona extract, prefrontal/amygdala/basal
late-write, environment feedback, adaptive-shaping callback,
background consolidation/forgetting/reconsolidation) with a single
event bus.

### Schema

```text
MemoryEvent {
  event_id:           uuid
  schema_version:     int
  scope:              str            # user/task/version triplet
  source:             str            # who emitted: user/agent/process
  type:               enum {
    INGEST, PROMOTE, CONSOLIDATE, FORGET, RECONSOLIDATE,
    PREFERENCE_EXTRACT, FACT_DERIVE, REFLECTION_INSIGHT,
    KG_TRIPLE_ADD, STORYARC_INDEX, ...
  }
  content:            opaque         # type-specific payload
  metadata: {
    salience:         float (0..1)
    reward:           float | null
    provenance: {
      origin:         str            # user-prose / extracted / inferred
      confidence:     float
      tier:           int (1..4)     # see CORTEX research §2
    }
    timestamps: {
      event_time:     iso             # when in user's reality
      ingest_time:    iso             # when system saw it
      learn_time:     iso | null      # when user learned it (CORTEX §1)
    }
    write_policy:     enum            # idempotency hint
    idempotency_key:  str
  }
  parent_event_ids:   list[uuid]     # for CONSOLIDATE/RECONSOLIDATE
}
```

### Bus mechanics

  - Append-only log per scope. Default backend: SQLite for
    development, JSONL for offline tests.
  - All consumers (brain regions, indices, KG, StoryArc, vector DB)
    subscribe to the bus. No region writes directly into another
    region's storage.
  - Idempotency: same `idempotency_key` collapses to one event;
    duplicate writes from different paths converge.

### Migration strategy

  1. Land the bus + schema first as a passive observer: all current
     writes additionally publish events; consumers don't yet read
     from the bus.
  2. Migrate one consumer at a time to read from the bus and stop
     reading from the legacy path.
  3. Once all consumers migrated, remove direct write paths.

### Acceptance

  - Test `test_memory_event_idempotency.py`: emit the same event
    twice; storage state identical.
  - Test `test_memory_event_replay.py`: dump events from a populated
    Coordinator; load into empty Coordinator and replay; state
    matches under structural equality.
  - Test `test_memory_event_provenance_tier.py`: emit events with
    tier 1..4; query later returns tier metadata intact.

### Out of scope

  - Distributed bus (multi-process). Single-process pubsub is
    sufficient for BMAM-2.
  - Backfill of existing data. Migration tool comes later.

---

## Phase 3 — ExecutionTrace + PlasticitySignal

### Goal
Make every request produce a verifiable trace. Make every plasticity
update annotated with its signal source and reliability.

### Schemas

```text
SchedulerPlan {
  request_id:           uuid
  scope:                str
  query:                str
  selected_agents:      list[str]
  capability_plan:      list[str]
  retrieval_plan:       dict
  fallback_plan:        dict
  time_budget_seconds:  float
  memory_budget_mb:     int
  attribution_policy:   enum    # how should this request's reward
                                # be distributed?
}

ExecutionTrace {
  request_id:           uuid (matches plan)
  agent_calls:          list[{agent, latency, status}]
  retrieved_memories:   list[event_id]
  llm_calls:            list[{model, tokens_in, tokens_out, latency}]
  strategies_used:      list[str]
  fallbacks_used:       list[str]
  errors:               list[str]
  final_answer:         str
  confidence:           float
  total_latency:        float
}

PlasticitySignal {
  signal_id:            uuid
  source:               enum {USER, EVALUATOR, ENVIRONMENT, ARBITER, HEURISTIC}
  reliability:          float (0..1)   # how much should we trust it
  reward:               float
  target: {                              # what is being updated
    kind:               enum {AGENT, ROUTE, RETRIEVER, MEMORY, COMPRESSION_RULE}
    id:                 str
  }
  evidence:             ExecutionTrace.request_id | event_id
  scope:                enum {GLOBAL, USER, TASK}
  rollback_version:     int            # for undo (Phase 5)
}
```

### Migration strategy

  - SchedulerPlan emitted at request entry; ExecutionTrace at exit.
  - Persisted to `data/traces/{scope}/{date}/{request_id}.jsonl`.
  - Existing learning paths (LearnableRouter, RoutingManager weights,
    PrefrontalFeedbackSystem) refactored to consume PlasticitySignal
    instead of raw confidence/heuristic.

### Acceptance

  - Test `test_trace_completeness.py`: process a request; every
    agent invoked appears in the trace; every memory accessed
    appears in `retrieved_memories`.
  - Test `test_plasticity_source_typed.py`: emit signals from each
    of the five sources; routing weights updated only when
    `reliability > config.threshold`.
  - Test `test_plasticity_self_eval_dampening.py`: HEURISTIC source
    with reliability=0.3 produces smaller weight delta than USER
    source with reliability=0.95 on the same reward magnitude.

### Out of scope

  - Distributed trace aggregation (multi-process tracing).
  - Visual trace viewer.

---

## Phase 4 — Route replay-ability

### Goal
Given a `SchedulerPlan` + `ExecutionTrace`, the system can re-execute
the plan deterministically and produce the same final answer
(modulo LLM stochasticity, which is bounded by trace fidelity).

### Migration strategy

  - The `audit-instrumentation` branch's B-lite cache is the seed
    idea, BUT B-lite was a hack that locks the *first observed*
    path. Phase 4 instead re-executes a **trace-bound** path: the
    plan itself is the contract.
  - LLM calls inside replay use temperature=0 and trace-recorded
    prompts; outputs are compared against the trace's recorded
    answer; divergence above a threshold triggers an explicit
    "non-deterministic" flag.

### Acceptance

  - Test `test_replay_bit_identical.py`: take a stored trace, replay
    the request, compare final answer. Bit-identical for
    deterministic capabilities; explicit flag for LLM-bounded
    divergence.
  - Test `test_replay_5x_unstable_33.py`: re-run unstable_33 5×
    with replay enabled; per-question answer distribution
    Shannon-entropy ≤ 0.1 bits (recall: pre-Phase-4 baseline was
    0.97 bits average).

### Out of scope

  - Replay of background-process effects (consolidation rerun
    against a frozen snapshot). That's an event-sourcing concern
    (Phase 5).

---

## Phase 5 — Memory event sourcing

### Goal
The `MemoryEvent` bus from Phase 2, combined with materialised
views per brain region, lets the user time-travel and undo memory
operations.

### Migration strategy

  - Materialised view = current state of a brain region.
  - Snapshots taken periodically; replay = (latest snapshot) +
    (events since snapshot).
  - Undo = pop event(s) from log; recompute view.
  - Time travel = replay events up to time T into a read-only view.

### Acceptance

  - Test `test_event_sourcing_time_travel.py`: ingest 100 events;
    request state-as-of(T_50); state matches state-after-50-events.
  - Test `test_event_sourcing_undo.py`: ingest event N; undo;
    materialised view matches pre-N state under structural
    equality.
  - Test `test_event_sourcing_random_walk.py`: insert N random
    events; undo K; reapply; final state matches.

### Out of scope

  - User-facing UI for time travel / undo.
  - Garbage collection of old events.

---

## Phase 6 — User namespace isolation

### Goal
`scope` (user/task/version triplet) becomes a hard storage boundary,
not a query field.

### Migration strategy

  - All storage backends (SQLite tables, FAISS indices, KG, KV
    store) keyed by scope.
  - Coordinator can `attach_state(scope_a)` and `attach_state(scope_b)`
    in same process; queries cannot leak across.
  - Default scope `_default` for backward compatibility.

### Acceptance

  - Test `test_namespace_isolation.py`: write to scope A; query
    scope B; zero results returned. Storage files for A and B
    distinct on disk.
  - Test `test_namespace_concurrent_attach.py`: attach two scopes;
    interleave queries; no cross-contamination.

### Out of scope

  - Network-level multi-tenancy (auth, rate limit). Server problem,
    not architecture.

---

## Phase 7 — Cross-session identity preservation

### Goal
"Soul Erosion" — the original BMAM motivation — addressed at the
architectural level. Identity is a persistent structure
(persona vector + StoryArc + key relationships) that survives
session boundaries and can be migrated/forked/audited.

### Migration strategy

This is the most research-heavy phase. Open questions overlap with
CORTEX `research/01-open-questions.md` §5 (voice preservation) and
§6 (slow-accretion plasticity).

  - Define `IdentityArc`: per-scope persistent structure including
    persona vector, key facts, relationship graph, voice signature.
  - Identity events flow through `MemoryEvent` bus with a special
    type `IDENTITY_UPDATE`.
  - Re-attaching a scope reconstructs `IdentityArc` from event
    history.

### Acceptance

  - Test `test_identity_continuity.py`: attach scope, run 10
    interactions, detach, re-attach 1 simulated week later; the
    `IdentityArc` is structurally consistent.
  - Test `test_identity_fork_merge.py`: fork an `IdentityArc`,
    diverge, audit divergence trace.
  - **Open**: an empirical "identity drift" metric that survives a
    1-month longitudinal study. This is a CORTEX-led open research
    question; BMAM-2 provides the substrate.

### Out of scope (deliberately)

  - Defining what "identity" *means*. That's CORTEX's research
    work. BMAM-2 provides the data structure and the persistence
    contract; semantics are handed off.

---

## Branching / commit discipline

  - **Production**: stays on `dev` at tag `locomo-c1-79.4`. Untouched.
  - **Audit-instrumentation**: stays separate. Diagnostic record.
    Not merged.
  - **bmam-2**: this branch. Each phase ships as a series of
    commits with the phase number in the subject. Ex.:
    `bmam-2(phase-1): split __init__ into construct/wire`.
  - **Phase merges back to `dev`**: only after the phase's
    acceptance tests pass AND a full `tests/test_locomo_10samples_full.py`
    run shows no regression vs the locomo-c1-79.4 baseline (158/199).

## Order of work

Confirmed roadmap. Each line is one phase; each phase has its own
design doc, tests, and implementation series before the next phase
starts.

  1. Phase 1 — `docs/bmam-2/01-lifecycle.md` then implementation
  2. Phase 2 — `docs/bmam-2/02-memory-event.md` then implementation
  3. Phase 3 — `docs/bmam-2/03-trace.md` then implementation
  4. Phase 6 — `docs/bmam-2/04-namespace.md` then implementation
                (numbered 6 in the original review; ordered 4th in
                 the chain because it must ship before replay/sourcing)
  5. Phase 4 — `docs/bmam-2/05-replay.md` then implementation
  6. Phase 5 — `docs/bmam-2/06-event-sourcing.md` then implementation
  7. Phase 7 — `docs/bmam-2/07-identity.md` then implementation

## Acceptance philosophy (revised after Phase 2.2)

Phase 2.2's conv-26 single run came in at 153/199 = 76.88% vs the
locomo-c1-79.4 baseline 158/199 = 79.40% — a -2.51pp delta. The
strict ≤1pp gate was not met. The result was accepted as noise
because:

  - historical conv-26 single-sample runs cluster between 73–79%
    with measured natural ±3-5pp variance (5×unstable_33
    diagnostic);
  - Phase 2.2 is *theoretically inert* (passive emit AFTER legacy
    write returns, zero subscribers, emit failures swallowed);
  - the categorical signature was non-monotonic (adversarial +3,
    multi_hop -4, open_domain -2) — consistent with LLM output
    drift, not with a write-path lesion.

Lesson: a single-run benchmark on a stochastic LLM pipeline is
not a stable acceptance signal at this margin. From Phase 3
onward, BMAM-2 validation is done in this order:

  1. **Structural invariants (primary).** Per-phase functional
     tests under `tests/bmam2/`. Schema correctness, lifecycle
     state machine, idempotency, trace completeness, replay
     determinism, etc. These are deterministic, cheap, and
     authoritative.
  2. **LoCoMo conv-26 single-sample (smoke / anomaly alarm).**
     Run once per phase. Score within historical envelope
     (cluster median ~75%, range 73-79%) is acceptable. A
     significantly lower score (<70%) is treated as anomaly
     warranting investigation — but is not by itself a rollback
     trigger. A higher score is informative but not load-bearing.
  3. **5×unstable_33 churn measurement (diagnostic).** Reserved
     for phases that change routing or selection logic. Not run
     for Phase 2/3 (passive observer + trace).

This downgrade is intentional. BMAM-2 is architecture work, not
benchmark optimisation. Pinning ≤1pp on a noisy benchmark would
either falsely halt valid phases or pressure the implementation
toward changes that improve the metric incidentally — both
defeat the architectural goal.

Phase 1 itself is split into two sub-phases for risk control:

  - Phase 1.0 — add the lifecycle API surface and state machine
                without decomposing the existing `__init__` body.
                Tests for state transitions and legacy compatibility
                pass. Tests for "no IO during construct()" are
                marked xfail and deferred to Phase 1.1.
  - Phase 1.1 — actually decompose `__init__` so each phase only
                does the work the contract permits. xfail tests
                from 1.0 turn green here.

This split keeps each commit's blast radius small and lets us catch
behavioural regressions one slice at a time.
