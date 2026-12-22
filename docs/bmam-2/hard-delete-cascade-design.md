# Hard-delete cascade — design

> Status: design  •  Branch: `bmam-2`
> Predecessors:
>   - `interaction-recall-design.md` (events.jsonl is the
>     audit-log source of truth)
>   - `private-alpha-runbook.md` §8/§8.1 (drill #1, #2 — what
>     survives backup/restore byte-identical)
> Purpose: lock the contract for *targeted* hard delete (one
> memory, one interaction event, eventually one request) with
> a clearly-stated cascade and an explicit list of what v1
> can and cannot rewrite. Implementation is a separate
> commit; this is a doc-only refresh.

## Problem

Three deletion modes exist or are missing today:

| mode                              | scope          | who runs it     | reversible?      |
|-----------------------------------|----------------|-----------------|------------------|
| `/v1/memories/{id} DELETE`         | one memory     | end-user via UI | yes (soft hide)  |
| `scope_ops.py delete --hard-delete`| whole scope    | operator CLI    | no (rmtree)      |
| **targeted hard delete**           | one id + cascade| operator CLI → API → UI | no (locally) |

Soft delete leaves the underlying event in `events.jsonl`,
the embedding in FAISS, the hippocampus state row, and so on.
Whole-scope delete is fine when offboarding a tenant but is
overkill when one specific item must go (GDPR right-to-be-
forgotten on a single memory). The middle option is missing.

## Locked semantic vocabulary

  - **target id** — the canonical identifier the operator names
    when invoking hard delete:
      * `memory_id` — primary key in `brain_memory.db.memories`.
      * `event_id` — primary key in `events.jsonl`.
      * (`request_id` — out of scope for v1; many-to-many fanout.)
  - **cascade surface** — every store that holds data linked to
    the target id. v1 enumerates a fixed list (table below).
  - **rewriteable surface** — store where targeted DELETE is
    safe (SQLite, FAISS in-place removal, JSON state list).
  - **append-only surface** — log where rewriting violates the
    Phase 2.x immutability contract (`events.jsonl`,
    `traces.jsonl`, `route_plans.jsonl`,
    `memory_snapshots/manifests.jsonl`, `memory_snapshots/blobs/`).
    v1 emits a **tombstone event** instead of rewriting.
  - **tombstone event** — a new MemoryEvent of type
    `DELETE_TOMBSTONE` recording: target kind+id, cascade
    outcome per surface, operator-supplied reason, timestamp,
    failure list (if any). The tombstone itself is append-only
    and survives backups — the deletion is auditable.
  - **dry-run** — default mode of the CLI; reports the cascade
    plan without writing.
  - **apply** — opt-in flag; performs the cascade, in
    rewriteable-first order, then emits the tombstone last.

## Locked architecture — per-surface action table

For each store, what hard delete does for a given target id:

| surface                                       | classification | v1 action on `--apply`                                                  | notes |
|-----------------------------------------------|----------------|-------------------------------------------------------------------------|-------|
| `data/<scope>/memory/brain_memory.db`          | rewriteable    | `DELETE FROM memories WHERE id=?`                                        | row-level; idempotent |
| `data/<scope>/temporal/temporal_lobe.db`       | rewriteable    | `DELETE FROM <fact tables> WHERE memory_id=?`                            | per-table; surface only fact tables that join on memory_id |
| `data/<scope>/kv/kv_value_store.db`            | rewriteable    | `DELETE FROM <pref tables> WHERE source_memory_id=?`                     | only if linked; preferences without provenance left alone |
| `data/<scope>/vector/<faiss_index>`            | rewriteable    | `index.remove_ids(np.array([id]))` if supported; rebuild fallback otherwise | FAISS `IDSelectorBatch` is supported on Flat / IDMap; rebuild required for some IVF variants — fall back loudly |
| `data/<scope>/state/hippocampus_state.json`   | rewriteable    | load → filter list by `memory_id` → save                                  | inherits the existing ndarray-serialization caveat — failure logged but does not block cascade |
| `data/<scope>/state/<other agent>.json`       | rewriteable    | scan-and-filter where the agent stores per-memory provenance              | most agents don't reference memory_id directly; v1 touches hippocampus_state only |
| `data/<scope>/events/events.jsonl`             | append-only    | **tombstone event emitted, file NOT rewritten**                           | the source-of-truth audit log; rewriting violates Phase 2.1 contract |
| `data/<scope>/traces/<DAY>/traces.jsonl`       | append-only    | left intact                                                              | references the request_id, not memory_id; not load-bearing for delete |
| `data/<scope>/route_plans/<DAY>/route_plans.jsonl` | append-only | left intact                                                              | same |
| `data/<scope>/memory_snapshots/<DAY>/manifests.jsonl` + `blobs/` | append-only | left intact                                                              | sha256-pinned blobs power Phase 4.4 replay; rewriting them invalidates replay-gate cohort manifests |
| `data/cache/embedding/embeddings.json`         | rewriteable    | **NOT touched in v1**                                                    | global cache keyed by content hash; deleting one row is cheap but doesn't remove the embedding for re-derivable text. v2 candidate. |
| `backups/*.tar.gz`                             | immutable      | **NOT touched in v1**                                                    | see backup policy below |
| `data/_replay_<rid8>/`                          | diagnostic     | **NOT touched in v1**                                                    | replay scopes are short-lived, cleaned by `scope_ops delete` |

## Tombstone event schema

Add one new type to `memory_events.EVENT_TYPES`:

```text
DELETE_TOMBSTONE   # operator-issued hard delete; references
                   # the target id and records cascade outcome
```

Event content shape:

```json
{
  "target_kind": "memory_id" | "event_id",
  "target_id": "<uuid hex>",
  "linked_ids": {
    "memory_id": "<uuid hex>",     // if event_id resolved to memory
    "request_id": "<uuid hex>"     // if found
  },
  "cascade": {
    "brain_memory_db":  {"deleted_rows": int, "ok": bool},
    "temporal_db":      {"deleted_rows": int, "ok": bool},
    "kv_db":            {"deleted_rows": int, "ok": bool},
    "faiss_index":      {"removed": int, "ok": bool, "fallback": bool},
    "hippocampus_state":{"removed": int, "ok": bool}
  },
  "skipped": [
    {"surface": "events.jsonl",                "reason": "append-only contract"},
    {"surface": "traces.jsonl",                "reason": "append-only contract"},
    {"surface": "route_plans.jsonl",           "reason": "append-only contract"},
    {"surface": "memory_snapshots/blobs/",     "reason": "sha256-pinned, replay-load-bearing"}
  ],
  "operator": {
    "tool": "hard_delete.py",
    "reason": "<operator-supplied free text>",
    "argv_sha256": "<16 char>"
  },
  "ended_with_failure": bool
}
```

The tombstone is itself a `MemoryEvent` (`type='DELETE_TOMBSTONE'`,
`source='hard_delete'`), so it lands in `events.jsonl` like any
other event. It is **NOT** rewriteable by `hard_delete` itself
(no recursion). If an operator absolutely must delete a tombstone,
that is a manual sledgehammer outside this design.

## CLI surface (v1)

Mirrors `scope_ops.py`: dry-run by default, JSON output, explicit
`--apply`. Lives at `scripts/bmam2/hard_delete.py`.

```text
usage: hard_delete --scope SCOPE
                   (--memory-id ID | --event-id ID)
                   [--reason "free text"]
                   [--data-root PATH]
                   [--apply | --dry-run]
```

**Dry-run output (default):**

```json
{
  "mode": "dry-run",
  "target": {"kind": "memory_id", "id": "..."},
  "linked": {"event_id": "...", "memory_id": "..."},
  "plan": {
    "brain_memory_db":   {"would_delete": 1},
    "temporal_db":       {"would_delete": 0},
    "kv_db":             {"would_delete": 0},
    "faiss_index":       {"would_remove": 1, "method": "remove_ids" | "rebuild"},
    "hippocampus_state": {"would_remove": 1},
    "tombstone_event":   {"would_emit": true}
  },
  "skipped": [...],
  "warnings": ["backups/* may still contain target id"]
}
```

**Apply output:** same shape with `mode: "apply"` and
`would_*` → actual counts, plus `tombstone_event.event_id`.

## Cascade execution order (v1)

Strict order, fail-fast within each step but tombstone always
emitted last:

```text
1. lookup target id
   - memory_id  → resolve event_id by linked_ids if possible
   - event_id   → resolve memory_id from event content
2. for each rewriteable surface, in this order:
   2a. brain_memory.db          (DELETE)
   2b. temporal_lobe.db         (DELETE)
   2c. kv_value_store.db        (DELETE)
   2d. FAISS index              (remove_ids, fallback rebuild)
   2e. hippocampus_state.json   (filter + save)
   each step records {ok, count} in the cascade payload;
   on exception: capture, set ok=false, continue.
3. emit DELETE_TOMBSTONE event with full cascade payload
   (including any failures). Append-only.
4. exit 0 if every step ok=true; exit 2 if any step failed
   (so CI pipelines see the difference).
```

There is **no transaction** across surfaces. Operators get
idempotent re-runs: every step is safe to repeat
(`DELETE WHERE id=?` is idempotent; FAISS `remove_ids` on a
missing id is a no-op; JSON filter on a removed id is a no-op).

## Backup policy — locked decision: **immutable + warn**

v1 does NOT modify `backups/*.tar.gz`. Reasons:

  - Backup tarballs are sha256-spreadable archives. Editing
    them in-place breaks integrity verification and any
    operator-side off-host replicas.
  - Cross-restore data flow becomes ill-defined: if a backup
    is restored after a hard delete, the deleted target
    re-appears. Operators expect that.
  - Compliance frameworks (GDPR Art. 17, CCPA §1798.105)
    accept "deleted from production; backups retained for
    integrity, deleted on the next backup cycle that excludes
    the data" — they do NOT require historical-backup edit.

**Operator obligation in v1:** when restoring an old backup,
also re-run `hard_delete --memory-id <id>` for every id in the
deletion log accumulated since the backup was taken. The
deletion log is just `cat events/events.jsonl | jq 'select(.type=="DELETE_TOMBSTONE")'`.

UI copy on the future "Permanently delete" button (when it
ships) MUST reflect this. Suggested text:

> Hard delete is irreversible from the live scope. Old
> backups taken before now still contain this memory. If
> you ever restore from such a backup you will need to
> re-run the hard delete.

## What v1 cannot do safely (locked deferred list)

  - **Rewrite append-only logs**. Tombstones only.
  - **Rewrite snapshot blobs**. Phase 4.4 manifests would
    fail sha256 verification. Replay gate would break. v2
    candidate: snapshot retention policy + selective
    blob expiry, but that is its own design.
  - **Modify backups in place**. Out of scope (see above).
  - **Cascade into `_replay_<rid8>` scopes**. Diagnostic;
    cleaned via `scope_ops delete` for the whole replay
    scope.
  - **Cross-tenant cascade**. Hard delete is per-scope;
    closed-beta + multi-tenant fan-out is a separate problem.
  - **Recover from partial cascade failure**. Best-effort
    idempotent re-run is the recovery story.
  - **Hard-delete a `DELETE_TOMBSTONE` event**. No recursion.
  - **`request_id` as a target**. Many-to-many fanout (one
    request → N memories, M traces, K plans). v2 candidate
    after v1 ships and the cascade graph is empirically clear.

## Failure model

  - **Best-effort sequential cascade.** Each surface step is
    idempotent. No XA transaction.
  - **On exception inside a step**: capture the traceback
    head, set `ok=false` on that surface, continue.
  - **Tombstone always emits**, even on partial failure, with
    `ended_with_failure=true` so auditors find these
    incidents quickly.
  - **Re-running the CLI** after a partial failure is the
    recovery action. Idempotent → second run cleans up
    whatever was missed and emits a second tombstone.
  - **CLI exit codes**: 0 = clean cascade; 2 = at least one
    surface failed; 1 = CLI / I/O error before any cascade
    started.

## Audit verification

After a hard delete, an auditor must be able to reconstruct
"what was deleted, when, by whom, with what outcome" from
`events.jsonl` alone (the audit log is the source of truth).
Every cascade-affected surface is enumerated on the tombstone;
no out-of-band log is required. This is the same property
Phase 2 promised; hard delete preserves it.

## v1 stop condition

Hard-delete cascade closes v1 when ALL of:

  1. Dry-run produces a correct plan for each of:
     - existing memory_id with linked event,
     - missing memory_id (404 → empty plan + clear error),
     - existing event_id pointing at an INGEST event
       (cascade resolves the linked memory),
     - event_id pointing at a non-INGEST event (tombstone
       only, no cascade).
  2. `--apply` performs the cascade, lands a
     `DELETE_TOMBSTONE` event in `events.jsonl`.
  3. After apply, `query_event_log(metadata_type='interaction')`
     by default does NOT return the deleted event (filter on
     "no tombstone covers this event_id" — small reader
     change, gets specced separately).
  4. Re-running `--apply` on the same id is a no-op cascade
     and emits a second clean tombstone (idempotent).
  5. Replay-gate cohort still passes (the append-only logs
     stay intact, so replay diff stays stable).

## Implementation order (post-design)

In strict order, smallest first. NONE of these are in this
commit.

  1. Add `DELETE_TOMBSTONE` to `memory_events.EVENT_TYPES`
     (1-line change + tombstone construction helper).
  2. `src/coordination/hard_delete.py` — pure functions:
     `plan(scope, target) -> Plan`,
     `apply(scope, target, plan) -> CascadeResult`,
     `emit_tombstone(scope, plan, result, reason) -> Event`.
     Red tests first, mock backed by `tmp_path` scope tree.
  3. `scripts/bmam2/hard_delete.py` CLI — dry-run default,
     `--apply` opt-in, JSON output. Mirrors `scope_ops.py`
     argparse + main shape. CLI tests via subprocess.
  4. `query_event_log` reader update: filter out events
     covered by a tombstone (default behaviour); accept
     `include_tombstoned=True` for full audit reads.
  5. End-to-end test: seed greeting → query (sees it) →
     hard_delete --apply → query (no longer sees it) →
     audit query with `include_tombstoned=True` (sees both
     the original event AND the tombstone).
  6. Manual drill on `rehearsal_alpha`: seed → hard delete
     → confirm. Document in private-alpha-runbook §8.x.
  7. Only after CLI is stable + drilled: add
     `DELETE /v1/memories/{id}?hard=true` API route + UI
     "Permanently delete" button with the locked copy.

## Out of scope (deferred, named explicitly)

  - **Backup GC** that selectively rewrites historical
    tarballs. Operator obligation suffices for v1.
  - **Bulk hard delete** — one id at a time in v1. Bulk is
    a v2 wrapper script that loops the CLI.
  - **Soft → hard transition** for already-soft-deleted
    memories. v1 treats hard delete as orthogonal: a soft-
    deleted memory can be hard-deleted; the soft-delete bit
    is checked but not required.
  - **Backup integrity verifier** ("does any backup tarball
    contain target id?"). Useful, but out of scope —
    operators run it manually with `tar tzf | jq` today.
  - **Embedding cache GC**. Leaves stale embeddings keyed by
    text hash; harmless for re-derivable content.
  - **GDPR-compliance documentation** referencing this design.
    Productization-readiness-checklist §3 (data import/export/
    delete) is the right home for the user-facing claim;
    this design just enables the claim to be true.

## Why this matters for "infinite memory"

The productization-readiness-checklist named the staged ladder
*interaction / fact / preference / knowledge*. Hard delete
completes the **delete** half of the layered model. Without
it, "infinite memory" is opaque and risky — users can't
trust they own what gets stored. With targeted cascade +
audited tombstone + immutable-backup contract, the system
gains the property:

  > **Anything written can be deleted, verifiably, on
  > request, from the live scope. Old backups remain
  > immutable until they age out — that is operator
  > policy, not a substrate gap.**

That's the floor closed-beta needs. v1 of this design ships
that floor.
