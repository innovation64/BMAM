# Phase 4 — route replay-ability (design only)

> Status: design  •  Branch: `bmam-2`
> Predecessor checkpoints: `bmam-2-phase-3.3c` (`7fcc178`),
> `bmam-2-phase-6` (`b887799`).
> Implementation: deferred — this document is the contract that
> Phase 4 work must pass before any code lands.
>
> Phase 4 closes the original LoCoMo audit's root finding:
> **stochastic routing / unreplayable paths**. With Phase 1 lifecycle,
> Phase 2 MemoryEvent, Phase 3 trace + plasticity audit, and
> Phase 6 namespace isolation already in place, every state-changing
> path is durably recorded. What is still missing: the ability to
> *deterministically re-run a request from its trace alone* and
> verify the routing/agent decisions were the cause of the answer
> rather than non-determinism in the pipeline.

## Why Phase 4 now (and not Phase 3.4 LearnableRouter)

LearnableRouter migration (Phase 3.4) would add another behaviour-
changing weight surface to the audit chain. Without replay, any
learned routing change is hard to attribute or reproduce — a flipped
answer between two LearnableRouter weight versions can't be
distinguished from sampling noise in a single retrieval pipeline.
Phase 4 makes that distinction possible. **Phase 3.4 stays gated
on Phase 4.2 (replay dry-run mode).**

## The seven questions this doc locks

  1. What is replayable from ExecutionTrace today?
  2. What extra fields must SchedulerPlan / ExecutionTrace capture?
  3. Which path decisions are deterministic vs LLM-bounded?
  4. How to replay without mutating memory or plasticity state?
  5. How does replay interact with scope and MemoryEvent logs?
  6. What divergence threshold counts as replay failure?
  7. How to run the `unstable_33` replay entropy test?

## 1. What is replayable from ExecutionTrace today

The Phase 3.1 schema (`src/coordination/execution_trace.py`,
13 locked fields):

```
request_id schema_version scope query started_at ended_at status
agents_involved retrieved_memory_ids strategies_used
fallbacks_used errors final_answer confidence
```

What this **already** lets a Phase 4 replayer reconstruct:

  - **Request identity**: `request_id` + `started_at` ordering for
    deterministic re-execution sequence within a scope.
  - **Input**: `query` is the verbatim user input.
  - **Outcome**: `status`, `final_answer`, `confidence`, `errors`
    are observable end-states a replay can diff against.
  - **Coarse path**: `agents_involved` and `strategies_used` are
    the high-level decisions that fired.
  - **Memory grounding**: `retrieved_memory_ids` is sufficient to
    verify whether replay re-retrieved the same memory set.
  - **Fallback footprint**: `fallbacks_used` flags the alternative
    paths the runtime opened. A replay that hits a different
    fallback is a divergence signal even if the final answer
    matches.

What is **not** replayable from this alone:

  - **Why** a strategy was chosen (no record of the per-strategy
    suitability scores, no record of the route_confidence value).
  - **Which** route decision the runtime committed to first vs
    the one that retroactively claimed credit (multiple route
    decision sites fire per request — see §3).
  - **Order** of agent activations within `agents_involved` (the
    field is a flat list).
  - **LLM call history** — temperature, max_tokens, prompt hash,
    model id, response token counts. The trace records the
    *inputs* (query, retrieved_memory_ids) and the *output*
    (final_answer) but nothing about the LLM steps in between.
  - **Random / stochastic seeds** — none captured. If anything
    in the path uses a Python `random` or numpy RNG, the replay
    cannot reproduce its draw.

Phase 4.1 closes the gap by adding a structured **route plan**
record per request, separate from the existing trace. ExecutionTrace
stays as-is (a stable observation surface); the new record sits
alongside it and references via `request_id`.

## 2. Extra fields the route plan must capture

A new `SchedulerPlan` dataclass shipped in Phase 4.1, written
synchronously alongside `ExecutionTrace` (different log file,
same per-scope per-day shape as `traces.jsonl` /
`signals.jsonl` / `applications.jsonl`).

Layout (locked):

```
data/<scope>/route_plans/<YYYY-MM-DD>/route_plans.jsonl
```

### SchedulerPlan schema (locked for Phase 4.1)

| field | type | purpose |
|-------|------|---------|
| `plan_id` | str (uuid hex) | plan identifier |
| `schema_version` | int = 1 | freeze + future-migration |
| `request_id` | str | FK → `ExecutionTrace.request_id` |
| `scope` | str | resolver scope id (matches trace) |
| `started_at` | float | plan-start ts |
| `ended_at` | float | plan-end ts (when last decision was committed) |
| `query_features` | dict | the analyzed feature vector — what the deciders saw |
| `route_decision` | dict | output of `RoutingManager.decide_retrieval_route` (recommended_strategy, confidence, reasoning, scores, alpha) |
| `learnable_route` | dict \| null | output of `LearnableRouter.route(query)` if active (selected_agents, scores) |
| `capability_decision` | dict \| null | `CapabilityOrchestrator` selected capability + score, when invoked |
| `agent_dispatch` | list[str] | ordered agent activations (vs the unordered `agents_involved` in trace) |
| `llm_call_summary` | list[dict] | per-LLM-call: model_id, temperature, prompt_sha256 (first 16 hex), response_token_count, elapsed_ms |
| `random_state` | dict | snapshot of any seeded RNG draws (Phase 4.1 minimum: empty dict; Phase 4.x grows it as we identify stochastic sites) |
| `policy_version` | str | identifier of the routing policy / weights snapshot in effect (`route_policy_v2`, `learnable_v1`, etc.) |
| `metadata` | dict \| null | free-form extension slot |

`prompt_sha256` rather than the prompt itself: prompts include
retrieved memory text and can be large; the hash is enough to
detect "different prompt" across replays without writing the
content twice (the content is reconstructable from query +
retrieved_memory_ids if needed).

`llm_call_summary` is **not** the full LLM transcript — that's
out of scope for Phase 4 (storage cost + privacy / scope
implications). Phase 4 only needs to know whether the same LLM
calls happened in the same order, which the summary covers.

### What stays in ExecutionTrace, what moves to SchedulerPlan

ExecutionTrace remains the **outcome** record (passive observation
of what the user-facing call returned). SchedulerPlan is the
**decision** record (what the routing/agent layer decided and
why). One trace → one plan, linked by `request_id`. A failed
request still gets a plan recording the partial decisions made
before failure.

Rationale for two records, not one wide trace: Phase 3.1's
trace shape is observed by `tests/bmam2/test_execution_trace_*`
and is locked. Adding 6+ fields to it is a contract change.
The clean separation also lets Phase 5 replay restore plans
selectively without loading every trace's `final_answer`.

## 3. Deterministic vs LLM-bounded path decisions

Mapping every routing/agent decision in `process_user_input` to its
determinism class:

| decision | function | class | replay strategy |
|----------|----------|-------|-----------------|
| Query feature extraction | `routing_manager.analyze_query_features` | **deterministic** (string ops + regex over query) | re-run; expect bit-exact features |
| Route decision | `routing_manager.decide_retrieval_route` | **deterministic** (pure scoring over features + strategy_weights) | re-run with snapshotted `strategy_weights`; expect identical recommendation |
| Strategy selection | `routing_manager.select_optimal_retrieval_strategy` | **deterministic** (same shape) | same |
| LearnableRouter routing | `learnable_router.route` | **deterministic given weights** | re-run with snapshotted LearnableRouter weights |
| Capability analysis | `CapabilityOrchestrator.run` | **LLM-bounded**: uses temperatures 0.0 / 0.2 / 0.3 (see `reasoning_capabilities.py`) | replay treats the LLM call as opaque; `prompt_sha256` + `response_token_count` flag divergence; full LLM-equivalence is not the bar |
| Brain-region activation order | `_activate_agent` chain | partly deterministic (driven by feature-based scoring) but **may include LLM dispatch** | log `agent_dispatch` order; replay asserts same order |
| Memory retrieval | hybrid retriever (BM25 + vector + KG) | **deterministic given the index state** | replay against the same DB / FAISS / KG snapshot (Phase 6 scope isolation already gives us per-scope snapshots) |
| Answer generation | LLM at temperatures 0.0–0.3 | **LLM-bounded** | `prompt_sha256` records what was asked; `final_answer` is the divergence anchor |
| Per-strategy LLM reranking | varies | **LLM-bounded** | included in `llm_call_summary` |

### Determinism classes — locked vocabulary

  - **deterministic** — given the same input + same persisted
    state (weights, indexes), produces a bit-exact same output.
    Replay asserts identity.
  - **deterministic given weights** — adds the constraint that
    snapshotted weight state must be restored. Replay asserts
    identity once weights are pinned.
  - **deterministic given index state** — adds the constraint that
    the underlying DB / FAISS / KG snapshot must be restored.
    Phase 6 scope isolation already makes this tractable —
    `data/<scope>/...` is the snapshot boundary.
  - **LLM-bounded** — the call is non-deterministic above
    temperature 0, and even at temperature 0 different model
    versions can drift. Replay does NOT assert response identity;
    it asserts the *call shape* (model_id, temperature,
    prompt_sha256) is identical, and uses
    `final_answer == trace.final_answer` as a coarse
    end-to-end divergence signal.

## 4. Replay must not mutate memory or plasticity state

Hard rule. The Phase 4 replayer is a **dry-run executor** by
design. Implementation constraints:

  - **No write to `data/<scope>/memory/...`**. Replay opens the
    SQLite DB and FAISS index in read-only mode, or against a
    forked snapshot; no `commit()` ever fires.
  - **No write to `data/<scope>/applications/...`**. The
    `RoutingManager` consumer is detached for the duration of the
    replay (`coord.routing_manager.detach_plasticity_consumer()`
    or attach with `mode='permissive'` against a `/dev/null`-like
    application log). Recap from 3.3b: every `consume_signal`
    persists an application before mutation. A replayer must not
    ship phantom audit records.
  - **No write to `data/<scope>/signals/...`**. `signal_log` is
    redirected to a no-op or in-memory log for replay; the
    original signal records aren't duplicated.
  - **No write to `data/<scope>/state/routing_weights.json`**.
    `_save_persisted_weights` is short-circuited (set
    `_weights_path = None` on the replay coord, mirroring the
    test `_routing_manager()` helper pattern).
  - **No `MemoryEvent` emission**. The `event_bus` is detached
    for the replay duration (`event_bus.detach_log()`). Replay's
    role is observation, not record.

The cleanest enforcement: spin up a fresh `BrainInspiredCoordinator`
in a **replay scope** (e.g. `_replay_<original_scope>_<request_id>`)
that:

  - bootstraps from a snapshot of the original scope's
    `data/<scope>/...` tree (read-only mount or copy-on-write
    overlay)
  - attaches NO consumer / no event_bus log handlers
  - on `stop()`, deletes the entire replay scope dir

This piggybacks on Phase 6 namespace isolation: each replay is
its own scope, the original scope is untouched.

## 5. Replay × scope × MemoryEvent interaction

  - **Scope.** Replay always runs in a derived scope, never the
    original. Phase 6's `attach_state(scope)` already supports
    per-scope storage, so a replay scope is just a new attach
    target. The Phase 4 replayer is responsible for cleaning up
    its scope dir at end-of-replay (or leaving it for inspection
    if `--keep-replay-data` is set).

  - **MemoryEvent.** Replay does NOT emit MemoryEvents. The
    event_bus is detached at replay scope attach. If a future
    Phase 5 event-sourced reconstruction wants to USE the
    original scope's `MemoryEventLog` to rebuild the memory
    state, that's an alternate replay strategy (rebuild-from-events
    instead of restore-from-snapshot). Phase 4 picks
    restore-from-snapshot because it's simpler and proves the
    decision-replay invariant first; Phase 5 can re-attempt the
    event-sourced shape.

  - **PlasticityApplication.** Replay does NOT consume the
    original scope's applications. Routing weights are
    snapshotted at replay-scope attach time and stay frozen for
    the duration of the replay. This is consistent with the
    "deterministic given weights" determinism class — to verify
    a route decision was caused by the weights as recorded, the
    weights must not move during replay.

  - **ExecutionTrace.** Replay produces its own ExecutionTrace
    (with status=SUCCESS/ERROR/TIMEOUT for the replay itself)
    in the replay scope, separately from the original. Diffing
    is at the application/comparator layer, not at the log layer.

## 6. Divergence threshold = replay failure

Phase 4 needs a binary "did the replay match" predicate. The
predicate is graded — different fields tolerate different levels
of divergence.

| comparison | tolerance | rationale |
|-----------|-----------|-----------|
| `route_decision.recommended_strategy` | **exact** | deterministic (§3); any mismatch is a real bug |
| `route_decision.confidence` | exact within `1e-9` | deterministic float |
| `learnable_route.selected_agents` (set) | **exact set match** (order may legitimately reshuffle if scores tie) | deterministic given weights |
| `agent_dispatch` (ordered) | **exact** | deterministic given features + weights |
| `retrieved_memory_ids` (set) | **exact set match** | deterministic given index state; ranking order can shuffle on ties |
| `llm_call_summary[i].prompt_sha256` | **exact** | same prompt for same step → same hash |
| `llm_call_summary[i].model_id` / `temperature` | **exact** | parameter records |
| `llm_call_summary[i].response_token_count` | tolerance ±10 % | LLM provider can return slightly different lengths even at temp=0 |
| `final_answer` | **substring or LLM-judge equivalence** | LLM-bounded; use the existing LoCoMo judge for fuzzy match |
| `confidence` (final) | tolerance ±0.1 | LLM-bounded scalar |

A replay **passes** when every "exact" / "exact set" comparison
matches AND the LLM-bounded fields fall within tolerance. A
replay **fails** when any "exact" comparison diverges, OR when
≥ 2 LLM-bounded fields exceed tolerance.

The Phase 4 implementation will expose the comparator as a
public function returning a `ReplayDiff` record, so downstream
gates (Phase 4.3 `unstable_33` entropy test; future Phase 5
rollback verifier) can read the structured outcome.

## 7. The `unstable_33` replay entropy test (Phase 4.3 gate)

Background: `tests/data/locomo_unstable_33.json` is the curated
33-question fixture from the LoCoMo audit — questions that
flipped right↔wrong between two back-to-back full conv-26 runs.
Pre-Phase-4, this fixture is a *symptom catcher*: re-running it
at HEAD shows whether the answer-stability situation has gotten
better or worse. Phase 4 turns it into an *invariant gate*.

### The gate, locked

  1. Run conv-26 once on a fresh OLDBACKUP-restored coordinator.
     Record the 33 ExecutionTrace + SchedulerPlan pairs for the
     unstable_33 questions.
  2. Replay each of those 33 requests through the Phase 4 dry-run
     executor against the SAME memory snapshot.
  3. For each replay, compute the `ReplayDiff` per §6.
  4. **Replay-entropy** =
     `(# replays with any "exact" divergence) / 33`.
  5. **Pass criterion**: replay-entropy ≤ `0.10` (≤ 3 of 33
     replays may diverge on an exact field; LLM-bounded
     divergence within tolerance is allowed without limit).

The threshold is generous on purpose — Phase 4 is the first
attempt; we want a moving target that exposes the worst
non-determinism, not perfection. Phase 4.3 ships the test red
against the current pre-replay baseline; Phase 4.x tightens the
threshold as we identify and pin specific stochastic sites.

### Why this gate, not "100 % stable answers"

Answer stability is a **downstream** consequence of replay
fidelity. If route decisions are deterministic and memory state
is pinned and LLM calls are fingerprinted, then a flipping
answer is a real LLM-side stochastic event we can't fix — only
flag. The replay-entropy gate measures what BMAM-2 itself
controls (the route + memory path).

### Pre-existing artefacts — historical reference

`metrics/unstable_33/*.json` already exists. The
`unstable_33_<ts>_audit_baseline.json` and subsequent runs were
the empirical evidence of stochastic routing the user originally
flagged. Phase 4.3's gate run is a **fresh baseline** against
the post-Phase-4.1/4.2 plan-recording infrastructure; it doesn't
need to compare to the historical numbers. The historical files
are kept for context.

## Phase 4 sub-stage breakdown — locked

```
4.0  design (this document)                            no code
4.1  record SchedulerPlan alongside ExecutionTrace     passive observer
                                                       no replay yet
4.2  replay dry-run mode                               read-only executor
                                                       new scope per replay
                                                       ReplayDiff comparator
4.3  unstable_33 replay entropy gate                   pass criterion ≤ 0.10
                                                       red-first test
```

### 4.0 — this design doc

Lock the seven questions above. No code. Decision gate before
opening 4.1.

### 4.1 — passive plan recording

  - `SchedulerPlan` dataclass + JSONL log (mirror of
    `ExecutionTrace` shape).
  - `PlanLog` lifecycle: opens in `attach_state(scope)` alongside
    signal/application/trace logs; closes in `stop()`.
  - `process_user_input` populates the plan synchronously as
    decisions fire. **No** behaviour change — this is purely
    additive observation.
  - Test contract: `tests/bmam2/test_route_plan_log.py` (red
    first) + per-decision-site tests verifying the plan captures
    each decision exactly once.
  - Validation: `tests/bmam2/` stays green; no benchmark needed.

### 4.2 — dry-run replay executor

  - `replay_request(plan_id, *, snapshot_root)` function in a
    new module `src/coordination/replay_executor.py`.
  - Spins up a fresh coordinator in a derived replay scope.
  - Detaches consumer + event_bus + signal_log writes (per §4).
  - Re-runs the request from the recorded plan / trace inputs.
  - Returns a `ReplayDiff` per §6 comparator rules.
  - No mutation of original-scope state ever. Verified by a test
    that snapshots the entire `data/<scope>/` tree before + after
    a replay and asserts byte-identity.
  - Validation: `tests/bmam2/test_replay_executor.py` (red
    first); existing 3.3 audit tests stay green.

### 4.3 — `unstable_33` entropy gate

  - Wire the existing `tests/test_unstable_33.py` runner to
    record SchedulerPlans + replay each of the 33 in dry-run
    mode.
  - Compute replay-entropy across the 33 replays.
  - Land a CI test (or a doc-recorded periodic check —
    not in the bmam2 sweep because it needs the OLDBACKUP and
    runs ~10 min) that asserts replay-entropy ≤ 0.10.
  - Validation: one fresh `unstable_33` run, replay-entropy
    recorded in `docs/bmam-2/04-route-replay-gate.md` (a
    successor doc analogous to the 3.3c gate doc).

LearnableRouter migration (Phase 3.4) gates on Phase 4.2 being
green. Until then, LearnableRouter weights stay un-audit-bound
because there's no way to verify a learned routing change
without replay.

## Open questions deferred to a 4.x kickoff

These are explicitly **not** locked in this document. They
become Phase 4.1+ kickoff decisions:

  - **`random_state` capture surface.** Phase 4.1 ships an empty
    `random_state: {}` placeholder. The first time we observe a
    legitimate stochastic site (np.random, Python random) inside
    `process_user_input`, we add a per-site capture. Doing it
    proactively risks over-engineering — letting it grow
    case-by-case as Phase 4 catches divergences keeps the schema
    honest.
  - **LLM call ordering canonicalization.** Async dispatch may
    reorder LLM calls between runs even when the call set is
    identical. Phase 4 may need to canonicalise
    `llm_call_summary` order by something other than completion
    timestamp (maybe by call-site id + index).
  - **CapabilityOrchestrator's per-step LLM calls.** The
    orchestrator makes 3-5 internal LLM calls (analysis,
    planning, execution). Whether `llm_call_summary` flattens
    them or treats the orchestrator as one composite call is a
    Phase 4.1 decision.
  - **Replay scope cleanup contract.** Default delete-on-stop vs
    `--keep-replay-data` for inspection. Phase 4.2 picks once.
  - **Compatibility with Phase 5 event-sourced replay.** Phase 5
    aims for *generic* replay over events / traces / plans /
    applications. Phase 4 ships a *route-decision* replayer
    only; the two should converge but don't have to share an
    executor surface.
  - **`fallbacks_used` semantics.** ExecutionTrace records this
    today but the population is sparse. Phase 4.1 should decide
    whether SchedulerPlan also records fallback decisions
    explicitly (they're a route decision too) or whether we lean
    on the existing trace field.

## Decision gate before opening 4.1 commits

Stop and re-evaluate before writing any 4.1 implementation if:

  - The `random_state` placeholder turns out to be load-bearing
    earlier than expected — i.e. the very first site we look at
    has unbounded RNG draws. In that case, design `random_state`
    in 4.0 before 4.1 ships.
  - The `llm_call_summary` size for a typical conv-26 question
    exceeds ~10 KB after canonicalisation. If it does, prompt
    hashing alone is not enough and Phase 4.1 needs a separate
    blob log.
  - Phase 6 namespace isolation turns out to be insufficient for
    "no mutation of original scope" — e.g. some shared singleton
    holds state outside the resolver. Investigate before
    landing 4.2.

If none of those triggers fire and the seven §1–§7 answers above
remain accepted, Phase 4.1 opens with `tests/bmam2/test_route_plan_log.py`
red and a `SchedulerPlan` schema commit.

## Reconciliation note vs `03-trace.md`

`03-trace.md` (Phase 3.1) explicitly stated: "Phase 3.1 does NOT
feed traces into any plasticity signal (Phase 3.2+)" and "passive
observer". Phase 4 inherits the same shape — passive observation
*plus* a structured plan record. The plan does NOT cause a request
to behave differently. It is observed-only until Phase 4.2's
replay executor reads it.

ExecutionTrace's locked 13-field schema does **not** change in
Phase 4. SchedulerPlan is a new sibling record.
