"""Bounded, read-only watcher that queues one sender's Slack thread replies for review.

Discovers new replies in a single pinned workspace, channel, thread, and sender,
and records each one once in the private dispatch state ledger. It never posts
to Slack, never invokes a model, and never claims or dispatches an event. A
person reviews each queued event through the existing ``agency.dispatch fetch``
and ``send`` steps, which keep their own separate consent.

Message text is never stored or printed: the queue holds the event scope and
the SHA-256 of the text as seen by the watcher.

Recovery. Queued events and the read position are committed together at the end
of each poll. A poll that stops at its page limit, or is rate limited after
reading at least one new reply, also saves how far it got, so the next poll or
run continues from there. Any other failed or interrupted poll records nothing
and is read again. Replies are deduplicated by the event key that dispatch uses
for replay protection, within the one ledger the operator selects.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO
from urllib.parse import urlencode

from .chat import _utc_now
from .dispatch import (
    ConsentError,
    DispatchError,
    TeamLookup,
    _state_transaction,
    _validate_token,
    default_team_lookup,
    event_key,
    validate_team_id,
)
from .inbox import (
    DEFAULT_TIMEOUT_SECONDS,
    SLACK_REPLIES_ENDPOINT,
    TOKEN_ENV_VAR,
    InboxError,
    InboxScope,
    Transport,
    _TS_RE,
    _parse_response_json,
    _validate_message,
    default_transport,
    validate_max_bytes,
    validate_timeout,
    validate_token,
)

DEFAULT_POLLS = 1
MAX_POLLS = 1440
DEFAULT_INTERVAL_SECONDS = 60.0
MIN_INTERVAL_SECONDS = 5.0
MAX_INTERVAL_SECONDS = 3600.0
DEFAULT_PAGE_SIZE = 15
MAX_PAGE_SIZE = 200
DEFAULT_MAX_PAGES = 4
MAX_PAGES = 50
DEFAULT_PAGE_BYTES = 256 * 1024
DEFAULT_PAGE_DELAY_SECONDS = 0.0
MAX_PAGE_DELAY_SECONDS = 300.0
MAX_CONSECUTIVE_FAILURES = 3
# Shortest wait before the next poll after Slack rate limits a read.
RATE_LIMIT_WAIT_SECONDS = 60.0
# Each pass re-reads this much before the saved position to catch late arrivals.
OVERLAP_SECONDS = 120

# The sanitized errors agency.inbox raises when Slack rate limits a read.
_RATE_LIMIT_ERRORS = frozenset(
    {
        "Slack HTTP error: status 429",
        "Unexpected HTTP status: 429",
        "Slack API returned error: ratelimited",
    }
)

_LAST_TS = "9999999999.999999"
_CURSOR_RE = re.compile(r"\A[\x21-\x7E]{1,512}\Z")

_WATCH_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS watch_positions (
        team_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        parent_ts TEXT NOT NULL,
        sender TEXT NOT NULL,
        start_ts TEXT NOT NULL,
        seen_ts TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (team_id, channel, parent_ts, sender))""",
    """CREATE TABLE IF NOT EXISTS watch_queue (
        event_key TEXT PRIMARY KEY,
        team_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        parent_ts TEXT NOT NULL,
        message_ts TEXT NOT NULL,
        sender TEXT NOT NULL,
        text_sha256 TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'dismissed')),
        queued_at TEXT NOT NULL,
        dismissed_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS watch_progress (
        team_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        parent_ts TEXT NOT NULL,
        sender TEXT NOT NULL,
        resume_ts TEXT,
        pass_ts TEXT,
        high_ts TEXT NOT NULL,
        PRIMARY KEY (team_id, channel, parent_ts, sender))""",
)


class WatchError(DispatchError):
    """Sanitized error raised when watching or reviewing the queue fails."""


@dataclass(frozen=True)
class WatchScope:
    """The one workspace, channel, thread, and sender a watch may read."""

    team_id: str
    channel: str
    parent_ts: str
    sender: str

    def event(self, message_ts: str) -> InboxScope:
        return InboxScope(self.channel, self.parent_ts, message_ts, self.sender)


@dataclass(frozen=True)
class QueuedEvent:
    """One reply waiting for human review; carries a text hash, never the text."""

    team_id: str
    event: InboxScope
    event_key: str
    text_sha256: str
    queued_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "event": self.event.to_dict(),
            "event_key": self.event_key,
            "text_sha256": self.text_sha256,
            "queued_at": self.queued_at,
        }


@dataclass(frozen=True)
class PollResult:
    """Outcome of one poll.

    ``skipped`` counts new messages from the pinned sender that failed the
    inbox safety rules (for example edited, or with files). ``backlog`` means
    replies remain unread and the next poll or run continues after the last one
    read; ``rate_limited`` means Slack's rate limit, not the page limit, ended
    the poll. ``error`` is set when the read failed and nothing was recorded.
    """

    poll: int
    queued: tuple[QueuedEvent, ...] = ()
    skipped: int = 0
    backlog: bool = False
    error: str | None = None
    rate_limited: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "poll": self.poll,
            "ok": self.error is None,
            "queued": [item.to_dict() for item in self.queued],
            "skipped": self.skipped,
            "backlog": self.backlog,
            "rate_limited": self.rate_limited,
            "error": self.error,
        }


@dataclass(frozen=True)
class _Position:
    """Saved read state. A pass reads to the end of the thread, over one or more polls.

    ``seen_ts`` moves only when a pass finishes. ``resume_ts`` and ``pass_ts``
    are set while a pass is unfinished: the last reply it read, and when it
    began. ``high_ts`` is the newest reply ever read, so skips count once.
    """

    start_ts: str
    seen_ts: str
    resume_ts: str | None
    pass_ts: str | None
    high_ts: str


@dataclass(frozen=True)
class _Window:
    """Metadata gathered by one poll, before anything is recorded."""

    digests: dict[str, str]
    skipped: int
    last_ts: str
    pass_ts: str
    backlog: bool
    rate_limited: bool


@dataclass(frozen=True)
class _Reader:
    """Validated settings for reading pages of the pinned thread."""

    scope: WatchScope
    token: str
    transport: Transport
    timeout: float
    max_bytes: int
    page_size: int
    max_pages: int
    page_delay: float
    sleep: Callable[[float], None]
    clock: Callable[[], float]


def _bounded_int(name: str, value: object, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise WatchError(f"{name} must be a whole number between 1 and {maximum}")
    return value


def _bounded_seconds(name: str, value: object, minimum: float, maximum: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not minimum <= value <= maximum
    ):
        raise WatchError(f"{name} must be between {minimum:g} and {maximum:g} seconds")
    return float(value)


def _validate_start(after_ts: object, parent_ts: str) -> str | None:
    if after_ts is None:
        return None
    if (
        not isinstance(after_ts, str)
        or _TS_RE.fullmatch(after_ts) is None
        or after_ts < parent_ts
    ):
        raise WatchError("after_ts must be a Slack timestamp no older than the parent")
    return after_ts


def _check_team(item: Mapping[str, Any], expected_team_id: str) -> None:
    """Refuse any present team field that is malformed or names another workspace."""
    for field in ("team", "team_id"):
        if item.get(field) is not None and not hmac.compare_digest(
            validate_team_id(item[field]), expected_team_id
        ):
            raise DispatchError("Slack workspace team ID mismatch")


def _verify_workspace(
    lookup: TeamLookup, token: str, expected_team_id: str, timeout: float, max_bytes: int
) -> None:
    try:
        actual = lookup(token, timeout, max_bytes)
    except DispatchError:
        raise
    except Exception:
        raise WatchError("Slack auth.test team verification failed") from None
    if not hmac.compare_digest(validate_team_id(actual), expected_team_id):
        raise WatchError("Slack workspace team ID mismatch")


def _overlap_start(start_ts: str, seen_ts: str) -> str:
    seconds, micros = seen_ts.split(".")
    earlier = f"{max(0, int(seconds) - OVERLAP_SECONDS):010d}.{micros}"
    return max(start_ts, earlier)


def _next_cursor(payload: Mapping[str, Any]) -> str | None:
    """Return the next page cursor, or None when this was the last page."""
    metadata = payload.get("response_metadata")
    cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
    if not cursor and not payload.get("has_more"):
        return None
    if not isinstance(cursor, str) or _CURSOR_RE.fullmatch(cursor) is None:
        raise InboxError("Rejected truncated or ambiguous Slack response")
    return cursor


def _read_page(reader: _Reader, oldest: str, cursor: str | None) -> dict[str, Any]:
    query = {
        "channel": reader.scope.channel,
        "ts": reader.scope.parent_ts,
        "oldest": oldest,
        "limit": str(reader.page_size),
    }
    if cursor is not None:
        query["cursor"] = cursor
    headers = {"Authorization": f"Bearer {reader.token}", "Accept": "application/json"}
    try:
        status, body = reader.transport(
            f"{SLACK_REPLIES_ENDPOINT}?{urlencode(query)}",
            headers,
            reader.timeout,
            reader.max_bytes,
        )
    except InboxError:
        raise
    except Exception:
        raise InboxError("Slack read failed") from None
    if len(body) > reader.max_bytes:
        raise InboxError("Response exceeded maximum byte limit")
    payload = _parse_response_json(status, body)
    _check_team(payload, reader.scope.team_id)
    return payload


def _read_window(reader: _Reader, position: _Position) -> _Window:
    """Read pages from the saved position, keeping only hashes and timestamps.

    Stops early at the page limit, or when rate limited after some progress.
    """
    scope = reader.scope
    if position.resume_ts is not None and position.pass_ts is not None:
        oldest, pass_ts = position.resume_ts, position.pass_ts
    else:
        oldest = _overlap_start(position.start_ts, position.seen_ts)
        pass_ts = f"{int(reader.clock()):010d}.000000"
    digests: dict[str, str] = {}
    skipped: set[str] = set()
    last = oldest
    ordered = True
    rate_limited = False
    cursor: str | None = None
    used_cursors: set[str] = set()

    for page in range(reader.max_pages):
        if page and reader.page_delay:
            reader.sleep(reader.page_delay)
        try:
            payload = _read_page(reader, oldest, cursor)
        except InboxError as exc:
            if last <= oldest or str(exc) not in _RATE_LIMIT_ERRORS:
                raise
            rate_limited = True
            break
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise InboxError("Missing messages list in Slack response")
        for item in messages:
            ts = item.get("ts") if isinstance(item, dict) else None
            if not isinstance(ts, str) or _TS_RE.fullmatch(ts) is None:
                raise InboxError("Rejected malformed item in Slack response")
            if ts <= position.start_ts:
                continue  # The parent, which Slack always includes, or before the start.
            ordered = ordered and ts >= last
            last = max(last, ts)
            if item.get("user") != scope.sender:
                continue
            _check_team(item, scope.team_id)
            try:
                text = _validate_message(item, scope.event(ts))
                digests.setdefault(ts, hashlib.sha256(text.encode("utf-8")).hexdigest())
            except (InboxError, UnicodeEncodeError):
                if ts > position.high_ts:
                    skipped.add(ts)
        cursor = _next_cursor(payload)
        if cursor is None:
            break
        if cursor in used_cursors:
            raise InboxError("Slack repeated a page cursor")
        used_cursors.add(cursor)

    backlog = cursor is not None
    if backlog and not ordered:
        # Resuming after the newest reply read would skip older unread ones.
        raise InboxError(
            "Slack returned replies out of order; increase --max-pages or --page-size "
            "to read them in one poll"
        )
    if backlog and last <= oldest:
        raise InboxError(
            "page limit reached before any new reply; increase --max-pages or --page-size"
        )
    return _Window(digests, len(skipped), last, pass_ts, backlog, rate_limited)


def _ensure_watch_schema(conn: sqlite3.Connection) -> None:
    for statement in _WATCH_SCHEMA_SQL:
        conn.execute(statement)


def _position_key(scope: WatchScope) -> tuple[str, str, str, str]:
    return scope.team_id, scope.channel, scope.parent_ts, scope.sender


def _select_position(conn: sqlite3.Connection, scope: WatchScope) -> _Position | None:
    row = conn.execute(
        "SELECT start_ts, seen_ts, resume_ts, pass_ts, coalesce(high_ts, seen_ts) "
        "FROM watch_positions "
        "LEFT JOIN watch_progress USING (team_id, channel, parent_ts, sender) "
        "WHERE team_id = ? AND channel = ? AND parent_ts = ? AND sender = ?",
        _position_key(scope),
    ).fetchone()
    return None if row is None else _Position(*row)


def _load_position(
    state_db: str | Path, scope: WatchScope, after_ts: str | None
) -> _Position:
    """Return the saved position, creating it on the first watch."""
    with _state_transaction(state_db) as conn:
        _ensure_watch_schema(conn)
        position = _select_position(conn, scope)
        if position is not None:
            if after_ts is not None and after_ts != position.start_ts:
                raise WatchError(
                    "this watch already started from a different after_ts; "
                    "omit it to resume from the saved position"
                )
            return position
        start_ts = after_ts if after_ts is not None else scope.parent_ts
        conn.execute(
            "INSERT INTO watch_positions "
            "(team_id, channel, parent_ts, sender, start_ts, seen_ts, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*_position_key(scope), start_ts, start_ts, _utc_now()),
        )
        return _Position(start_ts, start_ts, None, None, start_ts)


def _record_window(
    state_db: str | Path, scope: WatchScope, window: _Window
) -> tuple[tuple[QueuedEvent, ...], _Position]:
    """Queue unseen events and save read progress in one transaction.

    While a backlog remains, only the resume point moves. A finished pass moves
    ``seen_ts``, but never past the time the pass began: a reply that arrived
    late behind a long pass then still falls inside the next overlap.
    """
    now = _utc_now()
    queued: list[QueuedEvent] = []
    with _state_transaction(state_db) as conn:
        _ensure_watch_schema(conn)
        for ts, digest in sorted(window.digests.items()):
            item = QueuedEvent(scope.team_id, scope.event(ts), event_key(scope.event(ts)), digest, now)
            inserted = conn.execute(
                "INSERT INTO watch_queue (event_key, team_id, channel, parent_ts, "
                "message_ts, sender, text_sha256, status, queued_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?) "
                "ON CONFLICT(event_key) DO NOTHING",
                (
                    item.event_key, scope.team_id, scope.channel, scope.parent_ts,
                    ts, scope.sender, digest, now,
                ),
            )
            if inserted.rowcount == 1:
                queued.append(item)
        if not window.backlog:
            conn.execute(
                "UPDATE watch_positions SET seen_ts = max(seen_ts, ?), updated_at = ? "
                "WHERE team_id = ? AND channel = ? AND parent_ts = ? AND sender = ?",
                (min(window.last_ts, window.pass_ts), now, *_position_key(scope)),
            )
        conn.execute(
            "INSERT INTO watch_progress "
            "(team_id, channel, parent_ts, sender, resume_ts, pass_ts, high_ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(team_id, channel, parent_ts, sender) DO UPDATE SET "
            "resume_ts = excluded.resume_ts, pass_ts = excluded.pass_ts, "
            "high_ts = max(high_ts, excluded.high_ts)",
            (
                *_position_key(scope),
                window.last_ts if window.backlog else None,
                window.pass_ts if window.backlog else None,
                window.last_ts,
            ),
        )
        position = _select_position(conn, scope)
        if position is None:
            raise WatchError("the saved watch position is missing; nothing was recorded")
    return tuple(queued), position


def watch_thread(
    *,
    scope: WatchScope,
    token: str,
    state_db: str | Path,
    approve_read: bool = False,
    after_ts: str | None = None,
    polls: int = DEFAULT_POLLS,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_PAGE_BYTES,
    page_delay: float = DEFAULT_PAGE_DELAY_SECONDS,
    transport: Transport | None = None,
    team_lookup: TeamLookup | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    on_poll: Callable[[PollResult], None] | None = None,
) -> list[PollResult]:
    """Poll one pinned thread a bounded number of times and queue replies for review.

    ``approve_read=True`` is consent to every read in this one bounded run; it
    does not cover later runs, fetching text for review, or dispatching.

    The token's workspace is confirmed once, before the ledger is touched or
    the thread is read. A workspace mismatch or ledger failure stops the run at
    once. A failed Slack read is retried on the next poll, but the run raises
    WatchError after three consecutive failures or when the last poll fails.

    ``page_delay`` spaces the page requests. After a rate limit the next poll
    waits at least RATE_LIMIT_WAIT_SECONDS. A rate-limited poll that already
    read new replies keeps them and does not count as a failure.
    """
    if approve_read is not True:
        raise ConsentError("explicit read consent is required before watching Slack")

    team_id = validate_team_id(scope.team_id)
    event_key(scope.event(_LAST_TS))  # Reuses the dispatch scope checks.
    start = _validate_start(after_ts, scope.parent_ts)
    poll_count = _bounded_int("polls", polls, MAX_POLLS)
    delay = _bounded_seconds("page_delay", page_delay, 0.0, MAX_PAGE_DELAY_SECONDS)
    wait = max(
        delay, _bounded_seconds("interval", interval, MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS)
    )
    _validate_token(token)
    try:
        reader = _Reader(
            scope=scope,
            token=validate_token(token),
            transport=transport if transport is not None else default_transport,
            timeout=validate_timeout(timeout),
            max_bytes=validate_max_bytes(max_bytes),
            page_size=_bounded_int("page_size", page_size, MAX_PAGE_SIZE),
            max_pages=_bounded_int("max_pages", max_pages, MAX_PAGES),
            page_delay=delay,
            sleep=sleep,
            clock=clock,
        )
    except InboxError as exc:
        raise WatchError(str(exc)) from None

    _verify_workspace(
        team_lookup if team_lookup is not None else default_team_lookup,
        token,
        team_id,
        reader.timeout,
        reader.max_bytes,
    )
    position = _load_position(state_db, scope, start)

    results: list[PollResult] = []
    failures = 0
    for number in range(1, poll_count + 1):
        try:
            window = _read_window(reader, position)
        except InboxError as exc:
            failures += 1
            error = str(exc)
            result = PollResult(
                poll=number, error=error, rate_limited=error in _RATE_LIMIT_ERRORS
            )
        else:
            failures = 0
            queued, position = _record_window(state_db, scope, window)
            result = PollResult(
                number, queued, window.skipped, window.backlog, rate_limited=window.rate_limited
            )
        results.append(result)
        if on_poll is not None:
            on_poll(result)
        if result.error is not None and (
            failures >= MAX_CONSECUTIVE_FAILURES or number == poll_count
        ):
            raise WatchError(
                f"watch stopped after a failed read: {result.error}; "
                "events already queued are kept"
            )
        if number < poll_count:
            sleep(max(wait, RATE_LIMIT_WAIT_SECONDS) if result.rate_limited else wait)
    return results


def _require_ledger(state_db: str | Path) -> None:
    if not os.path.lexists(os.path.abspath(os.fspath(state_db))):
        raise WatchError("state database was not found; nothing was created")


def pending_events(state_db: str | Path) -> list[QueuedEvent]:
    """List queued events that were neither dismissed nor claimed by dispatch."""
    _require_ledger(state_db)
    with _state_transaction(state_db) as conn:
        _ensure_watch_schema(conn)
        rows = conn.execute(
            "SELECT team_id, channel, parent_ts, message_ts, sender, event_key, "
            "text_sha256, queued_at FROM watch_queue "
            "WHERE status = 'pending' "
            "AND event_key NOT IN (SELECT event_key FROM event_claims) "
            "ORDER BY message_ts, event_key"
        ).fetchall()
    return [
        QueuedEvent(row[0], InboxScope(row[1], row[2], row[3], row[4]), row[5], row[6], row[7])
        for row in rows
    ]


def dismiss_event(state_db: str | Path, event: InboxScope) -> str:
    """Mark one pending event as reviewed with no action; return its event key."""
    key = event_key(event)
    _require_ledger(state_db)
    with _state_transaction(state_db) as conn:
        _ensure_watch_schema(conn)
        updated = conn.execute(
            "UPDATE watch_queue SET status = 'dismissed', dismissed_at = ? "
            "WHERE event_key = ? AND status = 'pending' "
            "AND event_key NOT IN (SELECT event_key FROM event_claims)",
            (_utc_now(), key),
        )
        if updated.rowcount != 1:
            raise WatchError("event is not pending review; nothing was dismissed")
    return key


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.watch",
        description=(
            "Bounded read-only Slack thread watcher that queues replies for human "
            "review. Never posts, dispatches, or stores message text."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser(
        "run", help="Poll one pinned thread (requires --read and --approve-read)."
    )
    run.add_argument("--read", action="store_true", help="Required explicit read-only mode flag.")
    run.add_argument(
        "--approve-read",
        action="store_true",
        help="Required human consent to every read in this bounded run.",
    )
    run.add_argument("--team-id", required=True, help="Expected Slack workspace team ID.")
    run.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    run.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    run.add_argument("--sender", required=True, help="Exact allowed sender user ID.")
    run.add_argument("--state-db", required=True, help="Private dispatch state ledger path.")
    run.add_argument(
        "--after-ts",
        help="First watch only: ignore replies up to this ts (default: the parent).",
    )
    run.add_argument("--polls", type=int, default=DEFAULT_POLLS, help=f"Polls to make (1..{MAX_POLLS}).")
    run.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Seconds between polls ({MIN_INTERVAL_SECONDS:g}..{MAX_INTERVAL_SECONDS:g}).",
    )
    run.add_argument(
        "--page-size", type=int, default=DEFAULT_PAGE_SIZE, help=f"Replies per page (1..{MAX_PAGE_SIZE})."
    )
    run.add_argument(
        "--max-pages", type=int, default=DEFAULT_MAX_PAGES, help=f"Pages per poll (1..{MAX_PAGES})."
    )
    run.add_argument(
        "--page-delay",
        type=float,
        default=DEFAULT_PAGE_DELAY_SECONDS,
        help=f"Seconds between page requests (0..{MAX_PAGE_DELAY_SECONDS:g}).",
    )
    run.add_argument(
        "--max-bytes", type=int, default=DEFAULT_PAGE_BYTES, help="Maximum bytes per Slack response."
    )

    pending = commands.add_parser("pending", help="List events awaiting review (no network).")
    pending.add_argument("--state-db", required=True, help="Existing state ledger path.")

    dismiss = commands.add_parser(
        "dismiss", help="Mark one event reviewed with no action (no network)."
    )
    dismiss.add_argument("--state-db", required=True, help="Existing state ledger path.")
    dismiss.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    dismiss.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    dismiss.add_argument("--message-ts", required=True, help="Exact reply message ts.")
    dismiss.add_argument("--sender", required=True, help="Exact sender user ID.")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    team_lookup: TeamLookup | None = None,
    sleep: Callable[[float], None] = time.sleep,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint; prints one JSON line per successful poll."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    environ = env if env is not None else os.environ

    try:
        with redirect_stdout(out), redirect_stderr(err):
            args = _build_parser().parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    def emit(data: Mapping[str, Any]) -> None:
        out.write(json.dumps(data, sort_keys=True) + "\n")
        out.flush()

    def report(result: PollResult) -> None:
        if result.error is not None:
            err.write(f"warning: poll {result.poll} failed: {result.error}\n")
            return
        emit(result.to_dict())
        if result.rate_limited:
            err.write(
                "warning: Slack rate limited this poll; replies already read are kept and "
                "the next poll or run continues from there; consider --page-delay\n"
            )
        elif result.backlog:
            err.write(
                "warning: more replies remain; the next poll or run continues from there; "
                "increase --max-pages or --page-size to catch up faster\n"
            )

    try:
        if args.command == "pending":
            emit({"pending": [item.to_dict() for item in pending_events(args.state_db)]})
            return 0

        if args.command == "dismiss":
            event = InboxScope(args.channel, args.parent_ts, args.message_ts, args.sender)
            emit({"ok": True, "dismissed": dismiss_event(args.state_db, event)})
            return 0

        if not args.read or not args.approve_read:
            err.write("error: both --read and --approve-read are required\n")
            return 2
        token = environ.get(TOKEN_ENV_VAR, "")
        if not token.strip():
            err.write(f"error: {TOKEN_ENV_VAR} is not set\n")
            return 2
        watch_thread(
            scope=WatchScope(args.team_id, args.channel, args.parent_ts, args.sender),
            token=token,
            state_db=args.state_db,
            approve_read=True,
            after_ts=args.after_ts,
            polls=args.polls,
            interval=args.interval,
            page_size=args.page_size,
            max_pages=args.max_pages,
            max_bytes=args.max_bytes,
            page_delay=args.page_delay,
            transport=transport,
            team_lookup=team_lookup,
            sleep=sleep,
            on_poll=report,
        )
    except DispatchError as exc:
        err.write(f"error: {exc}\n")
        return 1
    except KeyboardInterrupt:
        err.write("stopped; events already queued are kept\n")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
