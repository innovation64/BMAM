# Phase 6 — Namespace Isolation (design)

> Status: design  •  Branch: `bmam-2`
> Predecessors: `00-rfc.md`, `01-lifecycle.md`, `02-memory-event.md`,
> `03-trace.md`, `03-plasticity-consumption.md`
> Successor: `04-replay.md`, `05-event-sourcing.md` (deferred)

This document is the contract that Phase 6 tests assert against.
If implementation diverges, update the document — do not let the
contract drift implicitly.

## Goal

**Same `BrainInspiredCoordinator` instance, same BMAM process — a
write made under `attach_state(scope=A)` must never be visible
under `attach_state(scope=B)`, and vice versa, across every
storage class the system owns.**

Phase 6 is **not** about multi-tenant servers, sandboxing,
authentication, or per-scope LLM keys. Those are out of scope
for this contract; they may build on top of namespace isolation
later. The first objective is the substrate: turn `scope` from a
label that *some* logs happen to honour into a hard boundary that
*every* persistent and semi-persistent store honours.

## Why now (Phase 6 before Phase 3.3)

Phase 3.3's locked rules in `03-plasticity-consumption.md` say
"a HEURISTIC signal must never update a *global* weight" and
"`reliability < 0.8` may only update *user/task scope* weight."
Today the words "global" and "user/task scope" have no enforcement
mechanism — `scope` is a string passed to `attach_state()` that
some Phase-2/3 logs respect and **most other stores ignore**
(see Audit below). Letting Phase 3.3 ship before that enforcement
exists means a single mis-attributed signal can silently corrupt
the routing/persona/calibration JSON files that every future
scope reads from.

So Phase 6 lands first: harden `scope`, then re-open Phase 3.3.

## Hard boundary — what 6 may and may not change

```
6 may change                            6 may NOT change
──────────────────────────────────      ───────────────────────────
storage paths to be scope-prefixed      legacy answer / routing logic
in-memory caches that survive a scope   retrieval algorithms
  switch                                LLM prompts
default-scope fallback resolution       Phase 2.x event vocabulary
ScopePathResolver helper                Phase 3.x trace / signal schemas
```

Phase 6 must remain answer-equivalent to pre-6 code when the
process only ever uses one scope (the legacy `default` scope).
This is the same passive-observer discipline that Phases 2 and 3
ran under: re-target where state lives, do not change *what* the
state means.

## Audit baseline — what is and isn't scoped today

Anchored to the Phase-2/3 commit chain on `bmam-2`. Verify with
`grep -n` against the cited file before assuming any line still
matches; the audit was taken on 2026-05-02.

### Already per-scope (Phase 2 / 3)

```
data/events/<scope>/events.jsonl                    Phase 2.1
data/traces/<scope>/<YYYY-MM-DD>/traces.jsonl       Phase 3.1
data/signals/<scope>/<YYYY-MM-DD>/signals.jsonl     Phase 3.2
```

### Still global (Phase 6 targets)

```
data/memory/brain_memory.db                MemorySystem  ← biggest
data/cache/faiss_index/                    FAISS embedding index
data/cache/knowledge_graph/                KG triples / nodes
data/cache/embedding/                      embedding cache
data/state/story_arc_state.json            StoryArc timeline
data/state/hippocampus_state.json          Hippocampus
data/state/prefrontal_state.json           Prefrontal
data/state/amygdala_state.json             Amygdala
data/state/basal_ganglia_state.json        BasalGanglia
data/state/prefrontal_weights.json         routing/fusion weights
data/state/calibration_state.json          confidence calibrator
data/state/persona_memory.*                persona / preferences
```

### Silent leak — in-memory caches across `attach_state(scope)` switch

`_attach_scope_state` reopens logs and rewires version managers,
but the agent objects themselves (`hippocampus`, `prefrontal`,
etc.) keep their Python-level caches: query caches, last-seen
embeddings, recent-context windows, soul state. Switching scope
without invalidating those caches lets scope A's recent activity
*influence* scope B's first request.

This is the most dangerous part of the audit because the leakage
is invisible at the file level — disk paths look isolated but
in-memory state is not.

### `'default'` hardcode landmines

There are seven sites in `src/coordination/` that fall back to
the string `'default'` when `_scope` is None:

```
brain_coordinator_refactored.py:~1235  initialize() fallback
brain_coordinator_refactored.py:~1507  start_system() fallback
brain_coordinator_refactored.py:~2110  trace emission
brain_coordinator_refactored.py:~2780  signal emission
brain_coordinator_refactored.py:~2949  signal context
memory_storage.py:~686                 metadata scope fallback
memory_storage.py:~955                 metadata scope fallback
```

Each of these is the kind of defensive `or 'default'` that turns
a missing-scope bug into a silent merge into the default
namespace. Phase 6 must replace the implicit fallback with a
single explicit resolver (`ScopePathResolver.current_or_raise()`)
so a missing scope is loud, not silent.

## Phase split

  - **6.0 — docs (this document)**
    Locks the path layout, the `ScopePathResolver` shape, the
    cache-invalidation contract, and the migration order. No code
    yet.
  - **6.1 — red tests**
    Acceptance test files asserting:
      - cross-scope read isolation (every store)
      - default scope path compatibility
      - in-memory cache invalidation on scope switch
      - `'default'` hardcode replaced
    Tests fail until 6.2 lands.
  - **6.2 — implementation**
    `ScopePathResolver`, scoped storage roots for the seven
    global stores listed above, cache-invalidation hooks in
    `_attach_scope_state`, removal of the seven `'default'`
    fallbacks (replaced with the resolver). Behaviour-equivalent
    for single-scope (legacy) usage.

## Locked decisions

### L1. Layout: `data/<scope>/<store-type>/...`

The new layout is *scope-first*, store-type-second:

```
data/<scope>/events/events.jsonl                    (was data/events/<scope>/...)
data/<scope>/traces/<YYYY-MM-DD>/traces.jsonl
data/<scope>/signals/<YYYY-MM-DD>/signals.jsonl
data/<scope>/memory/brain_memory.db
data/<scope>/cache/faiss_index/
data/<scope>/cache/knowledge_graph/
data/<scope>/cache/embedding/
data/<scope>/state/story_arc_state.json
data/<scope>/state/hippocampus_state.json
data/<scope>/state/prefrontal_state.json
data/<scope>/state/amygdala_state.json
data/<scope>/state/basal_ganglia_state.json
data/<scope>/state/prefrontal_weights.json
data/<scope>/state/calibration_state.json
data/<scope>/state/persona_memory.*
```

**Why scope-first:** a single `cp -r data/<scope>/ /backup/` snapshots
everything that belongs to a scope. Clearing a scope is one
`rm -rf`. Moving a scope to a different machine is a single
directory copy. Mixed-prefix layouts (some `<scope>/store/`, some
`store/<scope>/`) make every operation a multi-step shell loop.

**This is a change** from the Phase 2/3 logs which used the
`data/<store>/<scope>/...` shape. Phase 6 migrates those during
6.2 (read both layouts on startup, write only new layout — see
L4 default-scope migration).

### L2. `ScopePathResolver` is the only public path API

```python
class ScopePathResolver:
    def __init__(self, data_dir: Path, scope: str): ...

    @property
    def root(self) -> Path: ...                    # data/<scope>/

    @property
    def memory_db(self) -> Path: ...               # state/memory/...
    @property
    def faiss_index_dir(self) -> Path: ...
    @property
    def knowledge_graph_dir(self) -> Path: ...
    @property
    def embedding_cache_dir(self) -> Path: ...
    @property
    def state_dir(self) -> Path: ...               # data/<scope>/state/
    @property
    def events_log_path(self) -> Path: ...
    @property
    def traces_root(self) -> Path: ...             # data/<scope>/traces
    @property
    def signals_root(self) -> Path: ...
    @property
    def applications_root(self) -> Path: ...       # Phase 3.3 audit
```

Every storage class accepts a `ScopePathResolver` (or constructs
one from `(data_dir, scope)`) at attach time. **No storage class
may compute its own paths from `BMAMPaths` constants any more.**
That rule turns the resolver into a single chokepoint where
namespace bugs can be found.

`BMAMPaths` constants stay — they hold the `data_dir` root and
filename-only constants like `'events.jsonl'` — but the
join-into-a-full-path step belongs to the resolver.

### L3. Cache invalidation contract on scope switch

`_attach_scope_state(scope)` must, before any request can
arrive on the new scope, do a hard reset of every stateful
in-memory cache that could otherwise leak. The contract is:

```python
def _invalidate_in_memory_caches(self) -> None:
    # Per-agent caches — each agent must implement clear_caches()
    # for Phase 6. Default impl raises NotImplementedError until
    # the agent has been audited.
    for agent in self._scope_dependent_agents:
        agent.clear_caches()
    # Cross-cutting caches.
    self.confidence_calibrator.clear_session_state()
    self.routing_manager.clear_session_state()
    if self.brain_retrieval is not None:
        self.brain_retrieval.clear_query_cache()
    if self.story_arc is not None:
        self.story_arc.clear()
```

Every `clear_caches()` must be cheap (no network, no DB) and
synchronous. The audit step in 6.2 is "list every `self._cache`
/ `self._last_*` attribute on every agent class and add it to
the corresponding `clear_caches()`."

**Same-scope re-attach also clears.** `attach_state(scope=A)`
called twice in a row still runs `_invalidate_in_memory_caches`
both times. We deliberately do **not** optimise the
"detected-no-change" path. Detecting that nothing changed across
an attach is itself a stateful invariant we'd then have to
maintain — and the cost of getting that wrong (a stale cache
silently surviving a real scope change that the optimiser
mis-classified) is much higher than the cost of an extra
microsecond clear. Simple is reliable.

This is the only Phase 6 work that **changes runtime behaviour
in single-scope usage**: a no-op invalidation runs at every
`attach_state` call. It must therefore be cheap enough that the
single-scope golden-path tests remain green. Acceptance: a
single-scope smoke run shows `< 5 ms` total `_invalidate_in_memory_caches`
overhead per `attach_state` call. (Measured, not asserted —
this is a budget, not a hard test.)

### L4. Default-scope back-compat — legacy path mapping

For the `default` scope, the resolver reads from **both** the new
layout and the legacy layout, with the new layout winning on
write:

```
read order:    data/default/<store>/...      ← new (preferred)
               data/<store>/<scope=default>/ ← legacy (fallback)

write target:  data/default/<store>/...      ← new (always)
```

This makes Phase 6 a **silent migration** for any process that
only ever uses the default scope:

  - First run after upgrade: legacy paths exist. Reads succeed.
  - Each write produces a file in the new path. The system slowly
    "fills in" the new layout.
  - A migration script (deferred) can later be run offline to
    move the rest.

For non-default scopes, the legacy fallback is **not** consulted.
Phase 2/3 logs already wrote to scope-specific paths; we treat
`'default'` as the only ambiguous scope name worth supporting.

### L5. Missing-scope is loud, not silent

After Phase 6, `attach_state(scope)` is the only path to a usable
coordinator. If any code path reaches a scoped storage operation
without a current scope, the resolver raises:

```python
class ScopeNotAttachedError(LifecycleStateError):
    """Raised when a scoped resource is requested before
    attach_state(scope) has been called.
    """
```

The seven `or 'default'` fallbacks listed in the audit baseline
are removed. Production paths reach scoped storage only via the
resolver, which is set at `attach_state` time and unavailable
before. Tests that need the legacy fallback explicitly call
`attach_state('default')`.

## Q-locked decisions

### Q1 — when is a write deemed "isolated"?

A write is isolated if and only if a fresh process started against
the same `data/` directory, attached to a *different* `scope`,
returns `False` for every existence/lookup probe of that write.

This is verified by the cross-scope-read tests: write under scope
A in process 1; in process 2 attach to scope B; assert every
relevant `read_*` / `query_*` API returns empty. We use a fresh
process — not just a fresh attach in the same process — so any
in-memory cache that might cheat the test is bypassed.

### Q2 — what is the `scope` value space?

Phase 6 treats `scope` as an opaque non-empty string with a
character allowlist:

```text
scope_pattern = ^[a-zA-Z0-9._-]{1,64}$
```

The allowlist exists so the scope can be a directory name on any
reasonable filesystem without escaping. Anything that fails the
pattern is rejected at `attach_state` with a `ValueError`.

`'default'` is reserved (it is the back-compat scope from L4) but
is otherwise a regular scope value. There is no special-cased
empty scope; absence is represented by `_scope = None` and a
required `attach_state` call before use.

### Q3 — does Phase 6 introduce per-scope LLM clients?

**No.** LLM clients, embedding services, KG builders, and other
stateless capabilities remain process-singletons. Phase 6 is
about state, not capabilities; per-scope LLM keys are a future
concern that builds on top of Phase 6.

### Q4 — concurrent multi-scope access

Phase 6 does NOT support two scopes being attached at the same
time. `attach_state(B)` while attached to `A` raises (this is
already the Phase 1 lifecycle behaviour) — the only path is
`stop` + `attach_state(B)`. A future phase may relax this; not
this one.

The acceptance test set is therefore *sequential multi-scope*:
attach A, write, stop; attach B, read-must-return-empty, write,
stop; attach A again, read-A-must-still-see-A-writes.

### Q5 — what happens to existing `data/events/<scope>/` etc.?

L4's "read both, write new" rule applies. The old paths remain
readable for the `default` scope. For other scopes that already
have data in the old layout (some Phase 2.2 / Phase 3.2 test
runs may have produced these), the implementation in 6.2 includes
a one-time auto-migration on first attach: if the new layout is
empty and the old layout is non-empty, move (not copy) the files.
Migration is logged and idempotent.

### Q6 — relationship to Phase 5 event sourcing

Phase 6 makes Phase 5 *easier*, not harder: scope-first paths
mean an event-sourced reconstruction can be done by reading one
directory subtree per scope. The `applications_root` property is
already in the resolver so Phase 3.3 (consumed signals → audit
log) lands inside scope boundaries from day one.

### Q7 — relationship to Phase 3.3 (deferred)

Phase 6 does NOT consume PlasticitySignals. It only ensures that
when 3.3 finally consumes them, the consumer's "global vs scoped"
write is enforced by *path*, not by *intent*. After 6.2:

  - A `user_scope` consumption writes to
    `data/<scope>/state/prefrontal_weights.json` — invisible to
    other scopes.
  - A `global` consumption writes to
    `data/_global/state/prefrontal_weights.json`.

The `_global` "scope" is a reserved name that Phase 6.0 does
**not** introduce. It is mentioned here only so the Phase 3.3
re-opening doc knows where to put the path. Phase 6.2 leaves the
filesystem layout extensible without committing to it.

## Storage layout (final)

```
data/
├── default/                       ← legacy back-compat scope
│   ├── events/events.jsonl
│   ├── traces/<YYYY-MM-DD>/traces.jsonl
│   ├── signals/<YYYY-MM-DD>/signals.jsonl
│   ├── memory/brain_memory.db
│   ├── cache/faiss_index/
│   ├── cache/knowledge_graph/
│   ├── cache/embedding/
│   └── state/{hippocampus,prefrontal,amygdala,basal_ganglia,
│              story_arc,prefrontal_weights,calibration,persona}.{json,*}
├── <scope_a>/
│   └── ... (same shape)
├── <scope_b>/
│   └── ... (same shape)
└── (legacy paths preserved read-only for default scope)
```

## Acceptance gates

### Phase 6.0 (this commit)

  - This document exists.
  - L1–L5 + Q1–Q7 are reviewed by the user.
  - No source code changed.

### Phase 6.1 (red tests)

Test files under `tests/bmam2/`:

  - `test_scope_path_resolver.py`
    - resolver builds correct paths for every store-type
    - `default` scope reads both legacy and new layouts
    - non-default scope reads only new layout
    - `ScopeNotAttachedError` on resolver-without-scope
    - scope name allowlist enforcement (Q2)
  - `test_storage_isolation.py`
    - **cross-scope read returns empty** for every store-type
    - same-scope re-attach returns prior writes
    - sequential `A → B → A` round-trip preserves A's writes
  - `test_cache_invalidation_on_attach.py`
    - every wired agent's `clear_caches()` runs on attach
    - same-scope re-attach also clears (no optimised skip path)
    - legacy agent without `clear_caches()` does not crash but
      logs a warning (so the agent-by-agent migration in 6.2
      can ship one agent at a time)
  - `test_default_scope_legacy_compat.py`
    - existing legacy paths produced by Phase 2/3 still read
    - new writes land in new layout
    - migration of orphaned old layout to new layout (Q5)

All red until 6.2.

### Phase 6.2 (implementation)

  - `src/coordination/scope_paths.py` — `ScopePathResolver` +
    `ScopeNotAttachedError`.
  - Brain-region agents grow `clear_caches()`.
  - `_attach_scope_state` calls `_invalidate_in_memory_caches`.
  - The 7 storage classes listed in the audit accept a
    `ScopePathResolver` and use it instead of `BMAMPaths` for
    every join.
  - The 7 `or 'default'` fallback sites removed in favour of
    `coordinator.scope_paths.current_or_raise()`.
  - `tests/bmam2/` 6.1 suite green.
  - Pre-Phase-6 single-scope smoke test still passes.

### Phase 6 done condition

  - All 6.1 + 6.2 tests green.
  - One full LoCoMo (or whatever the user picks) smoke under
    a single `default` scope shows no regression vs the
    `9e18fc8` baseline. Per the revised RFC validation
    philosophy, this is a smoke check, not a hard gate.
  - Phase 3.3 doc remains valid — the user/task-scope
    enforcement it asks for is now achievable.

## Order of work

The Phase 6 implementation is split across **5 sub-phases**, not
one. The split is failure-cost ascending: each sub-phase builds
the smallest hard boundary the next one can rely on, and lands
as its own commit chain.

```
6.0  docs (committed at 02209ff; this commit revises §L3 + §6.1)
6.1  red tests — 4 files, all red, covering the resolver,
     storage isolation, cache invalidation, and default-scope
     legacy compat.  No implementation yet.
6.2  ScopePathResolver + ScopeNotAttachedError module only.
     No coordinator wiring, no storage migration. Goal: turn
     the 6.1 resolver tests green.
6.3  Coordinator integrates the resolver into attach_state +
     cache invalidation. Replace the 7 `or 'default'`
     fallbacks. Goal: turn the 6.1 cache-invalidation test
     green and lock missing-scope-is-loud.
6.4  Migrate JSON state paths (story_arc, hippocampus,
     prefrontal, amygdala, basal_ganglia, prefrontal_weights,
     calibration, persona) through the resolver. Goal: half of
     the storage_isolation test green; legacy default-scope
     compat green.
6.5  Migrate the heavy stores (memory DB, FAISS index, KG
     store, embedding cache). Goal: full storage_isolation
     test green; namespace boundary complete.
```

Do **not** roll 6.2–6.5 into one commit chain. The point of the
split is that 6.3 ships a hard boundary (resolver + missing-scope
loud) before any storage migration, so that if 6.4 or 6.5 hits
unexpected coupling we still have a working namespace primitive
to retreat to.

## Open questions deferred to a Phase 6 implementation kickoff

These are explicitly **not** locked here. They are flagged so
the 6.2 commits can answer them in PR descriptions, not in
silence:

  - Concurrent persona-memory queries from different scopes during
    a transition window — does any service hold a long-lived DB
    connection that needs explicit close on `stop`?
  - `BMAMPaths` deprecation timeline. Phase 6 removes most of the
    "compute path here" callers; a future phase deletes the
    constants entirely.
  - Whether the auto-migration in Q5 should be opt-in
    (`BMAM_AUTO_MIGRATE=1`) for production users vs default-on
    for development.
  - Per-scope quotas (max disk per scope, max events/sec). Out
    of scope for 6, but scope-first paths make it a one-`du`
    away when needed.

## Decision gate before opening 6.1 commits

Stop and re-evaluate before writing any 6.1 code if:

  - The user's intended deployment shape changes (e.g. genuine
    multi-tenant server lands first, requiring per-scope LLM
    keys before namespace isolation).
  - Anyone proposes treating `scope` as anything other than an
    opaque opaque string — e.g. baking user_id semantics into
    it. Scope is plumbing; identity is a higher layer.
  - The resolver design (L2) starts accumulating store-specific
    methods faster than store-types are migrated. That is a
    sign the resolver is the wrong shape; switch to a
    per-store-class adapter pattern instead.

If none of these triggers fire, the next step is
`tests/bmam2/test_scope_path_resolver.py` red, then the rest of
6.1.
