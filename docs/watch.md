# Watching a Slack Thread for Review

`agency.watch` finds new replies from one sender in one Slack thread and queues them for a person to review. It only reads. It never posts to Slack, calls a model, or dispatches work.

It adds discovery in front of the existing [remote workflow](remote-work.md). Without it, someone has to supply the exact timestamp of each reply.

## Run a Watch

Set the bot token in `SLACK_BOT_TOKEN`, then pin the workspace, channel, thread, and sender:

```bash
python -m agency.watch run \
  --read \
  --approve-read \
  --team-id T01234567 \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --sender U01234567 \
  --state-db ./state/dispatch.sqlite3 \
  --polls 30 \
  --interval 60
```

`--read --approve-read` is consent to every read in this one run, and to nothing else. The default is a single poll.

Each successful poll prints one JSON line:

| Field | Meaning |
| --- | --- |
| `queued` | Newly queued replies: event scope, event key, and text SHA-256 |
| `skipped` | New messages from the pinned sender that were not queued because they were edited, empty, from a bot, had files or attachments, or otherwise failed the inbox checks |
| `backlog` | `true` when unread replies remain; the next poll or run continues after the last one read |
| `rate_limited` | `true` when Slack's rate limit ended the poll early; replies read before that are kept |

## Review the Queue

These commands use only the local ledger:

```bash
python -m agency.watch pending --state-db ./state/dispatch.sqlite3
```

For each event, either:

- **Act on it.** Read the text with `python -m agency.dispatch fetch`, using the listed scope and `--expected-team-id`. Compare its `text_sha256` with the queued value; a difference means the text changed. Then follow the [remote workflow](remote-work.md). With the same `--state-db`, an event leaves the pending list once `dispatch send` claims it.
- **Dismiss it.** This records that no action is needed. It cannot be undone from the command line.

```bash
python -m agency.watch dismiss \
  --state-db ./state/dispatch.sqlite3 \
  --channel C01234567 \
  --parent-ts 1700000000.000100 \
  --message-ts 1700000001.000200 \
  --sender U01234567
```

## Limits

| Option | Default | Range |
| --- | --- | --- |
| `--polls` | 1 | 1 to 1440 |
| `--interval` | 60 seconds | 5 to 3600 |
| `--page-size` | 15 replies | 1 to 200 |
| `--max-pages` | 4 per poll | 1 to 50 |
| `--page-delay` | 0 seconds between pages | 0 to 300 |
| `--max-bytes` | 262144 per response | 1 to 1048576 |

Slack applies its own rate limits, which vary by app. To stay under a tight limit, set `--page-delay` and `--interval` to at least the spacing your app is allowed, or use `--max-pages 1` with a suitable interval. The wait between polls is never shorter than `--page-delay`.

After a rate limit, the next poll waits at least 60 seconds. The watcher does not read Slack's `Retry-After` value, so raise `--interval` if Slack asks for longer. Retries use up the run's `--polls`; they never add to it.

## Recovery

- **Restarting:** run the same command again. The saved position and queue are in the ledger, and each reply is queued once.
- **Backlog:** replies already read are queued, and the next poll or run continues after the last one. Repeating the same command works through the backlog; a higher `--max-pages` or `--page-size` does it in fewer polls.
- **Rate limit (status 429):** if the poll had already read new replies, they are kept as a backlog and the poll does not count as a failure. Otherwise it is a failed read.
- **Other interrupted or failed polls:** nothing from that poll is recorded, so the next one reads the same replies again. Progress from earlier polls is kept.
- **Failed reads:** retried at the next poll. The run exits with status 1 after three failures in a row, or if the last poll fails.
- **Workspace mismatch or ledger error:** the run stops immediately.
- **Page limit too small:** a poll that reaches its page limit without any new reply is a failed read. Raise `--max-pages` or `--page-size`.
- **Starting point:** the first watch reads the whole thread. Use `--after-ts` to ignore older replies. The starting point is then fixed for that workspace, channel, thread, and sender.

## What Is Stored

The ledger is the private (`0600`) SQLite file used by `agency.dispatch`. The watcher adds three tables, for the read position, backlog progress, and the queue. They hold workspace, channel, and user IDs, timestamps, text hashes, and review status. Slack page cursors are not stored; a backlog resumes by timestamp.

Message text and the token are never stored or printed. There is no option to store text. A hash is not secrecy: someone who can guess a short message can confirm the guess.

## What It Does Not Do

- It does not run in the background or restart itself.
- It does not detect edits or deletions after a reply is queued. `dispatch fetch` reads the message again and refuses edited ones.
- It re-reads the last 120 seconds before the saved position to catch late arrivals. A reply that appears later than that could be missed. After a long catch-up it re-reads from 120 seconds before the catch-up began, using the local clock; a clock that runs fast shortens that margin.
- It relies on Slack returning replies oldest first to resume a backlog. If a poll that leaves a backlog sees replies out of order, it fails and records nothing. A poll that reads only one reply cannot check the order, so avoid `--page-size 1` with `--max-pages 1`.
- It deduplicates only within the selected ledger. A new or moved ledger starts again.
- It confirms which workspace the token belongs to and which user Slack names as the author, not who was at the keyboard.
