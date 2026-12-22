"""Offline synthetic tests for agency.watch."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from agency import dispatch, watch
from agency.inbox import SLACK_REPLIES_ENDPOINT, TOKEN_ENV_VAR, InboxError, InboxScope

TEAM = "T01234567"
CHANNEL = "C01234567"
SENDER = "U01234567"
OTHER_SENDER = "U99999999"
PARENT = "1700000000.000100"
TOKEN = "test-watch-fixture"


def _ts(offset: int) -> str:
    return f"{1700000000 + offset}.000200"


def _message(offset: int, text: str = "Review this release note", **overrides: Any) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "message",
        "user": SENDER,
        "text": text,
        "ts": _ts(offset),
        "thread_ts": PARENT,
    }
    message.update(overrides)
    return message


class FakeSlack:
    """In-memory thread honoring the query parameters the watcher and fetch use."""

    def __init__(self, *messages: dict[str, Any], envelope: dict[str, Any] | None = None) -> None:
        self.messages = list(messages)
        self.envelope = envelope or {}
        self.queries: list[dict[str, str]] = []
        self.headers: list[dict[str, str]] = []
        self.failures: list[Exception | None] = []

    def __call__(
        self, url: str, headers: dict[str, str], timeout: float, max_bytes: int
    ) -> tuple[int, bytes]:
        parsed = urlparse(url)
        assert url.startswith(SLACK_REPLIES_ENDPOINT + "?")
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        self.queries.append(query)
        self.headers.append(dict(headers))
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure

        inclusive = query.get("inclusive") == "true"
        oldest = query["oldest"]
        latest = query.get("latest", "9999999999.999999")
        window = [
            item
            for item in sorted(self.messages, key=lambda item: item["ts"])
            if (oldest < item["ts"] < latest)
            or (inclusive and item["ts"] in (oldest, latest))
        ]
        start = int(query.get("cursor", "page-0").split("-")[1])
        end = start + int(query["limit"])
        parent = {"type": "message", "user": OTHER_SENDER, "text": "Start", "ts": PARENT, "thread_ts": PARENT}
        payload: dict[str, Any] = {"ok": True, "messages": [parent, *window[start:end]]}
        if end < len(window):
            payload["has_more"] = True
            payload["response_metadata"] = {"next_cursor": f"page-{end}"}
        payload.update(self.envelope)
        return 200, json.dumps(payload).encode("utf-8")


class WatchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-watch-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "state" / "dispatch.sqlite3"
        self.scope = watch.WatchScope(TEAM, CHANNEL, PARENT, SENDER)
        self.sleeps: list[float] = []
        self.lookups = 0

    def _lookup(self, token: str, timeout: float, max_bytes: int) -> str:
        self.lookups += 1
        return TEAM

    def _watch(self, slack: Any, **overrides: Any) -> list[watch.PollResult]:
        options: dict[str, Any] = {
            "scope": self.scope,
            "token": TOKEN,
            "state_db": self.db,
            "approve_read": True,
            "transport": slack,
            "team_lookup": self._lookup,
            "sleep": self.sleeps.append,
        }
        options.update(overrides)
        return watch.watch_thread(**options)

    def _pending_ts(self) -> list[str]:
        return [item.event.message_ts for item in watch.pending_events(self.db)]

    def _event(self, offset: int) -> InboxScope:
        return InboxScope(CHANNEL, PARENT, _ts(offset), SENDER)


class ConsentAndValidationTests(WatchTestCase):
    def test_exact_read_consent_is_required_before_any_access(self) -> None:
        for consent in (False, None, 1, "true", [True]):
            with self.subTest(consent=consent):
                slack = FakeSlack(_message(1))
                with self.assertRaises(dispatch.ConsentError):
                    self._watch(slack, approve_read=consent)
                self.assertEqual(slack.queries, [])
                self.assertEqual(self.lookups, 0)
                self.assertFalse(self.db.exists())

    def test_invalid_scope_is_refused_before_any_access(self) -> None:
        cases = (
            watch.WatchScope("bad", CHANNEL, PARENT, SENDER),
            watch.WatchScope(TEAM, "bad", PARENT, SENDER),
            watch.WatchScope(TEAM, CHANNEL, "1700000000", SENDER),
            watch.WatchScope(TEAM, CHANNEL, PARENT, "bad"),
            watch.WatchScope(TEAM, CHANNEL, PARENT, SENDER + "\n"),
        )
        for scope in cases:
            with self.subTest(scope=scope):
                slack = FakeSlack(_message(1))
                with self.assertRaises(dispatch.DispatchError):
                    self._watch(slack, scope=scope)
                self.assertEqual((slack.queries, self.lookups), ([], 0))
                self.assertFalse(self.db.exists())

    def test_unbounded_or_malformed_limits_are_refused(self) -> None:
        cases = (
            {"polls": 0},
            {"polls": True},
            {"polls": watch.MAX_POLLS + 1},
            {"interval": 0},
            {"interval": float("nan")},
            {"interval": float("inf")},
            {"interval": True},
            {"interval": watch.MAX_INTERVAL_SECONDS + 1},
            {"page_size": 0},
            {"page_size": watch.MAX_PAGE_SIZE + 1},
            {"max_pages": 0},
            {"max_pages": watch.MAX_PAGES + 1},
            {"timeout": 0},
            {"max_bytes": 0},
            {"after_ts": "yesterday"},
            {"after_ts": "1600000000.000000"},
        )
        for options in cases:
            with self.subTest(options=options):
                slack = FakeSlack(_message(1))
                with self.assertRaises(dispatch.DispatchError):
                    self._watch(slack, **options)
                self.assertEqual((slack.queries, self.lookups), ([], 0))

    def test_malformed_token_is_refused_without_echo(self) -> None:
        for token in ("", "test-watch fixture", "test-watch\r\nX-Injected: 1"):
            with self.subTest(token=token):
                slack = FakeSlack(_message(1))
                with self.assertRaises(dispatch.DispatchError) as ctx:
                    self._watch(slack, token=token)
                self.assertNotIn("test-watch", str(ctx.exception))
                self.assertEqual((slack.queries, self.lookups), ([], 0))


class ScopeTests(WatchTestCase):
    def test_workspace_mismatch_stops_before_reading_the_thread(self) -> None:
        slack = FakeSlack(_message(1))
        with self.assertRaises(dispatch.DispatchError):
            self._watch(slack, team_lookup=lambda *_args: "T99999999")
        self.assertEqual(slack.queries, [])
        self.assertFalse(self.db.exists())

    def test_failed_workspace_lookup_is_sanitized(self) -> None:
        def broken(*_args: Any) -> str:
            raise RuntimeError("RAW_DETAIL " + TOKEN)

        with self.assertRaises(dispatch.DispatchError) as ctx:
            self._watch(FakeSlack(), team_lookup=broken)
        self.assertNotIn("RAW_DETAIL", str(ctx.exception))
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_foreign_team_in_response_stops_immediately_and_queues_nothing(self) -> None:
        cases = (
            FakeSlack(_message(1), envelope={"team": "T99999999"}),
            FakeSlack(_message(1, team="T99999999")),
            FakeSlack(_message(1, team_id="not-a-team")),
        )
        for slack in cases:
            with self.subTest(messages=slack.messages, envelope=slack.envelope):
                with self.assertRaises(dispatch.DispatchError):
                    self._watch(slack, polls=3)
                self.assertEqual(len(slack.queries), 1)
                self.assertEqual(self._pending_ts(), [])

    def test_only_the_pinned_sender_is_queued(self) -> None:
        slack = FakeSlack(
            _message(1, user=OTHER_SENDER, team="T99999999"),
            _message(2),
            _message(3, user=None),
        )
        result = self._watch(slack)[0]
        self.assertEqual([item.event for item in result.queued], [self._event(2)])
        self.assertEqual(result.skipped, 0)
        self.assertEqual(slack.queries[0]["channel"], CHANNEL)
        self.assertEqual(slack.queries[0]["ts"], PARENT)
        self.assertEqual(slack.headers[0]["Authorization"], f"Bearer {TOKEN}")

    def test_unsafe_sender_messages_are_counted_but_not_queued(self) -> None:
        slack = FakeSlack(
            _message(1, bot_id="B01234567"),
            _message(2, edited={"user": SENDER, "ts": _ts(3)}),
            _message(3, files=[{"id": "F01234567"}]),
            _message(4, thread_ts="1700000099.000100"),
            _message(5, channel="C99999999"),
            _message(6, text="  "),
            _message(7, text="\ud800"),
        )
        result = self._watch(slack)[0]
        self.assertEqual(result.queued, ())
        self.assertEqual(result.skipped, 7)
        self.assertEqual(self._pending_ts(), [])
        # Already-seen messages are not reported as skipped a second time.
        self.assertEqual(self._watch(slack)[0].skipped, 0)


class DurabilityTests(WatchTestCase):
    def test_restart_and_repeat_polls_queue_each_message_once(self) -> None:
        slack = FakeSlack(_message(1), _message(2))
        first = self._watch(slack, polls=2)
        self.assertEqual([len(result.queued) for result in first], [2, 0])
        slack.messages.append(_message(3))
        second = self._watch(slack)
        self.assertEqual([item.event.message_ts for item in second[0].queued], [_ts(3)])
        self.assertEqual(self._pending_ts(), [_ts(1), _ts(2), _ts(3)])

    def test_resume_reads_a_bounded_overlap_and_catches_late_messages(self) -> None:
        slack = FakeSlack(_message(1), _message(1000))
        self._watch(slack)
        slack.messages.append(_message(990, text="Arrived late"))
        self.assertEqual(
            [item.event.message_ts for item in self._watch(slack)[0].queued], [_ts(990)]
        )
        self.assertEqual(slack.queries[-1]["oldest"], _ts(1000 - watch.OVERLAP_SECONDS))

    def test_after_ts_sets_a_fixed_start_and_resume_must_agree(self) -> None:
        slack = FakeSlack(_message(1), _message(5), _message(6))
        self._watch(slack, after_ts=_ts(5))
        self.assertEqual(self._pending_ts(), [_ts(6)])
        self._watch(slack, after_ts=_ts(5))
        self._watch(slack)
        self.assertEqual(self._pending_ts(), [_ts(6)])
        with self.assertRaises(watch.WatchError):
            self._watch(slack, after_ts=_ts(4))

    def test_failure_partway_through_pages_records_nothing_and_recovers(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 5)))
        slack.failures = [None, InboxError("Slack network request failed")]
        with self.assertRaises(watch.WatchError):
            self._watch(slack, page_size=2)
        self.assertEqual(self._pending_ts(), [])
        self.assertEqual(len(self._watch(slack, page_size=2)[0].queued), 4)

    def test_ledger_failure_does_not_advance_past_unqueued_messages(self) -> None:
        slack = FakeSlack(_message(1))
        with patch.object(watch, "_record_window", side_effect=dispatch.DispatchError("ledger")):
            with self.assertRaises(dispatch.DispatchError):
                self._watch(slack)
        self.assertEqual(len(self._watch(slack)[0].queued), 1)

    def test_backlog_is_reported_and_the_next_run_continues(self) -> None:
        slack = FakeSlack(*(_message(offset * 1000) for offset in range(1, 6)))
        result = self._watch(slack, page_size=2, max_pages=1)[0]
        self.assertTrue(result.backlog)
        self.assertEqual(len(result.queued), 2)
        self.assertEqual(len(slack.queries), 1)
        result = self._watch(slack, page_size=2, max_pages=3)[0]
        self.assertFalse(result.backlog)
        self.assertEqual(len(result.queued), 3)

    def test_raw_text_and_token_never_reach_disk_or_results(self) -> None:
        text = "SYNTHETIC_PRIVATE_TEXT"
        results = self._watch(FakeSlack(_message(1, text=text)))
        rendered = json.dumps([result.to_dict() for result in results])
        self.assertNotIn(text, rendered)
        self.assertIn(hashlib.sha256(text.encode()).hexdigest(), rendered)
        for path in self.db.parent.iterdir():
            data = path.read_bytes()
            self.assertNotIn(text.encode(), data)
            self.assertNotIn(TOKEN.encode(), data)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "POSIX permission check")
    def test_non_private_ledger_is_refused_before_reading_the_thread(self) -> None:
        shared = self.root / "shared.sqlite3"
        shared.touch()
        shared.chmod(0o644)
        slack = FakeSlack(_message(1))
        with self.assertRaises(dispatch.DispatchError):
            self._watch(slack, state_db=shared)
        self.assertEqual(slack.queries, [])


class PollingTests(WatchTestCase):
    def test_polls_and_sleeps_are_bounded(self) -> None:
        slack = FakeSlack()
        results = self._watch(slack, polls=3, interval=30)
        self.assertEqual([result.poll for result in results], [1, 2, 3])
        self.assertEqual(self.sleeps, [30, 30])
        self.assertEqual(self.lookups, 1)

    def test_transient_failure_is_reported_then_retried(self) -> None:
        slack = FakeSlack(_message(1))
        slack.failures = [RuntimeError("RAW_DETAIL " + TOKEN), None]
        seen: list[watch.PollResult] = []
        results = self._watch(slack, polls=2, on_poll=seen.append)
        self.assertEqual(results, seen)
        self.assertIsNotNone(results[0].error)
        self.assertNotIn("RAW_DETAIL", str(results[0].error))
        self.assertIsNone(results[1].error)
        self.assertEqual(len(results[1].queued), 1)

    def test_repeated_or_final_failure_is_not_success(self) -> None:
        slack = FakeSlack()
        slack.failures = [InboxError("Slack HTTP error: status 429")] * 10
        with self.assertRaises(watch.WatchError):
            self._watch(slack, polls=10)
        self.assertEqual(len(slack.queries), watch.MAX_CONSECUTIVE_FAILURES)

        slack = FakeSlack()
        slack.failures = [None, InboxError("Slack network request failed")]
        with self.assertRaises(watch.WatchError):
            self._watch(slack, polls=2)

    def test_malformed_pages_fail_closed(self) -> None:
        envelopes = (
            {"messages": None},
            {"messages": ["unexpected"]},
            {"messages": [{"ts": "bad", "user": SENDER}]},
            {"has_more": True},
            {"has_more": True, "response_metadata": {"next_cursor": "bad\ncursor"}},
            {"has_more": True, "response_metadata": {"next_cursor": "page-0"}},
            {"ok": False, "error": "channel_not_found"},
        )
        for envelope in envelopes:
            with self.subTest(envelope=envelope):
                with self.assertRaises(watch.WatchError):
                    self._watch(FakeSlack(_message(1), envelope=envelope))
                self.assertEqual(self._pending_ts(), [])

    def test_oversized_response_is_refused(self) -> None:
        with self.assertRaises(watch.WatchError):
            self._watch(FakeSlack(_message(1, text="x" * 512)), max_bytes=128)


class ReviewQueueTests(WatchTestCase):
    def test_queued_event_feeds_existing_fetch_and_claim_flow(self) -> None:
        slack = FakeSlack(_message(1))
        self._watch(slack)
        item = watch.pending_events(self.db)[0]
        review = dispatch.fetch_for_review(
            scope=item.event,
            token=TOKEN,
            approve_read=True,
            expected_team_id=item.team_id,
            transport=slack,
            team_lookup=self._lookup,
        )
        self.assertEqual(review.event_key, item.event_key)
        self.assertEqual(review.text_sha256, item.text_sha256)

        dispatch._claim_event(
            self.db, key=item.event_key, host="worker-a", provider="claude", approval_digest="0" * 64
        )
        self.assertEqual(watch.pending_events(self.db), [])

    def test_watching_never_claims_or_dispatches(self) -> None:
        with patch.object(dispatch, "run_remote", side_effect=AssertionError("no model sends")):
            self._watch(FakeSlack(_message(1)))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM event_claims").fetchone()[0], 0)

    def test_dismissed_event_stays_dismissed_after_another_poll(self) -> None:
        slack = FakeSlack(_message(1))
        self._watch(slack)
        watch.dismiss_event(self.db, self._event(1))
        self.assertEqual(self._pending_ts(), [])
        self.assertEqual(self._watch(slack)[0].queued, ())
        self.assertEqual(self._pending_ts(), [])
        for offset in (1, 2):
            with self.subTest(offset=offset), self.assertRaises(watch.WatchError):
                watch.dismiss_event(self.db, self._event(offset))

    def test_missing_ledger_is_an_error_and_is_not_created(self) -> None:
        with self.assertRaises(watch.WatchError):
            watch.pending_events(self.db)
        with self.assertRaises(watch.WatchError):
            watch.dismiss_event(self.db, self._event(1))
        self.assertFalse(self.db.parent.exists())


class WatchCliTests(WatchTestCase):
    def _main(self, *argv: str, slack: Any = None, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = watch.main(
            list(argv),
            env={TOKEN_ENV_VAR: TOKEN} if env is None else env,
            transport=slack,
            team_lookup=self._lookup,
            sleep=self.sleeps.append,
            stdout=out,
            stderr=err,
        )
        return code, out.getvalue(), err.getvalue()

    def _run_args(self, *extra: str) -> list[str]:
        return [
            "run", "--team-id", TEAM, "--channel", CHANNEL, "--parent-ts", PARENT,
            "--sender", SENDER, "--state-db", str(self.db), *extra,
        ]

    def test_run_requires_both_consent_flags_and_token(self) -> None:
        consent = ("--read", "--approve-read")
        for extra in ((), consent[:1], consent[1:]):
            with self.subTest(extra=extra):
                slack = FakeSlack(_message(1))
                self.assertEqual(self._main(*self._run_args(*extra), slack=slack)[0], 2)
                self.assertEqual(slack.queries, [])
        code, _out, err = self._main(*self._run_args(*consent), slack=FakeSlack(), env={})
        self.assertEqual(code, 2)
        self.assertIn(TOKEN_ENV_VAR, err)

    def test_nonconsented_run_makes_no_connection_or_subprocess(self) -> None:
        forbidden = AssertionError("external access is forbidden")
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(socket, "create_connection", side_effect=forbidden),
            patch.object(subprocess, "Popen", side_effect=forbidden),
        ):
            self.assertEqual(self._main(*self._run_args(), env={})[0], 2)
        self.assertFalse(self.db.exists())

    def test_run_pending_and_dismiss_round_trip(self) -> None:
        text = "SYNTHETIC_PRIVATE_TEXT"
        code, out, err = self._main(
            *self._run_args("--read", "--approve-read", "--polls", "2", "--interval", "30"),
            slack=FakeSlack(_message(1, text=text)),
        )
        self.assertEqual((code, err), (0, ""))
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([len(line["queued"]) for line in lines], [1, 0])
        self.assertNotIn(text, out)

        code, out, _err = self._main("pending", "--state-db", str(self.db), env={})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["pending"][0]["event"]["message_ts"], _ts(1))

        dismiss = (
            "dismiss", "--state-db", str(self.db), "--channel", CHANNEL,
            "--parent-ts", PARENT, "--message-ts", _ts(1), "--sender", SENDER,
        )
        self.assertEqual(self._main(*dismiss, env={})[0], 0)
        self.assertEqual(self._main(*dismiss, env={})[0], 1)
        self.assertEqual(json.loads(self._main("pending", "--state-db", str(self.db))[1])["pending"], [])

    def test_run_failure_and_backlog_are_reported_on_stderr(self) -> None:
        slack = FakeSlack()
        slack.failures = [InboxError("Slack network request failed")]
        code, out, err = self._main(*self._run_args("--read", "--approve-read"), slack=slack)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Slack network request failed", err)

        code, out, err = self._main(
            *self._run_args("--read", "--approve-read", "--page-size", "1", "--max-pages", "1"),
            slack=FakeSlack(_message(1), _message(2)),
        )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["backlog"])
        self.assertIn("--max-pages", err)

    def test_interrupt_exits_cleanly_and_keeps_the_queue(self) -> None:
        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        out, err = io.StringIO(), io.StringIO()
        code = watch.main(
            self._run_args("--read", "--approve-read", "--polls", "2"),
            env={TOKEN_ENV_VAR: TOKEN},
            transport=FakeSlack(_message(1)),
            team_lookup=self._lookup,
            sleep=interrupt,
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 130)
        self.assertEqual(self._pending_ts(), [_ts(1)])


if __name__ == "__main__":
    unittest.main()
