# Interaction-recall gate — design refresh

> Status: design  •  Branch: `bmam-2`
> Predecessors:
>   - `private-alpha-runbook.md` §8 (drill caveat)
>   - greeting fast-path commit `acd126f` (writes the events
>     this design reads back)
> Purpose: lock the contract for recall-intent queries that
> answer questions like "我跟你打过招呼吗" / "did I greet you
> earlier" by reading the Phase 2 MemoryEvent log directly,
> NOT by going through `BrainInspiredRetrieval` /
> hippocampus / FAISS.
> NO code in this commit. NO tests. NO new behaviour.

## Problem

Two facts arrived together this week:

  1. **Greeting fast-path now persists low-salience interaction
     events** (`metadata.type='interaction'`,
     `interaction_type='greeting'`,
     `storage_policy='episodic_only'`). This is the right
     product semantic — greetings should not vanish.

  2. **Drill #1 (2026-05-08) confirmed `events.jsonl`
     round-trips byte-identical** through
     backup → delete → restore, while
     `state/hippocampus_state.json` and `memory/brain_memory.db`
     have orthogonal recovery bugs. The audit log is the
     load-bearing source-of-truth in BMAM-2 by design — the
     drill made that empirically visible.

The product gap follows directly: a user asking "我跟你打过
招呼吗" / "did I greet you this morning?" should get an answer
that **reads from the audit log**, not from the live retrieval
pipeline. Three reasons:

  - The audit log already contains the marker; the live
    pipeline currently doesn't reflect it for short-lived
    sessions.
  - Routing recall queries through the fact-QA pipeline is
    semantically wrong: greetings are NOT facts and shouldn't
    pollute the candidate pool the orchestrator sees.
  - This sidesteps both the hippocampus serialization bug AND
    the SQLite-tables-not-created-yet bug — neither one needs
    to be solved for interaction recall to work end-to-end.

## Locked semantic vocabulary

  - **interaction event** — a MemoryEvent whose
    `content.metadata.type == 'interaction'`. Shaped by the
    greeting fast-path; future shapes (e.g. system pings, UI
    interactions) will share this layer.
  - **fact event** — a MemoryEvent whose
    `content.metadata.type` ∈ {`'conversation'`, `'fact'`,
    `'preference'`, `'knowledge'`}. The retrieval pipeline's
    pool today.
  - **recall intent** — a user query whose surface form
    references *whether/when an interaction happened*, not
    *what the world contains*. Example: "did I greet you" vs
    "what is my favorite color".
  - **interaction-recall** — the path that, given a recall
    intent, produces an answer by querying the MemoryEvent
    log filtered to interaction events.

The product slogan: *the system never claims an interaction
didn't happen if its event log says it did*.

## Locked architecture choices

### A. Source of truth

**Read from `data/<scope>/events/events.jsonl` (Phase 2
MemoryEvent log).** The file is per-scope, per-day, append-only,
and survives backup/restore byte-identical (drill #1 verdict).

**Do NOT** read from:

  - `state/hippocampus_state.json` — broken on ndarray
    serialization; lossy for live memories.
  - `memory/brain_memory.db` — lazy-init; empty for
    short-lived seeders; not Phase-2 isolated.
  - FAISS / vector index — overkill for substring/metadata
    queries on a small interaction set.

**Future-compat note**: when the "rehydrate hippocampus from
event log on attach" follow-up lands (currently filed under
private-alpha-runbook §9), interaction-recall stays primary on
events.jsonl. Hippocampus rehydration covers the *fact-QA*
recovery gap, not the recall-intent question.

### B. Wiring location

**In `process_user_input` (the wrapper), AFTER the greeting
fast-path check, BEFORE the impl call.** Same surgical pattern
as greeting fast-path:

```text
process_user_input
├── pre-gen request_id, plan_id
├── if is_pure_greeting(input):  # commit acd126f
│     return greeting_result
├── if is_recall_intent(input):  # this design
│     hits = query_event_log(scope_paths, input)
│     return interaction_recall_result(hits)
├── snapshot capture (skipped for fast-paths)
├── impl call (retrieval / capability / answer)
└── finally: emit trace + plan
```

**Why wrapper-level**: matches the greeting fast-path
precedent (skips snapshot capture, no contextvar wiring needed,
trace+plan emit unchanged), and keeps the impl pipeline focused
on fact-QA.

### C. No new agent, no new view

The recall path is a **pure function over the event-log file**.
No new BrainAgent, no MaterializedView consumer, no
BrainInspiredRetrieval mode flag. The Phase 5 event-sourcing
substrate already has `MemoryEventLog.read_all()`; we layer a
filter on top.

## Recall-intent classifier (v1 — keyword only)

Deterministic, replay-gate stable, zero LLM cost. Conservative
on positive (false positive = canned recall reply where a real
answer was wanted; false negative = normal pipeline runs and
user re-phrases).

**Locked v1 keyword set:**

  - **English (positive)**: `did i`, `have i ever`, `have i`,
    `remember when`, `do you remember`, `did we`, `was i`,
    `did you and i`, `earlier today`, `this morning`,
    `yesterday`, `last week`
  - **Chinese (positive)**: `我有没有`, `我是不是`, `我们之前`,
    `你还记得`, `还记得`, `那天`, `昨天`, `上次`, `今天早上`,
    `这周`, `这周早上`, `我跟你打过招呼`, `我打过招呼`
  - **Negative override** (any of these blocks a match — they
    indicate the user wants a fact answer, not a recall):
    `what is`, `what's`, `tell me about`, `summary`,
    `how many`, `why`, `因为`, `为什么`

**Match rule**: lowercase + normalize whitespace; require a
positive keyword AND no negative override. Substring match
(NOT word-boundary) — "didi" should not trigger but "did i" in
the middle of a sentence should.

**v2 (deferred)**: LLM-based binary classifier with a 30-token
prompt for ambiguous inputs ("how often have I greeted you?"
mixes recall + count). Cost gating: only fire LLM if v1
keyword search returns 0 matches AND query length > 8 tokens.
Out of scope for this commit.

## Event-log query surface (v1)

A single pure function:

```text
query_event_log(
    scope_paths: ScopePathResolver,
    *,
    metadata_type: Optional[str] = 'interaction',
    interaction_type: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    text_substring: Optional[str] = None,
    max_results: int = 50,
) -> List[QueryHit]
```

**`QueryHit`** is frozen:

```text
QueryHit:
  event_id: str
  emitted_at: datetime
  scope: str
  type: str                 # 'INGEST' / etc.
  metadata: Dict[str, Any]  # full content.metadata
  text_excerpt: str         # first 120 chars of content.text
```

**Implementation skeleton (for the next commit, NOT now)**:

  - Walk `data/<scope>/events/<DAY>/events.jsonl` ordered by
    day descending; stream-parse with json.loads per line.
  - Apply filters in cheapest-first order: type → metadata.type
    → interaction_type → time bounds → text substring.
  - Stop when `max_results` reached or the day predates `since`.
  - Cap days scanned at 90 by default (private alpha can
    override; production needs an index — out of scope).

**Latency budget**: < 200 ms for a scope with ~10 events/day
× 90 days. If exceeded, the query layer needs an index — flag
in the v1 implementation note as a known limit.

## Answer presentation (v1 — templates only)

No LLM call. Deterministic per-language reply:

  - **0 hits**:
    - en: `"I don't have a record of that."`
    - zh: `"我没有这件事的记录。"`
  - **1 hit**:
    - en: `"Yes — on {date} at {time} ({excerpt})."`
    - zh: `"是的——{date} {time}（{excerpt}）。"`
  - **N > 1 hits**:
    - en: `"Yes — {N} times. Most recently {date} {time}."`
    - zh: `"是的——{N} 次。最近一次：{date} {time}。"`

**v2 (deferred)**: optional LLM rewrite for natural phrasing,
gated on a flag. v1 must work without LLM so the recall path
is always deterministic.

## Wiring contract (`ProcessingResult` shape)

Mirrors the greeting fast-path contract so audit views can
distinguish the two:

```text
ProcessingResult(
    response=...,                                # template above
    routing_decision={'reasoning':
                      'interaction_recall_fast_path'},
    agents_involved=['recall'],
    memories_retrieved=[...QueryHit-as-dict...],  # privacy ↓
    memory_stored=False,                          # recall ≠ write
    insights={
        'fast_path': 'interaction_recall',
        'route_decision': {...as routing_decision},
        'capability_decision': {
            'source': 'interaction_recall_fast_path',
            'hit_count': N,
        },
        'agent_dispatch': ['recall'],
    },
    success=True,
    error=None,
)
```

**`memories_retrieved` privacy**: the hits are surfaced for the
UI to render ("show me the events"), but the trace
(`trace_log.read_all()`) MUST NOT serialize hit text — it
already records `user_input`, recording event-text on the
trace would double-store the user's words. Match Phase 4.6
RetrievalRankingTrace's privacy-by-construction pattern: only
ids + timestamps on the trace, full text only in the response
field.

## Replay-gate stability

The recall path is fully replay-stable:

  - The classifier is keyword-deterministic.
  - `events.jsonl` is append-only per-day; queries against a
    snapshotted scope are pure.
  - The answer template is deterministic per-language.

→ Replay-gate verdicts include this path automatically; the
existing Phase 4.5 cohort test will see `fast_path:
'interaction_recall'` plans with byte-stable responses.

## Test contract (for the implementing commit)

Red tests first, in `tests/bmam2/test_interaction_recall.py`:

  - `TestRecallIntentClassifier`
    - matches: english + chinese positive keyword set
    - rejects: short non-recall ("hi", "blah")
    - rejects: negative-override compounds
      ("what is the date today" — has "today" but blocked by
      "what is")
    - rejects: greetings (separate fast-path already owns them)
  - `TestEventLogQuery`
    - filters by metadata.type
    - filters by interaction_type
    - filters by time range
    - filters by text_substring
    - respects max_results cap
    - returns empty list on missing scope
    - skips malformed lines (defensive read contract)
  - `TestInteractionRecallIntegration`
    - seed 2 greeting events with known timestamps
    - issue "did I greet you this morning"
    - assert `result.insights['fast_path'] ==
      'interaction_recall'`
    - assert response contains the seeded date+time
    - assert `_analyze_query_features` (retrieval entry) is
      NOT called → the wrapper-layer fast-path bypassed it
    - assert `route_plans.jsonl` records the
      `interaction_recall_fast_path` reason
  - `TestPrivacy`
    - assert the trace JSONL line does NOT contain the hit
      text (only event_ids + timestamps)
  - `TestReplayStability`
    - call recall twice with the same input + scope; assert
      byte-identical response

## v1 stop condition

**v1 closes when:**

  1. After seeding a greeting via `process_user_input("hi")`,
     issuing `process_user_input("did I greet you today?")`
     returns a non-zero hit count and a templated response
     citing the greeting timestamp.
  2. The same query against a freshly-restored scope (drill
     #1 procedure) returns the same answer — proving the
     audit-log read survives backup/restore.
  3. Replay-gate cohort run shows the
     `interaction_recall_fast_path` plans as `stable` in the
     existing Phase 4.5 metric file.

If any of those don't hold, the gate stays open.

## Out of scope (deferred)

  - **LLM-based recall classification** (v2 fallback for
    ambiguous queries).
  - **Natural-language summarization of recall hits** ("you
    greeted me 3 times this week, all in the morning") — v1
    sticks to templates.
  - **Aggregations** ("how often", "what days").
  - **Cross-scope recall** ("compare alice's greeting count
    to bob's") — privacy boundary; closed-beta+.
  - **Index over events.jsonl** — needed at >> 100k events
    per scope; private alpha is far below that.
  - **Hippocampus rehydration from event log** — separate
    follow-up filed in private-alpha-runbook §9; orthogonal
    to this gate.
  - **`/v1/recall` HTTP route** — UI calls
    `process_user_input` today and the fast-path runs there.
    A dedicated route can come later if the recall-only
    surface needs different rate limits / quotas.

## How this advances "infinite memory"

The productization-readiness-checklist named the layered model:
*interaction / fact / preference / knowledge*. This design
commits the **first cross-layer routing**:

  - greeting fast-path WRITES interaction events.
  - interaction-recall READS them under recall intent.
  - fact-QA retrieval (current `BrainInspiredRetrieval`)
    continues to ignore interaction events — the candidate
    pool stays clean.

Two layers, two access paths, no cross-pollination. The next
layer to grow is `preference` (when explicit preference
queries arrive), and the layer after that is `knowledge`
(KG / fact view). Each layer keeps the same shape: write at
emit time with metadata; read under matching intent.

This is also the cheapest "infinite memory" win available
right now: greetings already accumulate, the audit log
already survives restore, and recall just needs a 200-line
classifier + filter + template.

## Implementation order (for the next commit)

In order, smallest first:

  1. `src/coordination/interaction_recall.py` — pure module
     with `is_recall_intent`, `query_event_log`,
     `build_recall_result`, plus `QueryHit` frozen dataclass.
  2. Test file — red tests covering the contract above.
  3. Wire into `process_user_input` after greeting fast-path
     check.
  4. Run `tests/bmam2/test_interaction_recall.py` + the full
     `tests/bmam2/` suite.
  5. Live smoke against a fresh API: seed `hi`, issue "did I
     greet you today?", assert templated reply with
     timestamp.
  6. Commit.

Pause point after step 6 — do NOT auto-extend to v2 (LLM
fallback / aggregation / cross-layer summary).
