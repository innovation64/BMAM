# Phase 7 — Per-tenant LLM choice (design)

> Status: **design — locked (Q1 = A, Q2 = β, 2026-05-11)**
> Branch: `bmam-2`
> Predecessors:
>   `06-namespace-isolation.md` (scope substrate),
>   openai-cost meter slice (`src/services/openai_cost.py`)
> Successors: red tests → resolver → ops-status surface

This is the contract Phase 7 tests assert against.
Engineering defaults D1–D6 and policy decisions Q1, Q2 are
locked; the rest of the slice is mechanical.

**Locked policy:**

  - Q1 = **A. BYOK only.** Tenant supplies their own key per
    scope; operator never pays for that scope. Operator-paid
    + quota becomes a future slice with its own design doc.
  - Q2 = **β. Per-scope JSON file + API.**
    `data/{scope}/llm_manifest.json`, settable via
    `PUT /v1/system/scopes/{scope}/llm`. Env config still
    wins when the file is absent (backward-compatible).

## Goal

> Tenant A uses OpenAI `gpt-4o-mini` via the operator's key.
> Tenant B uses Anthropic via an OpenAI-compatible proxy, with
> their own key.
> Tenant C uses a local Ollama `llama-3.1-8b` with no key at all.
>
> **Same BMAM process, same code path, no per-tenant fork.**

## Why now

The cost meter (closed-beta-ready slice) gives per-call USD
visibility. That is the substrate that has to exist *before*
LLM diversity — without metering, "tenant X overspent" or
"tenant Y is running on an unpriced local model" both have no
answer. Cost meter shipped 2026-05-11; per-tenant LLM is the
natural next slice.

## Hard boundary

| Phase 7 may change                                | Phase 7 must NOT change                                       |
|---------------------------------------------------|---------------------------------------------------------------|
| `AsyncOpenAI` client construction sites           | brain-region prompts / retrieval / KG algorithms              |
| LLM config resolution at request time             | tenant scope-isolation contract (`06-namespace-isolation.md`) |
| `spend_usd` tagging granularity (per-scope tally) | embedding vector format (locked per-scope on first write)     |
| `/v1/system/ops-status` per-scope spend block     | Phase 2.x event vocabulary, Phase 3.x trace schemas           |

## Design dimensions — locked defaults

### D1. Granularity: per-scope (per-tenant)

The caller MUST NOT specify a model in the request body. This
blocks the cost-attack vector where a low-trust caller forces
`gpt-4` (10× more expensive than the default) by inflating the
request. The model is bound to the scope, chosen by the scope
owner once.

### D2. Protocol: OpenAI-compatible only

Single `AsyncOpenAI` client path. Covers:

  - OpenAI direct
  - Azure OpenAI
  - OpenAI-compatible proxies (OpenRouter, together.ai, etc)
  - Local servers that speak the OpenAI protocol — Ollama,
    vLLM, LM Studio, llama.cpp server

Anthropic native SDK / Google native SDK are out of scope. If
tenant wants Claude, they go through an OpenAI-compatible
proxy. This is a one-SDK invariant — the cost meter, the
circuit breaker, the request semaphore, and the prompt
templates all assume the OpenAI shape.

### D3. Embedding model lock

Once a manifest's `embedding_model` is set AND memories exist
in the scope, `embedding_locked` flips to `True` (with a UTC
ISO timestamp at `embedding_locked_at` for forensic value).
Subsequent PUTs that try to change `embedding_model` return
**409 Conflict** with body
`{"reason": "embedding_model_locked", "scope", "current",
"requested"}`. PUTs sending `embedding_model=null` inherit
the prior pin and do not reset the timestamp.

Rationale: changing the embedding model invalidates every
indexed vector in that scope's FAISS index — dim mismatch
crashes at query time, semantic mismatch silently degrades
retrieval. The reindex flow is a separate slice; Phase 7
forbids the unsafe transition rather than implementing the
flow.

**Chat model has no such lock** — operator can swap a scope
between `gpt-4o-mini` and `gpt-4o` at runtime without
invalidating anything.

**Silent-corruption window (closed 2026-05-12 — auto-pin
slice):** the lock now engages on the FIRST `INGEST` /
`INGEST_TURN` event for a scope, not on the first explicit
PUT. `MemoryEventBus.emit` runs an idempotent helper
(`_auto_pin_embedding_for_scope`) that writes a manifest
pinning `embedding_model` to the currently resolved value.
After that, subsequent PUTs that try to change the
embedding model return 409 even if the operator never
manually configured the scope. See
`src/coordination/memory_events.py:_auto_pin_embedding_for_scope`
and `tests/test_auto_pin_embedding.py` for the contract.

The auto-pin only triggers on real-content events
(`INGEST` / `INGEST_TURN`). Derived events
(`EXTRACT_FACT`, `EXTRACT_PREF`, `KG_TRIPLE`,
`DELETE_TOMBSTONE`) do NOT trigger it — those fire after
the first INGEST that already pinned, so checking them is
redundant; they were considered triggers initially but the
gated set is tighter to avoid pinning a scope that's only
ever seen a TOMBSTONE.

### D4. Capability gate

Set / read / clear a scope's LLM config:

| Role     | Read own scope    | Write own scope     | Cross-scope         |
|----------|-------------------|---------------------|---------------------|
| viewer   | no                | no                  | no                  |
| member   | no                | no                  | no                  |
| owner    | yes (own scope)   | yes (own scope)     | no                  |
| operator | yes (any scope)   | yes (any scope)     | yes (cross-scope)   |

Locked: a viewer / member NEVER sees the LLM config — it
contains the API key on the BYOK path, which is a secret on
par with the operator's OPENAI_API_KEY today.

### D5. Fallback

If a scope has no per-scope LLM config, requests for that
scope use the operator's global env (`OPENAI_API_KEY`,
`DEFAULT_MODEL`, `EMBEDDING_MODEL`, `OPENAI_BASE_URL`).
Backward-compatible with every closed-beta deployment — no
config change needed on existing scopes.

### D6. Cost attribution

`spend_usd` on `/v1/system/ops-status` stays the **operator's
total** (process-lifetime USD against the operator's key only —
BYOK scopes do not contribute).

New surface in the same endpoint, operator-only:

```jsonc
"per_scope_spend": {
  "alice": {                       // scope on operator's key
    "spend_usd": 0.034,
    "byok": false,
    "model": "gpt-4o-mini",
    "tokens": {"prompt": 28700, "completion": 14500, "embedding": 9200}
  },
  "bob": {                         // BYOK scope
    "spend_usd": null,             // honest: BMAM does not bill this
    "byok": true,
    "model": "llama-3.1-8b",       // local Ollama
    "tokens": {"prompt": 12000, "completion": 3400, "embedding": 5800}
  }
}
```

Locked semantics:

  - `byok=false` → `spend_usd` is a real float (against the
    operator's key).
  - `byok=true`  → `spend_usd` is **`null`** (not `0.0`).
    `0.0` would lie — it suggests a usage measurement of zero
    dollars when in reality BMAM doesn't have visibility into
    the tenant's bill at their provider.
  - Token counts (`tokens.*`) are always real ints — BMAM sees
    `response.usage` regardless of who pays.

## Policy decisions — locked

### Q1 — Payment model = **A. BYOK only**

Tenant supplies their own key per scope. Operator's
`spend_usd` (process-lifetime, against operator's
`OPENAI_API_KEY`) is unaffected by BYOK calls. Per-scope
spend in the `per_scope_spend` block is informational only —
no enforcement, no 429 from BMAM.

Per-scope spend on BYOK is recorded against the tenant's
key at the tenant's own provider — BMAM does not have
visibility into that billing relationship. Per-scope token
counts ARE still recorded (BMAM sees `response.usage`); the
USD column for BYOK scopes is `null` rather than `0.0` to
honestly signal "not tracked here."

Quota enforcement (operator-paid path) becomes a future
slice with its own design doc; it can build on this one.

### Q2 — Config storage = **β. Per-scope JSON file + API**

Stored at `data/{scope}/llm_manifest.json`. Settable via:

```
GET /v1/system/scopes/{scope}/llm   (owner of scope OR operator)
PUT /v1/system/scopes/{scope}/llm   (owner of scope OR operator)
DELETE /v1/system/scopes/{scope}/llm  (owner of scope OR operator)
```

Resolution order at request time:

  1. Per-scope manifest file (if exists)
  2. Operator's `BMAM_API_KEY_SCOPES` JSON `llm` block — Q2-α
     fallback for operators who prefer env-only config
  3. Operator's global env (`OPENAI_API_KEY`, `DEFAULT_MODEL`,
     `EMBEDDING_MODEL`, `OPENAI_BASE_URL`) — original
     closed-beta default

`GET` redacts the api_key field (returns
`"api_key": "<set>"` or `"api_key": null`); the raw key
never appears in any response body, matching the privacy
contract on `/v1/system/ops-status`.

## Implementation phases (Q1=A, Q2=β locked)

| Phase | Title                                                                 | Status |
|-------|-----------------------------------------------------------------------|--------|
| 7.1   | Design (this doc)                                                     | done   |
| 7.2   | Red tests: manifest schema + embedding-pin 409 + scope-aware resolver | done   |
| 7.3   | `LLMConfigResolver` + per-scope `AsyncOpenAI` cache (BYOK path)       | done   |
| 7.4   | `SharedOpenAIClientManager` made scope-aware                          | next   |
| 7.5   | `GET/PUT/DELETE /v1/system/scopes/{scope}/llm` endpoints              | done   |
| 7.6   | `/v1/system/ops-status` per-scope spend block (operator-only)         | —      |

Operator-paid + quota is a follow-on slice (Phase 8 or
later) with its own design doc; out of scope for Phase 7.

## Phase 7.4 — Audit + contract (pre-impl)

### Audit: how brain regions get their OpenAI client today

Grepped every LLM/embedding call site under `src/`. Two
patterns observed, plus one dead path:

  - **Pattern A — fetch fresh per call** (the dominant path,
    used by every actual LLM/embedding call):
    ```python
    client = await shared_client_manager.get_chat_client()
    response = await client.chat.completions.create(...)
    ```
    Files: `src/agents/base.py:152,123`, `src/utils/
    knowledge_graph_builder.py:361`, `src/coordination/
    {adaptive_consolidation,memory_consolidation,
    memory_storage,semantic_router}.py`, `src/services/
    openai_embedding_service.py:286,392`, `src/brain/
    active_learning.py:118,157`.

  - **Pattern B — `self.client` cached in brain region**
    (DEAD PATH — verified):
    Brain region `__init__` accepts `client=None`, the
    `brain_coordinator_refactored.py` instantiates them
    WITHOUT passing a client (lines 1892, 1917). The
    `self.client is None` guard at `temporal_lobe_agent/
    search.py:286` short-circuits to BM25-only. So the
    `self.client.embeddings.create(...)` and
    `self.client.chat.completions.create(...)` lines under
    `brain_regions/` are dead today.

  - **Pattern C — instance-cached singleton in
    `adaptive_config.py`**:
    `self._llm_client = instrument_client(openai
    .AsyncOpenAI(api_key=api_key))` at line 261. Cached
    across requests; not scope-aware. Needs replacement
    with `shared_client_manager.get_chat_client()` so it
    picks up the scope-aware path.

**Conclusion**: Phase 7.4's surface area is one class
(`SharedOpenAIClientManager`) plus one file
(`adaptive_config.py`'s standalone client). **No
brain-region call site needs editing.** The scope-aware
behavior propagates automatically because every real call
site fetches from the manager per call.

### Phase 7.4 contract (red tests assert this)

`SharedOpenAIClientManager` becomes scope-aware:

  - `get_chat_client(scope: str | None = None)` resolves
    scope via:
      1. Explicit `scope` argument (test-friendly hook)
      2. `current_scope_id()` ContextVar from
         `src.api.tenant_scope` (per-API-request default)
      3. Literal ``"default"`` fallback for non-API code
         paths (benchmarks, CLI, background tasks)

  - Per-scope `AsyncOpenAI` clients cached on a dict keyed
    by scope. First call → lazy-construct via
    `LLMConfigResolver.resolve(scope)` + `instrument_client`.
    Subsequent calls for the same scope → same instance.

  - `invalidate_scope(scope)` drops the cached client for
    that scope. Called from `PUT` / `DELETE` endpoints in
    `routes/llm_config.py` so config changes take effect
    on the next LLM call — no process restart required.

  - `reset_clients()` (existing test-only hook) now drops
    ALL per-scope clients, matching the spirit of the old
    singleton reset.

  - `get_embedding_client(scope=...)` mirrors `get_chat
    _client`. Embedding clients are cached separately from
    chat clients (some scopes may use the same client for
    both; some may not — they're created from the same
    resolved config but registered separately so
    invalidation of one doesn't drop the other).

`coordination/adaptive_config.py:_llm_client` is removed.
The query-classification call routes through
`shared_client_manager.get_chat_client()` like every other
LLM path. Drops one local cache that wasn't scope-aware.

### Cost-meter impact (handed off to Phase 7.6)

The cost meter (`src/services/openai_cost.py`) is wrapped
into every per-scope client via `instrument_client`. After
7.4 lands, every scope's calls still increment the same
**global** counters — the meter has no scope dimension yet.
Phase 7.6 adds the scope tag so `per_scope_spend` becomes
honest. Until 7.6 ships, `spend_usd` on ops-status remains
the process-total without per-scope breakdown.

This staging is the load-bearing reason 7.4 + 7.6 should
ship close together: 7.4 alone enables BYOK technically
but charges everyone to the operator's `spend_usd` aggregate.

Each phase is its own red-then-green pair, matching the cadence
of every prior closed-beta slice.

## Out of scope (Phase 7 will NOT ship)

- Anthropic / Google native SDK adapters (one-SDK invariant).
- Per-request model override (cost-attack risk, D1).
- Tenant-facing UI for editing LLM config (server-side API
  only; UI is a frontend slice).
- Reindexing flow when a tenant wants to change their
  embedding model (D3 forbids the swap; reindex is its own
  slice).
- Multi-model fallback ("try claude, fall back to gpt-4o" —
  needs failure semantics + cost reasoning, separate slice).
- Per-tenant rate limits beyond `BMAM_RATE_LIMIT_PER_MINUTE`.

## Quality caveat (operator-visible)

BMAM's benchmarked accuracy (PersonaMem 48.9 %, LoCoMo 79.4 %,
PrefEval, LongMemEval) is measured against `gpt-4o-mini` +
`text-embedding-3-small`. A tenant on `llama-3.1-8b` or a
budget proxy model should expect lower retrieval and answer
quality. The cost meter shows what the tenant is paying; the
brain-region quality story is a separate dimension. Operator
should disclose this in tenant onboarding — Phase 7 surfaces
the model in the ops-status `per_scope_spend` block so the
operator can see at a glance which scope is on what model.
