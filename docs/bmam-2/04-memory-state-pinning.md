# Phase 4.4 — memory-state pinning

> Status: design  •  Branch: `bmam-2`
> Predecessors: `04-route-replay.md`, `04-replay-dry-run-design.md`,
> earlier replay audits,
> `04-replay-gate-second-run.md`.
> Purpose: lock 9 decisions before any 4.4 code lands. Short by
> design.

## Why this exists

The replay gate (Phase 4.3-a, both runs) showed the routing
layer is deterministic but two fields drift:

  - `retrieved_memory_ids`: 80–100% drift across runs.
  - `agent_dispatch` / `agents_involved`: 30% drift, with 3/4
    failures explained by **path divergence** in
    `_determine_answer_path`.

The 4.3 second-run note (§"Why the path diverges") traced both
to the same root cause: **memory-state drift between
original-time and replay-time**. The `data/default/memory/`,
`vector/`, `temporal/` stores accumulate writes between captures
and replays, so retrieval (and the `has_temporal_result` /
`has_reasoning` booleans it feeds) sees different content than
the original did.

Phase 4.4 closes that gap: each request pins a snapshot of the
retrieval-critical files at original-time, so replay can
bootstrap from the same memory state the original observed.

## Nine locks

### 1. What is pinned

**v1 minimum (locked):**

  - `memory/brain_memory.db`
  - `vector/faiss.index` (when present)
  - `vector/*_mappings.json` (sidecars; glob)
  - `temporal/temporal_lobe.db`
  - `working/working_memory.db` (when present)
  - `kv/kv_value_store.db`

**Optional, deferred (NOT in v1):**

  - `cache/` (knowledge graph + embedding cache; rebuildable)
  - `state/*.json` (brain-region state; path-decision-relevant
    but not retrieval-content-relevant)
  - `events/`, `signals/`, `applications/` (append-only logs;
    replay shouldn't replay these)

**Missing-file handling**: if a v1 file is absent at capture
time, the manifest records it as `missing` (NOT just absent).
Replay must reproduce the `missing` state — it must NOT silently
fall back to the current default-scope file. That preserves the
"original observed nothing" semantics.

### 2. Pin granularity

**Per-`request_id` snapshot manifest, not full inline copy.**

Each plan emits one manifest. The manifest is a small JSON
record (~few KB) listing each pinned file by relative path,
size, sha256, and the on-disk snapshot path. The actual file
bytes live elsewhere (see §3).

Why per-request, not per-day or per-session: replays target
specific historical requests by `plan_id`. The plan carries the
manifest reference, not a rough time window.

### 3. Where the manifest is stored

**Option A (locked for v1): sibling
`MemorySnapshotManifestLog`, mirror of `RoutePlanLog`.**

Path layout:

```
data/<scope>/memory_snapshots/<YYYY-MM-DD>/manifests.jsonl
```

One JSONL line per request. The plan's
`SchedulerPlan.metadata['memory_snapshot_id']` (or a new locked
field — see §"Schema decision" below) carries the manifest_id;
replay tooling joins manifest by id, just like trace ↔ plan
already join by request_id.

The actual snapshot file blobs live under

```
data/<scope>/memory_snapshots/<YYYY-MM-DD>/blobs/<manifest_id>/<relpath>
```

**Why a sibling log instead of inlining the manifest into
`SchedulerPlan`:**

  - Manifest can grow (new pinned files); inlining changes the
    plan schema each time. A separate log is additive.
  - Manifest size is bounded but variable per file count; the
    plan stays small and predictable.
  - The plan + trace + manifest triple mirrors the existing
    Phase 3.1/4.1 multi-log pattern; no new persistence shape.

**Schema decision: SchedulerPlan gains ONE locked field**

```python
manifest_id: Optional[str]  # uuid hex, ties to manifest log
```

NOT `manifest_path` (would tie to filesystem layout) and NOT
the full manifest dict (inlining defeats §3 Option A).
``Optional`` because pre-4.4 plans on disk have no manifest;
those replay with `manifest_id=None`, falling back to the 4.3
"current data" behaviour. Backward compat is automatic.

### 4. Snapshot strategy

**v1 = file-level, with SQLite-aware capture per file type.**

Per file class:

  - **SQLite databases** (`*.db`): captured via
    `sqlite3 source.db ".backup dest.db"` API
    (or `pysqlite3.Connection.backup()` from Python). This
    produces a consistent on-disk copy even when the source
    has open writers. WAL/SHM are merged automatically by the
    backup API; the snapshot is a single self-contained file.
    Cost: O(db size); for the current default scope that's
    ~12 MB total across the three databases — under 100 ms
    per request.
  - **FAISS indices** (`vector/*.index`): plain `cp` (or
    hardlink for read-only sharing — see below). FAISS
    indices are append-only on save, but Python re-saves
    overwrite-and-rename, so a hardlink captures the
    original-time bytes safely.
  - **JSON sidecars** (`vector/*_mappings.json`): plain `cp`.
  - **Hardlink-vs-copy choice**: v1 uses **`cp` for
    everything**. Hardlinks would be cheaper but mean the
    snapshot bytes share inodes with live files — if a live
    SQLite writer ever decided to truncate-and-rewrite (it
    shouldn't, but this is a robustness boundary), the
    snapshot would silently change. Phase 5 may revisit with
    copy-on-write filesystems or content-addressed blobs.

**Phase 5 replaces this** with event-sourced snapshot/replay
(per `04-route-replay.md` §Q3). Phase 4.4 v1 is the
filesystem-level bridge until then.

### 5. When the snapshot is taken

**After all retrieval inputs are attached, before
`_process_user_input_impl` mutates memory.**

In `process_user_input`:

```
1. construct request_id, started_at
2. call _process_user_input_impl(...)            ← memory may mutate
   inside impl:
     a. analyze query features
     b. route decision
     c. retrieve memories          ← reads from current memory state
     d. CapabilityOrchestrator     ← reads/may write
     e. memory storage             ← writes
3. emit trace + plan + ... in finally
```

The snapshot must capture the **state retrieval saw**, which is
between step (b) and step (c). Specifically: pre-retrieval, but
after any per-request initialization that would normally have
finished by then.

**Implementation site: a new hook `_capture_memory_snapshot`
called once at the top of the impl, BEFORE retrieval reads.**

The snapshot is conceptually "everything that exists right now
in the retrieval-critical paths", taken before the impl's own
work could change anything. This is the simplest invariant: the
snapshot equals "world state at request-receive-time".

If the impl writes to memory and then re-reads (a feedback
loop), the second read sees post-write state. v1 captures
pre-write only. If a future divergence is traced to this, that's
4.x.

### 6. Replay behavior

**Replay scope bootstraps from the manifest, not from the
current `data/<original_scope>/`.**

Today (4.2-b2): `copy_scope_subtrees(original_scope_root,
replay_scope_root, subtrees=('memory', 'vector', 'state'))`.
That copies whatever is in default RIGHT NOW.

After 4.4-c: the executor checks `original_plan.manifest_id`.

  - If `manifest_id is None` → fall back to current behaviour
    (pre-4.4 plans, or v1-pinned-but-manifest-deleted: log a
    warning and proceed with current data).
  - If `manifest_id is not None`:
    - Load the manifest from
      `data/<original_scope>/memory_snapshots/.../manifests.jsonl`.
    - Verify each blob's sha256 matches the manifest. If any
      file is corrupted, fail the replay loudly (not silently
      use current data).
    - Bootstrap the replay scope from blobs under
      `.../blobs/<manifest_id>/...`. Files marked `missing` in
      the manifest stay missing in the replay scope.
    - Skip the existing `copy_scope_subtrees` call for the
      pinned subtrees; non-pinned subtrees (e.g. `cache/` if
      ever needed) still copy from current.

The replay scope's **on-disk content is bit-identical to the
manifest**, NOT to current default. That is the whole point.

### 7. Mutation guard

The Phase 4.2-b2 mutation-guard contract is unchanged:
**original-scope `data/<original_scope>/` byte-identical
before and after replay**.

What's NEW: the **snapshot blobs are immutable by convention
once written**. The capture step writes them; nothing in the
codebase deletes or mutates them after. Replay reads them
read-only.

There's no OS-level enforcement (no `chmod a-w`); the
convention is: any code that touches
`data/<scope>/memory_snapshots/blobs/...` other than the
capture step is a bug. A test in 4.4-a pins this:
"snapshot_root has no other writer".

### 8. Cleanup

**No automatic deletion in 4.x.**

Snapshots persist as long as their plan + trace persist.
Whatever retention policy the route-plan log + trace log get
(4.x has none yet — no rotation), the snapshot log inherits.

If the user wants explicit cleanup, a separate manual tool
(`scripts/bmam2/prune_memory_snapshots.py`, deferred) takes a
date range and a confirmation flag. Not in 4.4.

This aligns with the "executor preserves replay scope on
failure for inspection" pattern from 4.2-b2 — observability
artifacts persist by default.

### 9. Cost control

**Capture only retrieval-critical files. Do NOT mirror
`data/<scope>/` wholesale.**

  - `state/*.json` (20 MB per request × N requests would
    explode disk in days) → not pinned in v1.
  - `cache/` (rebuildable, large) → not pinned.
  - Append-only logs (`events`, `signals`, `applications`,
    `traces`, `route_plans`, `memory_snapshots/manifests.jsonl`
    itself) → not pinned. They're authoritative-by-design;
    replay doesn't replay them.

**Estimated per-request snapshot size** (current default
scope, May 2026):

  - `memory/brain_memory.db`: ~20 KB
  - `vector/`: ~0 (no faiss index file currently present)
  - `temporal/temporal_lobe.db`: ~4.6 MB
  - `working/working_memory.db`: ~0 (currently absent)
  - `kv/kv_value_store.db`: ~7.4 MB

Total: **~12 MB per snapshot**. At 100 requests/day, that's
~1.2 GB/day. Not great long-term, but acceptable for the gate
window (recent N days). 4.x can add deduplication via
content-addressed blobs if needed.

**Capture speed**: ~100 ms per request (dominated by
sqlite-backup of the two larger DBs). Acceptable on the request
hot path; users won't notice.

## Implementation order — locked

```
4.4-a  src/coordination/memory_snapshot.py         schema + log
       tests/bmam2/test_memory_snapshot_schema.py  red-first
                                                   MemorySnapshotManifest
                                                   dataclass
                                                   Log mirroring RoutePlanLog
                                                   pure-fn capture pieces

4.4-b  capture hook in BrainInspiredCoordinator    one site, top of
       _capture_memory_snapshot called from        _process_user_input_impl
       inside finally → emit manifest log          + manifest_id stamped
                                                   onto SchedulerPlan
                                                   (locked field add)

4.4-c  replay_executor manifest bootstrap          replaces
                                                   copy_scope_subtrees for
                                                   pinned subtrees when
                                                   manifest_id present;
                                                   sha256 verification;
                                                   fail loudly on corrupt

4.4-d  rerun replay gate                           expect
                                                   retrieved_memory_ids
                                                   drops from 80% toward 0%
                                                   and agent_dispatch drops
                                                   from 30% toward 5–10%
                                                   (residual = the 1/4
                                                   in-orchestrator
                                                   non-determinism from
                                                   second-run note)
```

Each commit isolates one concern. Tests red-first throughout.

## Schema additions — locked

### `SchedulerPlan` gets ONE field

```python
@dataclass(frozen=True)
class SchedulerPlan:
    ...
    manifest_id: Optional[str] = None
```

`Optional[str]`; `None` for pre-4.4 plans (back-compat) and for
plans where capture was deliberately skipped (e.g. unit-test
fixtures). The route_plan_log read path already tolerates
unknown keys (Phase 4.1 contract).

### New `MemorySnapshotManifest` frozen dataclass

```python
@dataclass(frozen=True)
class MemorySnapshotEntry:
    relpath: str            # 'memory/brain_memory.db'
    status: str             # 'present' | 'missing'
    size: Optional[int]     # None when missing
    sha256: Optional[str]   # None when missing
    blob_path: Optional[str]  # relative to manifest dir; None when missing

@dataclass(frozen=True)
class MemorySnapshotManifest:
    manifest_id: str        # uuid hex
    schema_version: int
    request_id: str
    scope: str
    captured_at: float
    entries: List[MemorySnapshotEntry]
```

Locked. Future fields land additively.

## Acceptance — structural, not behavioural

A 4.4-a commit is acceptable when:

  1. `MemorySnapshotManifest` dataclass + log mirror the Phase
     4.1 RoutePlanLog shape (per-scope per-day JSONL).
  2. Capture function takes a `scope_root` and produces a
     manifest + writes blobs under
     `<scope_root>/memory_snapshots/<day>/blobs/<manifest_id>/`.
  3. Manifest entries record `status='missing'` for absent
     files.
  4. SQLite captures use the backup API (not `cp`) — verified
     by a test that mutates the source DB after capture and
     checks the snapshot is unchanged.
  5. `tests/bmam2/test_memory_snapshot_schema.py` and
     `tests/bmam2/` stay green.
  6. **No coordinator changes yet** — that's 4.4-b.

A 4.4-b commit is acceptable when:

  7. `_capture_memory_snapshot` is called once per request,
     before retrieval reads.
  8. `SchedulerPlan.manifest_id` is the captured manifest's id.
  9. Capture failure is swallowed (passive observer contract
     from Phase 3.1) — `manifest_id` falls back to `None`,
     replay gracefully degrades.

A 4.4-c commit is acceptable when:

 10. `ReplayDryRunExecutor.replay()` checks
     `original_plan.manifest_id`. When set, bootstraps the
     replay scope from blobs (verified via sha256). When unset,
     falls back to the existing `copy_scope_subtrees` path.
 11. Bootstrap-from-manifest is the new default mutation-guard
     baseline (the snapshot itself is what "the original saw");
     `original_unchanged` semantics unchanged.
 12. Corrupt blob (sha256 mismatch) raises and fails the replay
     loudly.

A 4.4-d run is acceptable when:

 13. The replay gate is rerun on 10 plans with manifests, the
     metric file is captured, and the per-field rates are
     reported in a `04-replay-gate-third-run.md` doc note.

## Decision gate before opening 4.4-a commits

Stop and re-evaluate if:

  - **`PRAGMA wal_checkpoint(TRUNCATE)` interactions** make
    sqlite backup-api capture inconsistent against an active
    consumer. Mitigation: run capture inside a brief read
    transaction. Test before landing 4.4-b.
  - **Per-request snapshot size grows unexpectedly** beyond
    ~50 MB per request. If the live KV store grows by 100×
    after a real benchmark, hardlink-or-content-addressing
    becomes load-bearing earlier than v1 expects. Re-evaluate
    cost-control; do NOT keep capturing inline.
  - **Captures take > 500 ms per request** (10× the estimate).
    That's a UX problem on the request hot path. Mitigation:
    move capture to a deferred async task (still synchronously
    reading the inputs). Re-evaluate before 4.4-b.
  - **Manifest-id collision** in `_replay_<rid8>` namespace.
    The 8-char prefix is per `request_id`, not per
    `manifest_id`; manifest ids and replay scope ids are
    independent. Should be a non-issue but worth pinning a
    test.

If none fire, 4.4-a opens with `tests/bmam2/test_memory_snapshot_schema.py`
red-first and a `MemorySnapshotManifest` dataclass commit.

## Non-goals — explicit

  - **Capturing the full coordinator state.** State JSONs,
    weights, learnable router policy, etc. — those are global
    (or scoped via Phase 6) and don't belong on a per-request
    snapshot. If a future divergence is traced to weight
    drift, a separate weight-pinning concern is the right
    answer; not retrofit memory pinning.
  - **Phase 5 event-sourced replay.** This is the bridge until
    Phase 5; the manifest concept survives the transition (Phase
    5's snapshot would be event-stream-based but the per-request
    pin point and the replay-bootstrap semantics carry over).
  - **Solving the in-orchestrator 1/4 reflection drift** from
    `04-replay-gate-second-run.md`. That's a separate
    investigation, downstream of this fix.
