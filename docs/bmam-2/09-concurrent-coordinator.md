# Phase 9 — Concurrent coordinator pool (design)

> Status: **design — locked options, recommendation flagged**
> Branch: `bmam-2`
> Predecessors:
>   - `01-lifecycle.md` (coordinator state machine)
>   - `06-namespace-isolation.md` (scope storage substrate)
> Successor: red tests → coordinator-pool impl → tear-down /
>   eviction → ops-status pool telemetry

## Goal

> 10 active scopes can serve concurrent HTTP requests
> through one BMAM process without `_maybe_switch_scope`
> serializing them. A request for scope B doesn't have to
> wait for the request for scope A to drain.

## Why now

Phase 7/8 made BMAM a real per-tenant system (BYOK, quota,
hard-delete, cost visibility). The serialized
`_maybe_switch_scope` pattern is the last closed-beta-scale
ceiling. Today an operator can ship to 2-3 simultaneously
active tenants per worker; above that, request latency
degrades because scopes serialize.

Workaround that exists today: run multiple uvicorn workers
(`--workers 4`) with a sticky-by-scope load balancer. That
shifts the parallelism out of BMAM, at the cost of N times
the process memory. Acceptable for ~10-tenant closed beta;
not great for ~50.

## Hard boundary

| Phase 9 may change                                  | Phase 9 must NOT change                                       |
|-----------------------------------------------------|---------------------------------------------------------------|
| `MiddlewareAdapter._maybe_switch_scope` logic       | brain-region algorithms / prompts / event vocabulary          |
| coordinator constructor / lifecycle                 | tenant scope-isolation contract (`06-namespace-isolation.md`) |
| per-scope state attach / detach order               | manifest / quota / cost-meter contracts (Phase 7 + 8)         |
| ops-status — new `coordinator_pool` block           | API surface (routes / Pydantic models)                        |

## Design space

### Option A — In-process per-scope coordinator pool

Keep N coordinator instances alive at once, keyed by scope.
LRU-evict when the pool is full and a fresh scope arrives.
Each coordinator owns its own FAISS index, KG, hippocampus
state in memory.

**Cost**: linear memory in N. Each coordinator's working set
is ~100-500 MB at LoCoMo-scale (estimate from
`benchmark_memory.py` peak RSS). Pool size 10 = 1-5 GB
just for coordinators.

**Pros**:
  - No deployment change for operators (works in any uvicorn
    config).
  - Hot-cache hits are instant (no scope-switch tear-down).
  - Cleanest match with Phase 6 namespace isolation: each
    coordinator's state lives in `data/{scope}/`, never
    cross-contaminates.

**Cons**:
  - Memory ceiling per process limits how many tenants per
    box; operator must tune pool size + worker count.
  - LRU eviction needs careful tear-down (lifecycle order
    matters — see Phase 1.0 lifecycle doc).

### Option B — Worker-per-scope process model

Use uvicorn `--workers N` with sticky-by-scope routing at
the load balancer (nginx `ip_hash` or per-key custom
hashing). Each worker handles a deterministic subset of
scopes; within a worker, the existing single-coordinator
serialization is fine because there's no cross-scope
interleaving.

**Cost**: N processes × full BMAM memory footprint. Worse
than A for the same simultaneous-active-count.

**Pros**:
  - Zero BMAM code change. Operator deploys it differently.
  - Process boundary is a hard isolation guarantee — a
    crash in one worker only takes down that worker's
    scopes.
  - Existing systemd / Compose templates extend cleanly.

**Cons**:
  - Operator must run a load balancer with sticky routing.
    Adds nginx config, deployment complexity.
  - Lossy if a worker dies — its tenants see request errors
    until the LB rebalances.
  - Restart cost: N × coordinator-init time.

### Option C — Worker pool of "warm" coordinators per worker

A hybrid: each worker keeps a small in-process pool (Option
A internals at pool size 2-3) AND multiple workers (Option
B). Most expensive in memory, lowest tail-latency.

**Pros**:
  - Best perf under realistic load mix.

**Cons**:
  - Most memory. Most deployment complexity. Most
    test surface.

## Recommendation: Option A with pool_size=4 default

For closed beta scale (≤50 tenants, ≤10 simultaneously
active), Option A at pool_size 4 covers the common case
without forcing operators to learn sticky load balancing.
Memory ceiling per worker is ~2 GB which fits a single
modest VM.

Option B remains AVAILABLE — operators who already run
multi-worker uvicorn just keep doing that. Phase 9 doesn't
break it.

Option C is overkill for closed beta. Revisit at Stage 4.

## Implementation phases (Option A)

| Phase | Title                                                          | Status |
|-------|----------------------------------------------------------------|--------|
| 9.1   | Design (this doc)                                              | next   |
| 9.2   | Red tests: CoordinatorPool — capacity, LRU eviction, isolation | —      |
| 9.3   | CoordinatorPool impl — dict + asyncio.Lock per scope           | —      |
| 9.4   | MiddlewareAdapter integration — `_get_coordinator(scope)`      | —      |
| 9.5   | ops-status `coordinator_pool` block — size, hits, evictions    | —      |
| 9.6   | tear-down sequencing — lifecycle (stop + persist) on eviction  | —      |

## Out of scope (Phase 9 will NOT ship)

- Cross-process coordinator sharing (would require shared
  memory or a separate stateful service — Phase 10+).
- Auto-scaling pool size based on observed load (constant
  default + env override only).
- Per-scope memory budget enforcement (a tenant with a huge
  KG can OOM the worker; mitigation is operator picks a
  smaller pool_size or runs more workers).
- Coordinator-to-coordinator messaging (brain regions
  remain scope-internal — no cross-scope agent calls).

## Notes on testability

The lifecycle state machine from `01-lifecycle.md` makes
Phase 9 testable: each coordinator goes through
``constructed → wired → resources_ready → attached →
running → stopped → resources_ready`` deterministically.
The pool's eviction path is one `stop()` call away from
returning resources to the OS.

Tests will:

  - Construct a CoordinatorPool with capacity 2.
  - Get coordinators for scopes A, B → both alive.
  - Get coordinator for scope C → A or B evicted (LRU).
  - Verify the evicted coordinator went through `stop()`.
  - Verify the active coordinators are isolated
    (data writes to A don't appear in B).
  - Verify concurrent gets for the same scope return the
    SAME instance (no double-construction).
