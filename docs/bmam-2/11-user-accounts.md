# Phase 11 — Real user account system (design)

> Status: **design — locked engineering defaults**
> Branch: `bmam-2`
> Predecessors:
>   - Phase 7 (`07-per-tenant-llm.md`) — per-scope LLM + BYOK
>   - Phase 6 (`06-namespace-isolation.md`) — per-scope data isolation
>   - `auth-permissions-design.md` — role taxonomy (viewer / member / owner / operator)
> Successors: red tests → AccountStore → auth routes → JWT dep → frontend forms

Phase 7 shipped operator-issued per-scope keys via the
`BMAM_API_KEY_SCOPES` env. That works for the closed-beta
"operator pre-issues key to alice" model but doesn't scale to
"anyone with the URL can sign up and create their own memory
scope." Phase 11 adds the real signup / login flow.

## Goal

> A visitor lands on `memory.example.com`, picks
> username + password, gets a personal memory scope keyed by
> their username. They log out, log back in months later from
> another device, and BMAM still remembers them — same brain
> regions, same persona, same StoryArc.

## Hard boundary

| Phase 11 may change                              | Phase 11 must NOT change                                 |
|--------------------------------------------------|----------------------------------------------------------|
| HTTP/WS auth gate (new JWT path)                 | Phase 6 storage namespace isolation contract             |
| `/v1/auth/*` routes (signup / login / me)        | Phase 7 BYOK / per-scope LLM config flow                 |
| Frontend: signup/login pages + token storage     | role taxonomy (viewer/member/owner/operator) — re-used   |
| `data/_accounts/accounts.db` (new SQLite store)  | Phase 8 quota enforcement (new accounts inherit defaults)|

## Locked engineering defaults

### D1. Storage: SQLite at `data/_accounts/accounts.db`

Single file, no service dependency, fits BMAM's "local-first"
posture. Schema is minimal:

```sql
CREATE TABLE accounts (
  username      TEXT PRIMARY KEY,    -- canonical lowercase
  password_hash TEXT NOT NULL,       -- bcrypt cost=12
  created_at    TEXT NOT NULL,       -- ISO8601 UTC
  last_login_at TEXT,                -- ISO8601 UTC, null until first login
  disabled      INTEGER NOT NULL DEFAULT 0
);
```

Username canonical form: `^[a-z0-9_]{3,32}$` (matches existing
`canonicalize_scope` constraint so username can be used as
scope_id directly).

### D2. Password hashing: **bcrypt cost 12**

Battle-tested, available in `bcrypt` Python package (no new
heavy dependency — passlib is overkill). Cost 12 ≈ 300 ms
hash time on modern CPU — fine for login (not on hot path),
strong enough for the threat model (single VM, no
intelligence-grade adversary).

Out of scope: argon2id (newer but adds dep), peppered hashes,
HSM signing.

### D3. Token: **JWT HS256, 30-day expiry**

Stateless. Signed by a server secret. Payload:

```json
{
  "sub": "yaoguang",
  "role": "owner",
  "iat": 1715760000,
  "exp": 1718352000
}
```

`role` is always `"owner"` for self-signup. Operator and
cross-scope roles come from `BMAM_API_KEY_SCOPES` env (Phase 7
flow, unchanged).

Secret: env `BMAM_JWT_SECRET`. If unset at startup, BMAM
generates a random 64-byte hex value, **logs a critical
warning**, and uses it for the process lifetime (tokens
invalidate on restart). Operators MUST set the env in
production so tokens survive restart.

Out of scope: refresh tokens (single-token + re-login),
revocation lists (single secret rotation invalidates all),
asymmetric (RS256) signing.

### D4. Scope == username

User `yaoguang` gets scope_id `yaoguang`. No mapping table,
no UUID. Username → scope is identity.

Consequence: a user can't have multiple scopes under one
account. If you need work + personal memory, sign up twice
(`yaoguang_work`, `yaoguang_personal`). Future Phase could
add explicit "scopes within an account" — out of scope
for v1.

### D5. Auth gate flow

```
HTTP request → middleware → check headers in order:
  1. JWT in `Authorization: Bearer <token>` → decode → scope, role
  2. `X-API-Key: <key>` → existing BMAM_API_KEY_SCOPES path
  3. no auth → existing disabled-mode (default scope, owner role)
```

WS connect: same priority. Token can be in `X-API-Key` header
or `?api_key=` query param (legacy).

The legacy `BMAM_API_KEY_SCOPES` env path stays untouched —
operator-issued keys keep working for ops + manual user
provisioning.

### D6. Roles for signup

Self-signup → role = `owner` of their own scope. No
viewer/member self-signup (those are intra-tenant sub-roles).
No operator self-signup (operator must be env-configured —
Phase 7 invariant).

### D7. Routes — minimal surface

```
POST /v1/auth/signup    {username, password} → 201 {access_token, expires_at}
POST /v1/auth/login     {username, password} → 200 {access_token, expires_at}
GET  /v1/auth/me        (Bearer)             → 200 {username, role, created_at, last_login_at}
```

Out of scope: logout (stateless JWT — client just discards),
password reset (operator runs SQL for v1), email verification
(no email field at all in v1).

### D8. Privacy

Passwords NEVER logged. Hashes NEVER returned by `/me`.
Username + role + timestamps are the only fields exposed.

The 401 response from login does NOT distinguish "username
doesn't exist" vs "password wrong" (locked username
enumeration prevention).

### D9. Rate limit

Signup + login both go through the existing
`BMAM_RATE_LIMIT_PER_MINUTE` per-IP counter (Phase 7 polish
adds per-scope; signup/login bucket by IP since there's no
authenticated scope yet). Default 60/min is enough for
real humans, blocks credential-stuffing scripts.

## Implementation phases

| Phase | Title                                                            | Status |
|-------|------------------------------------------------------------------|--------|
| 11.1  | Design (this doc)                                                | done   |
| 11.2  | Red tests: AccountStore + bcrypt + JWT mint/decode               | next   |
| 11.3  | AccountStore (sqlite) + JWT helpers impl                         | —      |
| 11.4  | `/v1/auth/{signup,login,me}` routes red+green                    | —      |
| 11.5  | Auth dep — JWT path in `verify_api_key` priority chain           | —      |
| 11.6  | Frontend: signup/login pages, store token, gated state           | —      |

11.1–11.5 are pure backend, can land in 2–3 commits. 11.6 is
a UI slice that lives in its own session.

## Out of scope (Phase 11 will NOT ship)

- Email field, email verification, password reset via email.
  Operator runs `sqlite3 accounts.db "UPDATE accounts SET
  password_hash=... WHERE username=..."` for v1 resets.
- OAuth (Google/GitHub/etc) — Phase 12.
- 2FA (TOTP / WebAuthn) — Phase 12.
- Account deletion endpoint — manual operator SQL for v1.
  (Phase 11 stores hashed passwords + timestamps only;
  scope content deletion uses Phase 6 hard-delete
  cascade through scope_ops.py.)
- Username changes — frozen on creation (scope id depends
  on it).
- Multi-scope-per-account — see D4. Sign up twice for now.
- Audit log of failed login attempts (rate limit catches
  brute-force; full audit needs SIEM, Phase 14+).

## Quality caveats

- **JWT secret rotation invalidates everyone**. Operator
  changing `BMAM_JWT_SECRET` forces re-login. v1 accepts
  this — there's no per-token revocation. Future Phase
  could add a token version field + per-account version
  bump.
- **30-day expiry is opinionated**. Some users want 1-day
  (high security), some want 1-year. v1 picks 30 — long
  enough for casual return visits, short enough that a
  stolen JWT has limited blast radius. Future Phase makes
  it configurable per-account.
- **No password complexity requirements**. v1 enforces only
  min length 8 + max 128. Operator picks complexity at
  signup-form level if needed. Don't want to over-validate
  and lock out reasonable passphrases.
