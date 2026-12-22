# Phase 2 — `MemoryEvent` unified write stream (design)

> Status: design  •  Branch: `bmam-2`  •  Parent: `00-rfc.md`  •  Predecessor: `01-lifecycle.md`

This document is the contract that Phase 2 tests assert against. If
implementation diverges, update the document — do not let the
contract drift implicitly.

## Goal

There are six entry points in BMAM that write to memory today:

  1. `MemoryCoordinator.store_memory_with_timestamp` — full event-
     segmentation pipeline used during conversation ingest
  2. `MemoryCoordinator.store_memory_if_needed` — lighter online-
     conversation path
  3. Persona preference extraction (coordinator-level late write)
  4. Late-write fan-out to prefrontal / amygdala / basal_ganglia
  5. Environment feedback + adaptive-shaping callback
  6. Background consolidation / forgetting / reconsolidation

Each writes through different code; each does its own segmentation,
indexing, KG insertion, and idempotency handling. The result is
exactly the failure mode the design review §3 names: the same fact
can land in storage with different shapes depending on which path
saw it first.

Phase 2 establishes a single canonical `MemoryEvent` stream that
**observes** every write. It does not yet replace any path.

## Hard boundary — passive observer only

Phase 2 is **observation, not migration**. State this explicitly so
no later iteration drifts into "while we're here, let's also fix…".

Phase 2 does NOT:

  - replay events (Phase 5)
  - undo / time-travel (Phase 5)
  - replace any existing storage (Phase 5+)
  - add backfill of existing memories (not on roadmap)
  - add a multi-process bus (never; single-process is sufficient)
  - migrate any consumer to read from the bus (Phase 3+)

Phase 2 does:

  - define the `MemoryEvent` schema
  - implement an in-process append-only event bus
  - persist events to a per-scope JSONL log
  - have the **two main write paths** (#1 and #2 above) emit events
    in addition to their existing writes
  - prove that LoCoMo behaviour, memory state on disk, and
    deduplication of same-content writes are all unchanged

The four other write paths (#3–#6) are **deferred to a follow-up
sub-phase or Phase 3** depending on what the audit data justifies.

## Phase split

Three sub-phases, mirroring the Phase 1 pattern:

  - **2.0 — docs + red tests**
    This document, plus the three test files
    (`test_memory_event_schema.py`,
    `test_memory_event_log.py`,
    `test_memory_event_passive_observer.py`).
    Tests fail at collection because the module doesn't exist yet.

  - **2.1 — schema + scoped append-only log + passive bus**
    `src/coordination/memory_events.py` defines the schema and the
    bus. Scoped log file is created on `attach_state(scope)`.
    Bus has no subscribers from existing code; tests verify it
    accepts events and persists them correctly. Lifecycle
    integration: bus is constructed in `wire()`, log is attached in
    `attach_state(scope)`, both torn down in `stop()`.

  - **2.2 — wire two main write paths**
    `store_memory_with_timestamp` and `store_memory_if_needed`
    publish events alongside their existing writes. Acceptance
    gate: LoCoMo conv-26 unchanged in mean and pass rate; memory
    state on disk byte-identical to baseline; for every write
    that lands in legacy storage there is exactly one
    corresponding `MemoryEvent` in the log.

## Q1 — `MemoryEvent` minimum schema

Eight required fields. Anything not on this list is optional /
extension metadata.

```text
MemoryEvent {
  event_id:         str       # uuid4 hex; unique per event
  schema_version:   int       # bump on every breaking change; 1 in 2.1
  scope:            str       # e.g. 'default', or a user/task/version
                              # triplet later; matches lifecycle scope
  ts:               float     # ingest time, epoch seconds (system clock)
  type:             str       # event type from the controlled vocabulary
                              # below — Phase 2 ships with five types
  source:           str       # the code path that emitted this event,
                              # e.g. 'store_memory_with_timestamp'
  content:          dict      # opaque type-specific payload, must be
                              # JSON-serialisable
  idempotency_key:  str       # see Q4
}
```

Optional metadata block:

```text
metadata: {
  provenance_tier:  int (1..4)   # see Q5
  salience:         float (0..1) # if known
  reward:           float | null # if attached to a reward signal
  event_time:       float | null # when the in-content event happened
                                 # (vs ts, which is ingest time)
  parent_event_ids: list[str]    # for events derived from earlier ones
  notes:            str          # debug-only, never read by code
}
```

Phase 2 ships with five `type` values. New types must be added
explicitly to this list before code emits them — do not let the
vocabulary grow implicitly.

  - `INGEST`         — raw user input enters the system
  - `INGEST_TURN`    — a single conversation turn (User+Assistant pair)
  - `EXTRACT_FACT`   — a fact derived from one or more INGEST events
  - `EXTRACT_PREF`   — a preference derived similarly
  - `KG_TRIPLE`      — a knowledge-graph triple derived

Phase 2.2 wires only `INGEST` and `INGEST_TURN` events from the
two write paths. The other three types are placeholders ready for
Phase 3 / 4 when their respective paths are added.

## Q3 — sync emit vs async queue (CONFIRMED)

**Sync contract, per-request buffering allowed internally.**

The contract is a visibility guarantee, not a per-line fsync
requirement:

```text
After the coordinator's process_user_input / store call returns,
every MemoryEvent emitted during that call is visible in the
scoped log.
```

What it does NOT promise:

  - That `bus.emit(event)` itself flushes to disk. Phase 2.1 may
    leave the event in a Python file buffer or an in-process
    queue.
  - That events are visible to a separate process tailing the
    log file *before* the request returns.

How implementations satisfy it:

  - **Phase 2.1**: simple sync `append` — write the JSON line via
    a buffered file handle. `flush()` is a separate method;
    Phase 2.1 does not yet call it because no caller is wired in.
  - **Phase 2.2**: the coordinator's request handler calls
    `bus.flush()` once at the end of the request, after the
    response is generated. Multiple events from a single request
    flush together. Per-event `fsync()` is avoided.

The acceptance test in 2.2 reads:

  ```text
  process/store call returns ⇒ event visible in scoped log
  ```

Not:

  ```text
  bus.emit(event) returned ⇒ event already on disk
  ```

This protects LoCoMo latency from being punctured by
fsync-per-event. If a future phase needs per-event durability
(crash recovery beyond the request boundary), Phase 5 is the
right place — not Phase 2.

## Q4 — `idempotency_key` generation

Default formula:

```text
idempotency_key = sha256(
  scope || '\0' ||
  type  || '\0' ||
  canonical_json(content)
).hexdigest()[:32]
```

Where `canonical_json` is `json.dumps(content, sort_keys=True,
separators=(',', ':'), ensure_ascii=False, default=str)`.

Properties:

  - Same `(scope, type, content)` from any source path produces the
    same key — duplicate writes collapse.
  - Different scopes never collide.
  - Different content (even by one character) produces a different
    key.
  - 128-bit truncation is sufficient for collision resistance at
    the per-scope event volumes we expect.

Callers may override the key when they know better — e.g.,
`store_memory_with_timestamp` already has a stable
`memory_id`, which can be used directly as the idempotency_key.
The bus accepts either a generated key or a caller-supplied one.

What `idempotency_key` does NOT do in Phase 2:

  - It does not block the second emit. The bus appends both
    events to the log; the *consumer* (added in Phase 3) is the
    one that deduplicates. This keeps Phase 2 strictly
    observational.

## Q5 — provenance tier

`metadata.provenance_tier` is an int 1..4:

  - 1 — user-authored prose (typed by user, transcribed audio)
  - 2 — user-curated quotation from an external source
  - 3 — machine-extracted from raw user content (LLM extraction
        pipelines, fact_recall, preference_extraction)
  - 4 — machine-inferred connection (KG triple, embedding-derived
        association, predicted relationship)

Initial mapping for Phase 2.2:

  - `INGEST` from raw user input  → tier 1
  - `INGEST_TURN` (full turn)      → tier 1 for the user side,
                                      tier 3 for the assistant side
                                      (assistant generated it from
                                      LLM call)

When a path cannot determine tier, use 3 as the conservative
default and note in `metadata.notes`.

## Q6 — event log storage (CONFIRMED)

**JSONL for Phase 2. SQLite reconsidered in Phase 5, not now.**

Reasoning:

  - Phase 2 is passive observer. It does not query, index,
    transactionally update, or concurrently read events.
  - Adopting SQLite now would drag Phase 5 problems (schema
    migration policy, transaction boundaries, scope-table
    design, concurrent reader semantics) into a phase whose
    goal is to *observe*, not query.
  - JSONL is inspectable by `cat` / `jq` / a text editor —
    valuable when debugging the first paths to publish events
    in Phase 2.2.
  - Migration JSONL → SQLite in Phase 5 is a one-pass script
    over append-only data; risk is low.



One JSONL file per scope:

```text
data/events/<scope>/events.jsonl
```

Format: one event per line, UTF-8, JSON, no trailing comma. The
lifecycle binding:

  - `wire()`: bus instance is constructed; no log file yet.
  - `initialize_resources()`: `data/events/` directory ensured to
    exist (mkdir -p).
  - `attach_state(scope)`: `data/events/<scope>/events.jsonl` is
    opened append-mode and bound to the bus.
  - `stop()`: log file is closed.
  - `persist()`: log already persistent (every emit fsyncs); no
    extra work.

Rotation, compression, and pruning are Phase 5 concerns. Phase 2
just keeps appending to a single file per scope.

Concurrency: single-process, single asyncio loop. Append from
within a coroutine is safe with a per-bus `asyncio.Lock` (or a
threading lock if any synchronous emit ever happens — Phase 2
explicitly forbids cross-thread emits to keep the model simple).

## Q7 — initial consumers

**None.** Phase 2 has zero consumers reading from the bus. The
log exists; nothing reads it.

This is the entire point of "passive observer first". Existing
brain regions / KG / vector index / FAISS / etc. continue to
read and write through their direct legacy paths. Phase 3+
introduces consumers when ExecutionTrace + PlasticitySignal need
them.

## Q8 — what's deferred to Phase 5+

Explicitly out of scope for any Phase 2 sub-phase:

  - **Replay**: reconstructing brain-region state by replaying the
    log against an empty coordinator. Phase 5.
  - **Undo / time-travel**: popping events off the log and
    recomputing. Phase 5.
  - **Storage replacement**: making the JSONL log the *primary*
    storage and treating brain-region state as materialised views.
    Phase 5+ depending on benchmarks.
  - **Backfill**: synthesising events for memories that already
    live in legacy storage from before Phase 2. Not on the
    roadmap.
  - **Multi-process bus**: distributing the bus across machines
    or processes. Never; the single-process bus is sufficient.
  - **Schema evolution / migration**: bumping `schema_version`
    means a careful migration; that's a Phase 5 problem.
  - **Garbage collection**: trimming old events. Phase 5 once
    rotation lands.

## Initial write paths (Q2 — what 2.2 wires)

Only two:

  1. `MemoryCoordinator.store_memory_with_timestamp`
     Emits one `INGEST` event per memory created, plus one
     `INGEST_TURN` event per logical conversation turn (when the
     caller passes turn metadata).
  2. `MemoryCoordinator.store_memory_if_needed`
     Emits one `INGEST_TURN` event per call.

Each path emits *after* its existing write succeeds (so a write
failure does not produce an orphan event). If `bus.emit` itself
raises, the failure is logged at WARN but does not propagate —
the legacy write succeeded, and missing one log line is
preferable to breaking the request.

The remaining four paths (#3–#6 in §Goal) are deferred:

  - persona preference extraction → Phase 3 alongside trace
  - prefrontal / amygdala / basal_ganglia late-writes → Phase 3
  - environment feedback + adaptive shaping → Phase 3
  - background consolidation / forgetting / reconsolidation →
    Phase 4 (these need event sourcing semantics first)

## Lifecycle integration

The bus and log are owned by the coordinator and follow the
lifecycle phases established in 01-lifecycle.md:

```text
construct      bus = None; log_handle = None
wire           bus = MemoryEventBus()  (no log yet)
initialize_resources    ensure data/events/ exists
attach_state(scope)     bus.attach_log(scope)  (opens JSONL)
start          (no change to bus)
stop           bus.detach_log()  (closes file)
persist        no-op for the bus; the log is already persistent
```

Phase 2.1 implements all the bindings; Phase 2.2 only flips the
emit calls in the two write paths.

## Acceptance gates

### Phase 2.0 (this commit set)

  - This document committed.
  - Three test files under `tests/bmam2/` exist and fail at
    collection because `src/coordination/memory_events` doesn't
    exist yet (the intended red state).

### Phase 2.1

  - `pytest tests/bmam2/test_memory_event_schema.py` green:
    schema validation, idempotency key formula, provenance tier
    rendering.
  - `pytest tests/bmam2/test_memory_event_log.py` green:
    open / append / round-trip / scope isolation / close.
  - `pytest tests/bmam2/test_memory_event_passive_observer.py`
    green for the bus + lifecycle integration. The "publish from
    write paths" tests in this file are skipped or xfail until
    2.2.
  - Existing `tests/bmam2/` suite (lifecycle) still 31 passed.
  - Smoke: legacy `BrainInspiredCoordinator()` + initialize +
    process_user_input on a trivial query does not raise; no
    event log file is created if no `INGEST_*` event is emitted
    yet.

### Phase 2.2

  - `pytest tests/bmam2/test_memory_event_passive_observer.py`
    fully green including the publish-from-write-paths tests.
  - LoCoMo conv-26 single-sample run regression ≤ 1% vs
    `locomo-c1-79.4` baseline (158/199 = 79.4%).
  - For every memory written by `store_memory_with_timestamp` or
    `store_memory_if_needed` during a run, exactly one
    `INGEST_TURN` event appears in the scope's log
    (instrumentation test, not a runtime invariant — counted
    after the run).
  - No new files appear under `data/memory/` or `data/state/`
    that did not exist on the baseline run.

## Order of work

The tests-first order:

  1. Write `docs/bmam-2/02-memory-event.md` — this file.
  2. Write `tests/bmam2/test_memory_event_schema.py` (red).
  3. Write `tests/bmam2/test_memory_event_log.py` (red).
  4. Write `tests/bmam2/test_memory_event_passive_observer.py`
     (red); the publish-from-write-paths tests are
     `pytest.mark.xfail(strict=True)` until 2.2.
  5. Implement `src/coordination/memory_events.py`:
     - `MemoryEvent` dataclass
     - `make_idempotency_key` helper
     - `MemoryEventBus` (sync emit, append to log, asyncio lock)
  6. Wire bus into `BrainInspiredCoordinator.wire()`.
  7. Wire log into `BrainInspiredCoordinator.attach_state(scope)`.
  8. Phase 2.2: emit from
     `store_memory_with_timestamp` and `store_memory_if_needed`
     (one or two-line edits each, after the existing write
     succeeds).
  9. Re-run lifecycle tests + bmam2 phase-2 tests + LoCoMo
     conv-26 smoke (single sample). Halt and revisit if any
     regression > 1%.

Stop. Wait for confirmation before writing any of (5)–(9).

## Confirmed design decisions

  - **Q3** — sync contract with internal per-request buffering.
    Visibility guarantee fires on call-return, not on
    `emit()`-return. Per-event fsync explicitly avoided.
  - **Q6** — JSONL. SQLite is a Phase 5 question, not a Phase 2
    question.

2.1 implementation may begin once 2.0 ships its red tests.
