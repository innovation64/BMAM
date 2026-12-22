# Phase 3.3 — `PlasticitySignal` consumption (design only)

> Status: design  •  Branch: `bmam-2`
> Predecessors: `00-rfc.md`, `01-lifecycle.md`, `02-memory-event.md`,
> `03-trace.md`
> Implementation: deferred — this document is the contract that
> Phase 3.3 work must pass before any code lands.

Phases 3.1 (ExecutionTrace) and 3.2 (PlasticitySignal schema +
passive emit) were observation-only. **Phase 3.3 is the first
phase in Phase 3 that may change behaviour.** Because of that,
this document locks every rule before code is written.

If implementation diverges, update the document — do not let the
contract drift implicitly. If a question is not answered here, the
answer is "do nothing yet."

## Why this is a design-only doc

In every previous phase the test → red → green chain was safe to
run end-to-end because the worst-case failure was a missed
observation. Phase 3.3 wires PlasticitySignal into the legacy
learning paths that adjust real routing weights. A bad signal,
mis-attributed source, or off-by-one polarity here produces
permanent state damage that is hard to roll back without Phase 5
event sourcing being in place.

So we lock the migration order, the consumption matrix, and the
audit trail before opening any consumer commit. The doc is the
acceptance gate; the next decision after this doc is **whether
to start Phase 3.3 implementation, or push it past Phase 6
namespace isolation** because rollback turned out to depend on
infrastructure that doesn't exist yet.

## Hard boundary — what 3.3 may and may not touch

```
3.3 may touch                     3.3 may NOT touch
──────────────────────────        ──────────────────────────
RoutingManager weight updates     persona memory updates
LearningManager case logging      retriever fusion weights
LearnableRouter (if present)      memory consolidation rules
PlasticityApplication audit log   compression-rule store
                                  KG triple store
                                  StoryArc indexing
```

Phase 3.3 lands the consumer pattern on the smallest, most
reversible target first (RoutingManager). It does NOT generalise
to memory/retrieval in the same commit set; that escalation is
explicitly Phase 3.4 (or later) and depends on Phase 5
event-sourcing being usable.

## Migration order — locked

The order is reversibility-first. We migrate the path whose
incorrect updates are easiest to walk back, and only widen the
blast radius after the audit log proves clean for that band.

1. **RoutingManager feedback path**
   - **Why first.** Phase 3.2 already passive-emits in
     `apply_feedback`, the same callsite that runs
     `routing_manager.update_type_weight`. The signal stream and
     the legacy update stream are already temporally aligned, so
     the migration is a substitution — read the signal that was
     just emitted, scale by the new consumption rules, then update.
   - **Reversibility.** A bad routing weight is recoverable by
     replaying the `PlasticityApplication` log in reverse over the
     persisted weights JSON. No retrieval state, no memory state,
     no agent state was changed by the bad weight — only routing
     bias for future requests.

2. **LearningManager / LearnableRouter**
   - **Why second.** These are larger surface area and cross-touch
     several agents' decisions; one bad signal here biases more
     downstream decisions than a routing weight does.
   - **Gate.** Allow only after RoutingManager has run with
     PlasticityApplication audit for at least one acceptance window
     with zero applications-without-signals (i.e. the audit log
     proves every weight change has a backing signal_id).

3. **Memory / retriever weights** (e.g. fusion weights, dense vs
   BM25 mix, KG injection thresholds)
   - **Why last.** A bad retrieval weight pollutes future memory
     outcomes, which can pollute future signals (positive feedback
     loop). Recovery requires either re-running every affected
     query (Phase 4 replay) or rebuilding the retrieval state
     (effectively Phase 5 event sourcing).
   - **Gate.** Do not start until Phase 5 lands an event-sourced
     reconstruction of memory state. If Phase 5 is delayed, this
     migration step is also delayed — there is no fallback
     plan to migrate retrieval weights without Phase 5.

```text
Phase 3.3 (this contract)   →  RoutingManager
Phase 3.4 (proposed)        →  LearningManager / LearnableRouter
Phase 3.5 (gated on Phase 5) →  Memory / retriever weights
```

## Consumption matrix — locked

The principle from the Phase 3 user spec:

```
USER / EVALUATOR / ARBITER  may drive weights
HEURISTIC                    record only, no global weight change
ENVIRONMENT                  task / user scope only, never global
```

Combined with the reliability ladder enforced at construction
(see `03-trace.md` §Q3 and `src/coordination/plasticity_signal.py`):

```
HEURISTIC      reliability ≤ 0.3    (rule-based guesses)
ENVIRONMENT    reliability ≤ 0.5    (telemetry / scripted checks)
USER /         reliability ≤ 1.0    (trusted human / arbiter /
EVALUATOR /                          automated grader)
ARBITER
```

The consumption thresholds **as applied to weight updates** are:

| reliability band | scope reach allowed                         |
|------------------|---------------------------------------------|
| `< 0.5`          | record only — no weight update              |
| `[0.5, 0.8)`     | user / task scope only — no global weights  |
| `≥ 0.8`          | may update global, **only** if source ∈ {USER, EVALUATOR, ARBITER} |

Plus the source overrides:

  - **HEURISTIC** never updates a *global* weight regardless of
    the band table above. Its hard cap of 0.3 already places it
    in the record-only row, but the rule is restated as an
    explicit override so a future change to the cap cannot
    accidentally promote heuristics to weight drivers.
  - **ENVIRONMENT** never updates a *global* weight regardless of
    the band table. Its hard cap of 0.5 places it on the boundary
    between record-only and user-scope; the override pins it to
    user/task scope when its reliability ≥ 0.5.
  - **USER / EVALUATOR / ARBITER** at `reliability ≥ 0.8` are the
    only sources that may drive global weights.

### Worked examples (for the implementer)

```text
signal                          → applied?
─────────────────────────────────────────────────────────────
HEURISTIC, r=0.3                → record only
HEURISTIC, r=0.5                → impossible (cap violation)
ENVIRONMENT, r=0.5              → user/task-scope weight only
USER, r=0.6                     → user/task-scope weight only
USER, r=0.85                    → may update global routing weight
EVALUATOR, r=0.95               → may update global routing weight
ARBITER, r=0.9                  → may update global routing weight
USER, r=0.4                     → record only (band 1)
EVALUATOR, r=0.5                → user/task-scope weight only (band 2)
```

### Magnitude scaling

Within an allowed band, the weight delta is scaled by a function
of `reliability` and `polarity`:

```
delta = base_delta × polarity × reliability_factor(reliability)

reliability_factor:
  band 1 (record only)     not consumed
  band 2 (user/task)       linear in r over [0.5, 0.8)  → [0.5, 0.8]
  band 3 (global)          linear in r over [0.8, 1.0]  → [0.8, 1.0]
```

`base_delta` for the RoutingManager migration is the existing
`(reward_signal − 0.5) × 0.05` magnitude. Reusing the same base
keeps the first migration behaviour-identical for `r=1.0,
source=USER` calls and gracefully damps unreliable signals.

## Rollback / audit — `PlasticityApplication` record

Every consumed signal must produce one application record. **Never
allow a signal to change state without a backing application
record.** Phase 5 event sourcing depends on this 1-to-1.

### Schema (locked)

```python
@dataclass(frozen=True)
class PlasticityApplication:
    application_id:  str            # uuid hex
    schema_version:  int            # = 1
    scope:           str
    ts:              float
    signal_id:       str            # FK into signals.jsonl
    target:          SignalTarget   # same kind/id as signal
    before_weight:   float
    after_weight:    float
    base_delta:      float          # the un-scaled delta
    applied_delta:   float          # what actually changed (after
                                    # source/reliability scaling)
    consumer:        str            # 'routing_manager',
                                    # 'learning_manager', etc.
    band:            str            # 'record_only' / 'user_scope' /
                                    # 'global'
    metadata:        Optional[Dict[str, Any]]
```

### Storage

```
data/plasticity_applications/<scope>/<YYYY-MM-DD>/applications.jsonl
```

Same per-scope per-day JSONL layout as ExecutionTraceLog and
PlasticitySignalLog. Each `PlasticityApplication` is appended
synchronously after the underlying weight write succeeds; on
`flush()` it must be visible to a fresh reader. The class
mirroring (`PlasticityApplicationLog`) reuses the same shape —
no new serialisation rules.

### What "rollback" means in 3.3

Phase 3.3 does NOT ship a rollback executor. What it ships is the
*audit trail* a future executor (Phase 5) can replay. Concretely:

  - `before_weight` and `after_weight` together let a Phase 5 tool
    walk an application history backwards and reconstruct any prior
    state.
  - `signal_id` lets that tool quarantine all applications that
    descend from a poisoned signal source — e.g. if a single
    EVALUATOR signal is later found to be wrong, every application
    citing that signal_id can be reversed.
  - `base_delta` is recorded alongside `applied_delta` so the
    reliability scaling itself can be re-derived; if the consumption
    matrix in this document changes in 3.4+, replay against the new
    matrix is possible.

This is why the rule "every weight change has a signal" is hard.
A weight write without an `application_id` is unrecoverable —
the same way a memory write without a MemoryEvent in Phase 2 is
unrecoverable.

## Test contract (still red — for the future 3.3 commit)

When Phase 3.3 implementation begins, the following acceptance
tests must precede code (red-first), under
`tests/bmam2/test_plasticity_consumption.py`:

  1. **Record-only band**: a signal with `reliability < 0.5`
     produces a `PlasticityApplication` with `band='record_only'`,
     `applied_delta == 0.0`, and `before_weight == after_weight`.
  2. **User-scope band**: a USER signal with `reliability=0.7`
     produces `band='user_scope'`, `applied_delta != 0`, scoped
     write only — global routing-weight JSON is byte-identical
     to a control run.
  3. **Global band**: a USER signal with `reliability=0.9`
     produces `band='global'`, updates the global routing weight,
     and emits one application record.
  4. **HEURISTIC override**: even at `reliability=0.3` (the cap),
     band must be `record_only`. No weight changes.
  5. **ENVIRONMENT override**: at `reliability=0.5` (the cap),
     band must be `user_scope`. No global weight changes.
  6. **One signal → one application**: replaying the same
     `signal_id` twice produces two application records (no
     dedup at this layer; replay protection is Phase 5).
  7. **No-application weight write rejected**: a unit test that
     forces RoutingManager to update a weight without going
     through the consumer must fail. (This is the
     "every weight change has a signal" invariant.)
  8. **Audit log replay**: writing N signals → N applications →
     summing `applied_delta` over the application log produces
     the same final weight as the live RoutingManager state. If
     they diverge, the audit log is broken.
  9. **Behaviour parity for trusted high-reliability**: a USER
     signal at `reliability=1.0` reproduces the legacy
     pre-3.3 behaviour to within a fixed tolerance, so the
     migration does not silently re-tune routing.
  10. **emit then crash**: if the consumer raises after `signal`
      append but before `application` append, the next start-up
      must detect the orphaned signal (signal without
      application) and *log a warning*. It must NOT auto-apply.

Tests 7, 8, and 10 are the load-bearing ones — they enforce the
no-state-change-without-audit-record contract that Phase 5
depends on.

## Lifecycle integration

The `PlasticityApplicationLog` lifecycle mirrors signal_log:

```
construct              application_log = None
initialize_resources   mkdir -p data/plasticity_applications/
attach_state(scope)    open PlasticityApplicationLog for scope
stop                   close application_log
```

No subscriber bus is needed — the consumer writes the application
synchronously after the weight write.

## Open questions deferred to a 3.3 implementation kickoff

These are explicitly **not** locked in this document. They will
be locked in a follow-up doc when 3.3 implementation actually
begins:

  - Which exact `RoutingManager` method(s) become the consumer
    boundary. Candidates: `update_type_weight`,
    `update_route_weights`, or a new `consume_signal(signal_id)`
    facade. Decision criterion: smallest possible change that
    preserves the legacy unit tests.
  - Whether `apply_feedback` should *stop* calling
    `update_type_weight` directly once Phase 3.3 ships, in favour
    of a single signal-driven path. The simplest safe answer is
    yes (single source of truth) but it requires the 3.2 emit to
    be 100% reliable; if the signal_log fails to append, the
    weight update would silently no-op.
  - Whether to allow mid-request consumption or batch at end of
    request. The ExecutionTrace finally block is the natural
    batching point.
  - Scope shape for "user_scope" weights. Phase 6 will define
    namespace isolation; this document assumes user_scope writes
    land in `data/state/<scope>/...` paths that namespace
    enforcement will respect.

## Decision gate before opening 3.3 commits

Stop and re-evaluate before writing any 3.3 implementation if:

  - Phase 5 timeline slips far enough that the audit log cannot
    be replayed by a planned Phase 5 tool. In that case **defer
    3.3 entirely** until Phase 5 is shippable; do not ship a
    consumer whose rollback story is "manually edit a JSON file."
  - The Phase 3.2 signal stream proves unstable in production
    (e.g. > 1% emit failures). A consumer that intermittently
    misses signals is worse than no consumer.
  - A use case appears that requires consuming retrieval-side
    signals before routing-side. Don't reorder the migration
    silently — open a new design doc instead.

If none of those triggers fire and Phase 3.2 has stabilised in
production, the next step is `tests/bmam2/test_plasticity_consumption.py`
red, then a `routing_manager` consumer implementation behind a
feature flag in `data/config/`. Both are **future** work; this
document closes when the rules above are reviewed and accepted.

## Reconciliation note vs `03-trace.md` §Q8

The reliability cap table in `03-trace.md` §Q8 was written when
Phase 3 was still one phase. The Phase 3.2 implementation
(landed at commit `9e18fc8`) and this document together
supersede that table. The current locked caps are:

```
HEURISTIC     ≤ 0.3
ENVIRONMENT   ≤ 0.5
USER          ≤ 1.0
EVALUATOR     ≤ 1.0
ARBITER       ≤ 1.0
```

If §Q8 is read in the future, treat this document as the
authoritative version.
