"""Synthetic tests for agency.chat (no network, no live credentials)."""

from __future__ import annotations

import email
import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import urllib.response
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from agency import chat


class FakeTransport:
    """In-memory Slack Web API transport for deterministic tests."""

    def __init__(self, handlers: dict[str, Any] | None = None) -> None:
        self.handlers: dict[str, Any] = dict(handlers or {})
        self.calls: list[tuple[str, dict[str, Any], dict[str, str], float]] = []

    def __call__(
        self,
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        self.calls.append((method, dict(payload), dict(headers), timeout))
        handler = self.handlers.get(method)
        if handler is None:
            raise AssertionError(f"Unexpected API method call: {method}")
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(payload, headers, timeout)
        return handler


class ChatConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "chat.sqlite3"
        self.env = {"SLACK_BOT_TOKEN": "fixture"}
        self.channel = "C0123456789"
        self.job = "job-42"
        self.text = "Build completed successfully."
        self.thread_ts = "1700000000.000100"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_preview_default_does_not_call_transport_or_write_db(self) -> None:
        transport = FakeTransport()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = chat.main(
                [
                    "--db",
                    str(self.db_path),
                    "--channel",
                    self.channel,
                    "--job",
                    self.job,
                    "--text",
                    self.text,
                ],
                transport=transport,
                env={},
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(transport.calls, [])
        self.assertFalse(self.db_path.exists())
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["mode"], "preview")
        self.assertEqual(data["channel"], self.channel)
        self.assertEqual(data["job_id"], self.job)
        self.assertEqual(data["outgoing_text"], "[job:job-42] Build completed successfully.")
        self.assertEqual(len(data["payload_hash"]), 64)

    def test_send_requires_approve_flag(self) -> None:
        transport = FakeTransport()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = chat.main(
                [
                    "--db",
                    str(self.db_path),
                    "--channel",
                    self.channel,
                    "--job",
                    self.job,
                    "--text",
                    self.text,
                    "--send",
                ],
                transport=transport,
                env=self.env,
            )
        self.assertNotEqual(code, 0)
        self.assertIn("--approve", stderr.getvalue())
        self.assertEqual(transport.calls, [])

    def test_send_claims_pending_before_post_and_records_durable_receipt(self) -> None:
        seen_status_during_post: list[str] = []

        def post_handler(
            payload: dict[str, Any], headers: dict[str, str], timeout: float
        ) -> dict[str, Any]:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                row = conn.execute("SELECT status FROM chat_receipts").fetchone()
                self.assertIsNotNone(row)
                seen_status_during_post.append(row[0])
            self.assertEqual(headers["Authorization"], f"Bearer {self.env['SLACK_BOT_TOKEN']}")
            self.assertGreater(timeout, 0)
            return {
                "ok": True,
                "channel": payload["channel"],
                "ts": "1700000001.000200",
                "message": {
                    "text": payload["text"],
                    "user": "U_BOT_1",
                },
            }

        transport = FakeTransport({"chat.postMessage": post_handler})
        receipt = chat.send_notification(
            db_path=self.db_path,
            channel=self.channel,
            job_id=self.job,
            text=self.text,
            approved=True,
            transport=transport,
            env=self.env,
        )
        self.assertEqual(seen_status_during_post, ["pending"])
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.message_ts, "1700000001.000200")
        self.assertEqual(receipt.author_user_id, "U_BOT_1")
        self.assertEqual(len(transport.calls), 1)

    def test_double_send_fails_closed_when_already_sent(self) -> None:
        transport = FakeTransport(
            {
                "chat.postMessage": {
                    "ok": True,
                    "channel": self.channel,
                    "ts": "1700000001.000200",
                    "message": {
                        "text": "[job:job-42] Build completed successfully.",
                        "user": "U_BOT_1",
                    },
                }
            }
        )
        chat.send_notification(
            db_path=self.db_path,
            channel=self.channel,
            job_id=self.job,
            text=self.text,
            approved=True,
            transport=transport,
            env=self.env,
        )
        with self.assertRaises(chat.DuplicateSendError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(len(transport.calls), 1)

    def test_lost_ack_leaves_pending_and_blocks_blind_repost(self) -> None:
        transport = FakeTransport({"chat.postMessage": TimeoutError("socket timed out")})
        with self.assertRaises(chat.TransportError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )
        with self.assertRaises(chat.PendingReceiptError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(len(transport.calls), 1)

    def test_reconcile_confirms_pending_message_without_resend(self) -> None:
        send_transport = FakeTransport({"chat.postMessage": TimeoutError("lost ack")})
        with self.assertRaises(chat.TransportError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=send_transport,
                env=self.env,
            )

        reconcile_transport = FakeTransport(
            {
                "auth.test": {"ok": True, "user_id": "U_BOT_1"},
                "conversations.history": {
                    "ok": True,
                    "messages": [
                        {
                            "user": "U_BOT_1",
                            "text": "[job:job-42] Build completed successfully.",
                            "ts": "1700000002.000300",
                        }
                    ],
                },
            }
        )
        receipt = chat.reconcile_notification(
            db_path=self.db_path,
            channel=self.channel,
            job_id=self.job,
            text=self.text,
            transport=reconcile_transport,
            env=self.env,
        )
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.message_ts, "1700000002.000300")
        self.assertEqual(receipt.author_user_id, "U_BOT_1")
        methods = [m for m, _, _, _ in reconcile_transport.calls]
        self.assertEqual(methods, ["auth.test", "conversations.history"])

    def test_reconcile_fails_closed_on_wrong_user(self) -> None:
        send_transport = FakeTransport({"chat.postMessage": TimeoutError("lost ack")})
        with self.assertRaises(chat.TransportError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=send_transport,
                env=self.env,
            )

        reconcile_transport = FakeTransport(
            {
                "auth.test": {"ok": True, "user_id": "U_BOT_1"},
                "conversations.history": {
                    "ok": True,
                    "messages": [
                        {
                            "user": "U_OTHER_99",
                            "text": "[job:job-42] Build completed successfully.",
                            "ts": "1700000002.000300",
                        }
                    ],
                },
            }
        )
        with self.assertRaises(chat.ReconcileNotFoundError):
            chat.reconcile_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                transport=reconcile_transport,
                env=self.env,
            )

    def test_reconcile_fails_closed_on_wrong_thread(self) -> None:
        send_transport = FakeTransport({"chat.postMessage": TimeoutError("lost ack")})
        with self.assertRaises(chat.TransportError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                thread_ts=self.thread_ts,
                approved=True,
                transport=send_transport,
                env=self.env,
            )

        reconcile_transport = FakeTransport(
            {
                "auth.test": {"ok": True, "user_id": "U_BOT_1"},
                "conversations.replies": {
                    "ok": True,
                    "messages": [
                        {
                            "user": "U_BOT_1",
                            "text": "[job:job-42] Build completed successfully.",
                            "ts": "1700000002.000300",
                            "thread_ts": "1700000099.000999",
                        }
                    ],
                },
            }
        )
        with self.assertRaises(chat.ReconcileNotFoundError):
            chat.reconcile_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                thread_ts=self.thread_ts,
                transport=reconcile_transport,
                env=self.env,
            )

    def test_reconcile_fails_closed_when_already_sent(self) -> None:
        transport = FakeTransport(
            {
                "chat.postMessage": {
                    "ok": True,
                    "channel": self.channel,
                    "ts": "1700000001.000200",
                    "message": {
                        "text": "[job:job-42] Build completed successfully.",
                        "user": "U_BOT_1",
                    },
                }
            }
        )
        chat.send_notification(
            db_path=self.db_path,
            channel=self.channel,
            job_id=self.job,
            text=self.text,
            approved=True,
            transport=transport,
            env=self.env,
        )
        with self.assertRaises(chat.ReconcileStateError):
            chat.reconcile_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                transport=FakeTransport(),
                env=self.env,
            )

    def test_mark_sent_non_pending_raises_state_error_with_single_rollback(self) -> None:
        with closing(chat._connect(self.db_path)) as conn:
            with self.assertRaises(chat.ReconcileStateError):
                chat._mark_sent(
                    conn,
                    payload_hash="0" * 64,
                    message_ts="1700000001.000200",
                    author_user_id=None,
                )
            self.assertFalse(conn.in_transaction)

    def test_send_reports_state_error_when_receipt_leaves_pending_mid_flight(self) -> None:
        def post(payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
            with closing(sqlite3.connect(self.db_path)) as other:
                other.execute(
                    "UPDATE chat_receipts SET status = 'sent', message_ts = ?",
                    ("1700000009.000900",),
                )
                other.commit()
            return {
                "ok": True,
                "channel": self.channel,
                "ts": "1700000001.000200",
                "message": {"text": "[job:job-42] Build completed successfully."},
            }

        with self.assertRaises(chat.ReconcileStateError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=FakeTransport({"chat.postMessage": post}),
                env=self.env,
            )
        with closing(sqlite3.connect(self.db_path)) as check:
            row = check.execute("SELECT status, message_ts FROM chat_receipts").fetchone()
        self.assertEqual(row, ("sent", "1700000009.000900"))

    def test_post_failure_interpolates_only_well_formed_slack_error_codes(self) -> None:
        with self.assertRaises(chat.ResponseValidationError) as ctx:
            chat._validate_post_response(
                {"ok": False, "error": "channel_not_found"},
                expected_channel=self.channel,
                expected_thread_ts=None,
                expected_text="x",
            )
        self.assertEqual(
            str(ctx.exception), "Slack chat.postMessage failed: channel_not_found"
        )

    def test_post_failure_never_echoes_malformed_slack_error_values(self) -> None:
        hostile: list[Any] = [
            "bad code\nInjected: line",
            "\x1b[31mred",
            "Upper_Case",
            "a" * 65,
            "",
            "ok_code\n",
            {"nested": "value"},
            ["list"],
            42,
            None,
        ]
        for value in hostile:
            with self.subTest(value=value):
                with self.assertRaises(chat.ResponseValidationError) as ctx:
                    chat._validate_post_response(
                        {"ok": False, "error": value},
                        expected_channel=self.channel,
                        expected_thread_ts=None,
                        expected_text="x",
                    )
                self.assertEqual(
                    str(ctx.exception), "Slack chat.postMessage failed: unknown_error"
                )
        with self.assertRaises(chat.ResponseValidationError) as ctx:
            chat._validate_post_response(
                {"ok": False},
                expected_channel=self.channel,
                expected_thread_ts=None,
                expected_text="x",
            )
        self.assertEqual(str(ctx.exception), "Slack chat.postMessage failed: unknown_error")

    def test_concurrent_claims_allow_only_one_post(self) -> None:
        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[type[Exception]] = []
        lock = threading.Lock()

        transport = FakeTransport(
            {
                "chat.postMessage": {
                    "ok": True,
                    "channel": self.channel,
                    "ts": "1700000005.000500",
                    "message": {
                        "text": "[job:job-42] Build completed successfully.",
                        "user": "U_BOT_1",
                    },
                }
            }
        )

        def worker() -> None:
            barrier.wait()
            try:
                receipt = chat.send_notification(
                    db_path=self.db_path,
                    channel=self.channel,
                    job_id=self.job,
                    text=self.text,
                    approved=True,
                    transport=transport,
                    env=self.env,
                )
                with lock:
                    results.append(receipt.status)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(type(exc))

        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results, ["sent"])
        self.assertEqual(len(errors), 1)
        self.assertIn(errors[0], (chat.PendingReceiptError, chat.DuplicateSendError))
        self.assertEqual(len(transport.calls), 1)

    def test_concurrent_new_db_initialization_stress(self) -> None:
        worker_count = 4
        rounds = 20
        for round_idx in range(rounds):
            db_path = Path(self._tmp.name) / f"chat-stress-{round_idx}.sqlite3"
            barrier = threading.Barrier(worker_count)
            results: list[str] = []
            errors: list[Exception] = []
            lock = threading.Lock()
            transport = FakeTransport(
                {
                    "chat.postMessage": {
                        "ok": True,
                        "channel": self.channel,
                        "ts": "1700000005.000500",
                        "message": {
                            "text": "[job:job-42] Build completed successfully.",
                            "user": "U_BOT_1",
                        },
                    }
                }
            )

            def worker(
                *,
                _db_path: Path = db_path,
                _barrier: threading.Barrier = barrier,
                _transport: FakeTransport = transport,
                _results: list[str] = results,
                _errors: list[Exception] = errors,
                _lock: threading.Lock = lock,
            ) -> None:
                _barrier.wait()
                try:
                    receipt = chat.send_notification(
                        db_path=_db_path,
                        channel=self.channel,
                        job_id=self.job,
                        text=self.text,
                        approved=True,
                        transport=_transport,
                        env=self.env,
                    )
                    with _lock:
                        _results.append(receipt.status)
                except Exception as exc:  # noqa: BLE001
                    with _lock:
                        _errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(worker_count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(results, ["sent"], f"round {round_idx}: unexpected results={results} errors={errors}")
            self.assertEqual(len(errors), worker_count - 1, f"round {round_idx}: errors={errors}")
            for exc in errors:
                self.assertIsInstance(
                    exc,
                    (chat.PendingReceiptError, chat.DuplicateSendError),
                    f"round {round_idx}: unexpected error {exc!r}",
                )
            self.assertEqual(len(transport.calls), 1, f"round {round_idx}: expected single post")

    def test_response_channel_mismatch_fails_closed(self) -> None:
        transport = FakeTransport(
            {
                "chat.postMessage": {
                    "ok": True,
                    "channel": "C9999999999",
                    "ts": "1700000001.000200",
                    "message": {"text": "[job:job-42] Build completed successfully."},
                }
            }
        )
        with self.assertRaises(chat.ResponseValidationError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )

    def test_token_never_leaks_in_errors(self) -> None:
        secret = self.env["SLACK_BOT_TOKEN"]
        transport = FakeTransport(
            {"chat.postMessage": RuntimeError(f"upstream failed for {secret}")}
        )
        with self.assertRaises(chat.TransportError) as ctx:
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )
        self.assertNotIn(secret, str(ctx.exception))

    def test_malformed_token_rejected_before_transport_without_leaking_fragments(self) -> None:
        malformed_cases = [
            ("internal-space", "tok-part1 tok-part2", ("tok-part1", "tok-part2")),
            ("internal-tab", "tok-tab1\ttok-tab2", ("tok-tab1", "tok-tab2", "\\t")),
            ("crlf-header-injection", "tok-crlf\r\nX-Injected: 1", ("tok-crlf", "X-Injected", "\\r", "\\n")),
            ("trailing-newline", "tok-trail\n", ("tok-trail", "\\n")),
            ("leading-space", " tok-lead", ("tok-lead",)),
            ("nul-control", "tok-nul\x00tail", ("tok-nul", "tail", "\\x00")),
            ("del-control", "tok-del\x7ftail", ("tok-del", "tail", "\\x7f")),
            ("non-ascii", "tok-uni\u00e9tail", ("tok-uni", "tail", "\\xe9", "\u00e9")),
            ("unicode-zwsp", "tok-zw\u200btail", ("tok-zw", "tail", "\\u200b")),
        ]
        for label, bad_token, forbidden_fragments in malformed_cases:
            with self.subTest(case=label):
                transport = FakeTransport()
                with self.assertRaises(chat.AuthError) as send_ctx:
                    chat.send_notification(
                        db_path=self.db_path,
                        channel=self.channel,
                        job_id=self.job,
                        text=self.text,
                        approved=True,
                        transport=transport,
                        env={"SLACK_BOT_TOKEN": bad_token},
                    )
                self.assertEqual(transport.calls, [])
                self.assertFalse(self.db_path.exists())
                err_msg = str(send_ctx.exception)
                self.assertNotIn(bad_token, err_msg)
                self.assertNotIn(repr(bad_token)[1:-1], err_msg)
                self.assertNotIn(ascii(bad_token)[1:-1], err_msg)
                for fragment in forbidden_fragments:
                    self.assertNotIn(fragment, err_msg)

                with self.assertRaises(chat.AuthError) as reconcile_ctx:
                    chat.reconcile_notification(
                        db_path=self.db_path,
                        channel=self.channel,
                        job_id=self.job,
                        text=self.text,
                        transport=transport,
                        env={"SLACK_BOT_TOKEN": bad_token},
                    )
                self.assertEqual(transport.calls, [])
                reconcile_msg = str(reconcile_ctx.exception)
                self.assertNotIn(bad_token, reconcile_msg)
                for fragment in forbidden_fragments:
                    self.assertNotIn(fragment, reconcile_msg)

                with self.assertRaises(chat.AuthError) as call_ctx:
                    chat._call_api(
                        transport,
                        method="auth.test",
                        payload={},
                        token=bad_token,
                        timeout=5.0,
                    )
                self.assertEqual(transport.calls, [])
                call_msg = str(call_ctx.exception)
                self.assertNotIn(bad_token, call_msg)
                for fragment in forbidden_fragments:
                    self.assertNotIn(fragment, call_msg)

    def test_sanitize_error_redacts_escaped_token_fragments(self) -> None:
        token = r"tok\escaped'fragment"
        escaped_repr = repr(token)[1:-1]
        msg = f"upstream error: {escaped_repr}"
        sanitized = chat._sanitize_error(msg, token)
        self.assertNotIn(token, sanitized)
        self.assertNotIn(escaped_repr, sanitized)
        self.assertIn("[REDACTED]", sanitized)

    def test_validation_rejects_bad_inputs_and_untrusted_methods(self) -> None:
        with self.assertRaises(chat.ValidationError):
            chat.validate_channel("bad-channel")
        with self.assertRaises(chat.ValidationError):
            chat.validate_job_id("job with spaces")
        with self.assertRaises(chat.ValidationError):
            chat.validate_thread_ts("not-a-ts")
        with self.assertRaises(chat.ValidationError):
            chat.build_api_url("evil.method")

    def test_validation_rejects_trailing_newline_in_ids(self) -> None:
        with self.assertRaises(chat.ValidationError):
            chat.validate_channel(f"{self.channel}\n")
        with self.assertRaises(chat.ValidationError):
            chat.validate_job_id(f"{self.job}\n")
        with self.assertRaises(chat.ValidationError):
            chat.validate_thread_ts(f"{self.thread_ts}\n")
        with self.assertRaises(chat.ResponseValidationError):
            chat._validate_post_response(
                {
                    "ok": True,
                    "channel": self.channel,
                    "ts": f"{self.thread_ts}\n",
                },
                expected_channel=self.channel,
                expected_thread_ts=None,
                expected_text="[job:job-42] Build completed successfully.",
            )

    def test_validate_timeout_rejects_bool_nonfinite_nonpositive_and_over_max(self) -> None:
        for bad_timeout in (
            True,
            False,
            0,
            -1.0,
            float("nan"),
            float("inf"),
            float("-inf"),
            chat.MAX_TIMEOUT + 1.0,
        ):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(chat.ValidationError):
                    chat.validate_timeout(bad_timeout)  # type: ignore[arg-type]

        self.assertEqual(chat.validate_timeout(0.5), 0.5)
        self.assertEqual(chat.validate_timeout(chat.MAX_TIMEOUT), chat.MAX_TIMEOUT)

        transport = FakeTransport()
        with self.assertRaises(chat.ValidationError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                timeout=float("inf"),
                transport=transport,
                env=self.env,
            )
        self.assertEqual(transport.calls, [])
        self.assertFalse(self.db_path.exists())

    @unittest.skipIf(os.name != "posix", "POSIX file permissions required")
    def test_db_created_with_private_0600_mode(self) -> None:
        transport = FakeTransport(
            {
                "chat.postMessage": {
                    "ok": True,
                    "channel": self.channel,
                    "ts": "1700000001.000200",
                    "message": {
                        "text": "[job:job-42] Build completed successfully.",
                        "user": "U_BOT_1",
                    },
                }
            }
        )
        chat.send_notification(
            db_path=self.db_path,
            channel=self.channel,
            job_id=self.job,
            text=self.text,
            approved=True,
            transport=transport,
            env=self.env,
        )
        mode = stat.S_IMODE(os.lstat(self.db_path).st_mode)
        self.assertEqual(mode, 0o600)

    @unittest.skipIf(os.name != "posix", "POSIX file permissions required")
    def test_rejects_unsafe_existing_db_permissions(self) -> None:
        self.db_path.write_bytes(b"")
        os.chmod(self.db_path, 0o644)
        transport = FakeTransport()
        with self.assertRaises(chat.ChatError):
            chat.send_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                approved=True,
                transport=transport,
                env=self.env,
            )
        with self.assertRaises(chat.ChatError):
            chat.reconcile_notification(
                db_path=self.db_path,
                channel=self.channel,
                job_id=self.job,
                text=self.text,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(transport.calls, [])

    @unittest.skipIf(os.name != "posix", "POSIX symlinks required")
    def test_rejects_symlink_and_dangling_symlink_db_paths(self) -> None:
        target = Path(self._tmp.name) / "real.sqlite3"
        target.write_bytes(b"")
        os.chmod(target, 0o600)
        symlink_path = Path(self._tmp.name) / "link.sqlite3"
        os.symlink(target, symlink_path)

        dangling_path = Path(self._tmp.name) / "dangling.sqlite3"
        os.symlink(Path(self._tmp.name) / "missing.sqlite3", dangling_path)

        transport = FakeTransport()
        for bad_path in (symlink_path, dangling_path):
            with self.assertRaises(chat.ChatError):
                chat.send_notification(
                    db_path=bad_path,
                    channel=self.channel,
                    job_id=self.job,
                    text=self.text,
                    approved=True,
                    transport=transport,
                    env=self.env,
                )
        self.assertEqual(transport.calls, [])

    def test_connect_fails_closed_when_file_missing(self) -> None:
        with mock.patch.object(chat, "_create_private", return_value=None):
            with self.assertRaises(chat.ChatError):
                chat._connect(self.db_path)
        self.assertFalse(self.db_path.exists())

    def test_slack_http_transport_refuses_redirects(self) -> None:
        for status_code in (301, 302, 307, 308):
            calls: list[str] = []
            bodies: list[io.BytesIO] = []

            def fake_https_open(
                _handler: Any, req: Any, *, _code: int = status_code
            ) -> urllib.response.addinfourl:
                calls.append(req.full_url)
                body = io.BytesIO(b"")
                bodies.append(body)
                hdrs = email.message_from_string(
                    "Location: https://evil.example/steal-token\r\n"
                )
                resp = urllib.response.addinfourl(
                    body, hdrs, req.full_url, code=_code
                )
                resp.msg = "Found"
                return resp

            with mock.patch.object(
                chat.urllib.request.HTTPSHandler, "https_open", fake_https_open
            ):
                with self.assertRaises(chat.TransportError) as ctx:
                    chat.slack_http_transport(
                        "chat.postMessage",
                        {"channel": self.channel, "text": self.text},
                        {"Authorization": f"Bearer {self.env['SLACK_BOT_TOKEN']}"},
                        5.0,
                    )
            self.assertIn("redirects are disabled", str(ctx.exception))
            self.assertEqual(calls, ["https://slack.com/api/chat.postMessage"])
            self.assertEqual(len(bodies), 1)
            self.assertTrue(bodies[0].closed)

    def test_slack_http_transport_rejects_oversized_response(self) -> None:
        body = io.BytesIO(b"a" * (chat.MAX_RESPONSE_BYTES + 16))

        def fake_https_open(_handler: Any, req: Any) -> urllib.response.addinfourl:
            hdrs = email.message_from_string("Content-Type: application/json\r\n")
            resp = urllib.response.addinfourl(body, hdrs, req.full_url, code=200)
            resp.msg = "OK"
            return resp

        with mock.patch.object(
            chat.urllib.request.HTTPSHandler, "https_open", fake_https_open
        ):
            with self.assertRaises(chat.ResponseValidationError) as ctx:
                chat.slack_http_transport(
                    "chat.postMessage",
                    {"channel": self.channel, "text": self.text},
                    {"Authorization": f"Bearer {self.env['SLACK_BOT_TOKEN']}"},
                    5.0,
                )
        self.assertIn("maximum size", str(ctx.exception))
        self.assertTrue(body.closed)

    def test_slack_http_transport_rejects_invalid_utf8_response(self) -> None:
        body = io.BytesIO(b"\xff\xfe\xfd")

        def fake_https_open(_handler: Any, req: Any) -> urllib.response.addinfourl:
            hdrs = email.message_from_string("Content-Type: application/json\r\n")
            resp = urllib.response.addinfourl(body, hdrs, req.full_url, code=200)
            resp.msg = "OK"
            return resp

        with mock.patch.object(
            chat.urllib.request.HTTPSHandler, "https_open", fake_https_open
        ):
            with self.assertRaises(chat.ResponseValidationError) as ctx:
                chat.slack_http_transport(
                    "chat.postMessage",
                    {"channel": self.channel, "text": self.text},
                    {"Authorization": f"Bearer {self.env['SLACK_BOT_TOKEN']}"},
                    5.0,
                )
        self.assertIn("UTF-8", str(ctx.exception))
        self.assertTrue(body.closed)


if __name__ == "__main__":
    unittest.main()
