# Distributed Remote Workflow

This guide documents the offline-by-default distributed workflow implemented across `agency/dispatch.py`, `agency/remote.py`, and `agency/notify.py`.

The workflow separates **human review**, **remote execution**, and **completion notification** into distinct, explicitly consented steps:

1. **Fetch for human review (`agency.dispatch fetch`)**: Reads one explicitly scoped Slack thread reply after explicit read consent, verifies the expected workspace when provided, and computes a SHA-256 `approval_digest`.
2. **Approved remote dispatch (`agency.dispatch send` + `agency.remote`)**: Requires separate send consent and the exact `approval_digest`, atomically claims the event in private SQLite state, allocates a local capacity slot, runs the approved provider on a trusted SSH host via a fixed receiver command, and returns model output locally only. An event left `claimed` (interrupted) or `unknown` is never sent again and stays unresolved until `agency.dispatch reconcile` records a human-verified outcome.
3. **Safe same-thread completion notification (`agency.notify`)**: Previews by default; with separate `--send --approve-notify` consent, verifies the completed ledger entry, workspace, and original thread reply, then posts a completion-only message prefixed with a stable opaque job identifier to the same thread. Ambiguous outcomes require `--reconcile --approve-read` for readback without resending. A send recorded as definitely not sent can be posted again only with `--resend-unsent --approve-notify --approve-resend`; that mode contacts Slack and is not an offline step.

To discover replies instead of supplying each timestamp, first run the read-only [watcher](watch.md). It queues replies for review and never dispatches them. To keep a reviewed reply as a steering rule, use [correction intake](intake.md), which requires its own approval.

---

## Trusted Host vs. Provisioning

`agency.remote` operates **only against an already-trusted, pre-configured OpenSSH host alias**. It does not provision hosts or manage infrastructure.

- **Trusted host usage (in scope)**:
  - The caller supplies a simple SSH config alias (for example `worker-a` — letters, digits, `_`, `-`, `.`; no `user@host`, IP literals, ports, or SSH options).
  - OpenSSH is invoked with hardened flags: `-T`, `-e none`, `BatchMode=yes`, `StrictHostKeyChecking=yes`, `ForwardAgent=no`, `ForwardX11=no`, `ClearAllForwardings=yes`, `PermitLocalCommand=no`, `ControlMaster=no`, `ControlPath=none`, `ControlPersist=no`, `Tunnel=no`, and bounded `ConnectTimeout`.
  - The remote command is fixed to `python3 -m agency.remote --receive`. Nothing in request data can alter the remote command.
  - Local environment variables are filtered to a minimal allow-list (`PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `TMPDIR`) and any secret-like variable names are excluded. Remote stderr and secrets are omitted from error messages.
- **Host provisioning (out of scope)**:
  - Creating or hardening remote machines, installing Python or model provider tooling, distributing SSH keys, populating `~/.ssh/config` and `known_hosts`, and rotating credentials are external operator responsibilities.

### Neon model on the execution host

The optional `neon` provider has no default model. The machine that actually runs `agy` must have `AGENCY_NEON_MODEL` set to a Neon model that its operator has configured, such as `gemini-4-neon-high` (an ID listed by the `agy` CLI; check what that host's installation lists). For remote work, that is the SSH host, not the sending machine.

- **Nothing is forwarded.** Agency does not send the variable over SSH: the local `ssh` child gets a reduced environment, and neither the fixed remote command nor the request carries a model. Do not rely on SSH to forward arbitrary environment variables.
- **Set it for the non-interactive command.** The host operator must configure it so that `python3 -m agency.remote --receive`, started over SSH, can see it. An `export` typed into a separate login session does not reach that process.
- **Missing or invalid means refusal.** The receiver refuses before starting `agy`, with no fallback model. The sender sees only a generic failure (`remote transport exited with status 1`), not the variable name.
- **Set it before `dispatch send`.** `send` cannot tell this refusal from any other remote failure, so it records the event as `unknown`, retains the capacity slot and will not send the event again. Resolve it as described under [Real Limitations](#real-limitations).
- **Not a secret, and not proof.** Put only a model ID in the variable, never a key or token. Send consent and the `approval_digest` do not cover the model, so neither proves which model served the reply.

---

## Binding the Expected Workspace and Original Event

Every step binds both the **original Slack event** and, for notification-eligible runs, the **expected Slack workspace**:

- **Original event scope**: Exact `--channel`, `--parent-ts`, `--message-ts`, and `--sender`. Together these form the canonical `event_key` (`<channel>:<parent_ts>:<message_ts>:<sender>`).
- **Expected workspace**: Passing `--expected-team-id` to `dispatch fetch` and `dispatch send` (and `--team-id` to `notify`) binds the Slack workspace ID (`T...`).
  - During `dispatch fetch`, `auth.test` is called to verify the token's workspace matches `--expected-team-id`, and any `team`/`team_id` fields in the `conversations.replies` response and matched message are verified.
  - During `dispatch send`, the `approval_digest` is recomputed over the exact reviewed text, event scope, target `host`, `provider`, and `expected_team_id`, and `team_id` is recorded in `event_claims`. `send` does not contact Slack: the team ID it receives is an operator assertion bound into the digest and the claim, not a fresh workspace check.
  - Unscoped dispatches (omitting `--expected-team-id`) are allowed for local-only runs, but are marked `"notification_eligible": false` and cannot issue completion notifications via `agency.notify`.
- **Approval digest**: A SHA-256 digest binding the exact reviewed text, event scope, target host, provider, and optional `expected_team_id`. Any change to the text, event, host, provider, or workspace invalidates the digest.

---

## Safe Same-Thread Notification

`agency.notify` posts a completion-only reply to the original Slack thread without echoing prompts, reviewed Slack text, or model output:

- **Outgoing text format and data minimization**: For data minimization, `agency.notify` derives the notification `job_id` as `'notify:' + hashlib.sha256(event_key.encode('utf-8')).hexdigest()[:32]` and formats `outgoing_text` via `agency.chat` as:
  `[job:notify:<sha256_prefix_32>] Approved job completed.`
  Prompts, reviewed Slack text, model output, and raw `event_key`, channel, user, and timestamp fields are never included in the posted text. This prefix provides stable opaque correlation only (for matching posted replies and readback reconciliation) and does not provide anonymity or secrecy, since the unkeyed SHA-256 prefix is deterministic and recomputable from the thread's event metadata. Local ledger keys (`event_key` in `event_claims` and `notification_claims`) remain unchanged, and the upstream `agency.chat` interface is preserved.
- **Same-thread targeting**: Posts only to `channel` with `thread_ts` set to the original `parent_ts`.
- **Dry-run by default**: Running `python -m agency.notify` without `--send`, `--reconcile`, or `--resend-unsent` performs validation and outputs a JSON preview with no database or network calls.
- **Pre-send verification**: With `--send --approve-notify`, `agency.notify`:
  1. Verifies the `event_claims` ledger row exists, has `status = 'completed'`, has nonempty `host` and `provider` metadata, and matches both `team_id` and `approval_digest` (refusing `unknown` holds or incomplete events).
  2. Checks `notification_claims` and `chat_receipts` to prevent duplicate sends or resending while a prior attempt is pending/unknown.
  3. Calls `auth.test` to confirm the authenticated workspace matches `--team-id`.
  4. Calls `conversations.replies` to confirm the original reply still matches exact `channel`, `thread_ts`, `ts`, and `user`, passes message integrity checks (non-bot, unedited, no attachments or files), and recomputes `approval_digest` against the original reply text.
  5. Claims the notification atomically in `notification_claims` before posting.
- **Ambiguous outcome recovery**: If posting fails or times out with an uncertain outcome, `notification_claims` is marked `unknown` and no automatic resend occurs. Run `python -m agency.notify --reconcile --approve-read ...` to verify ledger/workspace/original-reply state and inspect Slack readback without resending. If the local receipt already shows the post as sent, reconcile finalizes the claim from that receipt without posting. If the readback does not find the message, the hold stays `unknown`.
- **Known-not-sent recovery**: When no post was attempted, or Slack rejected the post before accepting it, the claim stays `pending` with a not-sent marker rather than `unknown`. `--reconcile` reports this state and leaves the hold in place. Only `--resend-unsent --approve-notify --approve-resend` posts again; it refuses `unknown` outcomes and any claim whose delivery may have been attempted, repeats the workspace, original-reply, and digest checks, and then posts once. Because it calls Slack (`auth.test`, `conversations.replies`, and the post itself), it is a live network step, not an offline one.

---

## CLI Reference

All Slack-facing commands read the bot token from the `SLACK_BOT_TOKEN` environment variable.

This section lists each mode, the consent it needs, and whether it contacts Slack. It is not a full flag list: every command prints its current flags with `--help` (for example `python -m agency.dispatch reconcile --help` or `python -m agency.notify --help`). The [End-to-End Example](#end-to-end-example) below shows complete invocations.

| Command and mode | Purpose | Required consent | Contacts Slack |
| --- | --- | --- | --- |
| `python -m agency.dispatch fetch` | Read one scoped reply for review | `--read --approve-read` | Yes (read) |
| `python -m agency.dispatch send` | Claim the event and run it on the trusted host | `--approve-send` and the matching `--approval-digest` | No (OpenSSH to the trusted host) |
| `python -m agency.dispatch reconcile` | Record a human-verified `completed` or `failed` outcome for a `claimed` or `unknown` event | `--approve-reconcile`, the recorded `--approval-digest`, and evidence on stdin | No |
| `python -m agency.notify` (no mode flag) | Preview the completion reply | None | No |
| `python -m agency.notify --send` | Post the completion-only reply | `--approve-notify` | Yes |
| `python -m agency.notify --reconcile` | Check an ambiguous send via readback, without resending | `--approve-read` | Yes (read) |
| `python -m agency.notify --resend-unsent` | Post again a send known not to have happened | `--approve-notify --approve-resend` | Yes |
| `python -m agency.remote` | Direct sender transport | `--approve` | No (OpenSSH to the trusted host) |
| `python3 -m agency.remote --receive` | Receiver, invoked on the trusted host over OpenSSH | None | No |

### `agency.dispatch fetch`

- Both `--read` and `--approve-read` are required.
- `--host` and `--provider` must either both be set (to include `approval_digest` in the output) or both be omitted.

### `agency.dispatch send`

- `--approve-send` and `--text-stdin` are required.
- `--text-stdin` reads the exact user-reviewed plain text from `stdin` without stripping, up to 100,000 UTF-8 bytes (`MAX_PROMPT_BYTES`, distinct from the inbound Slack API response limit of `--max-bytes 65536` on `dispatch fetch`). Supply the exact bytes returned in `text` by `dispatch fetch` (for example, avoid adding a trailing newline that was not in the original message, or `approval_digest` verification will fail).
- `--state-db` is created/verified as a private (`0600`) regular file; missing parent directories are created `0700`, and any existing SQLite sidecars (`-journal`, `-wal`, `-shm`) must also be private (`0600`) regular files.
- `--timeout` accepts whole numbers from `1` to `600` seconds.

### `agency.dispatch reconcile`

- Applies only to an event whose claim is `claimed` or `unknown` in an existing `--state-db`; a missing ledger or event is an error, and nothing is created.
- `--outcome` is `completed` or `failed`. `--evidence-stdin` reads one line (up to 1,024 characters, no control characters) describing how the outcome was verified.
- It records the outcome only. It does not contact Slack, re-run the job, or release a capacity slot; a retained slot still needs its own verified release through `python -m agency.capacity` (see its `--help`).

### `agency.notify`

- `--send`, `--reconcile`, and `--resend-unsent` are mutually exclusive; with none of them the command only previews.
- `--send` requires `--approve-notify`; `--reconcile` requires `--approve-read`; `--resend-unsent` requires both `--approve-notify` and `--approve-resend`.
- `--receipt-db` defaults to `--state-db` when omitted. Both `--state-db` and `--receipt-db` enforce private (`0600`) regular-file and sidecar permissions.

### `agency.remote`

- Sender mode requires `--approve`, `--host`, `--provider`, and `--request` (non-secret prompt text). `--receive` is the fixed receiver mode run on the trusted host.

---

## End-to-End Example

The example below uses placeholder IDs (`T01234567`, `C01234567`, `U01234567`, `worker-a`) and non-sensitive text. Follow along in `agency/dispatch.py`, `agency/remote.py`, and `agency/notify.py`.

### Step 1: Fetch the scoped reply for review

```bash
python -m agency.dispatch fetch \
  --read \
  --approve-read \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000001.000200 \
  --sender U01234567 \
  --host worker-a \
  --provider claude \
  --expected-team-id T01234567
```

Review the returned JSON (`text`, `event_key`, `team_id`, and `approval_digest`). Treat `text` strictly as inert prompt data, never as a shell command.

### Step 2: Dispatch to the trusted remote host

Pipe the exact reviewed `text` bytes (without adding an extra trailing newline) and pass the `approval_digest` from Step 1:

```bash
printf '%s' 'Summarize the release checklist.' | \
python -m agency.dispatch send \
  --approve-send \
  --approval-digest <APPROVAL_DIGEST_FROM_STEP_1> \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000001.000200 \
  --sender U01234567 \
  --text-stdin \
  --host worker-a \
  --provider claude \
  --expected-team-id T01234567 \
  --slots worker-a=2 \
  --capacity-db ./state/capacity.sqlite3 \
  --state-db ./state/dispatch.sqlite3 \
  --timeout 180
```

`dispatch send` atomically claims the event in `dispatch.sqlite3`, allocates a slot in `capacity.sqlite3`, runs `python3 -m agency.remote --receive` on `worker-a` over OpenSSH, marks the event `completed`, releases the slot, and prints the JSON result locally (including `"notification_eligible": true`). The model `reply` is returned locally and is not sent to Slack.

### Step 3: Preview the same-thread completion notification

```bash
python -m agency.notify \
  --state-db ./state/dispatch.sqlite3 \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000001.000200 \
  --sender U01234567 \
  --team-id T01234567 \
  --approval-digest <APPROVAL_DIGEST_FROM_STEP_1>
```

Verify that `channel` / `thread_ts` match the original thread and that `outgoing_text` has the form:
`"[job:notify:<SHA256_PREFIX_32>] Approved job completed."`
where `<SHA256_PREFIX_32>` is the first 32 lowercase hex characters of `SHA-256("C01234567:1700000000.000100:1700000001.000200:U01234567")` (with no raw `event_key`, channel, user, or timestamp values in the posted text).

### Step 4: Send the completion-only reply (only after deliberate approval)

Only after reviewing the Step 3 preview and deciding to post to Slack, add `--send --approve-notify`:

```bash
python -m agency.notify \
  --state-db ./state/dispatch.sqlite3 \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000001.000200 \
  --sender U01234567 \
  --team-id T01234567 \
  --approval-digest <APPROVAL_DIGEST_FROM_STEP_1> \
  --send \
  --approve-notify
```

If a network timeout leaves the notification in an `unknown` hold, run the same command with `--reconcile --approve-read` instead of `--send --approve-notify` to check Slack readback without resending. If the command instead reports that the notification is known not to have been sent, the only way to post it is `--resend-unsent --approve-notify --approve-resend`, which contacts Slack again.

---

## Real Limitations

- **Human approval and stable local ledger trust boundary**: `approval_digest` is an unkeyed SHA-256 digest and `fetch` is stateless; it verifies local operator approval integrity rather than cryptographic origin proof from Slack. Event-claim replay checks apply only within a single stable local `--state-db` file—a different, moved, or deleted `--state-db` has no memory of earlier claims, and the workflow provides no global replay protection across separate ledgers or machines.
- **No automatic replay on unknown remote failure**: If a remote SSH run fails or times out, the event claim is recorded as `unknown` in that local `--state-db` (blocking duplicate dispatch against the same ledger even if the target host changes) and the capacity slot is retained until explicit verified release. A claim left `claimed` by an interrupted process is blocked the same way.
- **`dispatch reconcile` controls the unknown state; a capacity release alone does not**: Releasing the retained slot in the capacity ledger frees the slot only. The event claim stays `claimed` or `unknown` until `agency.dispatch reconcile` records `completed` or `failed` with `--approve-reconcile`, the recorded approval digest, and one line of evidence. Reconcile updates the selected ledger only: it does not contact Slack, re-run the job, or release the slot, and the evidence is stored as written without being checked. A reconciled event still cannot be dispatched again, and `agency.notify` accepts it only when the recorded outcome is `completed`.
- **No automatic resend on notification failure**: An uncertain outcome during `notify --send --approve-notify` places `notification_claims` in an `unknown` hold; recovery requires explicit `--reconcile --approve-read` readback. A send known not to have happened stays held until an explicit `--resend-unsent --approve-notify --approve-resend`.
- **Restricted remote providers**: Only `neon` and `claude` are accepted by `agency.remote` and `agency.dispatch`.
- **No background service or automatic execution**: Every `agency.dispatch` and `agency.notify` read, remote run, notification, reconcile, and resend requires an explicit operator command and consent flag. [`agency.watch`](watch.md) can poll one thread, but only as an explicitly started, bounded, read-only run: `--read --approve-read` covers its Slack reads and does not approve dispatch, recording a rule ([intake](intake.md)) or applying one. The lower-level `python -m agency.chat --reconcile` is different: it reads Slack to check a pending receipt and has no separate consent flag, so treat running it as the consent.
- **Data minimization, not anonymity or secrecy**: Model replies are returned locally only; `agency.notify` sends `[job:notify:<sha256_prefix_32>] Approved job completed.` (where `<sha256_prefix_32>` is the first 32 lowercase hex characters of `SHA-256(event_key)`). This omits prompts, model output, and raw `event_key`, channel, user, and timestamp fields from the posted text, but provides stable opaque correlation only—not anonymity or secrecy—because the unkeyed SHA-256 prefix is deterministic and recomputable from the thread's event metadata. Local ledger keys remain the raw `event_key`.
- **Workspace binding required for notifications**: Dispatches run without `--expected-team-id` are marked `notification_eligible: false` and cannot be notified with `agency.notify`.
- **Strict network transport defaults**: Slack HTTP calls disable proxies and reject all HTTP redirects; SSH calls require pre-configured host aliases with `StrictHostKeyChecking=yes` and `BatchMode=yes`.

---

## Fake-Service Test Coverage

The test suite exercises the entire distributed workflow offline using injectable fakes and local fixture scripts, without live Slack or SSH network calls:

- **`tests/test_dispatch.py`**: Uses fake `transport`, `team_lookup`, and `remote_runner` callables to verify offline defaults, `--read`/`--approve-read` and `--approve-send` consent gates, workspace `team_id` verification, `approval_digest` binding, private (`0600`) local SQLite atomic event-claim replay checks, capacity slot allocation and retention on unknown remote failure, evidence-backed `reconcile` of unresolved claims, and CLI exit codes.
- **`tests/test_notify.py`**: Uses a fake Slack `transport` to verify dry-run preview mode, separate `--approve-notify` consent for `--send` and `--approve-read` consent for `--reconcile`, `event_claims` ledger preflight (including `unknown` hold refusal and workspace mismatch rejection), `auth.test` and `conversations.replies` integrity checks, digest recomputation against the original reply text, completion-only text formatting (`[job:notify:<sha256_prefix_32>] Approved job completed.`, never echoing prompts, output, or raw `event_key`/channel/user/timestamp fields while keeping local ledger keys unchanged), duplicate/pending holds, `--reconcile` readback without resending, and the `--resend-unsent` consent gates.
- **`tests/test_remote.py`**: Uses temporary executable fixture `ssh` wrapper scripts and fake `runner` callables to verify SSH host alias validation, hardened OpenSSH command construction, explicit `--approve` enforcement, bounded JSON request/response framing with SHA-256 digests, process-group timeout cleanup, and `--receive` mode behavior.
