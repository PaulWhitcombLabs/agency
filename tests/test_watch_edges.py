"""Synthetic edge regressions for agency.watch pagination, restart, and privacy."""

from __future__ import annotations

import contextlib
import gc
import io
import json
import sqlite3
import sys
import unittest
import warnings
from email.message import Message
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from agency import inbox, watch
from agency.inbox import MAX_INTEGER_DIGITS, TOKEN_ENV_VAR, InboxError

try:
    from . import test_watch as slack_fixture
except ImportError:  # discovery started inside tests/
    import test_watch as slack_fixture

CHANNEL = slack_fixture.CHANNEL
PARENT = slack_fixture.PARENT
SENDER = slack_fixture.SENDER
TEAM = slack_fixture.TEAM
TOKEN = slack_fixture.TOKEN
FakeSlack = slack_fixture.FakeSlack
WatchTestCase = slack_fixture.WatchTestCase
_message = slack_fixture._message
_ts = slack_fixture._ts

_DIGIT_LIMIT = getattr(sys, "get_int_max_str_digits", lambda: 0)()


class PaginationRestartTests(WatchTestCase):
    def _seen_ts(self) -> str:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT seen_ts FROM watch_positions").fetchone()[0]

    def test_position_is_held_until_the_backlog_clears_across_restarts(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 6)))
        self.assertTrue(self._watch(slack, page_size=2, max_pages=2)[0].backlog)
        self.assertEqual(self._seen_ts(), PARENT)
        result = self._watch(slack, page_size=2, max_pages=2)[0]
        self.assertFalse(result.backlog)
        self.assertEqual([item.event.message_ts for item in result.queued], [_ts(5)])
        self.assertEqual(self._seen_ts(), _ts(5))

    def test_restart_resumes_by_timestamp_without_a_saved_cursor(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 6)))
        self._watch(slack, page_size=2, max_pages=2)
        self._watch(slack, page_size=2, max_pages=2)
        self.assertEqual(
            [(query["oldest"], query.get("cursor")) for query in slack.queries],
            [(PARENT, None), (PARENT, "page-2"), (_ts(4), None)],
        )

    def test_long_backlog_drains_in_one_run_with_bounded_polls(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 21)))
        results = self._watch(slack, page_size=2, max_pages=1, polls=10)
        self.assertEqual([len(result.queued) for result in results], [2] * 10)
        self.assertEqual([result.backlog for result in results], [True] * 9 + [False])
        self.assertEqual(len(slack.queries), 10)
        self.assertEqual(self._pending_ts(), [_ts(offset) for offset in range(1, 21)])

    def test_new_reply_behind_a_full_overlap_window_is_reached(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1001, 1005)))
        self._watch(slack)
        slack.messages.append(_message(1005))
        results = [self._watch(slack, page_size=2, max_pages=1)[0] for _restart in range(3)]
        self.assertEqual([result.backlog for result in results], [True, True, False])
        self.assertEqual([len(result.queued) for result in results], [0, 0, 1])
        self.assertIn(_ts(1005), self._pending_ts())
        self.assertEqual(self._seen_ts(), _ts(1005))

    def test_skipped_reply_is_counted_once_while_backlog_remains(self) -> None:
        slack = FakeSlack(_message(1, edited={"ts": _ts(9)}), _message(2), _message(3))
        counts = [self._watch(slack, page_size=2, max_pages=1)[0].skipped for _ in range(3)]
        self.assertEqual(counts, [1, 0, 0])

    def test_late_reply_during_a_long_catch_up_is_not_lost(self) -> None:
        base = int(PARENT.split(".")[0])
        late = f"{base + 1}.500000"
        slack = FakeSlack(*(_message(offset) for offset in range(1, 4)))
        first = self._watch(slack, page_size=2, max_pages=1, clock=lambda: base + 10)[0]
        self.assertTrue(first.backlog)
        # This arrives behind the resume mark, and the catch-up ends much later.
        slack.messages += [_message(1, ts=late), _message(500)]
        self.assertFalse(self._watch(slack, clock=lambda: base + 500)[0].backlog)
        self.assertNotIn(late, self._pending_ts())
        result = self._watch(slack, clock=lambda: base + 560)[0]
        self.assertEqual([item.event.message_ts for item in result.queued], [late])

    def test_ledger_without_saved_progress_resumes_from_its_position(self) -> None:
        slack = FakeSlack(_message(1), _message(1000))
        self._watch(slack)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TABLE watch_progress")
            conn.commit()
        slack.messages.append(_message(1001))
        result = self._watch(slack)[0]
        self.assertEqual([item.event.message_ts for item in result.queued], [_ts(1001)])
        self.assertEqual(slack.queries[-1]["oldest"], _ts(1000 - watch.OVERLAP_SECONDS))

    def test_out_of_order_backlog_records_nothing(self) -> None:
        messages = [_message(offset) for offset in (3, 2)]
        payload = {
            "ok": True, "messages": messages, "response_metadata": {"next_cursor": "older"},
        }
        with self.assertRaisesRegex(watch.WatchError, "out of order"):
            self._watch(lambda *_args: (200, json.dumps(payload).encode()), max_pages=1)
        self.assertEqual(self._pending_ts(), [])
        self.assertEqual(len(self._watch(FakeSlack(_message(1), *messages))[0].queued), 3)

    def test_page_limit_without_any_new_reply_is_an_error(self) -> None:
        payload = {"ok": True, "messages": [], "response_metadata": {"next_cursor": "more"}}
        with self.assertRaisesRegex(watch.WatchError, "--max-pages"):
            self._watch(lambda *_args: (200, json.dumps(payload).encode()), max_pages=1)


class RateLimitTests(WatchTestCase):
    LIMITED = InboxError("Slack HTTP error: status 429")

    def test_throttled_poll_keeps_pages_and_finishes_later(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 7)))
        slack.failures = [None, self.LIMITED, None, self.LIMITED, None]
        results = self._watch(slack, page_size=2, polls=3, interval=5)
        self.assertEqual([len(result.queued) for result in results], [2, 2, 2])
        self.assertEqual([result.rate_limited for result in results], [True, True, False])
        self.assertEqual([result.backlog for result in results], [True, True, False])
        self.assertEqual(self.sleeps, [watch.RATE_LIMIT_WAIT_SECONDS] * 2)
        self.assertEqual(self._pending_ts(), [_ts(offset) for offset in range(1, 7)])

    def test_restart_after_a_throttled_run_loses_nothing(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 5)))
        slack.failures = [None, self.LIMITED]
        self.assertTrue(self._watch(slack, page_size=2)[0].rate_limited)
        slack.failures = [self.LIMITED]
        with self.assertRaises(watch.WatchError):
            self._watch(slack, page_size=2)
        self.assertEqual(self._pending_ts(), [_ts(1), _ts(2)])
        self._watch(slack, page_size=2)
        self.assertEqual(self._pending_ts(), [_ts(offset) for offset in range(1, 5)])

    def test_retries_without_progress_are_bounded_and_spaced(self) -> None:
        slack = FakeSlack(_message(1))
        slack.failures = [self.LIMITED] * 10
        with self.assertRaises(watch.WatchError):
            self._watch(slack, polls=10, interval=5)
        self.assertEqual(len(slack.queries), watch.MAX_CONSECUTIVE_FAILURES)
        self.assertEqual(
            self.sleeps, [watch.RATE_LIMIT_WAIT_SECONDS] * (watch.MAX_CONSECUTIVE_FAILURES - 1)
        )

    def test_every_rate_limit_form_is_recognised(self) -> None:
        closed_states: list[bool] = []

        def http_429(url: str, headers: dict[str, str], timeout: float, max_bytes: int) -> Any:
            error = HTTPError(url, 429, "Too Many Requests", Message(), None)
            try:
                with contextlib.closing(error):
                    with patch.object(inbox, "build_opener") as opener:
                        opener.return_value.open.side_effect = error
                        return inbox.default_transport(url, headers, timeout, max_bytes)
            finally:
                closed_states.append(error.closed)

        limited = (
            http_429,
            lambda *_args: (429, b""),
            lambda *_args: (200, b'{"ok": false, "error": "ratelimited"}'),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for number, response in enumerate(limited):
                with self.subTest(number=number):
                    slack = FakeSlack(_message(1), _message(2))

                    def transport(url: str, *args: Any) -> tuple[int, bytes]:
                        return response(url, *args) if "cursor=" in url else slack(url, *args)

                    db = self.root / f"ledger-{number}" / "dispatch.sqlite3"
                    result = self._watch(transport, page_size=1, state_db=db)[0]
                    self.assertTrue(result.rate_limited)
                    self.assertEqual(len(result.queued), 1)
            gc.collect()
        self.assertEqual(closed_states, [True])
        self.assertEqual(
            [w for w in caught if issubclass(w.category, ResourceWarning)],
            [],
        )

    def test_page_delay_paces_every_request(self) -> None:
        slack = FakeSlack(*(_message(offset) for offset in range(1, 6)))
        self._watch(slack, page_size=2, max_pages=2, polls=2, interval=5, page_delay=20)
        self.assertEqual(len(slack.queries), 3)
        self.assertEqual(self.sleeps, [20, 20])

    def test_invalid_page_delay_is_refused_before_any_access(self) -> None:
        for delay in (-1, True, "5", float("nan"), watch.MAX_PAGE_DELAY_SECONDS + 1):
            with self.subTest(delay=delay):
                slack = FakeSlack(_message(1))
                with self.assertRaises(watch.WatchError):
                    self._watch(slack, page_delay=delay)
                self.assertEqual((slack.queries, self.lookups), ([], 0))


class PrivacyAndParsingTests(WatchTestCase):
    def test_cursor_cannot_change_the_pinned_query(self) -> None:
        cursor = "next&channel=C99999999&ts=1.0#x"
        urls: list[str] = []

        def transport(url: str, *_args: Any) -> tuple[int, bytes]:
            urls.append(url)
            payload: dict[str, Any] = {"ok": True, "messages": []}
            if len(urls) == 1:
                payload["response_metadata"] = {"next_cursor": cursor}
            return 200, json.dumps(payload).encode("utf-8")

        self._watch(transport)
        query = parse_qs(urlparse(urls[1]).query)
        self.assertEqual(query["cursor"], [cursor])
        self.assertEqual(query["channel"], [CHANNEL])
        self.assertEqual(query["ts"], [PARENT])

    def test_cli_failure_does_not_echo_response_content_or_token(self) -> None:
        marker = "SYNTHETIC_PRIVATE_TEXT"
        slack = FakeSlack(
            _message(1, text=marker), envelope={"ok": False, "error": f"{marker} {TOKEN}"}
        )
        out, err = io.StringIO(), io.StringIO()
        code = watch.main(
            [
                "run", "--read", "--approve-read", "--team-id", TEAM, "--channel", CHANNEL,
                "--parent-ts", PARENT, "--sender", SENDER, "--state-db", str(self.db),
            ],
            env={TOKEN_ENV_VAR: TOKEN},
            transport=slack,
            team_lookup=self._lookup,
            sleep=self.sleeps.append,
            stdout=out,
            stderr=err,
        )
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertNotIn(marker, err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())

    def test_oversized_json_number_fails_safely_and_is_retried(self) -> None:
        # Over both the parser's own bound and the interpreter's digit limit.
        digits = max(MAX_INTEGER_DIGITS, _DIGIT_LIMIT) + 1
        body = b'{"ok": true, "messages": [], "n": ' + b"1" * digits + b"}"
        with self.assertRaises(watch.WatchError) as ctx:
            self._watch(lambda *_args: (200, body), polls=3)
        self.assertEqual(
            str(ctx.exception),
            "watch stopped after a failed read: Invalid JSON response from Slack API; "
            "events already queued are kept",
        )
        self.assertEqual(self.sleeps, [watch.DEFAULT_INTERVAL_SECONDS] * 2)
        self.assertEqual(self._pending_ts(), [])
        # The failed reads recorded no progress, so a later run still sees the reply.
        result = self._watch(FakeSlack(_message(1)))[0]
        self.assertEqual([item.event.message_ts for item in result.queued], [_ts(1)])


if __name__ == "__main__":
    unittest.main()
