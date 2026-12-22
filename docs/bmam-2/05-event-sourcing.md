# Phase 5 — memory event sourcing

> Status: design  •  Branch: `bmam-2`
> Predecessors: `02-memory-events.md` (Phase 2 schema),
> `04-replay-gate-fourth-run.md` (Phase 4 close).
> Purpose: lock 7 decisions before any 5.x code lands. Short
> by design. No implementation in 5.0.

## Why this phase exists

Phase 4 closed with the gate passing under file-pinning (memory
DB + vector index + embedding cache). The depth metric
(`jaccard_mean ≈ 0.67`) didn't meet the design's 0.75 ceiling,
and the cause is structural: file-pinning captures **all** the
state at one wall-clock instant — different files inside the
same snapshot can drift between each other by milliseconds, and
re-derived state (FAISS internal indices, retrieval ranking
tie-breaks) can't be reproduced from frozen bytes alone.

The next architectural layer is **event-sourced memory**: the
MemoryEvent log (Phase 2) is the authoritative write history;
materialized views are deterministically derived from it; a
"snapshot" is a known view-state at event `N`; replay-from-N
recomputes the rest.

Phase 5 doesn't replace Phase 4. It augments: when an
event-sourced snapshot is available for the request's scope,
the replay executor uses it for stronger fidelity. Otherwise
falls back to Phase 4 file-pinning.

## What Phase 5 explicitly does NOT do (in 5.0)

  - **Event-source every store.** Brain region SQLite, FAISS
    index, KV value store, etc. — all are out of scope until
    the narrow case proves out. Start with ONE store.
  - **Change MemoryEvent's schema.** Phase 2's locked event
    fields and `EVENT_TYPES` vocabulary stay. Phase 5 consumes
    what Phase 2 emits.
  - **Replace file-pinning.** Phase 4 stays. Phase 5 is an
    optional alternate path the executor can prefer when
    available.
  - **Add new event types beyond Phase 2's vocabulary.** If 5.x
    needs new types (e.g. compensating events for undo), that's
    a deliberate Phase 2 schema bump, not a side-effect of 5.x.

## Seven locks

### 1. Materialized view definition per store

**A materialized view is a deterministic function of the event
log up to a sequence number `N`:**

```python
View = state(events[:N])
```

**Locked v1 view: `MemoryFactView`** — derived from
`EXTRACT_FACT` events only. Each `EXTRACT_FACT` event's
`content` carries one or more facts (key-value or
subject-predicate-object); the view aggregates them into a
dict-of-current-facts. Why this view first:

  - Smallest possible reduction over the event vocabulary.
  - Already test-coverable in Phase 2 — `EXTRACT_FACT` events
    are emitted by the existing fact-extraction path.
  - Dict-of-strings serializes trivially as JSON for snapshot
    storage.
  - Conceptually closest to "the same fact extracted twice
    should converge on the same view," which is the
    determinism property Phase 5 actually claims.

The view interface (locked):

```python
class MaterializedView(Protocol):
    @property
    def view_id(self) -> str: ...        # 'memory_facts.v1'
    @property
    def event_filter(self) -> Set[str]:  # {'EXTRACT_FACT'}
    @property
    def state(self) -> Dict[str, Any]: ...

    def apply(self, event: MemoryEvent) -> None: ...
    def to_snapshot(self) -> Dict[str, Any]: ...
    @classmethod
    def from_snapshot(cls, payload: Dict[str, Any]) -> 'MaterializedView': ...
```

`apply` is the fold step. `from_snapshot` + iterating
remaining events == `apply`-ing all events from event 0.
Implementations are pure functions; tests can construct +
verify them without I/O.

**Other views deferred to later 5.x phases:**
  - `MemoryPreferenceView` — `EXTRACT_PREF` (5.6 candidate)
  - `KnowledgeGraphView` — `KG_TRIPLE` (5.7 candidate)
  - `IngestTurnLogView` — `INGEST_TURN` (5.8 candidate; mostly
    pass-through)

### 2. Snapshot cadence and format

**Cadence (locked v1):** snapshot is taken **on demand**, not
on a schedule. A 5.x caller (replay executor in 5.5, manual
inspection in 5.4) requests a view-state at event N; the
snapshot module computes it and optionally persists.

**Why on-demand vs. periodic:** periodic snapshots have an
ongoing capture cost (~few KB to a few MB per scope per N
events) that we don't yet have a budget for. The replay
executor only needs snapshots for the requests it actually
replays. Periodic cadence is a future 5.x once we know the
read pattern.

**Format (locked):** per-scope, per-view JSONL log:

```
data/<scope>/event_snapshots/<view_id>/<YYYY-MM-DD>/snapshots.jsonl
```

Each line is one snapshot record:

```json
{
  "snapshot_id": "<uuid hex>",
  "schema_version": 1,
  "view_id": "memory_facts.v1",
  "scope": "<scope>",
  "captured_at": <unix-ts>,
  "event_seq": <int>,
  "event_id_at_seq": "<event_id of events[event_seq-1]>",
  "state": <view-specific dict>
}
```

`event_seq` is the **count of events folded into the snapshot**,
NOT a monotonically-incrementing event number. Phase 2 doesn't
assign sequence numbers to events; we sequence them at fold time
by reading the log in canonical order. This is a Phase 5
*derived* property, not a Phase 2 schema change.

`event_id_at_seq` lets a snapshot consumer verify the snapshot
was built against the SAME tail of the event log they're now
reading from — if `events[event_seq-1].event_id` differs, the
log has been re-ordered or truncated and the snapshot is stale.

### 3. Event replay contract from MemoryEvent log

Locked function shape (5.2):

```python
def replay_view(
    *,
    events: Iterable[MemoryEvent],
    view_class: Type[MaterializedView],
    snapshot: Optional[MaterializedView] = None,
    until_event_id: Optional[str] = None,
) -> MaterializedView:
    """Fold ``events`` into a fresh ``view_class``, optionally
    starting from a pre-built ``snapshot`` and stopping after
    the event whose ``event_id`` matches ``until_event_id``."""
```

**Determinism contract (locked):**

  - Events are folded in canonical order: log file order
    (chronological by `ts`, with `event_id` as the tie-break
    so equal-ts events are stable across runs).
  - `view.apply(event)` only sees `event.content`; ambient
    state (current time, random sources, network) is forbidden.
    Tests verify by running `replay_view(events)` twice and
    asserting `state` is byte-equal.
  - Filter contract: `view.event_filter` is checked BEFORE
    `apply` is called; non-matching events are silently
    skipped. The replayer never passes an out-of-vocab event
    to `apply`.
  - `until_event_id` is exclusive of the named event NO —
    inclusive: the named event IS folded, then folding stops.
    (Pick one and lock; "inclusive" matches mental model
    "give me the view AT event X.")

**Idempotency contract:** `view.apply(e)` followed by
`view.apply(e)` again (same event) MUST be a no-op. Phase 2's
`idempotency_key` exists for exactly this; the view holds a
seen-set of keys.

### 4. Undo semantics

**Undo is one of the two reasons to event-source.** Lock the
contract before code lands.

**v1 (5.3) — undo == truncate-and-replay**:

```python
def undo_last_event(
    *,
    events: List[MemoryEvent],
    view_class: Type[MaterializedView],
) -> Tuple[List[MemoryEvent], MaterializedView]:
    """Drop events[-1], rebuild view from events[:-1]."""
```

Returns the surviving event list AND the recomputed view. The
caller decides whether to persist the truncation.

**Why not compensating events:** a compensating event
(`UNDO(target_event_id=X)`) would be a Phase 2 schema bump and
introduce ordering-dependent semantics that complicate replay
(does an UNDO event undo the original even if the log is read
out of order? does an UNDO+redo idempotently land on the same
state?). v1's truncation approach is simpler: undo is a write
to the log file (rewrite minus the last line); replay is a
fresh fold. **No new event types in 5.x.**

**Truncation safety (locked):** the log file is
append-only on disk; a truncation rewrites it. Concurrent
writers would race. v1 acquires an OS-level file lock
(`fcntl.flock` on POSIX) for the rewrite; failed lock = caller
sees `RuntimeError`, retries or aborts. Distributed scenarios
out of scope for 5.x.

**v2+ (deferred):** undo by N events; redo; selective replay
that skips an event by id. Not 5.x.

### 5. Time-travel read-only scope

**The other reason to event-source.** A "time-travel scope"
is a read-only view of the system state at some past event
seq, materialised on demand without mutating live data.

Locked v1 (5.4) shape:

```python
def time_travel_view(
    *,
    event_log: MemoryEventLog,
    view_class: Type[MaterializedView],
    at_event_seq: int,
) -> MaterializedView:
    """Compute the view-state at exactly the first
    ``at_event_seq`` events. Returns a fresh, immutable
    snapshot view; never persisted, never written to."""
```

  - Pure function: no side effects, no log truncation.
  - The returned view is **frozen** post-build (Python doesn't
    enforce frozenness on dicts but the convention is locked).
  - Multiple time-travel calls are safe to interleave.
  - **Naming contract:** the time-travel result CANNOT be
    persisted under a `_replay_<rid8>` scope — that namespace
    is owned by Phase 4.2-b2 mutation-guarded replay. Time-
    travel is a separate, read-only thing.

Use cases (informational, not load-bearing):
  - Manual debugging: "what did the fact view look like before
    yesterday's INGEST_TURN at 14:23?"
  - Phase 4.2-b2 replay-scope materialization (Phase 5.5):
    when both a manifest snapshot AND a time-travel view are
    available, the executor prefers the time-travel view.

### 6. How Phase 4 memory-state pinning maps to event-sourced snapshots

**Phase 4 file-pinning ≠ Phase 5 event-snapshot.** They
capture different things:

| | Phase 4 file pin | Phase 5 event snapshot |
|---|---|---|
| What | bytes of `memory/brain_memory.db` etc. | view-state of `EXTRACT_FACT` events |
| Cost | ~30 MB/req (with cache) | KB-scale (just the dict) |
| Determinism | bytes-equal, but cross-file race | reproducible from the log |
| Coverage | every store | one view at a time |
| Can replay produce it? | only by file restoration | by `replay_view(events)` |

**Mapping rule (locked for 5.5):** when the replay executor's
plan has both `manifest_id` (Phase 4.4-b) AND a Phase 5
snapshot for the same `(scope, event_seq)`, **the executor
prefers the Phase 5 snapshot for the views it covers** and
falls back to Phase 4 file-pinning for everything else.

This is additive: no Phase 4 contract changes, no breakage of
existing replay tests. The `ReplayDryRunExecutor.replay()` call
gains an optional consult-event-snapshot step before
`materialize_snapshot_manifest`. If event-snapshot covers the
needed views, materialize skips those view-relevant blobs.

**The eventual goal** (post-Phase 5): every store has a
materialized-view in Phase 5; file-pinning becomes a fallback
for anything not yet event-sourced. The 30 MB/request cost
drops as views cover more state.

### 7. Which stores enter Phase 5 first

**Ordered by signal-per-effort:**

  - **5.1-5.4 narrow case: `MemoryFactView` (`EXTRACT_FACT`).**
    Smallest reduction; already-emitted events; dict state.
    Test-coverable end-to-end without touching SQLite.
  - **5.5 hybrid integration:** wire `MemoryFactView` into
    the replay executor as a hinted snapshot source. Don't
    expand views yet.
  - **5.6 (deferred):** `MemoryPreferenceView` (`EXTRACT_PREF`)
    — same shape as 5.1, different filter.
  - **5.7 (deferred):** `KnowledgeGraphView` (`KG_TRIPLE`).
    Bigger reduction (graph), but well-typed.
  - **5.8+ (deferred):** `IngestTurnLogView`, brain-region
    state views (require new event types — Phase 2 schema bump).

Stop-condition between phases: **if `MemoryFactView`'s replay
gate impact is negligible, stop expanding views and pivot back
to retrieval ranking trace (Phase 4.6 candidate).** Don't
event-source for its own sake.

## Implementation order — locked

```
5.0  design (this doc)

5.1  src/coordination/memory_view.py       schema-only:
                                            MaterializedView protocol
                                            MemoryFactView class
                                            EventSnapshot dataclass + log
                                            no replayer yet
     tests/bmam2/test_memory_fact_view.py

5.2  replay_view(events, view_class, ...)   pure-fn replayer
                                            tests over hand-crafted event lists
                                            determinism: replay × 2 = same state

5.3  undo_last_event(events, view_class)    truncate + recompute
                                            file-lock under fcntl.flock
                                            tests: idempotency, lock contention

5.4  time_travel_view(...)                  read-only at event_seq
                                            tests: at seq 0 / mid / end
                                            no side effects on log

5.5  ReplayDryRunExecutor consults event    additive — Phase 4 unchanged
     snapshot when (scope, event_seq)       tests: gate verdict same or better
     mapping is available
```

Each commit is small. Tests red-first throughout.

## Acceptance — structural, not behavioural

A 5.0 commit is acceptable when:

  1. This document committed under `docs/bmam-2/`.
  2. Five follow-on tasks created: 5.1, 5.2, 5.3, 5.4, 5.5.
  3. No code changes.

Per-phase acceptance landing later:

  - **5.1**: `MaterializedView` protocol + `MemoryFactView`
    class + `EventSnapshot` log shape; tests verify schema
    round-trips. No replayer yet.
  - **5.2**: `replay_view(...)` is a pure function; tested with
    hand-crafted event lists (idempotency, ordering, filter
    skip). Replay × 2 produces byte-equal state.
  - **5.3**: `undo_last_event` truncates the log under file
    lock; the recomputed view matches `replay_view(events[:-1])`.
  - **5.4**: `time_travel_view(at=N)` is side-effect-free;
    tested via mock log + view classes.
  - **5.5**: Executor optionally consults the event snapshot;
    Phase 4 replay tests still pass; one new test verifies the
    view-snapshot path is taken when available.

## Decision gate before opening 5.1 commits

Stop and re-evaluate if:

  - The `EXTRACT_FACT` event volume is so high that snapshot
    sizes explode (e.g. 100K facts × ~1 KB each = 100 MB).
    Audit the current event log first; if so, sharded snapshots
    or compressed views become 5.1 concerns.
  - Phase 2's `EXTRACT_FACT` events turn out to be sparse or
    schemaless in `content` — the dict-fold contract assumes
    `content` carries identifiable fact records. Verify in 5.1.
  - File-locking semantics (`fcntl.flock`) don't extend to the
    deployment target (e.g. Windows, NFS). v1 is POSIX-only;
    if portability matters, defer 5.3.

## Non-goals — explicit

  - **Distributed event ordering.** Single-process, single-
    writer for 5.x. Multi-coordinator scenarios are a Phase 6
    concern, not Phase 5.
  - **Event compaction / retention.** Old events stay until
    explicit truncation. v1 has no automatic compaction.
  - **Schema migration of historical events.** A schema_version
    bump in Phase 2 doesn't auto-rewrite older events; views
    need to handle older shapes or skip them. v1 punts on this
    by emitting `metadata.skipped_reason='unsupported_version'`
    and continuing the fold.
  - **Performance gates.** v1's correctness is the goal, not
    speed. If `replay_view` is too slow on 100K events,
    snapshots-with-cadence (deferred) is the answer, not
    optimization.
  - **Replacing Phase 4.** Phase 4 file-pinning stays. Phase 5
    is an additive, prefer-when-available alternate path.

## Strategic summary

Phase 4 found the practical replay-fidelity boundary under
file-pinning (gate passes at 0.10 divergence; depth at
Jaccard ~0.67). Phase 5 picks up where pinning hits diminishing
returns: derive state from the authoritative event log
deterministically, view by view. Start narrow with
`MemoryFactView`; if the gate impact is real, expand. If not,
stop expanding views and pivot to Phase 4.6 (retrieval ranking
trace) — the diagnostic alternative.
