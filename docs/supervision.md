# Supervision, Capacity, Pools, and Bridges

This document describes the public CLI commands, Python APIs, and operator
procedures for supervised DAG execution in `agency`, cross-checked against
`agency/supervise.py`, `agency/queue.py`, `agency/capacity.py`,
`agency/bridges.py`, and `agency/pools.py`.

## Architecture Overview

Supervised execution separates planning, durable job state, local slot
accounting, and derived reporting:

| Component | Module | Role |
| :--- | :--- | :--- |
| **Supervisor** | `agency.supervise` | Offline preview + SHA-256 approval digest, fail-closed execution, cross-process locking (`<state>.lock`), declarative policy enforcement, and manual recovery. |
| **Job Queue** | `agency.queue` | Authoritative private (`0600`) SQLite state machine (`<state>.queue.db`) with states `ready`, `running`, `held`, `completed`, `failed` and per-claim random leases. `failed` is terminal and records a kind (`policy_failed` or `recovered_failed`) with evidence. No automatic lease expiry or retries. |
| **Capacity Ledger** | `agency.capacity` | Local private (`0600`) SQLite slot claim ledger (`claims` table) for configured host aliases. Performs no remote commands, no SSH probing, no fleet discovery, and no blind timeout expiry. |
| **Derived Report** | `<state>` (JSON) | Private (`0600`) JSON summary derived from the queue and capacity ledger; never the source of truth over `<state>.queue.db`. |
| **Pool Accounting** | `agency.pools` | Policy-driven validation and remaining-availability accounting for operator-supplied subscription/pool records (`PoolPolicy`, `parse_pools`, `remaining_available`, `route_availability`). |
| **Local Bridges** | `agency.bridges` | Registration of caller-supplied, approved local stdio adapter executables (`register_bridge`). |

## Public CLI Commands

### 1. `python -m agency.supervise`

```text
python -m agency.supervise SPEC \
  --run-id RUN_ID \
  --state STATE_JSON \
  --capacity-db CAPACITY_DB \
  [--approve DIGEST] \
  [--timeout SECONDS] \
  [--parallel N] \
  [--show-output] \
  [--recover ROLE --evidence TEXT --confirm]
```

- `SPEC`: Path to a UTF-8 JSON file (max `1_048_576` bytes) containing keyword arguments for `agency.assemble.assemble(**spec)`.
- `--run-id`: Non-empty run identifier (must not contain `/`, `\`, `\0`, or `..`).
- `--state`: Path to the private derived JSON report. The supervisor also creates `<state>.lock` and `<state>.queue.db` alongside it.
- `--capacity-db`: Path to the local SQLite capacity ledger.
- `--approve DIGEST`: SHA-256 approval digest emitted by preview. Omitting `--approve` runs offline preview only. Required for execution and for `--recover`.
- `--timeout`: Whole-second run deadline (`1` to `providers.MAX_TIMEOUT`, default `180`). Bound into the approval digest.
- `--parallel`: Max concurrent role workers (`1` to `32`, default `4`).
- `--show-output`: Include raw role output text in the JSON response (hidden by default; `output_sha256` is always returned).
- `--recover ROLE`: Manually recover a `held`/`unknown` role. Requires `--approve DIGEST`, `--evidence TEXT`, and `--confirm`.
- `--output`: Always rejected by `recover`; arbitrary output injection is blocked.

Exit codes: `0` when the command returns a result (prints JSON to stdout), `2` on validation, approval, capacity, or supervision errors (prints `{"error": "..."}` to stderr).

**Exit `0` does not mean the work succeeded.** An approved run also exits `0` when it is held or failed. Inspect the top-level `status` in the JSON:

- `completed`: every role is `done`.
- `held`: at least one role is `unknown` or still holds a slot claim. See [Step 3](#step-3-unknown-holds-and-manual-recovery).
- `failed`: nothing is held, but not every role is `done` (for example, a role is `policy_failed` or `blocked`). Check each role's `status` and `error`.

### 2. `python -m agency.capacity`

```text
python -m agency.capacity --db CAPACITY_DB claim JOB --slots HOST=SLOTS [...] --eligible HOST [...]
python -m agency.capacity --db CAPACITY_DB release JOB HOST --verified
```

- `claim`: Atomically claims one slot on the least-busy eligible host (lowest `used / capacity` ratio, then lowest `used`, then host name) and prints the chosen host.
- `release`: Releases an `active` claim for `JOB` on `HOST`. Requires `--verified`. Completed/released job IDs remain recorded in `claims` so they cannot be reused.

Exit codes: `0` on success, `1` on `CapacityError` (prints `error: ...` to stderr).

---

## Complete Usable Example

Save the following UTF-8 JSON spec as `spec.json`:

```json
{
  "project": "demo-service",
  "team": "docs",
  "request": "Document the local supervision workflow",
  "routes": [
    {
      "host": "local",
      "provider": "claude",
      "roles": ["researcher", "writer", "reviewer"],
      "slots": 2,
      "used": 0,
      "available": true
    }
  ],
  "entries": [
    {
      "id": "ctx-1",
      "project": "demo-service",
      "roles": ["writer", "reviewer"],
      "text": "Keep the supervision guide concise and aligned with public CLI flags."
    }
  ]
}
```

Each route requires `provider`, `host`, `roles`, `slots`, `used`, and `available`; `remaining`, `cost`, and `readiness` are optional, and other keys are rejected. The routes must cover every role in the team (`docs` has `researcher`, `writer`, and `reviewer`). Each context entry requires `id`, `project`, `roles`, and `text`; `priority` is optional. An entry reaches a role only if its project and role match and its text shares a word with the request.

### Providers and Registration

- **Built in**: `claude` runs the `claude` CLI and `neon` runs the `agy` CLI. The CLI must be on `PATH` and already signed in, since API key variables are not passed to it. `neon` also needs `AGENCY_NEON_MODEL` set to a Neon model ID.
- **Other names**: register with `agency.providers.register_model` or `agency.bridges.register_bridge(..., approve=True)`. Registration lasts only for that Python process, so call `supervise()` from the same process. `python -m agency.supervise` has no registration option.
- **Remote hosts**: the default runner sends only `claude` or `neon` over SSH. Local registrations do not carry over.

Preview does not check that a provider is installed, signed in, or registered. After approval, such a failure leaves the role `unknown` with its slot held, and needs [manual recovery](#step-3-unknown-holds-and-manual-recovery).

### Step 1: Offline Preview

Run without `--approve`. This makes no network calls and writes no state, queue, or capacity files.

```bash
python -m agency.supervise spec.json \
  --run-id run-001 \
  --state ./state/run-001.json \
  --capacity-db ./state/capacity.db \
  --timeout 180
```

Inspect the JSON output before approving:

- `mode`: `"preview"`
- `digest`: Canonical SHA-256 hex digest binding `run_id`, `timeout`, `slots`, `assembled` (skills, context, routing, DAG), `bindings`, `remote_consent`, `remote_hosts`, normalized policy rules, and `max_calls` if set.
- `slots`: Free slots (`slots - used`) for each planned host, taken only from the live routes chosen for the plan (e.g. `{"local": 2}`).
- `remote_consent` / `remote_hosts`: `true` and non-empty list if any role routes to a host other than `"local"`. The generic hosts `remote`, `cloud`, and `hosted` can be previewed, but they name no machine and cannot be run over SSH.
- `assembled`: Exact plan that will be executed.

### Step 2: Approved Execution

Pass the exact `digest` from Step 1 to `--approve`:

```bash
python -m agency.supervise spec.json \
  --run-id run-001 \
  --state ./state/run-001.json \
  --capacity-db ./state/capacity.db \
  --timeout 180 \
  --parallel 2 \
  --approve <DIGEST_FROM_PREVIEW>
```

Execution guarantees:

1. **Fail-closed verification**: Digest mismatch, changed spec for an existing `run_id`, a `run_id` bound to a different state in the capacity ledger, or another active supervisor holding `<state>.lock` aborts before any dispatch.
2. **Pre-send policy check**: Static routing rules (`allowed_hosts`, `allowed_providers`) are verified before locking, claiming, or sending. With the default runner, a plan that routes any role to `remote`, `cloud`, or `hosted` is refused at the same point; use a specific SSH alias. A `runner` passed through the Python API still receives the normalized host `remote`.
3. **Claim-before-slot-before-send**: For each ready role whose dependencies are `done`, the supervisor claims `job_id = "<run_id>:<role>"` in `<state>.queue.db`, then allocates a slot in `capacity.db` for `[target_host]`. If no slot is free (`NoCapacityError`), the queue job is cleanly returned to `ready` via `resolve(job_id, confirmed_unsent=True)`.
4. **Complete-before-release**: After output passes policy checks, `q.complete(job_id, lease, output)` commits before `capacity.release(cap_db, job_id, host, verified=True)`.
5. **Stranded-slot reconciliation**: If a crash occurred between `q.complete()` and `capacity.release()`, restarting `supervise` with the same `run_id` and `digest` idempotently releases the stranded `active` slot.
6. **Ledger-context binding**: The first approved execution of a `run_id` binds it, in the capacity ledger, to the approval digest and to this run's state. See [Approval and Ledger Binding](#approval-and-ledger-binding).

### Approval and Ledger Binding

The preview digest is a portable content digest: it contains no state or ledger paths, and `preview` takes none. An approval therefore has to be tied to a concrete ledger when it is used, or the same digest could be presented again from a fresh `--state` path.

On the first approved execution of a `run_id`, under `<state>.lock` and before any queue job, claim, slot, or send:

- A random token is stored in the `supervise_context` table of `<state>.queue.db` (private, `0600`).
- The capacity ledger records `run_id`, the approval digest, and the SHA-256 of that token in its `supervise_bindings` table. No path, hostname, or other local detail is recorded.

Every later `supervise` or `--recover` call for that `run_id` against the same capacity ledger must present the same state (token) and digest. Otherwise it fails closed with `run_id is bound in the capacity ledger to a different approval or run state; refusing execution`, before any state file, queue job, claim, or send. This refuses:

- **Replay**: the same approval with a fresh `--state` path against the same capacity ledger.
- **Run ID reuse across projects**: another plan (with its own valid approval) using a `run_id` already bound in a shared capacity ledger. Its recovery cannot release the first run's active `<run_id>:<role>` claim. Use a distinct `run_id` per run in a shared ledger.

Claims with no binding (for example made with `python -m agency.capacity claim <run_id>:<role>`) are not adopted: `supervise` refuses to start a run whose state has no queue record of such a claim, and `--recover` refuses to release an active claim for an unbound `run_id` (`capacity ledger holds a claim for this run_id that this run state does not own; refusing to adopt or release it`). Release such a claim explicitly with the capacity CLI after verifying it.

Restarting with the original `--state` and `--capacity-db` is unaffected.

**Limit — trusted ledger operator.** The binding lives in the capacity ledger and the state's queue file, so it only protects runs that share a capacity ledger:

- Presenting an approval with a fresh `--state` **and** a fresh `--capacity-db` executes the plan again. Nothing portable can prevent this; whoever chooses the ledger paths is trusted to keep one capacity ledger per pool of hosts.
- Pointing an existing `--state` at a capacity ledger that has no record of the `run_id` binds it there. Completed roles are not re-sent (the queue is authoritative), but slot caps and held claims in the previous ledger are not carried over.
- Anyone who can write the ledger or queue files directly can edit or remove a binding. The files are private (`0600`) to the operator account; the binding is not a defence against that account.

Add `--show-output` if you need raw role outputs in stdout (otherwise only `output_sha256` is printed).

### Step 3: Unknown Holds and Manual Recovery

A role enters `status: "unknown"` (and the run reports `status: "held"`) when:

- A worker raises an ambiguous runtime/transport error during execution (the queue job is moved to `held`, and `claim_held` remains `true`).
- A previous supervisor process exited mid-flight while a role was `running` in `<state>.queue.db` (on restart, `supervise` converts `running` roles to `unknown` and **never** silently redispatches them).
- A non-capacity-full `CapacityError` occurs after the queue claim.

Downstream roles that depend on an `unknown` or failed role are marked `blocked` and are not dispatched.

To recover a held role:

1. Independently verify on the target host/provider whether the job finished, failed, or never ran.
2. Run manual recovery with the original approval digest, non-empty `--evidence`, and `--confirm`:

```bash
python -m agency.supervise spec.json \
  --run-id run-001 \
  --state ./state/run-001.json \
  --capacity-db ./state/capacity.db \
  --approve <DIGEST_FROM_PREVIEW> \
  --recover <ROLE_NAME> \
  --evidence "Verified process exited cleanly on local host with no side effects" \
  --confirm
```

Recovery behavior:

- Verifies the ledger binding for `run_id` first (see [Approval and Ledger Binding](#approval-and-ledger-binding)); a binding held by another state, or an active claim with no binding, is refused before the queue or ledger is changed.
- Releases any `active` capacity claim for `<run_id>:<role>` with `verified=True`.
- Updates the derived report entry to `status: "recovered_failed"`, `claim_held: false`, and records `evidence`.
- Rejects `--output` (`arbitrary output injection during recovery is not permitted`).
- Moves the queue job to the terminal `failed` state (kind `recovered_failed`) with your evidence; an orphaned `running` job is moved to `held` first. It is never marked completed, so downstream roles will not run with fabricated output. Start a new `run_id` if you need to re-run the workflow.

### Step 4: Slot Verification

Check whether a role's slot is still held in the derived report (`roles.<role>.claim_held`) or verify directly via the capacity CLI.

Job IDs in `capacity.db` always use the format `<run_id>:<role>`. If an operator needs to release a verified active claim outside `supervise --recover`:

```bash
python -m agency.capacity \
  --db ./state/capacity.db \
  release run-001:<ROLE_NAME> local --verified
```

- Attempting `release` without `--verified` fails with `release requires verified=True`.
- Attempting `release` on an already-released job fails with `job '...' is already released`.
- Attempting `claim` with a previously used `<run_id>:<role>` fails with `DuplicateJobError`.

---

## Current Policy Rules

### Supervision Policy (`agency.supervise`)

Declarative per-role policy rules are passed via the Python API (`preview(..., policy=...)` / `supervise(..., rules=...)`; there is no CLI flag for policy rules).

- **Fail-closed validation**: Callables and unknown keys are rejected. Pass role rules through either `policy` (a role-keyed dict or `{"rules": {...}}`) or `rules`, not both.
- **Optional `max_calls`** (positive `int`, top-level key in `policy`, e.g. `{"max_calls": 3}`): If the plan has more roles than this, `supervise` refuses it before any lock, claim, or send. `preview` validates the value and binds it into the digest but does not refuse the plan, so pass the same value to both. It is a plan-size check, not a running call counter.
- **Role keys**: Exact role names from the assembled plan, or `"*"` to apply to all roles.
- **Allowed rule keys**:
  - `allowed_hosts` (`list[str]`): Enforced **pre-send** before lock, claim, slot allocation, or network dispatch.
  - `allowed_providers` (`list[str]`): Enforced **pre-send**.
  - `max_chars` / `min_chars` (`int >= 0`): Enforced **post-output** before `q.complete()`.
  - `must_contain` / `required` (`list[str]`): Substrings that must appear in output.
  - `must_not_contain` / `forbidden` (`list[str]`): Substrings forbidden in output.
  - `instructions` / `revisions` (`list[str]`): Appended to the role's prompt under `Policy Instructions:` / `Policy Revisions:`.
- **Policy violation handling**: A post-output violation calls `q.fail(job_id, kind="policy_failed", evidence=..., lease=lease)`, releases the capacity slot (`verified=True`), and records `status: "policy_failed"` with `claim_held: false`. The failure is terminal: no further roles are dispatched, and `--recover` does not apply. Start a new `run_id` to re-run the workflow.
- **Digest binding**: Normalized policy rules are included in the canonical SHA-256 approval digest.

---

## How Pool and Capacity Data Are Used

`agency.pools` and `agency.capacity` serve distinct stages:

1. **Pool Accounting (`agency.pools`, Python API, pre-routing)**:
   - Validates operator-supplied pool dictionaries against a caller-defined `PoolPolicy` (`models`, `routes`, `max_observation_age`, `group_budgets`, `provider_max_observation_age`).
   - `parse_pools(raw, now, policy, age=None)` checks allowed fields, explicit booleans (`subscription`, `exhausted`, `allow_unknown`), valid `remaining_pct` (`0..100` or `None`), consistent shared meter tuples across providers in the same `group`, and observation freshness (`now - observed_at <= limit` and `now < reset_at`). Stale observations clear `remaining_pct` to `None` and emit `"expired_observation"` / `"unknown_allowance"` warnings.
   - `remaining_available(pools, policy)` computes `available = max(0, effective_budget - active)`, where `effective_budget` is `min(pool.max_jobs, policy.group_budgets[group])` (or whichever is set). Availability drops to `0` if no budget is configured, the pool is exhausted, the observation is expired, or `remaining_pct is None` while `allow_unknown` is `False`.
   - `route_availability(pools, policy)` returns `{route: {provider: available_count}}` for providers with `available > 0`, which callers can use to construct or filter `spec.routes` before calling `supervise`.

2. **Capacity Ledger (`agency.capacity`, local SQLite, execution-time)**:
   - `supervise` computes one cap per planned host from `spec.routes` and binds it into the approval digest. The cap is `slots - used` of the live route chosen for each role. Offline, full, expired, and unrelated routes do not affect it.
   - The ledger counts claims per host, not per provider. If several matching or planned routes share a host, the smallest free count applies to the whole host.
   - Ledger claims count against the cap in addition to `used`. Set `used` only for work the ledger does not track; otherwise that work is counted twice and fewer roles run at once.
   - If the spec sets `usage_db`, it must be the same file as the capacity ledger. Approved execution refuses two different ledgers before any state write, claim, or send, even if the usage ledger has no active claims, because claims there would not count at dispatch. Preview is unaffected. Omit `usage_db` if you do not need ledger usage for routing.
   - At dispatch time, `capacity.allocate(cap_db_path, job_id, slots, [target_host])` enforces the local concurrency cap in SQLite under `BEGIN IMMEDIATE` and `PRAGMA synchronous = FULL`.
   - Active claims never expire automatically; they are only freed by verified completion (`supervise`), stranded-slot reconciliation on restart, or explicit verified recovery/release.

---

## Limits of Registered Bridges (`agency.bridges`)

`agency.bridges.register_bridge(name, executable, *, approve=False)` registers a caller-supplied local executable as a named provider in `agency.providers`:

- **No bundled vendor CLIs**: `agency.bridges` does not ship, wrap, or imply support for any vendor-specific CLI. The operator supplies and explicitly approves (`approve=True`) their own local stdio adapter.
- **Strict executable checks** (enforced at registration and re-validated before every invocation):
  - Must be an absolute path to a local regular file (no symlinks).
  - Must be owned by the current effective UID or `root` (UID `0`).
  - Must not have group-write, world-write, `setuid`, or `setgid` bits set.
  - Must be executable by the owner (`S_IXUSR` and `os.X_OK`).
- **Process isolation**: Started directly with no shell and no command-line arguments (`argv == [executable]`) inside a fresh empty temporary working directory (`0700`).
- **Environment stripping**: API keys and credential environment variables are stripped; only allow-listed `HOME` and standard desktop session variables are passed. There is no fallback to any other provider or paid API.
- **Strict stdio JSON contract**:
  - **stdin**: One UTF-8 JSON line: `{"request_id": "<hex>", "prompt": "<text>", "timeout": <int>}\n`
  - **stdout**: One UTF-8 JSON object with matching `"request_id"` and non-empty string `"text"` within `MAX_OUTPUT_BYTES`: `{"request_id": "<hex>", "text": "<reply>"}`
  - Any non-zero exit, timeout, oversized output, invalid JSON, missing/empty `"text"`, or mismatched `"request_id"` raises `ProviderError`.
