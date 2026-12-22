# Auth & permissions — design

> Status: design  •  Branch: `bmam-2`
> Predecessors:
>   - `06-namespace-isolation.md` (per-scope storage roots)
>   - `hard-delete-cascade-design.md` (current env-gated
>     hard-delete API)
>   - `private-alpha-runbook.md` §1 (existing API-key model)
> Purpose: lock the role taxonomy and permission boundaries
> for memory read / write / soft-delete / hard-delete /
> export / ops in a multi-user alpha. The current "every
> authenticated key has every right in its scope" contract
> doesn't survive contact with users who want a viewer-only
> collaborator or an operator who shouldn't see content.
>
> Doc-only. Implementation lands as a separate slice chain at
> the bottom of this file.

## Problem

Today's contract:

  - Identity = API key. `BMAM_API_KEY_SCOPES='{"k": "alice"}'`
    maps a key to a scope. Single-key fallback
    (`BMAM_API_KEY`) maps every request to `default`.
  - `verify_api_key` returns `TenantAuthContext(api_key,
    scope_id)`.
  - **Every authenticated request has every right** within its
    scope: read, write, edit, soft delete, hard delete (when
    the global env flag is on), backup. There is no axis of
    differentiation other than which scope.

Three concrete gaps once a deployment grows past a single
trusted operator:

1. **No within-scope role separation.** "Add bob to alice's
   project as a read-only collaborator" today requires giving
   bob a key that can also delete and edit. There is no viewer
   tier.
2. **No operator role.** The host CLI / scope_ops / hard-delete
   CLI all work because they're local-host scripts authorized
   by filesystem permissions. There is no way to authorize a
   *remote* operator (someone who manages the deployment from
   `/ui/ops` but should never read user content) without
   handing them an owner-class key.
3. **Hard-delete env flag is global.** Once
   `BMAM_ENABLE_HARD_DELETE_API=1`, *every* key in *every*
   scope gains the `?hard=true` capability. The flag was
   designed as an operator opt-in, but in a multi-user
   deployment it's an over-broad authorization surface — the
   tenant scoping prevents cross-tenant damage, but does not
   prevent within-tenant escalation.

## Non-goals (explicitly out of v1 scope)

  - Full user accounts: sign-up, login form, password hashing,
    session cookies, "forgot password" flow.
  - OAuth / SAML / SSO providers.
  - Self-service tenant invite flow ("alice invites bob via UI").
  - Per-key audit log surface (the `ExecutionTrace` log already
    captures per-request data; a per-key view is a separate
    slice).
  - UI for managing keys / roles.
  - Key rotation, expiration, revocation tooling. Today: edit
    env, restart.

These are written down as the v1 boundary, not because they're
unimportant. They are the right next round of work once the
role model below has shipped and felt real.

## Locked v1 contract

### 1. Identity primitive

API keys remain the **only** identity primitive in v1. No user
accounts.

Rationale:

  - Current scale is "1-3 technical users on one trusted
    machine" (per the runbook), and the immediate driver is
    role separation, not authentication ergonomics.
  - User accounts would add login UI, password hashing, session
    management, password reset — strictly bigger LOE than the
    actual gap.
  - The role+scope metadata locked below survives a future
    migration to user accounts: a "user" entity sits above
    keys; each user has one or more keys; each key still
    carries its own role+scope. Nothing here would have to be
    revisited.

### 2. Role taxonomy

**Four roles.** A role lives on a key, not on a "user" (since
v1 has no users above keys).

| role     | content reads | scope writes | soft delete | edit | hard delete (API) | export / backup | system / ops endpoints |
|----------|---------------|--------------|-------------|------|-------------------|-----------------|------------------------|
| viewer   | yes           | no           | no          | no   | no                | no              | no                     |
| member   | yes           | yes          | yes         | yes  | no                | no              | no                     |
| owner    | yes           | yes          | yes         | yes  | yes               | yes             | yes                    |
| operator | **NEVER**     | no           | no          | no   | no (CLI only)     | yes             | yes                    |

`viewer ⊂ member ⊂ owner` for the content axis. `operator` is
orthogonal — it sits on a different axis (system access vs.
content access) and is locked to deny content reads.

Per-role intent:

  - **viewer** — sharing read access. Alice gives bob a viewer
    key so bob can browse alice's memories without being able
    to add, edit, or delete anything.
  - **member** — trusted collaborator. Can add and edit, can
    soft-delete (hide from retrieval), cannot permanently
    destroy. Catches the "I deleted that by mistake, restore
    it" case because soft delete is reversible.
  - **owner** — what the existing single-key path is today.
    GDPR self-deletion (`?hard=true`) lives here. Backup /
    export of own scope lives here.
  - **operator** — manages the deployment, never reads content.
    Sees `/v1/system/productization`, `/v1/system/stats`,
    `/healthz`. Can run backup/restore tooling. Has API parity
    with the `scripts/bmam2/host-status` operator UX. Critical
    privacy boundary: NO endpoint on this role's allowlist
    returns scope content.

### 3. Hard-delete permission boundary

This is the part the product owner specifically called out, so
it gets its own subsection.

**API path** (`DELETE /v1/memories/{id}?hard=true&reason=...`)
returns `403` unless **both**:

  - The caller's role is `owner`.
  - `BMAM_ENABLE_HARD_DELETE_API=1`.

The env flag is kept (belt-and-suspenders) so an operator
deploying the new role-aware build still has a kill switch to
disable hard delete fleet-wide without revoking owner keys.
Either gate denying yields 403; both must be open to pass.

`member` and `viewer` cannot reach hard delete. `operator`
cannot reach it via the API either — operator's hard-delete
path is the local CLI:

**CLI path** (`scripts/bmam2/hard_delete.py`) is unchanged.
Authorization is filesystem permissions on the host. No API
key required. This stays the canonical "operator deletes on
behalf of an offboarded user" path.

We deliberately do NOT add a `/v1/admin/hard_delete?scope=X&id=Y`
endpoint in v1. Two reasons:

  - It would breach the operator privacy boundary unless we
    also build per-action audit + reason capture; bigger LOE.
  - The CLI already covers operator-driven hard-delete with
    full audit (the `DELETE_TOMBSTONE` event records the
    `operator_reason`).

### 4. Backup / export permission boundary

`POST` (or future `GET`) backup endpoints, when surfaced via
HTTP, require role `owner` or `operator`. `member` and
`viewer` are denied.

The local backup CLI (`scripts/bmam2/backup_all_scopes.py`,
`scripts/bmam2/scope_ops.py backup`) is unchanged: filesystem
permissions on the host. This stays the canonical scheduled
backup path.

### 5. Scope assignment — JSON shape

Extend `BMAM_API_KEY_SCOPES`. Both old and new shapes
co-exist; the parser auto-detects.

**Old (still supported)**:

```json
{"alice-key": "alice", "bob-key": "bob"}
```

The string form is treated as `{"scope": <string>, "role":
"owner"}`. Existing deployments remain green with no env edit.

**New (locked v1)**:

```json
{
  "alice-owner-key":  {"scope": "alice", "role": "owner"},
  "alice-viewer-key": {"scope": "alice", "role": "viewer"},
  "alice-member-key": {"scope": "alice", "role": "member"},
  "operator-key":     {"scope": "*",     "role": "operator"}
}
```

Locked validation rules:

  - `role` must be in `{"viewer", "member", "owner", "operator"}`.
    Unknown role → reject the whole config at startup with a
    clear error (do NOT silently downgrade).
  - `scope == "*"` is allowed **only** for `role == "operator"`.
    Any other role with scope `"*"` → reject. This keeps the
    "operator never names a real scope" invariant simple.
  - `role == "operator"` REQUIRES `scope == "*"`. An operator
    cannot be scoped to a real tenant. (See §6 for why.)
  - Scope id otherwise follows the existing
    `validate_scope_id` rules from `src/api/tenant_scope.py`.
  - Duplicate keys across map entries → reject.

Single-key path (`BMAM_API_KEY=...` with no scopes map) keeps
its current default: `scope_id="default", role="owner"`.

### 6. Operator privacy boundary

The operator role MUST NOT have any endpoint that returns scope
*content*. This is the load-bearing privacy property of the
role and must survive future endpoint additions.

**Operator-allowed allowlist (locked v1)**:

  - `GET  /healthz`
  - `GET  /v1/system/productization`
  - `GET  /v1/system/stats`            (counts only, no content)
  - (future) `GET /v1/system/host_status`

**Operator-denied (always)**:

  - `GET  /v1/memories/`
  - `GET  /v1/memories/{id}`
  - `GET  /v1/memories/events`
  - `POST /v1/memories/search/`
  - `POST /v1/memories/`               (write also denied)
  - `PUT  /v1/memories/{id}`
  - `DELETE /v1/memories/{id}`         (soft AND hard)
  - `POST /v1/brain/process/`

This invariant is enforced server-side by each route declaring
its allowed role set. Code review checklist for any new
content-touching endpoint: "does this `require_role` exclude
operator?".

The reason operator role is forbidden from being scoped to a
real tenant (§5 rule) is to make this enforcement easy: if
operator can never have `scope_id == "alice"`, then the tenant
routing in storage paths physically cannot land them in
`data/alice/*`.

### 7. Server-side enforcement

New dependency in `src/api/auth.py` (or a sibling module):

```python
def require_role(*allowed: str) -> Callable:
    """FastAPI dependency. Wraps verify_api_key, then 403s if
    auth_context.role not in allowed."""
```

Each route declares the allowed set. The hard-delete handler
goes one step further and re-checks role inside the handler
(belt-and-suspenders against future refactors that move the
`hard=true` branch around):

```python
@router.delete("/{memory_id}", ...)
async def delete_memory(
    memory_id: str,
    hard: bool = Query(default=False),
    auth: TenantAuthContext = Depends(
        require_role("member", "owner")
    ),
    ...
):
    if hard:
        if auth.role != "owner":
            raise HTTPException(403, ...)
        # existing env-gate + reason check + cascade
        ...
```

Locked principle: **never trust a client-supplied role**. Role
is derived only from the API key map at request time.

### 8. UI visibility

UI gating is **purely UX** — server still enforces every
boundary. The UI MUST never trust role to authorize an action,
only to show/hide affordances.

**Single source of truth**: extend the existing
`/v1/system/productization` `auth` block to expose the caller's
role and scope:

```jsonc
"auth": {
  "mode": "scoped_api_keys",
  "protected": true,
  "scoped_key_count": 4,
  "rate_limit_per_minute": 60,
  "hard_delete_api_enabled": true,
  "role":  "viewer",          // NEW
  "scope": "alice"            // NEW (already implicitly there
                              //      as current_scope at top)
}
```

The UI reads role on mount (same useEffect that already reads
`hard_delete_api_enabled`) and threads it through props.

**Per-component visibility (locked)**:

  - `MemoryPage` Stored tab:
      - viewer → list-only, no Add / Edit / soft-delete /
        hard-delete buttons.
      - member → Add / Edit / soft-delete; hard-delete button
        hidden.
      - owner → all affordances when env gate is on.
  - `MemoryPage` Events tab: read-only for ALL roles by design
    (already locked in event-backed-memory-browse-design.md);
    the role check matters only for read access.
  - `OpsPage`: owner + operator only. Hidden in nav for viewer
    / member.
  - `Add memory` button: hidden for viewer.
  - Search: visible to viewer / member / owner; not operator
    (operator should never reach `/ui/memories` at all).
  - Operator UI shell: ideally lands on `/ui/ops` directly; if
    they navigate to `/ui/memories`, the page renders an empty
    state with copy "This account is operator-scoped and has
    no content access. See /ui/ops."

### 9. Permission matrix — single reference

For quick lookup (this table is the canonical lookup; the
prose above explains the *why*):

| operation                           | viewer | member | owner | operator |
|-------------------------------------|--------|--------|-------|----------|
| `GET  /v1/memories/`                | ✓      | ✓      | ✓     | ✗        |
| `GET  /v1/memories/{id}`            | ✓      | ✓      | ✓     | ✗        |
| `GET  /v1/memories/events`          | ✓      | ✓      | ✓     | ✗        |
| `POST /v1/memories/search/`         | ✓      | ✓      | ✓     | ✗        |
| `POST /v1/memories/`                | ✗      | ✓      | ✓     | ✗        |
| `PUT  /v1/memories/{id}`            | ✗      | ✓      | ✓     | ✗        |
| `DELETE /v1/memories/{id}` (soft)   | ✗      | ✓      | ✓     | ✗        |
| `DELETE /v1/memories/{id}?hard=…`   | ✗      | ✗      | ✓ †   | ✗ (CLI)  |
| `POST /v1/brain/process/`           | ✗      | ✓      | ✓     | ✗        |
| backup / export (HTTP, future)      | ✗      | ✗      | ✓     | ✓        |
| `GET  /v1/system/productization`    | ✓ ‡    | ✓ ‡    | ✓     | ✓        |
| `GET  /v1/system/stats`             | ✗      | ✗      | ✓     | ✓        |
| `GET  /healthz`                     | (n/a — unauth)                   |
| `/ui/ops` panels                    | ✗      | ✗      | ✓     | ✓        |
| `/ui/memories`                      | ✓ §    | ✓ §    | ✓     | ✗        |

  - † additionally requires `BMAM_ENABLE_HARD_DELETE_API=1`.
  - ‡ productization is shown to all authenticated roles since
    the UI needs `auth.role` to gate. Response is filtered for
    non-owner: only `auth.{mode, protected, role, scope}` and
    `stage`. No diagnostic flags, no backup paths, no runtime
    block. (Locked: keep ops detail behind owner+operator.)
  - § with role-appropriate affordances per §8.

### 10. Open questions resolved here, written down

| question                                                               | resolution                                                                                                 |
|------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------|
| Should viewer see hard-delete tombstones in the Events tab?            | yes — tombstones are audit metadata, not content. They already pass through `is_event_tombstoned`'s filter. |
| Should there be a `member-with-export` role?                           | no in v1. Export is owner-only. Add later if a real product need shows up.                                  |
| Operator + scope on the same key (e.g. `operator + scope=alice`)?      | rejected at parse time. See §5 / §6.                                                                       |
| Does the backup CLI need an API key?                                   | no. Local-host script, filesystem auth.                                                                    |
| Does the hard-delete CLI need a role check?                            | no. Local-host script, filesystem auth. The CLI is the operator path.                                      |
| What does `BMAM_API_KEY` (single-key fallback) get?                    | `scope=default, role=owner`. Unchanged. Single-user dev case.                                              |
| Default when no scopes AND no single key?                              | `scope=default, role=owner`. Mirrors today (the runbook calls this "single-user local development").       |

## Migration

Existing deployments with string-form `BMAM_API_KEY_SCOPES`
keep working unchanged. The parser fallback at §5 makes them
behave identically to today (every key is owner of its scope).

When the role-aware build ships, an operator who wants to use
the new roles edits the JSON and restarts. No data migration.
No file format change. No API breakage for existing clients
(any role-unaware client request lands as owner of its scope,
same as today).

## Implementation slice ordering (when we choose to build)

This doc is doc-only. The following order is what the next
build phase looks like. Each line is intended to be its own
red-test → green commit pair, mirroring the cadence we used
for hard-delete and event-backed browse.

  1. **Doc** (this) → commit.
  2. **Red tests** for the extended `parse_api_key_scopes`:
     accepts both old string-form and new dict-form; rejects
     unknown roles, `scope=*` for non-operator, missing scope
     for operator, duplicate keys.
  3. **Implement** the parser. `TenantAuthContext` grows
     `role: str`. `verify_api_key` populates it. Existing
     callers see `role="owner"` and stay green.
  4. **Red tests** for the `require_role` dependency: 403 on
     wrong role, 401 still wins when there's no key, lets the
     right roles through.
  5. **Implement** `require_role`. Wire it into ONE endpoint
     as a smoke (recommend `DELETE /v1/memories/{id}` since
     the contract is most explicit).
  6. **Red tests** for hard-delete owner-only invariant:
     viewer/member 403, owner 200 when env gate also on,
     owner 403 when env gate off (regression check).
  7. **Implement** the hard-delete role check (`require_role`
     at the route + a belt-and-suspenders re-check inside the
     handler when `hard=true`).
  8. **Roll out** role gates to the rest of the memory routes
     and `/v1/system/*`. Surface `auth.role` + `auth.scope` on
     `/v1/system/productization`.
  9. **UI**: read role on mount (same useEffect that already
     reads `hard_delete_api_enabled`); pass through props;
     gate Add / Edit / soft-delete / hard-delete buttons;
     gate `/ui/ops` nav. Bundle test.
 10. **Runbook update**: §1 grows the new JSON shape; new
     subsection for role assignment guidance.

## What lands in v1 product behavior, in one paragraph

Operators issue keys with explicit roles; the role lives in
`BMAM_API_KEY_SCOPES`. Each authenticated request carries a
role; every endpoint declares the roles it allows; the UI
reads role from productization and shows only the affordances
the role authorizes. Hard-delete via the API requires both
`role=owner` and `BMAM_ENABLE_HARD_DELETE_API=1`. Operator
keys can never read scope content. Existing deployments with
string-form scopes keep working unchanged.
