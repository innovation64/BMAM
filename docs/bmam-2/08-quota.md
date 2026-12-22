# Phase 8 — Operator-paid quota / cost ceiling (design)

> Status: **design — locked engineering defaults; no policy questions**
> Branch: `bmam-2`
> Predecessors:
>   - `07-per-tenant-llm.md` (BYOK + cost meter substrate)
> Successor: red tests → quota field → enforcement → ops-status

Phase 7 shipped BYOK and per-scope cost visibility. Phase 8
adds the enforcement teeth: an operator-paid scope that runs
hot returns 429 instead of silently burning the operator's
key.

## Goal

> Operator sets `quota_usd_daily: 5.00` on tenant Alice's
> scope. Alice's brain calls accumulate against her bucket.
> On any call AFTER the bucket crosses $5.00 in a UTC day,
> BMAM returns 429 `quota_exceeded` instead of forwarding
> to OpenAI. At UTC midnight the bucket resets.

## Why now

Closed-beta requires this. Without it, one tenant looping a
20K-token prompt can rack up $100 in an hour on the
operator's key. Phase 7's per-scope spend visibility lets
the operator *see* the runaway after the fact; Phase 8 *stops*
it in flight.

## Hard boundary

| Phase 8 may change                                | Phase 8 must NOT change                                       |
|---------------------------------------------------|---------------------------------------------------------------|
| `LLMManifest` schema (one new field)              | brain-region prompts / retrieval / KG / event vocabulary      |
| cost meter — adds a check helper                  | Phase 7 BYOK semantics (BYOK is exempt by definition)         |
| `/v1/system/ops-status` per-scope spend (extends) | tenant scope-isolation contract (`06-namespace-isolation.md`) |
| HTTP error mapping (429 + body shape)             | embedding-model lock, auto-pin behavior                       |

## Locked engineering defaults

### D1. Window: **daily, UTC midnight reset**

Rationale: matches OpenAI's own quota mental model and the
operator's billing cycle they can verify against the provider
dashboard. Monthly is too coarse (a runaway loop can burn
the whole month in a day); lifetime is too sticky (a tenant's
manifest carries a budget the operator forgot to refresh).

UTC because the operator's local TZ is unknowable and per-
tenant TZ would multiply test surface for no real benefit.

### D2. Unit: **USD**

Tokens-denominated quota would be price-stable across model
swaps, but operators think in dollars (and budget approvals
are in dollars). The cost meter already computes USD via
the PRICING_USD_PER_MTOK table — same source of truth.

Caveat: if PRICING_USD_PER_MTOK drifts vs OpenAI's listed
prices, quota math drifts too. Operators should refresh the
table when OpenAI changes prices. Same caveat already applies
to the `spend_usd` field shipped in Phase 7.6.

### D3. Enforcement layer: **at LLM-call site, before the call**

`record_chat_usage` is post-call (we already paid). The
enforcement check needs to run *before* `chat.completions
.create`. Two natural points:

  - **Inside the wrapper installed by `instrument_client`**
    — checks scope's bucket vs quota at the start of every
    LLM call. Closest to the metering data.

  - At the brain coordinator level, before dispatching. More
    intrusive — every call path would need to be aware.

**Chosen**: instrument_client wrapper. The wrapper already
closes over `scope`; adding a quota check is one read +
comparison. If over, raise `QuotaExceeded(scope, spent, limit)`.

### D4. BYOK scopes: **exempt**

BMAM doesn't see the tenant's bill at their provider — a
"budget" we'd enforce is fiction relative to the tenant's
actual spend. BYOK scopes are economically self-limiting
(tenant runs out of credit at their provider, that's their
own circuit breaker).

The quota field on a BYOK manifest is accepted but ignored
with a debug log. Surfaced on the GET as `null` or omitted,
so the UI doesn't show a non-functional control.

### D5. Resolution chain for quota

Same as LLM config (`07-per-tenant-llm.md` §D5):
file → env BMAM_API_KEY_SCOPES.llm → global env. New env var
`BMAM_DEFAULT_QUOTA_USD_DAILY` provides a process-wide
default for scopes that don't set their own.

`None` means "unlimited" — explicit opt-in to spending.

### D6. 429 error contract

```jsonc
{
  "reason": "quota_exceeded",
  "scope": "alice",
  "window": "daily",
  "limit_usd": 5.00,
  "spent_usd": 5.012,
  "resets_at": "2026-05-13T00:00:00Z"
}
```

Top-level keys (not wrapped in FastAPI's `detail` envelope —
matches the Phase 7 409 contract for embedding-lock).
`resets_at` is the next UTC midnight; clients displaying
"try again at HH:MM" can render it directly.

### D7. Bucket persistence

Quota buckets are per-process counters (same shape as the
existing `_per_scope` dict in `openai_cost.py`). At UTC
midnight the daily bucket auto-resets — checked lazily on
each `record_chat_usage` call (compare the bucket's
window-date with today). Restart resets buckets to 0 — fine,
it errs toward "tenant gets a fresh budget after restart"
which is a soft-fail.

If the operator wants persistent bucket survival across
restarts, that's a Phase 9 extension. The simpler in-memory
form ships first.

## Implementation phases

| Phase | Title                                                                | Status |
|-------|----------------------------------------------------------------------|--------|
| 8.1   | Design (this doc)                                                    | done   |
| 8.2   | Red tests: quota_usd_daily field on manifest + resolved config       | next   |
| 8.3   | LLMManifest field + LLMConfigResolver passes through                 | —      |
| 8.4   | cost_meter: daily-windowed buckets + QuotaExceeded raise             | —      |
| 8.5   | instrument_client wrapper: check quota before call, translate raise  | —      |
| 8.6   | API error mapping: QuotaExceeded → 429 with locked body shape        | —      |
| 8.7   | ops-status per_scope_spend: surface quota_usd_daily + resets_at      | —      |

## Out of scope (Phase 8 will NOT ship)

- Token-denominated quotas (D2: USD only).
- Monthly / lifetime windows (D1: daily only).
- Soft "warn the operator at 80%" alerts — alerting backend
  is a separate slice. Operator can poll ops-status.
- Persistent quota buckets across restarts. In-memory v1 is
  acceptable for closed beta (operators can tolerate a
  fresh budget after a restart). Phase 9 if needed.
- BYOK quotas (D4: BMAM has no visibility).
- Per-tenant rate limits beyond per-scope-per-minute
  (already shipped via `BMAM_RATE_LIMIT_PER_MINUTE`).
- UI for editing quotas. Server-side API only; UI is a
  frontend slice.
- Budget approval workflows (owner requests increase →
  operator approves). Future slice.
