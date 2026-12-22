# Event-backed memory browse — design

> Status: design  •  Branch: `bmam-2`
> Predecessors:
>   - `02-memory-event.md` (event log is post-Phase-2 source of
>     truth, locked schema + `EVENT_TYPES` vocabulary)
>   - `interaction-recall-design.md` (greeting interactions are
>     stored through `INGEST` with `metadata.type='interaction'`)
>   - `05-event-sourcing.md` (EventSnapshot + MaterializedView
>     pattern; v1 of this slice deliberately does NOT use it —
>     see §2)
>   - `hard-delete-cascade-design.md` (DELETE_TOMBSTONE filter
>     contract; reader re-uses `event_tombstones.py`)
> Purpose: lock the contract for an event-backed memory browse
> that surfaces the activity the legacy `/v1/memories/` endpoint
> misses. UI gains an *Events* tab alongside *Stored* so an
> empty Stored tab no longer reads as "system has no memory".
>
> Doc-only. Implementation lands as subsequent slices in the
> order at the bottom of this file.

## Problem

`/v1/memories/` lists rows from `brain_memory.db` via the legacy
adapter. Most write paths since Phase 2.x flow through
`MemoryEventLog → events.jsonl`; the SQLite store is no longer
authoritative for what users see in their session. The list
endpoint therefore structurally misses post-Phase-2 activity.

The hard-delete UI smoke just confirmed this end-to-end: three
`POST /v1/memories/` returned `201` while `GET /v1/memories/`
reported `total=0`. The system clearly had memory; the surface
hid it. This is a productization-readiness bug, not a
coordinator bug — the events were recorded correctly, the only
operator-facing surface for "what's in there" just doesn't read
them.

## Non-goals

  - Replacing `/v1/memories/`. The legacy DB-backed list keeps
    its current contract; this slice ADDS a sibling endpoint.
  - Cross-tab de-duplication. An event that did successfully
    produce a brain_memory row will appear in both tabs. v1
    accepts this as honest dual-view; v2 can add a join hint
    once the legacy adapter cheaply exposes "does row X exist".
  - Real-time push. The UI re-fetches on tab switch and on
    pagination only.
  - Write paths. Read-only endpoint.
  - Hard-delete by `event_id` from the UI. CLI + API already
    support it; surfacing an event-id button needs extra audit
    copy and is deferred.

## Locked v1 contract

Each subsection reflects a locked decision; do NOT relax
without an updated doc.

### 1. Event-type filter

Surfaced to the user list:

  - `INGEST` — raw user input.
  - `INGEST_TURN` — one (User + Assistant) turn.

Greeting/low-salience interactions ARE included: they land as
`INGEST` events with `content.metadata.type = 'interaction'`
(set by the greeting fast-path in interaction recall) and reach
the user via the same code path as ordinary `INGEST`. The
existing `MEMORY_LAYERS` filter (`interaction | fact |
preference | conversation`) continues to apply on the UI side
by reading `metadata.type`.

NEVER returned in this list:

  - `EXTRACT_FACT`, `EXTRACT_PREF`, `KG_TRIPLE` — derived; not
    direct user-visible turns. A future "Facts" tab can surface
    these once there's UI demand.
  - `DELETE_TOMBSTONE` — never a user-visible memory; acts only
    as a FILTER. See §5.
  - Any other event type — silent skip (filter pass-through),
    NOT a 500.

### 2. Pagination model

In-memory replay of the full `events.jsonl` per request, then
`limit` + `offset` slice.

  - `limit`: default `50`, max `100`. Values `> 100` are
    silently clamped to `100`. Values `< 1` clamp to `1`.
  - `offset`: default `0`. Values `< 0` clamp to `0`.
  - Reader reads the file once per request; no caching, no
    snapshots, no event_seq cursor.

This is **deliberately simple** for private alpha. Events.jsonl
stays under low five-figure line counts in the alpha tenant set,
so a per-request linear pass is acceptable. When that ceases to
hold, this contract expects to be replaced by a paged
event_seq cursor backed by `EventSnapshot` (Phase 5.1) — at
that point bump the contract to a v2 doc, do not patch in place.

v1 deliberately does NOT promise stable cursors across calls
(an event appended between two list calls can shift offsets).
Clients that need stability should pass the same `(limit,
offset)` quickly or, in v2, use the snapshot-backed cursor.

### 3. Response shape

Reuses `MemoryResponse` (`src/api/models/memory.py`). The
existing model already permits arbitrary keys under
`metadata: Dict[str, Any]`, so the additions land there
without a schema bump.

Per-item field derivation (locked):

| field                   | source                                                                        |
|-------------------------|-------------------------------------------------------------------------------|
| `id`                    | `event.event_id` — NOT a memory_id; collisions across the two tabs impossible |
| `content`               | `event.content.text` when present and a string; else `_canonical_json(event.content)` (compact JSON) so the row is never empty |
| `memory_type`           | constant `'episodic'` — INGEST events are episodic by definition              |
| `importance`            | `event.content.metadata.importance` if a number in `[0,1]`; else `0.5`        |
| `brain_region`          | constant `'hippocampus'` for v1                                               |
| `consolidation_level`   | `0`                                                                           |
| `access_frequency`      | `0`                                                                           |
| `timestamp`             | `datetime.utcfromtimestamp(event.ts).isoformat()`                             |
| `emotion_tags`          | `[]`                                                                          |
| `context_tags`          | `[]`                                                                          |
| `metadata`              | `dict(event.content.metadata or {})` UNIONed with the four extra keys below — note: precedence is event-metadata first, then the four locked keys overwrite (so a malicious `metadata.source` in the event content cannot impersonate the badge) |
| `metadata.source`       | literal `'event'` — lets the UI badge events vs DB rows                       |
| `metadata.event_id`     | `event.event_id`                                                              |
| `metadata.event_type`   | `event.type` (`'INGEST'` or `'INGEST_TURN'`)                                  |
| `metadata.event_seq`    | line index of the event in events.jsonl, 0-based; synthesised at read time, not persisted on the event itself |

`MemoryListResponse` reused unchanged. For the events tab,
`total` is the count of surfaced events AFTER tombstone +
type filter, BEFORE limit/offset slice. `page` derived as
`offset // limit + 1` when `limit > 0`; `page_size` = `limit`.

INGEST_TURN content-shape note: the v1 reader treats
INGEST_TURN identically to INGEST — both pull `content.text`
when present. If the live INGEST_TURN payload turns out to use
`content.user_text` + `content.assistant_text` instead of
`text`, slice (b) test fixtures will catch it and we'll update
the derivation rule then; the doc rule today is "prefer `text`,
fall back to canonical JSON of the whole content".

### 4. UI tabs

`/ui/memories` gains two tabs at the top of the page:

  - **Stored** — existing DB-backed list/search. The empty-state
    copy changes from "No memories stored yet" to:

    > *No stored DB memories; event memories may still exist.
    > Switch to the Events tab to view recent activity.*

  - **Events** — event-backed timeline (this slice). Reuses
    `MemoryCard` / `MemoryRow` rendering. Each item shows a
    small gray pill labeled `EVENT` keyed off
    `metadata.source === 'event'`. The existing `LayerChip`
    keeps working because `metadata.type` is preserved.

The layer / type / region selects continue to filter both
tabs. Search is **Stored-only** in v1 — the existing
`POST /v1/memories/search/` is DB-backed. An event-side search
is a follow-up (likely substring filter over `content` in the
reader; cheap, but out of scope for this contract).

### 5. Tombstone filter

Re-uses `read_tombstones_from_events` and `is_event_tombstoned`
from `src/coordination/event_tombstones.py` (already shipped
with the hard-delete cascade slice).

Locked order inside the reader:

  1. Read `events.jsonl` line-by-line, tolerating malformed
     lines (skip + log; never 500).
  2. Pre-compute `TombstonedTargets` from the SAME file via
     `read_tombstones_from_events`.
  3. For each event: drop if `event.type == 'DELETE_TOMBSTONE'`
     (never user-visible). Drop if `is_event_tombstoned(event,
     tombstoned)` is true. Drop if `event.type` is not in
     `{INGEST, INGEST_TURN}`.
  4. Compute `total` (post-filter count). Then apply
     `offset` + `limit` slice.
  5. Project survivors through the §3 derivation.

`DELETE_TOMBSTONE` events themselves are never returned — same
contract as `query_event_log`. Memory-id tombstones filter
events whose `content.memory_id` matches; INGEST events don't
typically carry a memory_id, so memory-id tombstones are
effectively a no-op for the events tab. Event-id tombstones
*do* hide their target — same as the recall layer.

### 6. Endpoint surface

```
GET /v1/memories/events?limit=50&offset=0
```

  - Auth: `verify_api_key` (same dependency the rest of
    `/v1/memories/*` uses). Tenant scope from
    `TenantAuthContext` — reader operates on
    `data/<scope>/events/events.jsonl`.
  - Missing events.jsonl → `200` with `total=0, memories=[]`.
    The endpoint MUST NOT create the file or the scope dir.
  - Malformed JSON line → skip + log at WARNING. Never 500.
  - Reader exceptions other than file-missing → bubble as a
    `500` with a generic detail; the operator dashboard
    productization page is the place to see WHY.
  - Response model: `MemoryListResponse`.

### 7. Soft delete & the Events tab

Soft delete in `MemoryPage` is unchanged — it still calls
`DELETE /v1/memories/{id}` (legacy DB id) and only appears on
the Stored tab.

The Events tab does NOT show a soft-delete affordance. Soft
delete is a DB-row hide; event memories are immutable by Phase
2.x contract. Hard delete by `event_id` from the UI is OUT OF
SCOPE for this slice (the API and CLI already support it; the
button surface needs separate audit copy and a "this affects
audit replay" warning).

## File plan

  - `src/api/event_memory_reader.py` — pure module.
    `list_event_memories(scope_root: Path, *, limit: int,
    offset: int) -> EventMemoryPage` (frozen dataclass:
    `items: list[dict]`, `total: int`, `page: int`,
    `page_size: int`). Pure: no FastAPI imports, no settings
    reads, no env access. Easy to unit-test with fixture
    events.jsonl strings.
  - `src/api/routes/memories.py` — add `@router.get('/events',
    response_model=MemoryListResponse, ...)` endpoint that
    resolves `scope_root = settings.data_root / scope_id` and
    delegates to the reader.
  - `src/ui/web_ui_server/frontend/src/pages/MemoryPage.jsx` —
    `Stored` / `Events` tab switcher; `eventMemories` state;
    conditional fetch on tab change; updated empty-state copy
    on Stored; `EVENT` badge on event-sourced cards.
  - `tests/api/test_event_memory_reader.py` — unit tests on
    the pure reader.
  - `tests/api/test_event_memories_endpoint.py` — endpoint
    tests (auth, scope routing, pagination clamps, tombstone
    filter end-to-end, malformed-line tolerance).
  - `docs/bmam-2/event-backed-memory-browse-design.md` (this).

## Slice ordering

  1. **a.** Doc (this) → commit.
  2. **b.** Red tests for the reader (pure module). Cover:
     - INGEST surfaced; INGEST_TURN surfaced.
     - Other event types not surfaced (silent skip).
     - DELETE_TOMBSTONE itself never surfaced.
     - Tombstone of an event_id hides that INGEST event.
     - Malformed JSON line skipped; reader still returns
       valid output for the rest.
     - `limit > 100` clamps to 100; `limit < 1` clamps to 1;
       `offset < 0` clamps to 0.
     - `total` reflects post-filter count, NOT post-slice.
     - Empty file ⇒ `total=0, items=[]`.
     - Missing file ⇒ `total=0, items=[]` (reader contract;
       caller decides 200 vs 404).
     - Field derivation: `metadata.source = 'event'`,
       `metadata.event_id`, `metadata.event_type`,
       `metadata.event_seq` present and correct.
     - Adversarial: an INGEST event with
       `content.metadata.source='database'` does NOT survive —
       the locked-key overwrite forces `source='event'`.
  3. **c.** Reader implementation → green.
  4. **d.** Red tests for the endpoint:
     - 200 happy with seeded events.jsonl.
     - Auth required (no key → 401).
     - Tenant scope routing (different keys → different files).
     - Missing events.jsonl ⇒ 200 + total=0.
     - `limit` / `offset` round-trip and clamping.
     - End-to-end tombstone filter (write a tombstone, target
       no longer in response).
  5. **e.** Endpoint implementation → green.
  6. **f.** UI tabs. Add Stored / Events tabs to MemoryPage,
     update Stored empty-copy, add EVENT badge. Bundle build
     + bundle grep proof for `metadata.source==="event"`,
     `Switch to the Events tab`, and the new endpoint URL.
  7. **g.** Live smoke in rehearsal scope: POST a few real
     memories via API, verify `/v1/memories/events` returns
     them, hard-delete one (CLI or API) and verify the Events
     tab no longer shows it.

## What we'll learn after the slice ships

  - INGEST_TURN's actual locked content-shape (we don't have
    a live sample yet; slice b's fixture authoring will pin it).
  - Whether `/v1/memories/search/` should grow an event-side
    branch or whether the layer filter is enough.
  - Whether `metadata.has_db_row` is worth wiring (would let
    the UI dim the duplicate that appears in both tabs).

These are explicitly NOT v1 promises.
