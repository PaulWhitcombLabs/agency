# Distributed Building Blocks

Agency provides five optional command-line modules for work that spans more than one machine or interacts with a team chat workspace:

| Module | What it does | Default without approval flags |
| --- | --- | --- |
| `python3 -m agency.capacity` | Records slot claims for named hosts in a private (`0600`) local SQLite ledger | Local file only; never uses the network |
| `python3 -m agency.remote` | Sends one text prompt to a provider CLI on a trusted host over OpenSSH | Refuses; starts no process |
| `python3 -m agency.chat` | Posts one job notification to Slack with a durable receipt | Prints a preview; no network, no database write |
| `python3 -m agency.inbox` | Reads one exactly scoped Slack thread reply for human review | Refuses; no network |
| `python3 -m agency.dispatch` | Composes scoped Slack review (`fetch`) and a separate approved remote run (`send`) with slot claims and replay protection | Refuses; no network, no database write |

The first four modules are independent building blocks—none calls another, and nothing in `python3 -m agency`, `agency.team` or `agency.develop` invokes them. `agency.dispatch` composes `inbox`, `capacity`, and `remote` into a two-step, operator-gated CLI workflow. Every network action still requires an explicit flag on that invocation.

Two companion guides cover steps around these modules. [Watching a Slack thread](watch.md) (`agency.watch`) finds new replies from one sender in one thread and queues them for review. [Correction intake](intake.md) (`agency.intake`) records a reviewed reply as a steering rule. Consent to watch covers only the Slack reads in that run. It does not approve dispatching a reply, recording a rule or applying one.

All five use only the Python 3.10+ standard library. `agency.remote` and `agency.dispatch send` also need an `ssh` client on `PATH`.

## What has been checked

- **Automated checks** in this repository run on Linux with simulated services only: injected Slack transports that return canned responses, a fixture executable standing in for `ssh`, substitute provider runners, and temporary SQLite files. No automated check contacts Slack, opens an SSH connection, or calls a live provider.
- **Phone and PC support**: the broader workflow is supported from phones and PCs, through clients, across local and configured cloud workers. The automated checks do not exercise client devices, and this is not a compatibility guarantee for every device or setup.
- **Client access is not worker placement**: the client is the device you work from; the worker host is where a provider CLI runs. Phones and non-POSIX PCs act as clients, not native worker hosts; see the [Quickstart](quickstart.md) for native host requirements. A cloud worker here is a machine you have already set up and reach by its own SSH alias, not the generic name `cloud`.
- **Provisioned outside Agency**: you supply client software, machines or cloud accounts, SSH access, provider CLI installation and sign-in, and any Slack app. These modules create none of them.
- **Configuration limits**: this guide makes no claim that any particular operating system release, SSH server, provider CLI version, or Slack workspace configuration is supported in production. Try each command against a non-production host or a private test channel before relying on it.

## Safe defaults at a glance

- Every network action needs an explicit flag on that invocation (`--approve`, plus `--send` or `--read` where applicable; `agency.dispatch` uses `--approve-read` and `--approve-send`). The exception in form is `agency.chat --reconcile`, where that one flag requests Slack reads only. Approval is never stored or inherited.
- These five modules never retry automatically. An unknown outcome stays unknown until you check it. The separate [watcher](watch.md#recovery) retries failed reads within its bounded run.
- Destinations are fixed in code: the remote command is always `python3 -m agency.remote --receive`, and Slack requests go only to `https://slack.com/api/` with proxies and redirects disabled.
- The Slack bot token is read only from the `SLACK_BOT_TOKEN` environment variable, never from an argument, and is redacted from error messages.
- Send only approved, non-sensitive text. `agency.remote --request` and `agency.chat --text` take text on the command line, where other local processes may see it; `agency.dispatch send` reads it from standard input. Text is stored or forwarded as described below.

## Slot claims (`agency.capacity`)

A local ledger that answers "which configured host should take this job?" and remembers the answer until you release it.

Claim a slot. The command prints the chosen host alias:

```bash
python3 -m agency.capacity --db ./state/capacity.db \
  claim job-0001 --slots local=2 buildbox=1 --eligible local buildbox
```

Release it after you have confirmed the job finished:

```bash
python3 -m agency.capacity --db ./state/capacity.db \
  release job-0001 local --verified
```

Behavior:

- The chosen host is the eligible host with the lowest ratio of active claims to slots; ties go to the host with fewer active claims, then to the alphabetically first name. The order of `--eligible` does not matter.
- If every eligible host is full the command prints an error and exits `1`. It does not queue, wait, or fall back to a host you did not list.
- A job ID can be claimed once. It stays recorded after release and cannot be reused.
- `release` requires `--verified` and the host that holds the claim. A wrong host, unknown job or repeated release is refused.
- Claims are made inside an immediate SQLite transaction, so two processes sharing the same ledger file cannot take the same last slot.
- Exit codes: `0` success, `1` refused or failed, `2` malformed command line.

Limitations:

- **It is bookkeeping only.** It runs no remote command, does not probe hosts, and does not know whether a host is reachable or actually busy. Host names are free-form labels; nothing checks that they match an SSH alias.
- **Slot counts are not stored.** Pass the same `--slots` values on every claim. Callers that pass different values will get inconsistent placements.
- **Claims never expire.** If a job crashes, its slot stays taken until you run `release ... --verified`. `--verified` is your assertion; the module does not inspect any proof of completion.
- **No list or status command.** The ledger is a single `claims` table in the SQLite file you name.
- **One machine's view.** The ledger coordinates only processes that open the same local file. Keep it on a local filesystem.

## Remote prompts over OpenSSH (`agency.remote`)

Sends one prompt to a built-in provider CLI (`neon` or `claude`) on another machine and prints the reply.

One-time setup, done by you outside Agency:

1. On the remote host, make `python3 -m agency.remote --receive` work for the login account (Python 3.10+ with this package importable), and install and sign in to the provider CLI there, as described in the [Quickstart](quickstart.md).

   The command starts outside your checkout, without activating a virtual environment. If Agency is installed in one, put its `bin` directory first on the login account's non-interactive `PATH`. Where Bash reads `~/.bashrc` for SSH commands, add this line above any early return for non-interactive shells:

   ```bash
   export PATH="/path/to/checkout/.venv/bin:$PATH"
   ```

   Other shells and SSH setups may need a different startup file. This changes `python3` for other commands that read the same file, and also affects where the provider CLI is found.

   After step 2, you can check the result from the sending machine. This imports the receiver and prints versions and paths without running a prompt; `-B` stops Python writing bytecode files:

   ```bash
   ssh buildbox 'python3 -B -c "import sys, agency.remote; print(sys.executable); print(sys.version.split()[0]); print(agency.__version__, agency.__file__)"'
   ```

   Expect the virtual environment's `python3`, version 3.10 or newer, and an `agency` path inside that environment. The check does not test the provider CLI or its sign-in.
2. On the sending machine, define a host alias in your OpenSSH client configuration and connect once manually so the host key is recorded. For example, in `~/.ssh/config`:

   ```
   Host buildbox
       HostName build.example.internal
       User agency
       IdentityFile ~/.ssh/id_ed25519_buildbox
   ```

Then send an approved request:

```bash
python3 -m agency.remote --host buildbox --provider claude \
  --request "Suggest a one-line hint for a blank Message field." \
  --timeout 120 --approve
```

Without `--approve` the command exits `1` before any `ssh` process is started.

Behavior:

- `--host` must be a plain alias of at most 64 characters: it starts with a letter and contains only letters, digits, `_`, `-` and dot-separated segments. Logins (`user@host`), ports, numeric addresses and options are rejected; put those in your SSH configuration.
- `ssh` runs non-interactively with `BatchMode=yes` and `StrictHostKeyChecking=yes`, with agent, X11 and port forwarding, connection sharing, tunnels and local commands turned off. It will not prompt for a password or passphrase and will not accept an unknown host key.
- The request travels on standard input as one JSON envelope. Both sides check a protocol version, a random request ID, an approval marker, size bounds and a SHA-256 digest over the fields. The sender accepts only a reply carrying its own request ID and a matching digest.
- Limits: request text up to 100,000 bytes and reply text up to 1,000,000 bytes, counted as UTF-8; `--timeout` 1–600 seconds (default 180). The local deadline covers connecting and the remote run together, so leave headroom.
- The serialized JSON has its own caps: 116,384 bytes for the request envelope and 1,016,384 for the reply. Escaping enlarges non-ASCII characters, quotes, backslashes and control characters, so text within its limit can still be refused. An oversized request is refused before `ssh` starts; an oversized reply is rejected after the remote run.
- Exit codes: `0` reply printed, `1` refused or failed, `2` missing or malformed arguments.

Limitations:

- **Trusted hosts only; no sandbox.** The remote provider CLI runs as the remote login account with the same process hygiene, and the same absence of isolation, described in the Quickstart.
- **The digest is an integrity check, not authentication.** It is unkeyed. Authentication, host identity and confidentiality come from your OpenSSH configuration and keys.
- **Your SSH configuration still applies.** Settings for the alias, including any proxy or jump settings you have written there, are honored. Review that entry as carefully as the command.
- **The `ssh` child receives a reduced environment** (`PATH`, `HOME`, locale and similar). Variables whose names suggest credentials are not passed, and that includes the agent socket variable, so a key available only through an inherited agent session will not be found. Use an identity the client can read without prompting, or name the agent socket in your SSH configuration.
- **Only `neon` and `claude`.** Callback providers registered in a local process are not reachable through the receiver command.
- **Failures are deliberately terse.** Remote error text is not relayed; you see a short local message such as a non-zero transport status. Diagnose on the remote host.
- **A timeout means unknown, not cancelled.** The local `ssh` process group is killed at the deadline, but remote work may already have run or may continue, and may have consumed provider quota. Nothing is retried.
- **One request per connection.** There is no streaming, session reuse, file transfer or remote repository access.
- **Sender platform.** The sender uses `os.waitid` when available and falls back to a POSIX wait path when Python does not provide `os.waitid`. See [What has been checked](#what-has-been-checked).
- The prompt is visible in the local argument list, and for `neon` in the remote argument list as well.

## Outbound notifications (`agency.chat`)

Posts one message of the form `[job:<job>] <text>` to a Slack channel or thread and keeps a receipt in a local SQLite file so the same notification is never posted twice by accident.

Preview first. This validates the input and prints the exact outgoing text and its `payload_hash`; it does not need a token, contact Slack, or create the database:

```bash
python3 -m agency.chat --db ./state/chat.db --channel C0123456789 \
  --job job-0001 --text "Review is ready."
```

Provide the bot token through the environment, from wherever you keep credentials, without typing it into a command line or a file in the repository:

```bash
read -rs SLACK_BOT_TOKEN && export SLACK_BOT_TOKEN
```

Send with both flags. Add `--thread` to reply in an existing thread:

```bash
python3 -m agency.chat --db ./state/chat.db --channel C0123456789 \
  --job job-0001 --text "Review is ready." --send --approve
```

On success the command prints the receipt as JSON with `"status": "sent"` and the message timestamp.

If the send fails after the receipt was claimed (a timeout, a dropped connection, a rejected or unexpected response), the receipt stays `pending` and a repeat `--send` is refused. Check what actually happened with the same arguments and `--reconcile`:

```bash
python3 -m agency.chat --db ./state/chat.db --channel C0123456789 \
  --job job-0001 --text "Review is ready." --reconcile
```

Passing `--reconcile` is your consent to the Slack reads in that run; it takes no `--approve`. Reconcile asks Slack which user the token belongs to, reads the channel history or the thread, and marks the local receipt `sent` only if it finds a message from that user with exactly the expected text in the expected place. That update is a local record of what was found, not approval to send: reconcile never posts, and posting still requires `--send --approve`.

Behavior:

- A notification is identified by channel, thread and outgoing text (which includes the job ID). An identical one already `sent` is refused as a duplicate; one that is `pending` is refused until reconciled.
- The receipt is claimed in the database before the request is made, so two concurrent senders of the same notification produce at most one post.
- The response is checked against the request (channel, text, thread, timestamp format) before the receipt is marked `sent`.
- Input rules: channel IDs start with `C`, `G` or `D` followed by 6–32 uppercase letters or digits; job IDs are 1–128 characters from letters, digits and `. _ : -`; thread timestamps look like `1700000000.000100`; text is non-empty and at most 40,000 characters after trimming. `--timeout` defaults to 10 seconds.
- Exit codes: `0` preview, sent or reconciled; `1` any refusal or error; `2` malformed command line.

Limitations:

- **A pending receipt has no undo.** If Slack definitely rejected the message, the receipt still stays `pending`, reconcile reports that the message was not found, and no command clears it. To try again, fix the cause and send a notification that differs (for example a new job ID), so the decision to repost is explicit.
- **Reconcile reads the first page only.** It examines only the first page of results that Slack returns for the channel or thread. A message that has scrolled beyond that page will not be found, and the receipt stays in a safe `pending` hold rather than reposting.
- **Exact text matching.** If Slack returns the text in an altered form (for example with special characters escaped or links rewritten), the send can be left `pending` and reconcile can miss it. Plain text is the safest content.
- **Text only.** No blocks, attachments, files, edits, deletions, reactions or mentions handling, and one fixed method allow-list.
- **Receipts are local and unencrypted.** The database stores the channel, job ID and full message text. SQLite state files are created with private `0600` permissions, but remain unencrypted on disk; keep them in a private directory. A different or deleted database has no memory of earlier sends.
- **Direct HTTPS only.** Proxies are disabled, so networks that require one are unsupported.
- **Your Slack app, your permissions.** The token must be allowed to post to the channel, and reconcile additionally needs permission to read that conversation's history. Agency does not create or configure the app.

## Scoped inbound read (`agency.inbox`)

Fetches one specific reply in one specific thread from one specific sender, and prints it as JSON for a person to review. You must already know all four identifiers.

```bash
python3 -m agency.inbox --read --approve \
  --channel C0123456789 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000050.000200 \
  --sender U0123456789
```

Output on success (one line; wrapped here for reading):

```json
{"ok": true, "review_only": true,
 "scope": {"channel": "C0123456789", "message_ts": "1700000050.000200",
           "parent_ts": "1700000000.000100", "sender": "U0123456789"},
 "sha256": "<hex SHA-256 of the UTF-8 message text>",
 "text": "Looks good to me."}
```

Behavior:

- Both `--read` and `--approve` are required, and `SLACK_BOT_TOKEN` must be set; otherwise the command exits `2` without contacting Slack.
- The message is rejected unless its timestamp, thread and author match the scope exactly, exactly one message matches, and the text is non-empty.
- Messages marked as coming from a bot or app, carrying a subtype, edited, forwarded, shared or carrying attachments are rejected.
- Identifier rules are slightly stricter than in `agency.chat`: channel IDs are `C`, `G` or `D` plus 8–20 uppercase letters or digits, and sender IDs are `U` or `W` plus 8–20.
- `--max-bytes` (default 65,536, at most 1,048,576) limits the whole serialized Slack API response, not just the message text. The request timeout is 10 seconds. Errors never include the token or the raw response.
- Exit codes: `0` message printed, `1` rejected or failed, `2` missing flags, missing token or malformed command line.

Limitations:

- **Review only.** The module never executes anything, never calls a model and never posts. `review_only` is always `true`. Treat `text` as untrusted input written by someone else; do not pipe it into a shell or paste it into a prompt as instructions without reading it.
- **No listening, polling or search.** `agency.inbox` cannot discover new messages. Someone has to supply the exact timestamps and sender ID. For bounded, read-only discovery in one thread, run [`agency.watch`](watch.md) explicitly.
- **A point-in-time read.** The hash describes the text as fetched. The message can be edited or deleted afterwards; read again if that matters.
- **Identity is Slack's.** The check confirms which user ID Slack attributes the message to, not who was at the keyboard.
- **Plain text field only.** Rich formatting, files and anything outside the `text` field are not returned, and the checks above cover only the listed markers.
- Direct HTTPS only, with proxies and redirects disabled, as for `agency.chat`.

## Split review-then-send dispatch (`agency.dispatch`)

Composes `agency.inbox`, `agency.capacity`, and `agency.remote` into a two-step day-to-day workflow controlled by an explicit trusted operator. Review (`fetch`) and execution (`send`) are deliberately split into two separate invocations so Slack text is never dispatched without human inspection.

### Step 1: Fetch for review

Set `SLACK_BOT_TOKEN` in your environment, then fetch one specific Slack thread reply. Passing `--host` and `--provider` (both or neither) computes the `approval_digest` for the second step:

```bash
python3 -m agency.dispatch fetch --read --approve-read \
  --channel C0123456789 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000050.000200 \
  --sender U0123456789 \
  --host buildbox \
  --provider claude
```

`fetch` prints JSON with `"review_only": true`, the exact `text`, `event_key`, and `approval_digest`. It never claims a slot, starts `ssh`, or posts to Slack.

### Step 2: Send after review

After reading the fetched `text` and confirming it is safe, non-sensitive input, run `send` with `--approve-send` and the exact `--approval-digest` from step 1:

`send` reads the text from standard input (`--text-stdin`) without stripping it, so pipe in exactly the `text` that `fetch` returned. An added trailing newline changes the digest and the send is refused.

```bash
printf '%s' 'Suggest a one-line hint for a blank Message field.' | \
python3 -m agency.dispatch send --approve-send \
  --approval-digest "<sha256-digest-from-fetch>" \
  --channel C0123456789 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000050.000200 \
  --sender U0123456789 \
  --text-stdin \
  --host buildbox \
  --provider claude \
  --slots local=2 buildbox=1 \
  --capacity-db ./state/capacity.db \
  --state-db ./state/dispatch.db \
  --timeout 120
```

On success, `send` prints JSON containing `ok`, `event_key`, `host`, `provider`, `approval_digest`, and `reply`. Model output is returned locally and is never posted back to Slack.

Behavior and safeguards:

- **Explicit trusted operator required.** Both `fetch` (`--read --approve-read`) and `send` (`--approve-send --approval-digest`) refuse to run without explicit flags. Slack text is passed strictly as inert prompt data and is never interpreted as a command.
- **Digest is not authentication.** `approval_digest` is an unkeyed SHA-256 hash binding the exact reviewed text, event scope, host, and provider to prevent accidental mismatch between review and send. Authentication and transport security come from your OpenSSH configuration and Slack token.
- **Non-sensitive text only.** `--text-stdin` keeps the text out of the `dispatch send` argument list, but the command that feeds the pipe may expose it (for example in shell history), and for `neon` the prompt appears in the remote argument list. Both the prompt and model output are handled as plain text. Do not pass secrets or sensitive data.
- **Capacity and ambiguous failures.** If the target host has no free slot when `send` runs, the event is not permanently consumed and can be retried once capacity is available. If a remote run fails ambiguously (such as a timeout or transport error where remote state is unknown), the event stays claimed in `--state-db` (preventing blind replay) and the capacity slot stays held until you confirm what happened on the remote host and manually run `agency.capacity release ... --verified`.
- **Encoded size is checked late.** `send` checks the text's UTF-8 size first, but the [serialized envelope cap](#remote-prompts-over-openssh-agencyremote) applies after the event and slot are claimed. Exceeding it starts no `ssh`, yet is reported as an unknown outcome: the slot stays held, and the event needs `agency.dispatch reconcile` with outcome `failed` and cannot be sent again.
- **Private local state.** `--state-db` and `--capacity-db` are local SQLite files created with private `0600` permissions (still unencrypted; keep them in a private directory).
- Exit codes: `0` success, `1` refused or failed, `2` missing flags, missing token, or malformed command line.

## Putting the pieces together

A manual end-to-end pass, with a person deciding at each step:

```bash
# 1. Pick a host and hold a slot.
python3 -m agency.capacity --db ./state/capacity.db \
  claim job-0001 --slots local=2 buildbox=1 --eligible buildbox

# 2. Run the approved prompt on the host that was printed.
python3 -m agency.remote --host buildbox --provider claude \
  --request "Suggest a one-line hint for a blank Message field." --approve

# 3. Preview, then announce the result.
python3 -m agency.chat --db ./state/chat.db --channel C0123456789 \
  --job job-0001 --text "Hint wording is ready for review."
python3 -m agency.chat --db ./state/chat.db --channel C0123456789 \
  --job job-0001 --text "Hint wording is ready for review." --send --approve

# 4. Later, read the reviewer's specific reply.
python3 -m agency.inbox --read --approve --channel C0123456789 \
  --parent-ts 1700000000.000100 --message-ts 1700000050.000200 \
  --sender U0123456789

# 5. Release the slot once you have confirmed the job is finished.
python3 -m agency.capacity --db ./state/capacity.db \
  release job-0001 buildbox --verified
```

The identifiers above are illustrative. If any step fails or times out, stop and establish what happened (`--reconcile` for a notification, the remote host for a prompt) before repeating it. Nothing here merges, deploys or activates anything, and a reply read from Slack is information for a person, not an instruction to the tools.
