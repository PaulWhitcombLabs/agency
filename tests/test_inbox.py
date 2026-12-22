"""Offline synthetic tests for agency.inbox."""

from __future__ import annotations

import hashlib
import io
import json
import unittest
from email.message import Message
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPSHandler, Request, build_opener
from urllib.response import addinfourl

from agency import inbox
from agency.inbox import (
    DEFAULT_MAX_BYTES,
    MAX_RESPONSE_BYTES,
    MAX_TIMEOUT_SECONDS,
    InboxError,
    InboxScope,
    build_replies_url,
    fetch_inbound_message,
    main,
    validate_scope,
)


def _make_scope(
    channel: str = "C01234567",
    parent_ts: str = "1700000000.000100",
    message_ts: str = "1700000001.000200",
    sender: str = "U01234567",
) -> InboxScope:
    return InboxScope(
        channel=channel,
        parent_ts=parent_ts,
        message_ts=message_ts,
        sender=sender,
    )


def _make_message(**overrides: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "type": "message",
        "user": "U01234567",
        "text": "Review this release note",
        "ts": "1700000001.000200",
        "thread_ts": "1700000000.000100",
        "channel": "C01234567",
    }
    msg.update(overrides)
    return msg


def _json_transport(
    payload: Any,
    status: int = 200,
    captured: list[dict[str, Any]] | None = None,
):
    raw = json.dumps(payload).encode("utf-8")

    def transport(
        url: str,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, bytes]:
        if captured is not None:
            captured.append(
                {
                    "url": url,
                    "headers": dict(headers),
                    "timeout": timeout,
                    "max_bytes": max_bytes,
                }
            )
        if len(raw) > max_bytes:
            raise InboxError("Response exceeded maximum byte limit")
        return status, raw

    return transport


class TestInboxScopeAndUrl(unittest.TestCase):
    def test_validate_scope_accepts_valid_values(self) -> None:
        scope = _make_scope()
        validate_scope(scope)

    def test_validate_scope_rejects_bad_channel_or_sender_or_ts(self) -> None:
        bad_scopes = [
            _make_scope(channel=""),
            _make_scope(channel="bad-channel"),
            _make_scope(sender=""),
            _make_scope(sender="not-a-user"),
            _make_scope(parent_ts="1700000000"),
            _make_scope(message_ts="abc.defghi"),
        ]
        for scope in bad_scopes:
            with self.subTest(scope=scope):
                with self.assertRaises(InboxError):
                    validate_scope(scope)

    def test_validate_scope_rejects_trailing_newline(self) -> None:
        bad_scopes = [
            _make_scope(channel="C01234567\n"),
            _make_scope(sender="U01234567\n"),
            _make_scope(parent_ts="1700000000.000100\n"),
            _make_scope(message_ts="1700000001.000200\n"),
        ]
        for scope in bad_scopes:
            with self.subTest(scope=scope):
                with self.assertRaises(InboxError):
                    validate_scope(scope)

    def test_validate_scope_rejects_parent_as_reply_and_older_timestamps(self) -> None:
        bad_scopes = [
            ("parent_as_reply", _make_scope(parent_ts="1700000000.000100", message_ts="1700000000.000100")),
            ("older_seconds", _make_scope(parent_ts="1700000001.000100", message_ts="1700000000.999999")),
            ("older_micros", _make_scope(parent_ts="1700000000.000100", message_ts="1700000000.000099")),
        ]
        for label, scope in bad_scopes:
            with self.subTest(case=label):
                with self.assertRaises(InboxError):
                    validate_scope(scope)
                captured: list[dict[str, Any]] = []
                transport = _json_transport(
                    {"ok": True, "messages": [_make_message(ts=scope.message_ts, thread_ts=scope.parent_ts)]},
                    captured=captured,
                )
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=True,
                    )
                self.assertEqual(captured, [])

    def test_build_replies_url_is_exact_slack_endpoint(self) -> None:
        scope = _make_scope()
        url = build_replies_url(scope)
        parsed = urlparse(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "slack.com")
        self.assertEqual(parsed.path, "/api/conversations.replies")
        params = parse_qs(parsed.query)
        self.assertEqual(params["channel"], [scope.channel])
        self.assertEqual(params["ts"], [scope.parent_ts])
        self.assertEqual(params["oldest"], [scope.message_ts])
        self.assertEqual(params["latest"], [scope.message_ts])
        self.assertEqual(params["inclusive"], ["true"])


class TestFetchInboundMessage(unittest.TestCase):
    def test_requires_explicit_approve_read_consent_before_transport(self) -> None:
        scope = _make_scope()

        captured_default: list[dict[str, Any]] = []
        transport_default = _json_transport(
            {"ok": True, "messages": [_make_message()]},
            captured=captured_default,
        )
        with self.assertRaises(InboxError):
            fetch_inbound_message(
                scope=scope,
                token="test-inbox-fixture",
                transport=transport_default,
            )
        self.assertEqual(captured_default, [])

        for bad_consent in (False, None, 0, 1, "true", "yes", [True]):
            with self.subTest(approve_read=bad_consent):
                captured: list[dict[str, Any]] = []
                transport = _json_transport(
                    {"ok": True, "messages": [_make_message()]},
                    captured=captured,
                )
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=bad_consent,  # type: ignore[arg-type]
                    )
                self.assertEqual(captured, [])

    def test_valid_message_returns_text_hash_and_scope(self) -> None:
        scope = _make_scope()
        captured: list[dict[str, Any]] = []
        transport = _json_transport(
            {"ok": True, "messages": [_make_message()]},
            captured=captured,
        )
        result = fetch_inbound_message(
            scope=scope,
            token="test-inbox-fixture",
            transport=transport,
            approve_read=True,
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.review_only)
        self.assertEqual(result.text, "Review this release note")
        self.assertEqual(
            result.sha256,
            hashlib.sha256(b"Review this release note").hexdigest(),
        )
        self.assertEqual(result.scope, scope)
        self.assertEqual(len(captured), 1)
        self.assertEqual(
            captured[0]["headers"]["Authorization"],
            "Bearer test-inbox-fixture",
        )
        self.assertEqual(captured[0]["max_bytes"], DEFAULT_MAX_BYTES)

    def test_rejects_bot_edited_forwarded_and_empty_messages(self) -> None:
        cases = [
            ("bot_id", _make_message(bot_id="B01234567")),
            ("bot_profile", _make_message(bot_profile={"id": "B1"})),
            ("app_id", _make_message(app_id="A01234567")),
            ("subtype_bot", _make_message(subtype="bot_message")),
            ("edited", _make_message(edited={"user": "U01234567", "ts": "1700000002.000000"})),
            ("forwarded_flag", _make_message(forwarded=True)),
            ("is_share_flag", _make_message(is_share=True)),
            ("attachments_share", _make_message(attachments=[{"is_share": True, "text": "hi"}])),
            ("files", _make_message(files=[{"id": "F01234567"}])),
            ("empty_text", _make_message(text="")),
            ("whitespace_text", _make_message(text="   \n\t  ")),
        ]
        scope = _make_scope()
        for label, msg in cases:
            with self.subTest(case=label):
                transport = _json_transport({"ok": True, "messages": [msg]})
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=True,
                    )

    def test_rejects_wrong_author_channel_thread_or_time(self) -> None:
        cases = [
            ("wrong_author", _make_message(user="U99999999")),
            ("missing_author", _make_message(user="")),
            ("wrong_channel", _make_message(channel="C99999999")),
            ("wrong_thread", _make_message(thread_ts="1700000099.000100")),
            ("wrong_time", _make_message(ts="1700000009.000200")),
        ]
        scope = _make_scope()
        for label, msg in cases:
            with self.subTest(case=label):
                transport = _json_transport({"ok": True, "messages": [msg]})
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=True,
                    )

    def test_rejects_duplicate_matching_ts(self) -> None:
        scope = _make_scope()
        transport = _json_transport(
            {"ok": True, "messages": [_make_message(), _make_message()]}
        )
        with self.assertRaises(InboxError):
            fetch_inbound_message(
                scope=scope,
                token="test-inbox-fixture",
                transport=transport,
                approve_read=True,
            )

    def test_accepts_parent_and_single_matching_reply(self) -> None:
        scope = _make_scope()
        parent_msg = _make_message(
            ts=scope.parent_ts,
            thread_ts=scope.parent_ts,
            user="U99999999",
            text="Thread starter",
        )
        reply_msg = _make_message()
        transport = _json_transport(
            {"ok": True, "has_more": False, "messages": [parent_msg, reply_msg]}
        )
        result = fetch_inbound_message(
            scope=scope,
            token="test-inbox-fixture",
            transport=transport,
            approve_read=True,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "Review this release note")

    def test_rejects_ambiguous_responses(self) -> None:
        scope = _make_scope()
        parent_msg = _make_message(
            ts=scope.parent_ts,
            thread_ts=scope.parent_ts,
            text="Thread starter",
        )
        other_msg = _make_message(
            ts="1700000002.000300",
            text="Unrelated reply",
        )
        cases = [
            ("has_more_true", {"ok": True, "has_more": True, "messages": [_make_message()]}),
            ("extra_unrelated_message", {"ok": True, "messages": [_make_message(), other_msg]}),
            ("three_messages", {"ok": True, "messages": [parent_msg, _make_message(), other_msg]}),
            ("non_dict_item", {"ok": True, "messages": [_make_message(), "unexpected"]}),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                transport = _json_transport(payload)
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=True,
                    )

    def test_bounds_successful_response_from_unbounded_transport(self) -> None:
        scope = _make_scope()
        raw = json.dumps({"ok": True, "messages": [_make_message(text="x" * 256)]}).encode("utf-8")

        def unbounded_transport(
            url: str,
            headers: dict[str, str],
            timeout: float,
            max_bytes: int,
        ) -> tuple[int, bytes]:
            return 200, raw

        with self.assertRaises(InboxError):
            fetch_inbound_message(
                scope=scope,
                token="test-inbox-fixture",
                transport=unbounded_transport,
                max_bytes=128,
                approve_read=True,
            )

    def test_errors_never_leak_token_or_raw_response(self) -> None:
        secret_token = "test-redacted-fixture"
        secret_body = "RAW_SENSITIVE_PAYLOAD_12345"

        def bad_transport(
            url: str,
            headers: dict[str, str],
            timeout: float,
            max_bytes: int,
        ) -> tuple[int, bytes]:
            return 500, secret_body.encode("utf-8")

        with self.assertRaises(InboxError) as ctx:
            fetch_inbound_message(
                scope=_make_scope(),
                token=secret_token,
                transport=bad_transport,
                approve_read=True,
            )
        msg = str(ctx.exception)
        self.assertNotIn(secret_token, msg)
        self.assertNotIn(secret_body, msg)

    def test_rejects_oversized_response(self) -> None:
        scope = _make_scope()
        big_msg = _make_message(text="x" * 1024)
        transport = _json_transport({"ok": True, "messages": [big_msg]})
        with self.assertRaises(InboxError):
            fetch_inbound_message(
                scope=scope,
                token="test-inbox-fixture",
                transport=transport,
                max_bytes=128,
                approve_read=True,
            )

    def test_rejects_invalid_timeouts_before_transport(self) -> None:
        scope = _make_scope()
        for bad_timeout in (
            True,
            False,
            0,
            -1.0,
            float("nan"),
            float("inf"),
            float("-inf"),
            MAX_TIMEOUT_SECONDS + 1.0,
        ):
            with self.subTest(timeout=bad_timeout):
                captured: list[dict[str, Any]] = []
                transport = _json_transport(
                    {"ok": True, "messages": [_make_message()]},
                    captured=captured,
                )
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        timeout=bad_timeout,  # type: ignore[arg-type]
                        approve_read=True,
                    )
                self.assertEqual(captured, [])

    def test_rejects_invalid_or_over_1mib_max_bytes_before_transport(self) -> None:
        scope = _make_scope()
        for bad_max_bytes in (
            True,
            False,
            0,
            -1,
            MAX_RESPONSE_BYTES + 1,
        ):
            with self.subTest(max_bytes=bad_max_bytes):
                captured: list[dict[str, Any]] = []
                transport = _json_transport(
                    {"ok": True, "messages": [_make_message()]},
                    captured=captured,
                )
                with self.assertRaises(InboxError):
                    fetch_inbound_message(
                        scope=scope,
                        token="test-inbox-fixture",
                        transport=transport,
                        max_bytes=bad_max_bytes,  # type: ignore[arg-type]
                        approve_read=True,
                    )
                self.assertEqual(captured, [])

        captured_ok: list[dict[str, Any]] = []
        transport_ok = _json_transport(
            {"ok": True, "messages": [_make_message()]},
            captured=captured_ok,
        )
        result = fetch_inbound_message(
            scope=scope,
            token="test-inbox-fixture",
            transport=transport_ok,
            max_bytes=MAX_RESPONSE_BYTES,
            approve_read=True,
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(captured_ok), 1)
        self.assertEqual(captured_ok[0]["max_bytes"], MAX_RESPONSE_BYTES)

    def test_rejects_malformed_tokens_before_transport_with_sanitized_error(self) -> None:
        scope = _make_scope()
        bad_tokens = [
            ("internal_space", "test-fixture secret-part"),
            ("internal_tab", "test-fixture\tsecret-part"),
            ("crlf_injection", "test-fixture\r\nX-Injected: secret-header"),
            ("trailing_newline", "test-fixture\n"),
            ("nul_control", "test-fixture\x00secret-part"),
            ("del_control", "test-fixture\x7fsecret-part"),
            ("non_ascii", "test-fixt\u00fcre"),
            ("nbsp", "test-fixture\u00a0secret-part"),
        ]
        for label, bad_token in bad_tokens:
            with self.subTest(case=label):
                captured: list[dict[str, Any]] = []
                transport = _json_transport(
                    {"ok": True, "messages": [_make_message()]},
                    captured=captured,
                )
                with self.assertRaises(InboxError) as ctx:
                    fetch_inbound_message(
                        scope=scope,
                        token=bad_token,
                        transport=transport,
                        approve_read=True,
                    )
                self.assertEqual(captured, [])
                msg = str(ctx.exception)
                self.assertEqual(msg, "Invalid SLACK_BOT_TOKEN format")
                self.assertNotIn("test-fixture", msg)
                self.assertNotIn("secret-part", msg)
                self.assertNotIn("X-Injected", msg)
                self.assertNotIn("secret-header", msg)

    def test_rejects_hostile_json_with_sanitized_error(self) -> None:
        marker = "SYNTHETIC_RAW_MARKER"
        huge_int = "9" * 5000
        cases = [
            ("oversized_int", f'{{"ok": true, "note": "{marker}", "n": {huge_int}}}'),
            ("oversized_negative_int", f'{{"ok": true, "note": "{marker}", "n": -{huge_int}}}'),
            ("deeply_nested_array", f'{{"note": "{marker}", "n": ' + "[" * 60000),
            ("deeply_nested_object", f'{{"note": "{marker}", "n": ' + '{"a":' * 12000),
        ]
        for label, document in cases:
            with self.subTest(case=label):
                raw = document.encode("utf-8")
                self.assertLessEqual(len(raw), DEFAULT_MAX_BYTES)

                def transport(
                    url: str,
                    headers: dict[str, str],
                    timeout: float,
                    max_bytes: int,
                ) -> tuple[int, bytes]:
                    return 200, raw

                with self.assertRaises(InboxError) as ctx:
                    fetch_inbound_message(
                        scope=_make_scope(),
                        token="test-inbox-fixture",
                        transport=transport,
                        approve_read=True,
                    )
                self.assertEqual(str(ctx.exception), "Invalid JSON response from Slack API")
                self.assertIsNone(ctx.exception.__cause__)
                self.assertTrue(ctx.exception.__suppress_context__)

    def test_rejects_slack_ok_false_without_raw_response(self) -> None:
        scope = _make_scope()
        transport = _json_transport(
            {"ok": False, "error": "channel_not_found", "detail": "RAW_DETAIL_LEAK"}
        )
        with self.assertRaises(InboxError) as ctx:
            fetch_inbound_message(
                scope=scope,
                token="test-inbox-fixture",
                transport=transport,
                approve_read=True,
            )
        self.assertNotIn("RAW_DETAIL_LEAK", str(ctx.exception))


class TestDefaultTransportLifecycle(unittest.TestCase):
    def test_rejected_http_responses_are_closed_before_the_error_escapes(self) -> None:
        cases = [
            (429, "Slack HTTP error: status 429"),
            (500, "Slack HTTP error: status 500"),
            (302, "HTTP redirects are not allowed"),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                body = io.BytesIO(b"SYNTHETIC_RAW_MARKER")

                class OfflineHTTPSHandler(HTTPSHandler):
                    def https_open(self, req: Request) -> Any:
                        headers = Message()
                        headers["Location"] = "https://slack.com/elsewhere"
                        response = addinfourl(body, headers, req.full_url, status)
                        response.msg = "Synthetic"  # type: ignore[attr-defined]
                        return response

                def offline_opener(*handlers: Any) -> Any:
                    return build_opener(*handlers, OfflineHTTPSHandler())

                with patch.object(inbox, "build_opener", offline_opener):
                    try:
                        fetch_inbound_message(
                            scope=_make_scope(),
                            token="test-inbox-fixture",
                            approve_read=True,
                        )
                    except InboxError as exc:
                        # Check while the traceback is alive: assertRaises clears its
                        # frames, and garbage collection could then hide a leak.
                        closed = body.closed
                        message = str(exc)
                    else:
                        self.fail("InboxError was not raised")
                self.assertTrue(closed)
                self.assertEqual(message, expected)


class TestInboxCli(unittest.TestCase):
    def test_cli_requires_read_and_approve(self) -> None:
        base_args = [
            "--channel",
            "C01234567",
            "--parent-ts",
            "1700000000.000100",
            "--message-ts",
            "1700000001.000200",
            "--sender",
            "U01234567",
        ]
        for extra in ([], ["--read"], ["--approve"]):
            with self.subTest(extra=extra):
                out = io.StringIO()
                err = io.StringIO()
                captured: list[dict[str, Any]] = []
                code = main(
                    argv=base_args + extra,
                    env={"SLACK_BOT_TOKEN": "test-inbox-fixture"},
                    transport=_json_transport(
                        {"ok": True, "messages": [_make_message()]},
                        captured=captured,
                    ),
                    stdout=out,
                    stderr=err,
                )
                self.assertNotEqual(code, 0)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(captured, [])

    def test_cli_requires_token_env(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            argv=[
                "--read",
                "--approve",
                "--channel",
                "C01234567",
                "--parent-ts",
                "1700000000.000100",
                "--message-ts",
                "1700000001.000200",
                "--sender",
                "U01234567",
            ],
            env={},
            transport=_json_transport({"ok": True, "messages": [_make_message()]}),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 2)
        self.assertIn("SLACK_BOT_TOKEN", err.getvalue())

    def test_cli_outputs_json_with_hash_and_scope(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            argv=[
                "--read",
                "--approve",
                "--channel",
                "C01234567",
                "--parent-ts",
                "1700000000.000100",
                "--message-ts",
                "1700000001.000200",
                "--sender",
                "U01234567",
            ],
            env={"SLACK_BOT_TOKEN": "test-inbox-fixture"},
            transport=_json_transport({"ok": True, "messages": [_make_message()]}),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["review_only"], True)
        self.assertEqual(payload["text"], "Review this release note")
        self.assertEqual(
            payload["sha256"],
            hashlib.sha256(b"Review this release note").hexdigest(),
        )
        self.assertEqual(
            payload["scope"],
            {
                "channel": "C01234567",
                "parent_ts": "1700000000.000100",
                "message_ts": "1700000001.000200",
                "sender": "U01234567",
            },
        )

    def test_cli_rejects_malformed_token_before_transport_without_leak(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        captured: list[dict[str, Any]] = []
        bad_token = "test-fixture\r\nX-Injected: secret-header"
        code = main(
            argv=[
                "--read",
                "--approve",
                "--channel",
                "C01234567",
                "--parent-ts",
                "1700000000.000100",
                "--message-ts",
                "1700000001.000200",
                "--sender",
                "U01234567",
            ],
            env={"SLACK_BOT_TOKEN": bad_token},
            transport=_json_transport(
                {"ok": True, "messages": [_make_message()]},
                captured=captured,
            ),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(captured, [])
        self.assertEqual(err.getvalue(), "Error: Invalid SLACK_BOT_TOKEN format\n")
        self.assertNotIn("test-fixture", err.getvalue())
        self.assertNotIn("X-Injected", err.getvalue())

    def test_cli_rejects_ambiguous_response_without_stdout(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            argv=[
                "--read",
                "--approve",
                "--channel",
                "C01234567",
                "--parent-ts",
                "1700000000.000100",
                "--message-ts",
                "1700000001.000200",
                "--sender",
                "U01234567",
            ],
            env={"SLACK_BOT_TOKEN": "test-inbox-fixture"},
            transport=_json_transport(
                {"ok": True, "has_more": True, "messages": [_make_message()]}
            ),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
