# BMAM private-alpha runbook

> Status: operator runbook  •  Stage: private alpha only
> Scope: 1-3 technical users on one trusted machine.

This runbook is the productization floor after the Phase 4.6
checkpoint. It does not make BMAM public-beta or production ready.
It gives a single operator enough procedure to run a small private
alpha without shared-scope data bleed.

## 1. Tenant API keys + roles

Use one pre-issued API key per alpha user. Do not let users choose
their own scope. Each key carries a **role** that determines what
they can do within their scope. Roles are enforced server-side;
the UI also gates affordances by role for UX.

### 1.1. Key JSON format

Two shapes are accepted; the parser auto-detects per entry. New
deployments should use the dict form.

**Legacy string form** (still supported, treated as `owner`):

```bash
export BMAM_API_KEY_SCOPES='{
  "replace-with-alice-key": "alice",
  "replace-with-bob-key":   "bob"
}'
```

**Role-aware dict form** (locked v1):

```bash
export BMAM_API_KEY_SCOPES='{
  "alice-owner-key":  {"scope": "alice", "role": "owner"},
  "alice-member-key": {"scope": "alice", "role": "member"},
  "alice-viewer-key": {"scope": "alice", "role": "viewer"},
  "bob-owner-key":    {"scope": "bob",   "role": "owner"},
  "ops-key":          {"scope": "*",     "role": "operator"}
}'
export BMAM_CORS_ORIGINS='["https://your-alpha-client.example"]'
export BMAM_RATE_LIMIT_PER_MINUTE=60
```

The parser **rejects on startup** (loud failure, not silent
downgrade):

  - unknown role (must be `viewer | member | owner | operator`,
    lowercase only)
  - `role: "operator"` with anything other than `scope: "*"`
  - `scope: "*"` with anything other than `role: "operator"`
  - dict-form entries missing either `scope` or `role` key
  - role values that are not strings

Legacy single-key mode still exists for single-user dev:

```bash
export BMAM_API_KEY='replace-with-dev-key'
```

That maps every request to `scope=default, role=owner`. Acceptable
for local development; not for shared deployments.

### 1.2. Role matrix

| Operation                               | viewer | member | owner | operator |
|-----------------------------------------|--------|--------|-------|----------|
| `GET /v1/memories/`                     | ✓      | ✓      | ✓     | ✗        |
| `GET /v1/memories/events`               | ✓      | ✓      | ✓     | ✗        |
| `GET /v1/memories/{id}`                 | ✓      | ✓      | ✓     | ✗        |
| `POST /v1/memories/search/`             | ✓      | ✓      | ✓     | ✗        |
| `POST /v1/memories/`                    | ✗      | ✓      | ✓     | ✗        |
| `PUT /v1/memories/{id}`                 | ✗      | ✓      | ✓     | ✗        |
| `DELETE /v1/memories/{id}` (soft)       | ✗      | ✓      | ✓     | ✗        |
| `DELETE /v1/memories/{id}?hard=true`    | ✗      | ✗      | ✓ †   | ✗ (CLI)  |
| `POST /v1/brain/process/`               | ✗      | ✓      | ✓     | ✗        |
| `GET /v1/system/whoami`                 | ✓      | ✓      | ✓     | ✓        |
| `GET /v1/system/productization`         | ✗      | ✗      | ✓     | ✓        |
| `GET /v1/system/health`                 | ✗      | ✗      | ✓     | ✓        |
| `GET /v1/system/stats`                  | ✗      | ✗      | ✓     | ✗ ‡      |
| `/healthz` (unauth liveness)            | ✓ (n/a — public)                |
| `/ui/memories`                          | ✓      | ✓      | ✓     | (blocked page) |
| `/ui/ops`                               | ✗      | ✗      | ✓     | ✓        |

  - † additionally requires `BMAM_ENABLE_HARD_DELETE_API=1`
    (see §1.4).
  - ‡ stats today is per-scope; operator is locked out until a
    follow-up slice makes the response a true cross-scope
    aggregate. Granting now would leak default-scope counts.

Server enforces every row via `require_role` on the relevant
route. The UI gates the same set via the response from
`/v1/system/whoami` (see §1.3).

### 1.3. Role discovery — `/v1/system/whoami`

Any authenticated key can read its own
`{role, scope, hard_delete_api_enabled}`. The UI calls this on
mount of `/ui/memories` to derive `canRead / canWrite /
canSoftDelete / canHardDelete`. Productization stays
owner+operator (deeper ops detail); whoami exists so viewer and
member can also gate UI affordances correctly.

```bash
curl -sS -H "X-API-Key: alice-viewer-key" \
  http://127.0.0.1:8100/v1/system/whoami
# → {"role":"viewer","scope":"alice","hard_delete_api_enabled":false}
```

The UI behaves as follows for each role:

  - **viewer** — page loads; no Add / Edit / soft-delete /
    hard-delete buttons; search and tab switching work.
  - **member** — Add / Edit / soft-delete visible; no
    hard-delete (irreversibility is owner-grade).
  - **owner** — full UI; hard-delete button visible when the
    env gate is on.
  - **operator** — `/ui/memories` renders a "no content access"
    page directing the operator to `/ui/ops`. Operator never
    fetches memories.

### 1.4. Hard-delete authorization

Hard delete via the HTTP API requires **both** gates open:

  1. `role == "owner"` on the calling key.
  2. `BMAM_ENABLE_HARD_DELETE_API=1` in the server's env.

Any other combination returns 403:

  - viewer / member / operator → 403 (role gate, even with env on).
  - owner with env off → 403 (env gate; detail names the flag).

Hard-delete via the local CLI (`scripts/bmam2/hard_delete.py`) is
unchanged: filesystem permissions on the operator host are the
authorization surface. The env flag and role gate do not apply
to the CLI. Use the CLI for offboarding-driven hard deletes;
the API is for self-service GDPR right-to-erasure on a single
memory_id.

See `docs/bmam-2/auth-permissions-design.md` for the locked
contract behind the table above and
`docs/bmam-2/hard-delete-cascade-design.md` for the cascade
shape.

### 1.5. Key rotation + revocation

Keys live in the `BMAM_API_KEY_SCOPES` env JSON; the parser
reads it ONCE at process start. **Any change requires a
restart** — a hot-edit of the env without restart is silently
ignored.

#### 1.5.1. Add a key

  1. Generate a high-entropy random string (the operator
     issues it; users don't choose their own). Suggested:
     `openssl rand -hex 32`.
  2. Add an entry to `BMAM_API_KEY_SCOPES` with the right
     `{scope, role}`:

     ```json
     "alice-member-2026-05-12": {"scope": "alice", "role": "member"}
     ```

  3. Restart the API process (§2.1 host CLI, §2.2 compose,
     or §4.6 systemd timer-managed service).
  4. Verify with `/v1/system/whoami` (see §1.5.5).
  5. Hand the key to the user via an out-of-band channel
     (signal / 1password share / encrypted email). Never via
     the same channel as the deployment URL.

#### 1.5.2. Change a role (downgrade or upgrade)

The simplest path is to **remove the old entry and add a new
one** — don't edit the role in place. New entry with new key
makes log forensics easy ("which key did the call use?") and
forces a re-issue conversation.

  1. Remove the old `BMAM_API_KEY_SCOPES` entry.
  2. Add a new entry with the desired role (and ideally a
     fresh key string so the old one is uniquely
     invalidated).
  3. Restart.
  4. Verify both via `/v1/system/whoami` — the old key
     should 401; the new key should return its new role.

For trusted operators who insist on in-place edits, the
parser accepts `"role": "owner"` → `"role": "viewer"` in a
single restart cycle. Logs won't disambiguate "alice's old
owner-key" from "alice's new viewer-key" since the string is
the same.

#### 1.5.3. Emergency revoke (suspected leak)

Treat any of these as a leak signal:

  - Key seen in a screenshot, public log, screen share, or
    chat paste.
  - Multiple 401s on a configured key (someone is probing).
  - User reports their device / clipboard was compromised.

Fast path:

  1. Remove the suspect entry from `BMAM_API_KEY_SCOPES`
     **before restarting** — keep the env edit minimal so
     other tenants stay up.
  2. Restart the API (`make host-down && make host-up`, or
     `docker compose -f compose.private-alpha.yml restart`,
     or `sudo systemctl restart bmam-alpha`).
  3. Verify the revoked key is rejected:

     ```bash
     curl -sS -o /dev/null -w 'HTTP %{http_code}\n' \
       -H 'X-API-Key: <leaked-key>' \
       http://127.0.0.1:8100/v1/system/whoami
     # expect: HTTP 401
     ```

  4. Issue a replacement key to the affected user via
     out-of-band channel (§1.5.1).
  5. Audit `data/logs/private_alpha.log` (or
     `journalctl -u bmam-alpha`, or compose logs) for
     timestamps where the leaked key was used. Note any
     write / hard-delete events as a follow-up cleanup
     task.
  6. **If the leak window may have exposed `OPENAI_API_KEY`**
     (e.g., screenshot of `.env` or full process env): rotate
     the OpenAI key from the OpenAI dashboard, update
     `.env`, restart. `/v1/system/ops-status` should still
     show `openai.configured: true` after the swap.

#### 1.5.4. Restart requirement

Every key / role change requires a process restart. There is
no hot-reload path.

| Deployment path | Restart command |
|------|---------------------------|
| Host CLI (§2.1) | `make host-down && make host-up` |
| Docker compose (§2.2) | `docker compose -f compose.private-alpha.yml restart` |
| systemd (§4.6) | `sudo systemctl restart bmam-alpha` |

Restart wipes in-memory rate-limit counters and the API
process's uptime; that's fine for closed beta. Restart does
NOT wipe scope data on disk; live conversations may briefly
disconnect.

#### 1.5.5. Verify with `/v1/system/whoami`

After every rotation / revocation, re-run whoami with each
affected key. The response is the canonical source of truth
for what the server thinks the key does:

```bash
curl -sS -H 'X-API-Key: alice-member-2026-05-12' \
  http://127.0.0.1:8100/v1/system/whoami
# → {"role":"member","scope":"alice","hard_delete_api_enabled":false}
```

A revoked key:

```bash
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: alice-old-key' \
  http://127.0.0.1:8100/v1/system/whoami
# → HTTP 401
```

#### 1.5.6. Operator key rule

The operator role is locked to `scope: "*"` (parser
enforces this — see auth-permissions-design.md §5). Operator
keys grant the bearer:

  - Cross-scope view via `/v1/system/productization`,
    `/v1/system/health`, `/v1/system/ops-status`.
  - Archive export / import / upload across scopes (the
    offboarding-courier surface).
  - WebSocket → denied. Memory CRUD → denied. Brain process
    → denied. Operator never reads or writes scope content
    over HTTP.

**Operator keys MUST never be issued to a normal user.** A
normal user's content-tier role (viewer / member / owner)
is always scoped to a single tenant. If the same human is
both the operator AND a normal user of a scope, issue
**two separate keys** — one operator key for cross-scope
ops, one role-scoped key for content access. Logs and
audits then distinguish "operator activity" from
"user activity" without ambiguity.

## 2. Start

### Port map

| Port | Service                   |
|------|---------------------------|
| 8000 | vLLM (if running locally) |
| 8100 | BMAM API + UI             |

The compose file pins 8100; the host CLI defaults to 8100; the
systemd unit binds 8100. Don't pick a different port unless
you also update the UI bookmarks and `BMAM_CORS_ORIGINS`.

### Choose a path

| Situation                                  | Command                                |
|--------------------------------------------|----------------------------------------|
| Dev box, no docker, no systemd             | `make host-up` (host CLI, §2.1)        |
| Dev box with docker                        | `make alpha-up` (compose, §2.2)        |
| Production-ish auto-restart on a server    | systemd unit (§4.1)                    |

All three call `run_api.py` under the hood with the same env
contract; they differ only in supervision and lifecycle. Pick
one — running two simultaneously will collide on port 8100.

### 2.1. Host CLI (no-docker / no-systemd)

For a single operator on a dev box. Daemonizes `run_api.py`,
writes a PID file at `data/.private_alpha.pid`, and tees stdout
+ stderr to `data/logs/private_alpha.log`.

```bash
make host-up                          # start
make host-status API_KEY=replace-...  # PID, port, log path, healthz, productization
make host-down                        # SIGTERM, escalate after 10s, clean PID file
```

Equivalent without make:

```bash
.venv/bin/python scripts/bmam2/private_alpha.py start
.venv/bin/python scripts/bmam2/private_alpha.py status --api-key replace-...
.venv/bin/python scripts/bmam2/private_alpha.py stop
```

`start` blocks briefly until `/healthz` answers 200, so a
zero-exit means the API is actually serving (not just that
Popen succeeded). Stale PID files from a crashed previous run
are cleaned up on the next `start`.

This path has NO auto-restart. If you want the process to come
back after a crash, use compose (§2.2) or systemd (§4.1).

### 2.2. Docker Compose

Builds the React UI into the API image and serves it from `/ui`.
Compose's `restart: unless-stopped` gives auto-restart on crash.

```bash
cp deploy/private-alpha/env.example .env
$EDITOR .env
docker compose -f compose.private-alpha.yml up --build -d
curl -fsS http://127.0.0.1:8100/healthz
```

Equivalent make targets:

```bash
make alpha-build
make alpha-up
make alpha-smoke API_KEY=replace-with-alice-key
```

Open the UI at:

```text
http://127.0.0.1:8100/ui
```

Use Settings → API Access to store the pre-issued key in the
browser. Operations status is at `/ui/ops`.

### 2.3. Steady state

Private-alpha steady state should leave diagnostics off:

```bash
unset BMAM2_RETRIEVAL_TRACE
unset BMAM2_PIN_EMBEDDING_CACHE
unset BMAM2_PLASTICITY_STRICT
```

## 3. Smoke

Unauthenticated liveness:

```bash
curl -fsS http://127.0.0.1:8100/healthz
```

Per-key role check (works for every authenticated role):

```bash
curl -sS -H "X-API-Key: alice-owner-key" \
  http://127.0.0.1:8100/v1/system/whoami
# → {"role":"owner","scope":"alice","hard_delete_api_enabled":false}
```

Productization status (owner + operator only):

```bash
curl -sS \
  -H "X-API-Key: alice-owner-key" \
  http://127.0.0.1:8100/v1/system/productization
```

Expected: `auth.mode=scoped_api_keys`, `auth.role=owner`,
`current_scope=alice`, `auth.rate_limit_per_minute > 0`, and all
diagnostic flags false in steady state. Viewer / member keys
return 403 here — that's by design; they use whoami above.

Brain request:

```bash
curl -sS \
  -H "X-API-Key: replace-with-alice-key" \
  -H "Content-Type: application/json" \
  -d '{"input":"hello","user_id":"ignored-by-server"}' \
  http://127.0.0.1:8100/v1/brain/process/
```

Expected: request succeeds and server-side storage is under
`data/alice/`. The body `user_id` is not trusted for storage scope;
the API key determines the scope.

## 4. Backup / Export

### 4.0 Closed-beta readiness checklist

Before inviting users, an operator (owner or operator role)
hits one endpoint and the answer is in `ready_for_users`:

```bash
curl -sS -H "X-API-Key: ops-key" \
  http://127.0.0.1:8100/v1/system/ops-status | jq .
```

```jsonc
{
  "uptime_seconds": 3612,
  "log_path": "data/logs/private_alpha.log",
  "log_path_exists": true,
  "log_size_bytes": 12345,
  "request_count": 142,
  "error_count":   3,
  "error_rate":    0.021,
  "openai": {
    "configured": true,
    "base_url": "https://api.openai.com/v1",
    "default_model": "gpt-4o-mini",
    "embedding_model": "text-embedding-3-small",
    "spend_usd": 0.0438,
    "tokens": {
      "prompt": 287000,
      "completion": 14500,
      "embedding": 92000
    }
  },
  "embedding_cache": { "path": "...", "exists": true, "bytes": 4194304 },
  "backups": {
    "ok": 3, "stale": 0, "missing": 0,
    "warn_threshold_days": 7.0, "any_problem": false
  },
  "ready_for_users": true,
  "ready_for_users_reasons": []
}
```

**Closed-beta gate (locked):**

  - `ready_for_users` MUST be `true`, **or** the operator has
    written down which `ready_for_users_reasons` are
    knowingly accepted (e.g., "single trusted alpha user, no
    backup yet — accepted by <name> on <date>").
  - All observability fields (`request_count`, `error_count`,
    `error_rate`, `openai.spend_usd`, `openai.tokens.*`) are
    process-lifetime counters — they reset on restart. `0.0`
    on a fresh process is honest, not a gap signal. Surface
    them in your monitoring so spikes are visible across
    restarts.

When `ready_for_users` is `false`, pair this with
`make backup-status` (§4.1 below) for the exact per-scope
breakdown that drives the `backups` block.

### 4.1 Smoke — what backups exist right now

One command tells you which scopes have a recent backup,
which are stale, and which have none at all.

```bash
make backup-status
```

```text
SCOPE    STATUS  AGE        SIZE     LATEST
-------  ------  ---------  -------  ----------------------------------------
alice    OK      2.1 days   4.7 MB   backups/2026-05-08/bmam_scope_alice_….tar.gz
bob      STALE   12.0 days  3.1 MB   backups/2026-04-26/bmam_scope_bob_….tar.gz
charlie  MISSING -          -        (no backup)
```

Exit code is `1` if any scope is `MISSING` or `STALE` (so
monitoring / cron / CI can branch on the result without
parsing stdout). `--json` emits the same data machine-
readably; `--warn-after-days` overrides the staleness
threshold (default `7`).

The script also prints the locked reminder:

> *Older backups may still contain memories that were
> hard-deleted after the backup was taken. Re-run hard delete
> on those memory ids after restoring an older backup if they
> must remain unrecoverable.*

### 4.2 One-shot backup of a single scope

When `backup-status` says a scope is `STALE` or `MISSING`,
back it up immediately:

```bash
make backup-now SCOPE=alice
```

This writes `backups/alice.<YYYYMMDD>.tar.gz` via
`scope_ops.py backup --apply`. Without `SCOPE=` the target
errors out with a usage hint (no silent default).

### 4.3 Scheduled all-scope backup

```bash
python scripts/bmam2/backup_all_scopes.py            # dry-run
python scripts/bmam2/backup_all_scopes.py --apply
```

The scheduled wrapper writes
`backups/<YYYYMMDD>/bmam_scope_<scope>_<ts>.tar.gz`. Operators
running in production should drive this from the systemd
timer (§4.3) rather than by hand.

`backup-status` recognises both this scheduled naming and the
`<scope>.<YYYYMMDD>.tar.gz` produced by `make backup-now`.

### 4.4 Manual per-scope backup (custom path)

```bash
python scripts/bmam2/scope_ops.py backup \
  --scope alice \
  --output backups/alice.$(date -u +%Y%m%d).tar.gz \
  --apply
```

`export` is an alias of `backup`; both archive the full
`data/<scope>/` tree.

### 4.5 Retention

v1 retention is operator-managed: the scheduled wrapper does
not prune. If `backups/` grows past your disk budget, run a
manual sweep (e.g. keep the most recent 14 daily directories,
plus monthly snapshots). A future slice will surface
retention as a flag on the wrapper.

### 4.6 systemd timer

Copy the unit files after installing the repo at `/opt/bmam`:

```bash
sudo cp deploy/systemd/bmam-alpha.service /etc/systemd/system/
sudo cp deploy/systemd/bmam-alpha-backup.service /etc/systemd/system/
sudo cp deploy/systemd/bmam-alpha-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bmam-alpha.service
sudo systemctl enable --now bmam-alpha-backup.timer
systemctl list-timers bmam-alpha-backup.timer
```

## 5. Restore

Dry-run:

```bash
python scripts/bmam2/scope_ops.py restore \
  --scope alice \
  --archive backups/alice.20260507.tar.gz
```

Apply to an empty scope:

```bash
python scripts/bmam2/scope_ops.py restore \
  --scope alice \
  --archive backups/alice.20260507.tar.gz \
  --apply
```

If `data/alice/` already exists, restore refuses unless `--force` is
set. With `--force`, the existing scope is moved to
`data/.restore_replaced/` before the archive is installed.

## 6. Delete

This section covers **whole-scope** delete (operator
offboarding). For **per-memory** hard delete (GDPR right-to-be-
forgotten on a single id), use the cascade tooling described
at the end of this section.

Default delete is a quarantine move, not a hard delete:

```bash
python scripts/bmam2/scope_ops.py delete --scope alice --apply
```

This moves `data/alice/` to `data/.deleted_scopes/alice.<timestamp>`.

Hard delete requires an explicit second flag:

```bash
python scripts/bmam2/scope_ops.py delete \
  --scope alice \
  --apply \
  --hard-delete
```

Deleting `default` additionally requires `--allow-default`.

### 6.1. Per-memory hard delete

Two paths, with different authorization surfaces:

  - **CLI (operator)** —
    `python scripts/bmam2/hard_delete.py --scope alice --memory-id … --apply`
    Filesystem permissions on the host are the auth surface. No
    API key required. Use for offboarding-driven deletes and
    cross-scope cleanup. See drill #3 in §8.2.

  - **HTTP API (owner self-service)** —
    `DELETE /v1/memories/{id}?hard=true&reason=…`
    Requires **role=owner** on the calling key AND
    `BMAM_ENABLE_HARD_DELETE_API=1` in the server's env. Either
    gate denies → 403. Member / viewer / operator never reach
    this path. See §1.4 and the cascade design doc for the
    locked contract.

## 7. Rollback

Code rollback:

```bash
git switch bmam-2
git log --oneline -5
git revert <bad-commit>
```

Known safety pointer for this productization session:

```bash
git switch safety/productization-start-dc8af67
git switch safety/productization-pack-b3194c5
```

Data rollback:

1. Stop the API.
2. Move the bad scope aside:
   `python scripts/bmam2/scope_ops.py delete --scope alice --apply`
3. Restore last known-good archive:
   `python scripts/bmam2/scope_ops.py restore --scope alice --archive <archive> --apply`
4. Restart the API.

## 8. Backup / restore drill — exercised 2026-05-08

Before touching a real alpha tenant, the operator MUST have run
the drill below at least once on a throwaway scope. The exact
commands and verification gates are reproduced here so any
operator can repeat it.

**Procedure (uses `rehearsal_alpha`; never the live `default`).**

1. Seed the rehearsal scope with a recoverable marker. Write a
   one-shot Python script that drives a coordinator through
   `initialize → stop → attach_state('rehearsal_alpha') → start
   → process_user_input("...marker token...") → stop`. Confirm
   the marker bytes land in
   `data/rehearsal_alpha/events/events.jsonl`:

   ```bash
   grep -c '<marker-token>' data/rehearsal_alpha/events/events.jsonl
   # must print 1+
   ```

2. Snapshot pre-backup:

   ```bash
   find data/rehearsal_alpha -type d | wc -l   # dirs
   find data/rehearsal_alpha -type f | wc -l   # files
   du -sb data/rehearsal_alpha                 # bytes
   ```

3. Backup:

   ```bash
   .venv/bin/python scripts/bmam2/scope_ops.py backup \
       --scope rehearsal_alpha --apply
   ```

   Output JSON includes `output: <archive-path>` and
   `tree.{dirs, files, bytes}`. Record all four.

4. Confirm marker is inside the archive:

   ```bash
   tar -xzf <archive> -C /tmp/ rehearsal_alpha/events/events.jsonl
   grep -c '<marker-token>' /tmp/rehearsal_alpha/events/events.jsonl
   # must print 1+
   rm -rf /tmp/rehearsal_alpha
   ```

5. Quarantine-delete the live scope:

   ```bash
   .venv/bin/python scripts/bmam2/scope_ops.py delete \
       --scope rehearsal_alpha --apply
   ```

   Verify:

   ```bash
   ls data/rehearsal_alpha 2>&1                 # must error "No such file"
   ls data/.deleted_scopes/rehearsal_alpha.*    # quarantine sibling exists
   .venv/bin/python scripts/bmam2/scope_ops.py list \
       | jq -r '.scopes[].scope' | grep rehearsal_alpha
                                                  # must be empty
   ```

6. Restore from the archive:

   ```bash
   .venv/bin/python scripts/bmam2/scope_ops.py restore \
       --scope rehearsal_alpha --archive <archive> --apply
   ```

7. Confirm post-restore matches pre-backup snapshot:

   ```bash
   find data/rehearsal_alpha -type d | wc -l   # same dir count
   find data/rehearsal_alpha -type f | wc -l   # same file count
   du -sb data/rehearsal_alpha                 # SAME byte count
   grep -c '<marker-token>' \
       data/rehearsal_alpha/events/events.jsonl  # 1+
   ```

   `route_plans/<DAY>/route_plans.jsonl`,
   `traces/<DAY>/traces.jsonl`, and
   `memory_snapshots/<DAY>/manifests.jsonl` MUST all be
   readable (Phase 4.1 / 3.1 / 4.4 audit logs).

8. Cleanup the drill artifacts:

   ```bash
   .venv/bin/python scripts/bmam2/scope_ops.py delete \
       --scope rehearsal_alpha --hard-delete --apply
   rm -rf data/.deleted_scopes/rehearsal_alpha.*
   rm -f backups/bmam_scope_rehearsal_alpha_*.tar.gz
   ```

**Drill verdict (recorded run, 2026-05-08).**

| stage          | dirs | files | bytes  | marker in events.jsonl |
|----------------|-----:|------:|-------:|-----------------------:|
| pre-backup     |   14 |    11 | 68,107 | ✅ 1                   |
| in archive     |   14 |    11 | 68,107 | ✅ 1                   |
| post-delete    |    — |     — |      0 | scope dir absent       |
| post-restore   |   14 |    11 | 68,107 | ✅ 1                   |

Verdict: **PASS**. The audit-log layer (`events.jsonl`,
`traces.jsonl`, `route_plans.jsonl`, `manifests.jsonl`)
round-trips byte-identical through the
backup → delete → restore cycle.

**Caveat surfaced by the drill.** Re-attaching a fresh
coordinator to a restored scope does NOT recover memories via
`BrainInspiredRetrieval.retrieve` end-to-end: the
hippocampus-state JSON serializer fails on numpy ndarray
embeddings (the seeder log shows `Object of type ndarray is
not JSON serializable`), and the SQLite `brain_memory.db`
ends up with zero tables for short-lived seeders. The marker
IS recoverable from `events.jsonl` (the Phase 2 audit log,
which IS the source of truth), but a downstream "Re-hydrate
hippocampus from event log on attach" task is needed before
the live retrieval pipeline tells the same recovery story
the audit log already does. Filed as a follow-up; does NOT
block the alpha launch because operators reading
`events.jsonl` directly with `jq` always have the truth.

### 8.1 Drill #2 — interaction-recall survives restore (2026-05-08)

After interaction-recall fast-path landed (commit `c9d5a25`,
reads `events.jsonl` directly), drill #1's caveat became a
testable claim: *the live recall surface SHOULD return the
same answer before backup and after restore.* Drill #2 ran
the full cycle end-to-end:

  1. Seed `rehearsal_alpha` with `process_user_input("hi")`.
  2. Issue `process_user_input("did I greet you earlier
     today?")` and capture the response. **Pre-backup**:
     `"Yes — on 2026-05-08 at 02:42 (...)"`.
  3. `scope_ops.py backup --scope rehearsal_alpha --apply`.
  4. `scope_ops.py delete --scope rehearsal_alpha --apply`.
     Verify scope dir absent.
  5. `scope_ops.py restore --scope rehearsal_alpha
     --archive <path> --apply`.
  6. Re-attach a FRESH coordinator (new process), issue the
     same recall query — DO NOT re-seed. **Post-restore**:
     `"Yes — on 2026-05-08 at 02:42 (...)"`.
  7. Compare strings.

**Verdict: PASS.** Pre and post responses byte-identical.

This empirically retires the drill #1 caveat for the
recall path: the audit-log layer reads survive backup/restore
through to the live coordinator, even though the broader
fact-QA retrieval pipeline still has the hippocampus +
SQLite recovery gaps. Layered memory pays off — interaction
events are recoverable today, fact events become recoverable
when the rehydrate-hippocampus follow-up lands.

The drill #1 caveat is now scoped to *fact recall* only
(open) and §9 is updated accordingly.

### 8.2 Drill #3 — hard-delete cascade end-to-end (2026-05-08)

After the hard-delete CLI landed (commit `ee0dd17`), drill #3
exercised the full operator path on `rehearsal_alpha`:

  - **memory_id cascade** (rewriteable surfaces deleted +
    tombstone emitted)
  - **event_id tombstone-only path** (no rewriteable cascade,
    just an audit record)
  - **idempotent re-apply** for both kinds
  - **tombstone-filter on the live recall reader**
    (`include_deleted=False` hides the deleted greeting;
    `include_deleted=True` still sees it)

Targets captured up-front (so the rest of the drill can be
copy-pasted):

```text
synthetic_memory_id = drill3_target_001       (planted in
                                              brain_memory.db
                                              + hippocampus_state.json
                                              to simulate what
                                              hippocampus-rehydrate
                                              will eventually do)
greeting_event_id   = 239955e4ea634744a24311352340f3cd
                                              (the INGEST event for
                                              process_user_input("hi"))
```

**3a — memory_id cascade.**

```bash
# Pre-state: row exists in brain_memory.db + hippocampus_state.json
# Dry-run plan
.venv/bin/python scripts/bmam2/hard_delete.py \
    --scope rehearsal_alpha --memory-id drill3_target_001
# → exit 0; brain_memory.would_match=1, hippocampus.would_match=1

# Apply
.venv/bin/python scripts/bmam2/hard_delete.py \
    --scope rehearsal_alpha --memory-id drill3_target_001 \
    --reason 'drill 3a: validate memory_id cascade end-to-end' \
    --apply
# → exit 0
# → deleted_total=2, ended_with_failure=False
# → tombstone_event_id=130a52c912f34c61a9504eb9c53c3280
# → stderr: 2 reminder lines about events.jsonl + backups
```

Post-apply on-disk verification:

| store                          | before | after  |
|--------------------------------|-------:|-------:|
| `brain_memory.db.memories` row | 1      | **0**  |
| `hippocampus_state.json` entry | 1      | **0**  |
| `events.jsonl` line count       | 4      | **5** (+1 tombstone) |
| tombstone references `drill3_target_001` | n/a | **1** |

Idempotent re-apply: `deleted_total=0`, **exit 1** (the
"clean no-op" signal), tombstone still emits with a fresh
`event_id`. Operator running the same command twice gets a
clear "nothing left to delete" exit code.

**3b — event_id tombstone-only.**

Pre-3b, the live recall reader sees 4 greetings (one is the
target):

```text
default recall: ['e29772aa…', '0b543dfd…', 'c2dcbd0e…', '239955e4…']
audit recall  : ['e29772aa…', '0b543dfd…', 'c2dcbd0e…', '239955e4…']
```

```bash
.venv/bin/python scripts/bmam2/hard_delete.py \
    --scope rehearsal_alpha \
    --event-id 239955e4ea634744a24311352340f3cd \
    --reason 'drill 3b: tombstone the greeting event itself' \
    --apply
# → exit 0
# → deleted_total=0 (event_id targets do NOT drive rewriteable cascade)
# → ended_with_failure=False
# → tombstone_event_id=add24e70bc7e4134bb8ea4a0bdf29961
```

Post-3b, the live recall reader correctly hides the target
from default reads but still surfaces it on audit reads:

```text
default recall: ['e29772aa…', '0b543dfd…', 'c2dcbd0e…']        (3, was 4)
audit recall  : ['e29772aa…', '0b543dfd…', 'c2dcbd0e…', '239955e4…']  (4, unchanged)
```

This is the privacy contract the design promised: after
hard-delete, recall consumers honour the tombstone
automatically; only the operator (passing
`include_deleted=True`) still sees the deleted target — for
audit / restore / undo investigations.

Idempotent re-apply on the same event_id: emits a 2nd
tombstone with `deleted_total=0`, **exit 0** (the event_id
still matches a non-tombstone line in `events.jsonl`, so the
"found target" check still fires; the deletion is a no-op
but the audit record duplicates).

**Backup-policy reminder confirmed in stderr.** Both
`--apply` runs printed:

```text
# reminder: events.jsonl is append-only — the original event(s)
#           still exist on disk; the tombstone is the audit record.
# reminder: backups taken before now still contain the target.
#           Re-run hard_delete after restoring an older backup.
```

This matches the design's locked operator obligation: backups
are immutable; if an old backup is ever restored, the operator
must re-apply every tombstone in the deletion log
(`cat events/events.jsonl | jq 'select(.type=="DELETE_TOMBSTONE")'`).

**Drill verdict — PASS.** All five must-have behaviours from
the design's v1 stop condition were exercised and observed:

  1. ✅ Rewriteable surfaces removed what they could
     (brain_memory.db row + hippocampus_state.json entry).
  2. ✅ DELETE_TOMBSTONE event appended for every apply, including
     idempotent re-runs and the `event_id`-only path.
  3. ✅ Default `query_event_log` reader excludes the tombstoned
     greeting; `include_deleted=True` recovers it.
  4. ✅ Tombstone events themselves remain visible to audit reads
     (the `cat events.jsonl | jq 'select(.type=="DELETE_TOMBSTONE")'`
     pattern from the design works as documented).
  5. ✅ stderr reminders cite the immutable-backups + deletion-log
     obligation locked in the design.

**Caveats explicitly NOT hit by drill #3.**

  - **FAISS removal**: planner reports
    `would_match=RUNTIME_DEFERRED`; apply reports
    `ok=True, deleted=0, detail='FAISS removal deferred to
    follow-up slice'`. Embedding row still in any index file
    after `--apply`. This is the deferred slice; interaction
    recall already filters tombstoned events, so the
    deferral does not affect privacy semantics.
  - **memory_id ↔ event_id linking**: planner correctly
    reports `events.jsonl: 0 matches` for memory_id targets
    because event payloads do not persist the link. v1 punt;
    documented in the design.

Cleanup: `scope_ops.py delete --hard-delete` on
`rehearsal_alpha` plus `rm -rf` of the quarantine sibling.

## 9. Still Not Covered

Private alpha still lacks:

- per-tenant quotas and cost ceilings
- off-host backup replication
- request/error/cost alarms
- real user auth beyond pre-issued API keys
- public retention and privacy policy
- end-to-end "post-restore FACT retrieval reads back the same
  memory" — drill #2 (§8.1) closed the *interaction-recall*
  half of this; fact retrieval still depends on
  hippocampus rehydration which is filed separately.

Those block closed beta and public production.
