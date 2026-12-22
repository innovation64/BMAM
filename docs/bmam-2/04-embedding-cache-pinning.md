# Phase 4.5 — embedding-cache pinning

> Status: design  •  Branch: `bmam-2`
> Predecessors: `04-memory-state-pinning.md`,
> `04-replay-gate-third-run.md`, Phase 4.4-e Jaccard commit.
> Purpose: lock 7 items before any 4.5 code lands. Short by
> design — the architecture pattern is already proven by 4.4.

## Why this exists

The Phase 4.4-e tolerant Jaccard run on the same 10 plans:

  - `retrieved_memory_ids` divergence_rate **0.80 → 0.30**
    (binary set_equal → Jaccard ≥ 0.5 cutoff)
  - `jaccard_mean = 0.645`, `set_equal_count = 1`
  - 7 of 10 plans above 0.5; 3 below

The bottom 3 plans are pulling the gate to fail. Memory-state
pinning (4.4-c) didn't address them because retrieval also
consults a process-level **embedding cache** that's NOT scope-
aware and NOT pinned by the manifest. This phase pins it.

## Audit findings — paths and owner

```
$ du -sh data/embedding_cache data/cache
78M     data/embedding_cache
29M     data/cache

$ find data/embedding_cache -maxdepth 2 -type f
81154367  data/embedding_cache/embeddings.json     # 77.4 MB

$ find data/cache -maxdepth 3 -type f
30380430  data/cache/embedding/embeddings.json     # 29.0 MB
```

**Two `embeddings.json` files exist on disk:**

  - `data/cache/embedding/embeddings.json` — 29 MB. The
    **authoritative path** per `BMAMPaths.EMBEDDING_CACHE_DIR`
    (`src/utils/paths.py:107`).
  - `data/embedding_cache/embeddings.json` — 78 MB.
    **Pre-Phase-6 legacy path**. Consulted only on first load
    via `EmbeddingCache(legacy_paths=...)` (Phase 6.5b). Today
    this is a stale fallback — the live cache writes go to the
    authoritative path.

**Path naming drift confirmed.** The 78 MB number quoted in
the third-run note was the legacy file, not the authoritative
live cache. **Live cache is 29 MB.** The pin target is the
authoritative path.

## What's in the cache

`src/services/openai_embedding_service.py::EmbeddingCache`:

  - **Single JSON file** `embeddings.json` with shape
    ``{'cache': {md5(text): {'embedding': [floats], 'timestamp': ISO}}}``
  - Key = `md5(text)`; value carries the embedding vector +
    capture timestamp.
  - **TTL = 24 hours** (`embedding_cache_ttl_hours` env-tunable;
    `src/utils/config.py:216`). Entries past TTL get deleted on
    next `get()`.
  - **Max size = 10000** entries (`embedding_cache_max_size`;
    `src/utils/config.py:215`). LRU-style eviction implied.
  - Read on `_load_cache()` once at construction → `self._cache`
    in-memory dict. Subsequent `get()` / `put()` operate on the
    dict; `_save_cache()` rewrites the entire JSON.

## Is the cache used during replay retrieval

**Yes — every retrieval path hits it via `encode_text`:**

```
hippocampus retrieval / temporal_lobe storage / long_term_memory /
reflection / event_boundary_fallback ...
   → await self.embedding_service.encode_text(query | content)
   → self.cache.get_embedding(text, self._compute_embedding)
   → cache.get(text) on cache HIT
   → API call + cache.put(text, ...) on cache MISS
```

Every `encode_text` call — for queries AND memory content —
hits the singleton cache.

**Process-level singleton** (`get_embedding_service()` at
`openai_embedding_service.py:535`): the cache instance is
created once per Python process and shared by all coords. The
replay coord's `BrainInspiredCoordinator(...)` does NOT get a
fresh cache — it inherits the singleton with whatever's there
right now.

This is the determinism leak: the cache content at original-time
T1 differs from cache content at replay-time T2.

## Seven locks

### 1. What is in `data/embedding_cache/`

(See "Audit findings" above.) Locked target:
**`data/cache/embedding/embeddings.json`** — single file,
~29 MB live. Owner = `EmbeddingCache` in
`src/services/openai_embedding_service.py`. Read pattern =
load-once-into-memory; write pattern = batched flush every
10 entries or every 5 minutes.

The `data/embedding_cache/embeddings.json` (legacy 78 MB) is
**NOT pinned** — it's a one-time bootstrap fallback that the
live system stopped writing to after Phase 6.5b.

### 2. Is embedding_cache used during replay retrieval

Yes (proven by call-path trace above). Pinning is load-bearing
for the bottom-tail Jaccard improvement. **Without pinning, no
amount of memory pinning will move retrieved_memory_ids on
queries whose embeddings have churned.**

### 3. Pin strategy

**v1: whole-file copy** of `embeddings.json` per request
captured into the manifest. Documented cost:

  - **Disk per request**: ~29 MB at current cache size.
  - **Disk per day** (100 req/day): ~2.9 GB/day.
  - **Capture latency**: ~200-500 ms for a 29 MB JSON read +
    write. **Bigger than memory_snapshot's ~100 ms.**

**v2 (deferred)**: content-addressed dedup. Most cache entries
don't change between requests; sharing inodes via hardlinks or
a global blob store would drop per-request cost to ~few KB
(only the manifest itself). Defer until disk pressure becomes
real.

**Compression option** (cheap addition): write
`embeddings.json.gz` instead of raw JSON. Embedding floats
compress poorly (~70-80% of original), but JSON keys/timestamps
compress to ~30%. Worth measuring before committing. **Defer
to 4.5-b implementation; lock now: v1 is uncompressed JSON
file copy.**

### 4. Cost thresholds

**Hard stops** (4.5-b aborts capture and logs; manifest_id
stays None on the plan):

  - **Per-request snapshot size > 200 MB.** A 200 MB cache
    means something is broken — the design assumes
    max_size=10000 entries × ~3 KB per entry ≈ 30 MB. Beyond
    200 MB, capture is suspect.
  - **Capture latency > 2000 ms.** Observable to the user as
    request stutter. Beyond this, fall back to "skip embedding
    pin for this request" rather than block.

**Soft warning** (logged, not aborted):

  - Per-request size > 50 MB → log a one-time warning per
    process; suggests v2 (content-addressed) is overdue.

**Optional behind config:**

  - `BMAM2_PIN_EMBEDDING_CACHE` env var, default unset.
    Phase 4.4 captures memory unconditionally; this one is
    opt-in until disk cost is well-understood. Tests pin the
    default-off behaviour AND the on-when-set behaviour.
  - When unset, capture proceeds as Phase 4.4 (memory-only) —
    `manifest_id` still gets stamped, just without the
    embedding-cache entry.

### 5. Replay behavior

**Replay coord must point its embedding service at the pinned
cache copy.** Just dropping the file in the replay scope does
nothing if the singleton keeps reading from
`data/cache/embedding/`.

**v1 implementation path:**

  - Manifest gains one new entry: `cache/embedding/embeddings.json`
    (or `embedding_cache.embeddings.json` — TBD in 4.5-b;
    cache lives outside the per-scope subtree, so the relpath
    is at the data-root level, not inside `<scope>/`).
  - During materialization, the executor copies the blob into
    the replay scope at `<replay_scope>/cache/embedding/embeddings.json`.
  - The replay coord's factory MUST construct a non-singleton
    `OpenAIEmbeddingService(cache_dir=<replay_scope>/cache/embedding)`
    OR mutate `BMAMPaths.EMBEDDING_CACHE_DIR` for the duration
    of the replay.
  - Cleanest hook: add a `cache_dir_override` parameter to the
    coord's lifecycle so the replay-side factory can inject it
    without touching the global singleton.

**Important — singleton hazard.** If the replay coord
inadvertently calls `get_embedding_service()` (the module
singleton getter) instead of constructing its own, it gets
the global cache. **4.5-c must include a test that verifies
the replay coord's embedding service points at the replay
scope's pinned cache_dir, not the global one.**

### 6. Gate expectation

**Predicted impact** of pinning the embedding cache:

  - `retrieved_memory_ids`: divergence_rate **0.30 → ≤ 0.10**;
    `jaccard_mean` **0.645 → ≥ 0.85**. Bottom-tail plans (3/10
    below 0.5) should mostly clear since their queries' embeddings
    will hit pinned entries.
  - `set_equal_count`: **1/10 → ≥ 5/10**. Many plans should
    achieve identical retrieval sets when both cache and memory
    are pinned.
  - `agent_dispatch` / `agents_involved`: **NO movement
    expected** at the gate level. The 0.20 residual is the
    in-orchestrator non-determinism (reflection injection
    inconsistency) noted in the second-run report — embedding
    cache pinning does not address it.
  - `route_decision.recommended_strategy` / `status`:
    **unchanged** at 0.00.

If `retrieved_memory_ids` lands at ≤ 0.10 with the cache pin,
the gate **passes** on that field for the first time. The
remaining failing fields would be the agent_dispatch pair, which
is a separate investigation.

### 7. Stop condition

**Stop and re-evaluate if:**

  - Cache pin lands but `jaccard_mean < 0.75` on the same 10
    plans. That means our model of "embedding cache is the
    dominant residual-drift source" is wrong. Drift is somewhere
    we haven't pinned (LLM provider variability? KG cache?
    in-process random state?). Don't add another 30 MB
    snapshot blind — investigate first.
  - Capture latency exceeds the 2 s ceiling on a real run.
    Drop back to v2 design (content-addressed) before shipping.
  - The replay coord turns out NOT to be replaceable singleton-
    wise — i.e. some downstream brain-region agent re-imports
    `get_embedding_service()` and bypasses the override.
    Pinning the file does nothing if the read path bypasses
    it. **4.5-c MUST include a test that verifies cache reads
    during replay come from the pinned file (assert hash of
    a cached entry's bytes matches the manifest blob).**
  - Bottom-tail plans don't improve even with the cache pin.
    Then drift is in the orchestrator path; pivot to
    in-orchestrator non-determinism investigation, not yet
    another store pin.

## Implementation order — locked

```
4.5-a  cache path audit + config hook tests
       BMAM2_PIN_EMBEDDING_CACHE env gate, default off
       confirm authoritative cache_dir = data/cache/embedding/
       singleton-bypass test for OpenAIEmbeddingService

4.5-b  capture embedding cache snapshot
       extend MemorySnapshotManifest with one new entry shape:
         relative_path = 'cache/embedding/embeddings.json'
         (cache lives at data root, NOT under <scope>/)
       only fires when env gate is set
       respects 200 MB hard-cap + 2 s latency cap

4.5-c  replay coordinator uses pinned cache
       coord factory accepts cache_dir_override
       executor materialize copies embeddings.json into the
       replay scope's cache root (or a per-replay temp path)
       tests pin: replay's embedding cache reads from the
       pinned blob, not from data/cache/embedding/

4.5-d  rerun replay gate
       same 10 plan_ids cohort
       expected: retrieved_memory_ids divergence_rate ≤ 0.10,
       jaccard_mean ≥ 0.85
       output: docs/bmam-2/04-replay-gate-fourth-run.md
       stop-condition decision: did the bottom-tail clear?
```

## Decision gate before opening 4.5-a commits

Stop and re-evaluate if:

  - The default cache_dir audit reveals more than one live
    `embeddings.json` writer (we currently believe there's only
    the singleton). Multiple writers means capture races vs
    write batches. Lock-free capture would be wrong.
  - The 24-hour TTL means our pinned cache becomes useless
    after a day on disk (replay reads pinned entries → all
    expired → cache misses → fresh API calls anyway). Need
    to either (a) bypass TTL during replay OR (b) make this
    explicit in 4.5-c.
  - The legacy `data/embedding_cache/embeddings.json`
    (78 MB) turns out to still be load-bearing on some path
    (e.g. a default-scope coordinator boot reads it via the
    Phase-6.5b legacy_paths fallback). If true, both must be
    pinned, doubling the cost. **Verify in 4.5-a before
    committing to single-file pinning.**

If none of those fire, 4.5-a opens with red tests pinning the
config-gate behaviour and a cache-path audit script.

## Non-goals — explicit

  - **Making EmbeddingCache scope-aware** (Phase 6 direction).
    That's the right long-term answer; v1 just overrides
    cache_dir per replay. Scope-aware is a bigger change.
  - **Pinning `data/cache/knowledge_graph/`** (4 KB; empty in
    current data). Defer until KG retrieval becomes a
    measurable drift source.
  - **Pinning `data/cache/faiss_index/`** (4 KB; empty).
    FAISS index files are already pinned via the per-scope
    `vector/faiss.index` route; this top-level cache dir is a
    different (older) shape and currently unused.
  - **Compression** of the snapshot blob. Document the option
    in 4.5-b; defer until per-day disk cost is observable.
  - **Fixing the agent_dispatch 0.20 residual.** That's the
    in-orchestrator non-determinism — separate from cache
    pinning. The third-run note's recommendation stands: that
    investigation is independent.
