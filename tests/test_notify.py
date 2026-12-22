"""Offline simulated tests for agency.notify."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agency.chat import DEFAULT_TIMEOUT, TOKEN_ENV_VAR
from agency.dispatch import (
    _claim_event,
    _finish_event_claim,
    compute_approval_digest,
    event_key,
)
from agency.inbox import InboxScope
from agency.notify import (
    COMPLETION_TEXT,
    DuplicateNotifyError,
    EventStateError,
    NotifyConsentError,
    NotifyDigestError,
    NotifyError,
    NotifyLedgerError,
    NotifyTransportError,
    NotSentNotifyError,
    OriginalReplyMismatchError,
    PendingNotifyError,
    UnknownHoldError,
    WorkspaceMismatchError,
    _NOTIFY_SCHEMA_SQL,
    _finish_notification,
    _send_claimed_notification,
    main,
    notify_completion,
    preview_completion_notification,
    reconcile_completion_notification,
    resend_unsent_completion_notification,
)

FIXTURE_TOKEN = "fixture-token"
FIXTURE_TEAM_ID = "T01234567"
OTHER_TEAM_ID = "T99999999"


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


def _seed_event(
    state_db: Path,
    scope: InboxScope,
    *,
    status: str = "completed",
    text: str = "Sensitive prompt text that must never be echoed.",
    host: str = "worker-a",
    provider: str = "claude",
    team_id: str | None = FIXTURE_TEAM_ID,
    include_team_column: bool = True,
) -> str:
    key = event_key(scope)
    digest = compute_approval_digest(
        scope=scope,
        text=text,
        host=host,
        provider=provider,
        expected_team_id=team_id,
    )
    _claim_event(
        state_db,
        key=key,
        host=host,
        provider=provider,
        approval_digest=digest,
    )
    if status != "claimed":
        _finish_event_claim(
            state_db,
            key,
            status=status,
            error=None if status == "completed" else f"status_{status}",
        )
    if include_team_column:
        conn = sqlite3.connect(str(state_db))
        try:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(event_claims)").fetchall()
            }
            if "team_id" not in cols:
                conn.execute("ALTER TABLE event_claims ADD COLUMN team_id TEXT")
            conn.execute(
                "UPDATE event_claims SET team_id = ? WHERE event_key = ?",
                (team_id, key),
            )
            conn.commit()
        finally:
            conn.close()
    return digest


def _create_private_sqlite_file(path: Path) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        if os.chmod in os.supports_fd:
            os.chmod(fd, 0o600)
    finally:
        os.close(fd)
    if os.chmod not in os.supports_fd:
        os.chmod(path, 0o600)


def _make_fake_transport(
    *,
    scope: InboxScope,
    team_id: str = FIXTURE_TEAM_ID,
    reply_text: str = "Sensitive prompt text that must never be echoed.",
    reply_override: dict[str, Any] | None = None,
    replies_response_override: dict[str, Any] | None = None,
    readback_response_override: dict[str, Any] | None = None,
    post_exception: BaseException | None = None,
    post_response_override: dict[str, Any] | None = None,
    calls: list[dict[str, Any]] | None = None,
):
    def transport(
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        if calls is not None:
            calls.append({"method": method, "payload": dict(payload), "timeout": timeout})

        if method == "auth.test":
            return {"ok": True, "team_id": team_id, "user_id": "U90000001"}

        if method == "conversations.replies":
            is_exact_original_lookup = (
                payload.get("oldest") == scope.message_ts
                and payload.get("latest") == scope.message_ts
            )
            if not is_exact_original_lookup and readback_response_override is not None:
                return dict(readback_response_override)
            if replies_response_override is not None:
                return dict(replies_response_override)
            msg = (
                dict(reply_override)
                if reply_override is not None
                else {
                    "type": "message",
                    "channel": scope.channel,
                    "thread_ts": scope.parent_ts,
                    "ts": scope.message_ts,
                    "user": scope.sender,
                    "text": reply_text,
                }
            )
            return {"ok": True, "messages": [msg]}

        if method == "chat.postMessage":
            if post_exception is not None:
                raise post_exception
            if post_response_override is not None:
                return dict(post_response_override)
            return {
                "ok": True,
                "channel": payload["channel"],
                "ts": "1700000009.000900",
                "message": {
                    "text": payload["text"],
                    "thread_ts": payload.get("thread_ts"),
                    "user": "U90000001",
                },
            }

        raise AssertionError(f"Unexpected Slack API method: {method}")

    return transport


class TestNotifyCompletion(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "state.sqlite3"
        self.scope = _make_scope()
        self.env = {TOKEN_ENV_VAR: FIXTURE_TOKEN}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_cli_default_makes_no_network_or_db_side_effects(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)
        stdout = io.StringIO()
        stderr = io.StringIO()

        code = main(
            [
                "--state-db",
                str(self.state_db),
                "--channel",
                self.scope.channel,
                "--parent-ts",
                self.scope.parent_ts,
                "--message-ts",
                self.scope.message_ts,
                "--sender",
                self.scope.sender,
                "--team-id",
                FIXTURE_TEAM_ID,
                "--approval-digest",
                digest,
            ],
            env=self.env,
            transport=transport,
            stdout=stdout,
            stderr=stderr,
        )

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(calls, [])
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["mode"], "preview")
        self.assertEqual(data["channel"], self.scope.channel)
        self.assertEqual(data["thread_ts"], self.scope.parent_ts)
        self.assertIn(COMPLETION_TEXT, data["outgoing_text"])
        self.assertNotIn("Sensitive prompt", data["outgoing_text"])

    def test_send_without_explicit_consent_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        with self.assertRaises(NotifyConsentError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=False,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_cli_send_without_approve_notify_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)
        stdout = io.StringIO()
        stderr = io.StringIO()

        code = main(
            [
                "--send",
                "--state-db",
                str(self.state_db),
                "--channel",
                self.scope.channel,
                "--parent-ts",
                self.scope.parent_ts,
                "--message-ts",
                self.scope.message_ts,
                "--sender",
                self.scope.sender,
                "--team-id",
                FIXTURE_TEAM_ID,
                "--approval-digest",
                digest,
            ],
            env=self.env,
            transport=transport,
            stdout=stdout,
            stderr=stderr,
        )

        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_approved_completion_sends_to_original_thread_without_echo(self) -> None:
        secret_prompt = "Do not echo this prompt or model output."
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            text=secret_prompt,
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(
            scope=self.scope,
            reply_text=secret_prompt,
            calls=calls,
        )

        result = notify_completion(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_notify=True,
            transport=transport,
            env=self.env,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.event_key, event_key(self.scope))
        self.assertEqual(result.team_id, FIXTURE_TEAM_ID)
        self.assertEqual(result.channel, self.scope.channel)
        self.assertEqual(result.thread_ts, self.scope.parent_ts)
        self.assertEqual(result.message_ts, "1700000009.000900")
        self.assertEqual(
            [c["method"] for c in calls],
            ["auth.test", "conversations.replies", "chat.postMessage"],
        )
        post_payload = calls[2]["payload"]
        self.assertEqual(post_payload["channel"], self.scope.channel)
        self.assertEqual(post_payload["thread_ts"], self.scope.parent_ts)
        self.assertIn(COMPLETION_TEXT, post_payload["text"])
        self.assertNotIn(secret_prompt, post_payload["text"])

    def test_digest_mismatch_rejected(self) -> None:
        _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        with self.assertRaises(NotifyDigestError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest="0" * 64,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_cross_workspace_blocked_before_send(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(
            scope=self.scope,
            team_id=OTHER_TEAM_ID,
            calls=calls,
        )

        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual([c["method"] for c in calls], ["auth.test"])

    def test_wrong_reply_blocked_before_send(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        bad_cases = [
            {
                "type": "message",
                "channel": self.scope.channel,
                "thread_ts": self.scope.parent_ts,
                "ts": "1700000001.999999",
                "user": self.scope.sender,
                "text": "wrong ts",
            },
            {
                "type": "message",
                "channel": self.scope.channel,
                "thread_ts": "1700000000.999999",
                "ts": self.scope.message_ts,
                "user": self.scope.sender,
                "text": "wrong parent",
            },
            {
                "type": "message",
                "channel": self.scope.channel,
                "thread_ts": self.scope.parent_ts,
                "ts": self.scope.message_ts,
                "user": "U99999999",
                "text": "wrong sender",
            },
            {
                "type": "message",
                "channel": "C99999999",
                "thread_ts": self.scope.parent_ts,
                "ts": self.scope.message_ts,
                "user": self.scope.sender,
                "text": "wrong channel",
            },
        ]
        for override in bad_cases:
            calls: list[dict[str, Any]] = []
            transport = _make_fake_transport(
                scope=self.scope,
                reply_override=override,
                calls=calls,
            )
            with self.assertRaises(OriginalReplyMismatchError):
                notify_completion(
                    state_db=self.state_db,
                    scope=self.scope,
                    expected_team_id=FIXTURE_TEAM_ID,
                    approval_digest=digest,
                    approve_notify=True,
                    transport=transport,
                    env=self.env,
                )
            self.assertEqual(
                [c["method"] for c in calls],
                ["auth.test", "conversations.replies"],
            )

    def test_unknown_and_non_completed_event_holds_block_send(self) -> None:
        for idx, status in enumerate(("unknown", "claimed", "failed")):
            scope = _make_scope(message_ts=f"170000000{idx}.000200")
            digest = _seed_event(self.state_db, scope, status=status)
            calls: list[dict[str, Any]] = []
            transport = _make_fake_transport(scope=scope, calls=calls)
            expected_exc = UnknownHoldError if status == "unknown" else EventStateError
            with self.assertRaises(expected_exc):
                notify_completion(
                    state_db=self.state_db,
                    scope=scope,
                    expected_team_id=FIXTURE_TEAM_ID,
                    approval_digest=digest,
                    approve_notify=True,
                    transport=transport,
                    env=self.env,
                )
            self.assertEqual(calls, [])

    def test_timeout_leaves_pending_hold_and_blocks_retry(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
            calls=calls,
        )

        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(
            [c["method"] for c in calls],
            ["auth.test", "conversations.replies", "chat.postMessage"],
        )

        # Verify state ledger recorded an unknown hold.
        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT status FROM notification_claims WHERE event_key = ?",
                (event_key(self.scope),),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "unknown")
        finally:
            conn.close()

        # Retry must be blocked before any network call.
        retry_calls: list[dict[str, Any]] = []
        retry_transport = _make_fake_transport(scope=self.scope, calls=retry_calls)
        with self.assertRaises(PendingNotifyError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=retry_transport,
                env=self.env,
            )
        self.assertEqual(retry_calls, [])

    def test_duplicate_send_blocked(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        first = notify_completion(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_notify=True,
            transport=transport,
            env=self.env,
        )
        self.assertTrue(first.ok)

        dup_calls: list[dict[str, Any]] = []
        dup_transport = _make_fake_transport(scope=self.scope, calls=dup_calls)
        with self.assertRaises(DuplicateNotifyError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=dup_transport,
                env=self.env,
            )
        self.assertEqual(dup_calls, [])

    def test_preview_helper_returns_completion_only_payload(self) -> None:
        preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest="a" * 64,
        )
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(preview["event_key"], event_key(self.scope))
        self.assertEqual(preview["team_id"], FIXTURE_TEAM_ID)
        self.assertEqual(preview["channel"], self.scope.channel)
        self.assertEqual(preview["thread_ts"], self.scope.parent_ts)
        self.assertIn(COMPLETION_TEXT, preview["outgoing_text"])

    def test_missing_team_id_column_in_event_claims_denied(self) -> None:
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            include_team_column=False,
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_null_team_id_in_event_claims_denied(self) -> None:
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            team_id=None,
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_mismatched_team_id_in_event_claims_denied(self) -> None:
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            team_id=OTHER_TEAM_ID,
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)

        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_attachment_edited_multiple_and_team_mismatch_reply_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        base_msg = {
            "type": "message",
            "channel": self.scope.channel,
            "thread_ts": self.scope.parent_ts,
            "ts": self.scope.message_ts,
            "user": self.scope.sender,
            "text": "Sensitive prompt text that must never be echoed.",
        }

        attachment_msg = dict(base_msg, attachments=[{"text": "attached"}])
        files_msg = dict(base_msg, files=[{"id": "F01234567"}])
        edited_msg = dict(base_msg, edited={"user": self.scope.sender, "ts": "1700000002.000000"})
        extra_msg = dict(base_msg, ts="1700000002.000300")

        for resp_override in (
            {"ok": True, "messages": [attachment_msg]},
            {"ok": True, "messages": [files_msg]},
            {"ok": True, "messages": [edited_msg]},
            {"ok": True, "messages": [base_msg, extra_msg]},
            {"ok": True, "messages": [base_msg], "has_more": True},
        ):
            calls: list[dict[str, Any]] = []
            transport = _make_fake_transport(
                scope=self.scope,
                replies_response_override=resp_override,
                calls=calls,
            )
            with self.assertRaises(OriginalReplyMismatchError):
                notify_completion(
                    state_db=self.state_db,
                    scope=self.scope,
                    expected_team_id=FIXTURE_TEAM_ID,
                    approval_digest=digest,
                    approve_notify=True,
                    transport=transport,
                    env=self.env,
                )
            self.assertEqual(
                [c["method"] for c in calls],
                ["auth.test", "conversations.replies"],
            )

        team_mismatch_msg = dict(base_msg, team=OTHER_TEAM_ID)
        calls = []
        transport = _make_fake_transport(
            scope=self.scope,
            reply_override=team_mismatch_msg,
            calls=calls,
        )
        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(
            [c["method"] for c in calls],
            ["auth.test", "conversations.replies"],
        )

    def test_reconcile_ambiguous_receipt_confirms_without_resending(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
            calls=calls,
        )

        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )

        # Readback finds the posted completion reply; reconcile confirms without posting.
        reconcile_calls: list[dict[str, Any]] = []
        reconcile_transport = _make_fake_transport(
            scope=self.scope,
            readback_response_override={
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "channel": self.scope.channel,
                        "thread_ts": self.scope.parent_ts,
                        "ts": "1700000009.000900",
                        "user": "U90000001",
                        "text": preview["outgoing_text"],
                    }
                ],
            },
            calls=reconcile_calls,
        )
        reconciled = reconcile_completion_notification(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_read=True,
            transport=reconcile_transport,
            env=self.env,
        )
        self.assertTrue(reconciled.ok)
        self.assertEqual(reconciled.status, "sent")
        self.assertEqual(reconciled.message_ts, "1700000009.000900")
        self.assertNotIn("chat.postMessage", [c["method"] for c in reconcile_calls])

        # Subsequent send is blocked as duplicate before any network call.
        dup_calls: list[dict[str, Any]] = []
        dup_transport = _make_fake_transport(scope=self.scope, calls=dup_calls)
        with self.assertRaises(DuplicateNotifyError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=dup_transport,
                env=self.env,
            )
        self.assertEqual(dup_calls, [])

    def test_reconcile_not_found_retains_hold_without_resending(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )

        reconcile_calls: list[dict[str, Any]] = []
        reconcile_transport = _make_fake_transport(
            scope=self.scope,
            readback_response_override={"ok": True, "messages": []},
            calls=reconcile_calls,
        )
        with self.assertRaises(PendingNotifyError):
            reconcile_completion_notification(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_read=True,
                transport=reconcile_transport,
                env=self.env,
            )
        self.assertNotIn("chat.postMessage", [c["method"] for c in reconcile_calls])

        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT status FROM notification_claims WHERE event_key = ?",
                (event_key(self.scope),),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "unknown")
        finally:
            conn.close()

    def test_team_id_validation_aligned_to_dispatch(self) -> None:
        for valid_team in ("T" + "A" * 8, "T" + "0" * 20):
            with self.subTest(valid_team=valid_team):
                preview = preview_completion_notification(
                    scope=self.scope,
                    expected_team_id=valid_team,
                    approval_digest="a" * 64,
                )
                self.assertEqual(preview["team_id"], valid_team)

        for bad_team in (
            "E01234567",
            "E" + "A" * 8,
            "T" + "A" * 7,
            "T" + "A" * 21,
            "t01234567",
            "T01234567\n",
        ):
            with self.subTest(bad_team=bad_team):
                with self.assertRaises(NotifyError):
                    preview_completion_notification(
                        scope=self.scope,
                        expected_team_id=bad_team,
                        approval_digest="a" * 64,
                    )

    def test_response_level_team_and_team_id_mismatch_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        base_msg = {
            "type": "message",
            "channel": self.scope.channel,
            "thread_ts": self.scope.parent_ts,
            "ts": self.scope.message_ts,
            "user": self.scope.sender,
            "text": "Sensitive prompt text that must never be echoed.",
        }
        for field in ("team", "team_id"):
            with self.subTest(field=field):
                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(
                    scope=self.scope,
                    replies_response_override={
                        "ok": True,
                        field: OTHER_TEAM_ID,
                        "messages": [base_msg],
                    },
                    calls=calls,
                )
                with self.assertRaises(WorkspaceMismatchError):
                    notify_completion(
                        state_db=self.state_db,
                        scope=self.scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_notify=True,
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(
                    [c["method"] for c in calls],
                    ["auth.test", "conversations.replies"],
                )

    def test_empty_original_reply_text_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        for bad_text in ("", "   \n\t  ", None):
            with self.subTest(bad_text=bad_text):
                msg: dict[str, Any] = {
                    "type": "message",
                    "channel": self.scope.channel,
                    "thread_ts": self.scope.parent_ts,
                    "ts": self.scope.message_ts,
                    "user": self.scope.sender,
                }
                if bad_text is not None:
                    msg["text"] = bad_text
                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(
                    scope=self.scope,
                    reply_override=msg,
                    calls=calls,
                )
                with self.assertRaises(OriginalReplyMismatchError):
                    notify_completion(
                        state_db=self.state_db,
                        scope=self.scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_notify=True,
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(
                    [c["method"] for c in calls],
                    ["auth.test", "conversations.replies"],
                )

    def test_original_reply_text_digest_mismatch_rejected(self) -> None:
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            text="Approved original prompt text.",
        )
        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(
            scope=self.scope,
            reply_text="Different tampered reply text.",
            calls=calls,
        )
        with self.assertRaises(NotifyDigestError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(
            [c["method"] for c in calls],
            ["auth.test", "conversations.replies"],
        )

    def test_reply_team_mismatch_takes_precedence_over_shared_reply_validation(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        base_msg = {
            "type": "message",
            "channel": self.scope.channel,
            "thread_ts": self.scope.parent_ts,
            "ts": self.scope.message_ts,
            "user": self.scope.sender,
            "text": "Sensitive prompt text that must never be echoed.",
            "team": OTHER_TEAM_ID,
        }
        for extra in (
            {"attachments": [{"text": "attached"}]},
            {"type": "channel_join"},
            {"user": "U99999999"},
            {"text": ""},
        ):
            with self.subTest(extra=extra):
                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(
                    scope=self.scope,
                    reply_override=dict(base_msg, **extra),
                    calls=calls,
                )
                with self.assertRaises(WorkspaceMismatchError):
                    notify_completion(
                        state_db=self.state_db,
                        scope=self.scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_notify=True,
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(
                    [c["method"] for c in calls],
                    ["auth.test", "conversations.replies"],
                )

    def test_non_string_original_reply_sender_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        for bad_user in (None, [self.scope.sender], 0):
            with self.subTest(bad_user=bad_user):
                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(
                    scope=self.scope,
                    reply_override={
                        "type": "message",
                        "channel": self.scope.channel,
                        "thread_ts": self.scope.parent_ts,
                        "ts": self.scope.message_ts,
                        "user": bad_user,
                        "text": "Sensitive prompt text that must never be echoed.",
                    },
                    calls=calls,
                )
                with self.assertRaises(OriginalReplyMismatchError):
                    notify_completion(
                        state_db=self.state_db,
                        scope=self.scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_notify=True,
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(
                    [c["method"] for c in calls],
                    ["auth.test", "conversations.replies"],
                )

    def test_reconcile_without_approve_read_consent_rejected(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        timeout_transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=timeout_transport,
                env=self.env,
            )

        for bad_consent in (False, 1, "yes", None):
            with self.subTest(bad_consent=bad_consent):
                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(scope=self.scope, calls=calls)
                with self.assertRaises(NotifyConsentError):
                    reconcile_completion_notification(
                        state_db=self.state_db,
                        scope=self.scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_read=bad_consent,  # type: ignore[arg-type]
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(calls, [])

    def test_cli_reconcile_requires_approve_read_flag(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        timeout_transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=timeout_transport,
                env=self.env,
            )

        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = main(
            [
                "--reconcile",
                "--state-db",
                str(self.state_db),
                "--channel",
                self.scope.channel,
                "--parent-ts",
                self.scope.parent_ts,
                "--message-ts",
                self.scope.message_ts,
                "--sender",
                self.scope.sender,
                "--team-id",
                FIXTURE_TEAM_ID,
                "--approval-digest",
                digest,
            ],
            env=self.env,
            transport=transport,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertIn("--approve-read", stderr.getvalue())
        self.assertEqual(calls, [])

        ok_calls: list[dict[str, Any]] = []
        ok_transport = _make_fake_transport(
            scope=self.scope,
            readback_response_override={
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "channel": self.scope.channel,
                        "thread_ts": self.scope.parent_ts,
                        "ts": "1700000009.000900",
                        "user": "U90000001",
                        "text": preview["outgoing_text"],
                    }
                ],
            },
            calls=ok_calls,
        )
        ok_stdout = io.StringIO()
        ok_stderr = io.StringIO()
        ok_code = main(
            [
                "--reconcile",
                "--approve-read",
                "--state-db",
                str(self.state_db),
                "--channel",
                self.scope.channel,
                "--parent-ts",
                self.scope.parent_ts,
                "--message-ts",
                self.scope.message_ts,
                "--sender",
                self.scope.sender,
                "--team-id",
                FIXTURE_TEAM_ID,
                "--approval-digest",
                digest,
            ],
            env=self.env,
            transport=ok_transport,
            stdout=ok_stdout,
            stderr=ok_stderr,
        )
        self.assertEqual(ok_code, 0, ok_stderr.getvalue())
        self.assertNotIn("chat.postMessage", [c["method"] for c in ok_calls])
        data = json.loads(ok_stdout.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "sent")

    def test_stale_finish_cannot_overwrite_sent_state(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        transport = _make_fake_transport(scope=self.scope)
        first = notify_completion(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_notify=True,
            transport=transport,
            env=self.env,
        )
        self.assertEqual(first.message_ts, "1700000009.000900")

        key = event_key(self.scope)
        _finish_notification(
            self.state_db,
            key=key,
            status="unknown",
            message_ts=None,
            error="notify_outcome_unknown",
        )
        _finish_notification(
            self.state_db,
            key=key,
            status="sent",
            message_ts=None,
            error="stale_overwrite",
        )

        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT status, message_ts, error FROM notification_claims WHERE event_key = ?",
                (key,),
            ).fetchone()
            self.assertEqual(row, ("sent", "1700000009.000900", None))
        finally:
            conn.close()

    def test_missing_or_empty_host_provider_metadata_rejected(self) -> None:
        bad_metadata_cases = [
            ("", "claude"),
            ("   ", "claude"),
            ("worker-a", ""),
            ("worker-a", "   "),
        ]
        for idx, (bad_host, bad_provider) in enumerate(bad_metadata_cases):
            with self.subTest(host=bad_host, provider=bad_provider):
                scope = _make_scope(message_ts=f"170000001{idx}.000200")
                key = event_key(scope)
                digest = _seed_event(self.state_db, scope, status="completed")

                # Current schema enforces non-empty host/provider via CHECK constraint.
                conn = sqlite3.connect(str(self.state_db))
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            "UPDATE event_claims SET host = ?, provider = ? WHERE event_key = ?",
                            (bad_host, bad_provider, key),
                        )
                    conn.rollback()
                finally:
                    conn.close()

                # Genuine isolated legacy fixture without CHECK constraints must still fail closed.
                legacy_metadata_db = self.root / f"legacy_metadata_{idx}.sqlite3"
                _create_private_sqlite_file(legacy_metadata_db)
                legacy_conn = sqlite3.connect(str(legacy_metadata_db))
                try:
                    legacy_conn.execute(
                        """
                        CREATE TABLE event_claims (
                            event_key TEXT PRIMARY KEY,
                            status TEXT NOT NULL,
                            approval_digest TEXT NOT NULL,
                            team_id TEXT NOT NULL,
                            host TEXT,
                            provider TEXT
                        )
                        """
                    )
                    legacy_conn.execute(
                        """
                        INSERT INTO event_claims (
                            event_key, status, approval_digest, team_id, host, provider
                        ) VALUES (?, 'completed', ?, ?, ?, ?)
                        """,
                        (key, digest, FIXTURE_TEAM_ID, bad_host, bad_provider),
                    )
                    legacy_conn.commit()
                finally:
                    legacy_conn.close()

                calls: list[dict[str, Any]] = []
                transport = _make_fake_transport(scope=scope, calls=calls)
                with self.assertRaises(EventStateError):
                    notify_completion(
                        state_db=legacy_metadata_db,
                        scope=scope,
                        expected_team_id=FIXTURE_TEAM_ID,
                        approval_digest=digest,
                        approve_notify=True,
                        transport=transport,
                        env=self.env,
                    )
                self.assertEqual(calls, [])

        # Missing host/provider columns in event_claims must also be rejected.
        legacy_db = self.root / "legacy.sqlite3"
        legacy_scope = _make_scope(message_ts="1700000020.000200")
        legacy_key = event_key(legacy_scope)
        legacy_digest = "a" * 64
        _create_private_sqlite_file(legacy_db)
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.execute(
                """
                CREATE TABLE event_claims (
                    event_key TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    approval_digest TEXT NOT NULL,
                    team_id TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO event_claims (event_key, status, approval_digest, team_id) VALUES (?, 'completed', ?, ?)",
                (legacy_key, legacy_digest, FIXTURE_TEAM_ID),
            )
            conn.commit()
        finally:
            conn.close()

        legacy_calls: list[dict[str, Any]] = []
        legacy_transport = _make_fake_transport(scope=legacy_scope, calls=legacy_calls)
        with self.assertRaises(EventStateError):
            notify_completion(
                state_db=legacy_db,
                scope=legacy_scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=legacy_digest,
                approve_notify=True,
                transport=legacy_transport,
                env=self.env,
            )
        self.assertEqual(legacy_calls, [])

    def test_reconcile_verifies_original_reply_digest_adversarial(self) -> None:
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            text="Approved original prompt text.",
        )
        preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        timeout_transport = _make_fake_transport(
            scope=self.scope,
            reply_text="Approved original prompt text.",
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=timeout_transport,
                env=self.env,
            )

        reconcile_calls: list[dict[str, Any]] = []
        tampered_transport = _make_fake_transport(
            scope=self.scope,
            reply_text="Tampered prompt text during reconcile.",
            readback_response_override={
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "channel": self.scope.channel,
                        "thread_ts": self.scope.parent_ts,
                        "ts": "1700000009.000900",
                        "user": "U90000001",
                        "text": preview["outgoing_text"],
                    }
                ],
            },
            calls=reconcile_calls,
        )
        with self.assertRaises(NotifyDigestError):
            reconcile_completion_notification(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_read=True,
                transport=tampered_transport,
                env=self.env,
            )
        self.assertEqual(
            [c["method"] for c in reconcile_calls],
            ["auth.test", "conversations.replies"],
        )

        # Hold must remain unknown and not be marked sent.
        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT status FROM notification_claims WHERE event_key = ?",
                (event_key(self.scope),),
            ).fetchone()
            self.assertEqual(row, ("unknown",))
        finally:
            conn.close()

    def test_reconcile_rejects_mismatched_notification_claim_digest(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        timeout_transport = _make_fake_transport(
            scope=self.scope,
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_notify=True,
                transport=timeout_transport,
                env=self.env,
            )

        conn = sqlite3.connect(str(self.state_db))
        try:
            conn.execute(
                "UPDATE notification_claims SET approval_digest = ? WHERE event_key = ?",
                ("f" * 64, event_key(self.scope)),
            )
            conn.commit()
        finally:
            conn.close()

        calls: list[dict[str, Any]] = []
        transport = _make_fake_transport(scope=self.scope, calls=calls)
        with self.assertRaises(NotifyDigestError):
            reconcile_completion_notification(
                state_db=self.state_db,
                scope=self.scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=digest,
                approve_read=True,
                transport=transport,
                env=self.env,
            )
        self.assertEqual(calls, [])

    def test_opaque_job_id_format_and_data_minimization_across_preview_post_and_reconcile(
        self,
    ) -> None:
        secret_prompt = "Sensitive prompt text that must never leak."
        digest = _seed_event(
            self.state_db,
            self.scope,
            status="completed",
            text=secret_prompt,
        )
        raw_key = event_key(self.scope)
        expected_job_id = "notify:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
        expected_text = f"[job:{expected_job_id}] {COMPLETION_TEXT}"

        # Preview uses stable opaque job_id and omits raw identifiers and prompt text.
        preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        self.assertEqual(preview["event_key"], raw_key)
        self.assertEqual(preview["job_id"], expected_job_id)
        self.assertEqual(preview["outgoing_text"], expected_text)
        for forbidden in (
            raw_key,
            self.scope.channel,
            self.scope.parent_ts,
            self.scope.message_ts,
            self.scope.sender,
            FIXTURE_TEAM_ID,
            secret_prompt,
        ):
            self.assertNotIn(forbidden, preview["job_id"])
            self.assertNotIn(forbidden, preview["outgoing_text"])

        # Deterministic across calls and distinct for a different scope.
        preview_repeat = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        self.assertEqual(preview_repeat["job_id"], expected_job_id)
        other_scope = _make_scope(message_ts="1700000099.000200")
        other_preview = preview_completion_notification(
            scope=other_scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
        )
        self.assertNotEqual(other_preview["job_id"], expected_job_id)

        # Post uses the same opaque job_id, keeps local ledger key unchanged, and leaks no raw identifiers.
        post_calls: list[dict[str, Any]] = []
        post_transport = _make_fake_transport(
            scope=self.scope,
            reply_text=secret_prompt,
            calls=post_calls,
        )
        posted = notify_completion(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_notify=True,
            transport=post_transport,
            env=self.env,
        )
        self.assertEqual(posted.event_key, raw_key)
        self.assertEqual(posted.outgoing_text, expected_text)
        post_payload = post_calls[2]["payload"]
        self.assertEqual(post_payload["text"], expected_text)
        for forbidden in (
            raw_key,
            self.scope.channel,
            self.scope.parent_ts,
            self.scope.message_ts,
            self.scope.sender,
            FIXTURE_TEAM_ID,
            secret_prompt,
        ):
            self.assertNotIn(forbidden, post_payload["text"])

        # Local ledger keys remain unchanged raw event_key.
        conn = sqlite3.connect(str(self.state_db))
        try:
            claim_row = conn.execute(
                "SELECT event_key, status FROM notification_claims WHERE event_key = ?",
                (raw_key,),
            ).fetchone()
            self.assertEqual(claim_row, (raw_key, "sent"))
            receipt_row = conn.execute(
                "SELECT job_id, outgoing_text FROM chat_receipts WHERE payload_hash = ?",
                (posted.payload_hash,),
            ).fetchone()
            self.assertEqual(receipt_row, (expected_job_id, expected_text))
        finally:
            conn.close()

        # Reconcile matches the opaque job_id format on readback and keeps local ledger key unchanged.
        rec_scope = _make_scope(message_ts="1700000055.000200")
        rec_key = event_key(rec_scope)
        rec_job_id = "notify:" + hashlib.sha256(rec_key.encode("utf-8")).hexdigest()[:32]
        rec_expected_text = f"[job:{rec_job_id}] {COMPLETION_TEXT}"
        rec_digest = _seed_event(
            self.state_db,
            rec_scope,
            status="completed",
            text=secret_prompt,
        )
        timeout_transport = _make_fake_transport(
            scope=rec_scope,
            reply_text=secret_prompt,
            post_exception=TimeoutError("timed out"),
        )
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                scope=rec_scope,
                expected_team_id=FIXTURE_TEAM_ID,
                approval_digest=rec_digest,
                approve_notify=True,
                transport=timeout_transport,
                env=self.env,
            )

        reconcile_calls: list[dict[str, Any]] = []
        reconcile_transport = _make_fake_transport(
            scope=rec_scope,
            reply_text=secret_prompt,
            readback_response_override={
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "channel": rec_scope.channel,
                        "thread_ts": rec_scope.parent_ts,
                        "ts": "1700000059.000900",
                        "user": "U90000001",
                        "text": rec_expected_text,
                    }
                ],
            },
            calls=reconcile_calls,
        )
        reconciled = reconcile_completion_notification(
            state_db=self.state_db,
            scope=rec_scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=rec_digest,
            approve_read=True,
            transport=reconcile_transport,
            env=self.env,
        )
        self.assertTrue(reconciled.ok)
        self.assertEqual(reconciled.event_key, rec_key)
        self.assertEqual(reconciled.outgoing_text, rec_expected_text)
        self.assertNotIn("chat.postMessage", [c["method"] for c in reconcile_calls])
        for forbidden in (
            rec_key,
            rec_scope.channel,
            rec_scope.parent_ts,
            rec_scope.message_ts,
            rec_scope.sender,
            FIXTURE_TEAM_ID,
            secret_prompt,
        ):
            self.assertNotIn(forbidden, reconciled.outgoing_text)

    def test_missing_state_ledger_path_is_refused_without_creating_anything(self) -> None:
        # The real ledger holds the completed event; the operator mistypes its path.
        digest = _seed_event(self.state_db, self.scope, status="completed")
        before = sorted(p.name for p in self.root.iterdir())
        receipts = self.root / "receipts.sqlite3"

        operations = {
            "send": lambda **kw: notify_completion(approve_notify=True, **kw),
            "reconcile": lambda **kw: reconcile_completion_notification(
                approve_read=True, **kw
            ),
            "resend": lambda **kw: resend_unsent_completion_notification(
                approve_notify=True, approve_resend=True, **kw
            ),
        }
        missing_paths = (
            self.root / "typo" / "state.sqlite3",
            self.root / "state-typo.sqlite3",
        )
        for name, operation in operations.items():
            for missing in missing_paths:
                for receipt_db in (None, receipts):
                    with self.subTest(
                        operation=name, missing=missing.name, receipt_db=receipt_db
                    ):
                        calls: list[dict[str, Any]] = []
                        with self.assertRaises(EventStateError) as ctx:
                            operation(
                                state_db=missing,
                                scope=self.scope,
                                expected_team_id=FIXTURE_TEAM_ID,
                                approval_digest=digest,
                                receipt_db=receipt_db,
                                transport=_make_fake_transport(
                                    scope=self.scope, calls=calls
                                ),
                                env=self.env,
                            )
                        self.assertNotIn(str(self.root), str(ctx.exception))
                        self.assertEqual(calls, [])
                        self.assertFalse(missing.exists())
                        self.assertFalse((self.root / "typo").exists())
                        self.assertFalse(receipts.exists())
                        self.assertEqual(
                            sorted(p.name for p in self.root.iterdir()), before
                        )

        # The real ledger was not touched and still accepts the approved send.
        conn = sqlite3.connect(str(self.state_db))
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'notification_claims'"
                ).fetchone()
            )
        finally:
            conn.close()
        result = notify_completion(
            state_db=self.state_db,
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=digest,
            approve_notify=True,
            transport=_make_fake_transport(scope=self.scope),
            env=self.env,
        )
        self.assertEqual(result.status, "sent")

    def test_cli_send_with_missing_state_ledger_path_creates_nothing(self) -> None:
        digest = _seed_event(self.state_db, self.scope, status="completed")
        missing = self.root / "typo" / "state.sqlite3"
        calls: list[dict[str, Any]] = []
        stdout = io.StringIO()
        stderr = io.StringIO()

        code = main(
            [
                "--send",
                "--approve-notify",
                "--state-db",
                str(missing),
                "--channel",
                self.scope.channel,
                "--parent-ts",
                self.scope.parent_ts,
                "--message-ts",
                self.scope.message_ts,
                "--sender",
                self.scope.sender,
                "--team-id",
                FIXTURE_TEAM_ID,
                "--approval-digest",
                digest,
            ],
            env=self.env,
            transport=_make_fake_transport(scope=self.scope, calls=calls),
            stdout=stdout,
            stderr=stderr,
        )

        self.assertEqual(code, 1)
        self.assertEqual(calls, [])
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().startswith("error: "))
        self.assertNotIn(str(self.root), stderr.getvalue())
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())


class TestNotifyInterruptionRecovery(unittest.TestCase):
    """Interrupted, rejected, and ledger-failure outcomes of an approved send."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "state.sqlite3"
        self.scope = _make_scope()
        self.key = event_key(self.scope)
        self.env = {TOKEN_ENV_VAR: FIXTURE_TOKEN}
        self.digest = _seed_event(self.state_db, self.scope, status="completed")
        self.preview = preview_completion_notification(
            scope=self.scope,
            expected_team_id=FIXTURE_TEAM_ID,
            approval_digest=self.digest,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _send(self, transport: Any, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "state_db": self.state_db,
            "scope": self.scope,
            "expected_team_id": FIXTURE_TEAM_ID,
            "approval_digest": self.digest,
            "approve_notify": True,
            "transport": transport,
            "env": self.env,
        }
        kwargs.update(overrides)
        return notify_completion(**kwargs)

    def _reconcile(self, transport: Any, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "state_db": self.state_db,
            "scope": self.scope,
            "expected_team_id": FIXTURE_TEAM_ID,
            "approval_digest": self.digest,
            "approve_read": True,
            "transport": transport,
            "env": self.env,
        }
        kwargs.update(overrides)
        return reconcile_completion_notification(**kwargs)

    def _resend(self, transport: Any, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "state_db": self.state_db,
            "scope": self.scope,
            "expected_team_id": FIXTURE_TEAM_ID,
            "approval_digest": self.digest,
            "approve_notify": True,
            "approve_resend": True,
            "transport": transport,
            "env": self.env,
        }
        kwargs.update(overrides)
        return resend_unsent_completion_notification(**kwargs)

    def _claim_row(self) -> tuple[Any, ...] | None:
        conn = sqlite3.connect(str(self.state_db))
        try:
            return conn.execute(
                "SELECT status, message_ts, error FROM notification_claims WHERE event_key = ?",
                (self.key,),
            ).fetchone()
        finally:
            conn.close()

    def _receipt_row(self) -> tuple[Any, ...] | None:
        conn = sqlite3.connect(str(self.state_db))
        try:
            return conn.execute(
                "SELECT status, message_ts FROM chat_receipts WHERE payload_hash = ?",
                (self.preview["payload_hash"],),
            ).fetchone()
        finally:
            conn.close()

    def _execute(self, sql: str) -> None:
        conn = sqlite3.connect(str(self.state_db))
        try:
            conn.executescript(sql)
            conn.commit()
        finally:
            conn.close()

    def _posts(self, calls: list[dict[str, Any]]) -> int:
        return [c["method"] for c in calls].count("chat.postMessage")

    def _interrupt_before_delivery(self) -> None:
        """Claim the notification, then stop before any receipt or post exists."""
        with mock.patch(
            "agency.notify.send_notification", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._send(_make_fake_transport(scope=self.scope))
        self.assertEqual(self._claim_row(), ("pending", None, None))

    def test_pending_claim_with_sent_receipt_reconciles_with_zero_posts(self) -> None:
        # The post succeeds and the receipt is durable, but the claim update fails.
        self._execute(
            _NOTIFY_SCHEMA_SQL
            + "CREATE TRIGGER block_finish BEFORE UPDATE ON notification_claims "
            "BEGIN SELECT RAISE(ABORT, 'private-ledger-detail'); END;"
        )
        send_calls: list[dict[str, Any]] = []
        with self.assertRaises(NotifyLedgerError) as ctx:
            self._send(_make_fake_transport(scope=self.scope, calls=send_calls))
        self.assertNotIn("private-ledger-detail", str(ctx.exception))
        self.assertEqual(self._posts(send_calls), 1)
        self.assertEqual(self._claim_row(), ("pending", None, None))
        self.assertEqual(self._receipt_row(), ("sent", "1700000009.000900"))
        self._execute("DROP TRIGGER block_finish;")

        # A plain retry stays blocked before any network call.
        retry_calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._send(_make_fake_transport(scope=self.scope, calls=retry_calls))
        self.assertEqual(retry_calls, [])

        # Explicit resend is refused; the receipt proves it was already sent.
        resend_calls: list[dict[str, Any]] = []
        with self.assertRaises(DuplicateNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=resend_calls))
        self.assertEqual(resend_calls, [])

        # Reconcile finalizes from the durable receipt without posting.
        reconcile_calls: list[dict[str, Any]] = []
        result = self._reconcile(
            _make_fake_transport(scope=self.scope, calls=reconcile_calls)
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "sent")
        self.assertEqual(result.message_ts, "1700000009.000900")
        self.assertEqual(result.payload_hash, self.preview["payload_hash"])
        self.assertEqual(result.outgoing_text, self.preview["outgoing_text"])
        self.assertEqual(
            [c["method"] for c in reconcile_calls],
            ["auth.test", "conversations.replies"],
        )
        self.assertEqual(self._claim_row(), ("sent", "1700000009.000900", None))

        dup_calls: list[dict[str, Any]] = []
        with self.assertRaises(DuplicateNotifyError):
            self._send(_make_fake_transport(scope=self.scope, calls=dup_calls))
        self.assertEqual(dup_calls, [])

    def test_sent_receipt_reconcile_still_enforces_tenant_and_digest_checks(self) -> None:
        self._send(_make_fake_transport(scope=self.scope))
        self._execute(
            "UPDATE notification_claims SET status = 'pending', message_ts = NULL, "
            "finished_at = NULL;"
        )

        with self.assertRaises(WorkspaceMismatchError):
            self._reconcile(
                _make_fake_transport(scope=self.scope, team_id=OTHER_TEAM_ID)
            )
        with self.assertRaises(NotifyDigestError):
            self._reconcile(
                _make_fake_transport(scope=self.scope, reply_text="Tampered text.")
            )
        with self.assertRaises(NotifyDigestError):
            self._reconcile(
                _make_fake_transport(scope=self.scope), approval_digest="0" * 64
            )
        self.assertEqual(self._claim_row(), ("pending", None, None))

    def test_interrupted_claim_without_receipt_requires_explicit_resend(self) -> None:
        self._interrupt_before_delivery()
        self.assertIsNone(self._receipt_row_or_none())

        # A plain retry is not an automatic resend.
        retry_calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._send(_make_fake_transport(scope=self.scope, calls=retry_calls))
        self.assertEqual(retry_calls, [])

        # Reconcile reports known-not-sent, posts nothing, and keeps the hold.
        reconcile_calls: list[dict[str, Any]] = []
        with self.assertRaises(NotSentNotifyError):
            self._reconcile(
                _make_fake_transport(scope=self.scope, calls=reconcile_calls)
            )
        self.assertEqual(self._posts(reconcile_calls), 0)
        self.assertEqual(self._claim_row(), ("pending", None, None))

        # Resend needs both fresh consents, each exactly True.
        for consent in (
            {"approve_resend": False},
            {"approve_notify": False},
            {"approve_resend": 1},
            {"approve_notify": "yes"},
        ):
            with self.subTest(consent=consent):
                calls: list[dict[str, Any]] = []
                with self.assertRaises(NotifyConsentError):
                    self._resend(
                        _make_fake_transport(scope=self.scope, calls=calls), **consent
                    )
                self.assertEqual(calls, [])
        self.assertEqual(self._claim_row(), ("pending", None, None))

        # A different receipt database cannot prove that nothing was sent.
        other_calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._resend(
                _make_fake_transport(scope=self.scope, calls=other_calls),
                receipt_db=self.root / "other-receipts.sqlite3",
            )
        self.assertEqual(other_calls, [])

        resend_calls: list[dict[str, Any]] = []
        result = self._resend(
            _make_fake_transport(scope=self.scope, calls=resend_calls)
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "sent")
        self.assertEqual(
            [c["method"] for c in resend_calls],
            ["auth.test", "conversations.replies", "chat.postMessage"],
        )
        self.assertEqual(self._claim_row(), ("sent", "1700000009.000900", None))

        again_calls: list[dict[str, Any]] = []
        with self.assertRaises(DuplicateNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=again_calls))
        self.assertEqual(again_calls, [])

    def _receipt_row_or_none(self) -> tuple[Any, ...] | None:
        conn = sqlite3.connect(str(self.state_db))
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_receipts'"
            ).fetchone()
        finally:
            conn.close()
        return self._receipt_row() if has_table else None

    def test_explicit_resend_preserves_approval_and_tenant_checks(self) -> None:
        self._interrupt_before_delivery()

        calls: list[dict[str, Any]] = []
        with self.assertRaises(NotifyDigestError):
            self._resend(
                _make_fake_transport(scope=self.scope, calls=calls),
                approval_digest="0" * 64,
            )
        self.assertEqual(calls, [])

        with self.assertRaises(WorkspaceMismatchError):
            self._resend(
                _make_fake_transport(scope=self.scope, calls=calls),
                expected_team_id=OTHER_TEAM_ID,
            )
        self.assertEqual(calls, [])

        with self.assertRaises(WorkspaceMismatchError):
            self._resend(
                _make_fake_transport(
                    scope=self.scope, team_id=OTHER_TEAM_ID, calls=calls
                )
            )
        with self.assertRaises(NotifyDigestError):
            self._resend(
                _make_fake_transport(
                    scope=self.scope, reply_text="Tampered text.", calls=calls
                )
            )
        self.assertEqual(self._posts(calls), 0)
        self.assertEqual(self._claim_row(), ("pending", None, None))

    def test_resend_without_any_claim_is_refused(self) -> None:
        calls: list[dict[str, Any]] = []
        with self.assertRaises(EventStateError):
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertEqual(calls, [])

    def test_definitive_rejection_is_known_not_sent_and_recoverable(self) -> None:
        send_calls: list[dict[str, Any]] = []
        with self.assertRaises(NotSentNotifyError) as ctx:
            self._send(
                _make_fake_transport(
                    scope=self.scope,
                    post_response_override={"ok": False, "error": "channel_not_found"},
                    calls=send_calls,
                )
            )
        self.assertIsInstance(ctx.exception, PendingNotifyError)
        self.assertEqual(self._posts(send_calls), 1)
        self.assertEqual(self._claim_row(), ("pending", None, "slack_rejected"))
        self.assertEqual(self._receipt_row(), ("pending", None))

        retry_calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._send(_make_fake_transport(scope=self.scope, calls=retry_calls))
        self.assertEqual(retry_calls, [])

        reconcile_calls: list[dict[str, Any]] = []
        with self.assertRaises(NotSentNotifyError):
            self._reconcile(
                _make_fake_transport(scope=self.scope, calls=reconcile_calls)
            )
        self.assertEqual(self._posts(reconcile_calls), 0)
        self.assertEqual(self._claim_row(), ("pending", None, "slack_rejected"))

        resend_calls: list[dict[str, Any]] = []
        result = self._resend(
            _make_fake_transport(scope=self.scope, calls=resend_calls)
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(self._posts(resend_calls), 1)
        self.assertEqual(self._claim_row(), ("sent", "1700000009.000900", None))
        self.assertEqual(self._receipt_row(), ("sent", "1700000009.000900"))

    def test_non_definitive_rejection_stays_on_unknown_hold(self) -> None:
        for response in (
            {"ok": False, "error": "fatal_error"},
            {"ok": False, "error": "internal_error"},
            {"ok": False},
            {"ok": False, "error": ["channel_not_found"]},
            {"error": "channel_not_found"},
        ):
            with self.subTest(response=response):
                scope = _make_scope(
                    message_ts=f"17000001{len(repr(response)):02d}.000200"
                )
                digest = _seed_event(self.state_db, scope, status="completed")
                with self.assertRaises(NotifyTransportError):
                    self._send(
                        _make_fake_transport(
                            scope=scope, post_response_override=response
                        ),
                        scope=scope,
                        approval_digest=digest,
                    )
                calls: list[dict[str, Any]] = []
                with self.assertRaises(PendingNotifyError) as ctx:
                    self._resend(
                        _make_fake_transport(scope=scope, calls=calls),
                        scope=scope,
                        approval_digest=digest,
                    )
                self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
                self.assertEqual(calls, [])

    def test_unknown_hold_is_never_resent(self) -> None:
        with self.assertRaises(NotifyTransportError):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=TimeoutError("timed out")
                )
            )
        self.assertEqual(self._claim_row(), ("unknown", None, "notify_outcome_unknown"))

        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertEqual(calls, [])

        # A readback miss is not proof of non-delivery; the hold stays unknown.
        with self.assertRaises(PendingNotifyError) as ctx:
            self._reconcile(
                _make_fake_transport(
                    scope=self.scope,
                    readback_response_override={"ok": True, "messages": []},
                )
            )
        self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
        self.assertEqual(self._claim_row(), ("unknown", None, "reconcile_not_found"))

        with self.assertRaises(PendingNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertEqual(calls, [])

    def test_interruption_during_post_is_ambiguous_and_never_resent(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=KeyboardInterrupt()
                )
            )
        self.assertEqual(self._claim_row(), ("pending", None, None))
        self.assertEqual(self._receipt_row(), ("pending", None))

        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError) as ctx:
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
        self.assertEqual(calls, [])
        self.assertEqual(self._receipt_row(), ("pending", None))

        reconcile_calls: list[dict[str, Any]] = []
        result = self._reconcile(
            _make_fake_transport(
                scope=self.scope,
                readback_response_override={
                    "ok": True,
                    "messages": [
                        {
                            "type": "message",
                            "channel": self.scope.channel,
                            "thread_ts": self.scope.parent_ts,
                            "ts": "1700000009.000900",
                            "user": "U90000001",
                            "text": self.preview["outgoing_text"],
                        }
                    ],
                },
                calls=reconcile_calls,
            )
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(self._posts(reconcile_calls), 0)

    def test_receipt_store_failure_before_post_is_known_not_sent(self) -> None:
        calls: list[dict[str, Any]] = []
        with mock.patch(
            "agency.chat._claim_pending",
            side_effect=sqlite3.OperationalError("private-ledger-detail"),
        ):
            with self.assertRaises(NotSentNotifyError) as ctx:
                self._send(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertNotIn("private-ledger-detail", str(ctx.exception))
        self.assertEqual(self._posts(calls), 0)
        self.assertEqual(self._claim_row(), ("pending", None, "post_not_attempted"))

        resend_calls: list[dict[str, Any]] = []
        result = self._resend(
            _make_fake_transport(scope=self.scope, calls=resend_calls)
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(self._posts(resend_calls), 1)

    def test_ledger_sqlite_errors_raise_fixed_safe_error_without_side_effects(self) -> None:
        self._interrupt_before_delivery()
        operations = (self._send, self._reconcile, self._resend)
        messages = set()
        for operation in operations:
            with self.subTest(operation=operation.__name__):
                calls: list[dict[str, Any]] = []
                with mock.patch(
                    "agency.notify._open_state_db",
                    side_effect=sqlite3.OperationalError(
                        "unable to open /private-ledger-detail"
                    ),
                ):
                    with self.assertRaises(NotifyLedgerError) as ctx:
                        operation(_make_fake_transport(scope=self.scope, calls=calls))
                self.assertIsInstance(ctx.exception, NotifyError)
                self.assertNotIn("private-ledger-detail", str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)
                self.assertEqual(calls, [])
                messages.add(str(ctx.exception))
        self.assertEqual(len(messages), 1)
        self.assertEqual(self._claim_row(), ("pending", None, None))

    def test_cli_ledger_sqlite_error_is_fixed_and_sanitized(self) -> None:
        calls: list[dict[str, Any]] = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch(
            "agency.notify._open_state_db",
            side_effect=sqlite3.DatabaseError("private-ledger-detail"),
        ):
            code = main(
                self._cli_args("--send", "--approve-notify"),
                env=self.env,
                transport=_make_fake_transport(scope=self.scope, calls=calls),
                stdout=stdout,
                stderr=stderr,
            )
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().startswith("error: State ledger error"))
        self.assertNotIn("private-ledger-detail", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_ledger_failure_recording_unknown_outcome_keeps_hold(self) -> None:
        self._execute(
            _NOTIFY_SCHEMA_SQL
            + "CREATE TRIGGER block_finish BEFORE UPDATE ON notification_claims "
            "BEGIN SELECT RAISE(ABORT, 'private-ledger-detail'); END;"
        )
        with self.assertRaises(NotifyLedgerError) as ctx:
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=TimeoutError("timed out")
                )
            )
        self.assertNotIn("private-ledger-detail", str(ctx.exception))
        self._execute("DROP TRIGGER block_finish;")
        self.assertEqual(self._claim_row(), ("pending", None, None))
        self.assertEqual(self._receipt_row(), ("pending", None))

        # Pending claim with a pending receipt is ambiguous: no resend.
        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        with self.assertRaises(PendingNotifyError):
            self._send(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertEqual(calls, [])

    def test_claims_table_without_receipt_binding_column_is_upgraded_in_place(self) -> None:
        self._execute(
            """
            CREATE TABLE notification_claims (
                event_key TEXT PRIMARY KEY,
                team_id TEXT NOT NULL,
                approval_digest TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'unknown')),
                message_ts TEXT,
                claimed_at TEXT NOT NULL,
                finished_at TEXT,
                error TEXT
            );
            """
        )
        conn = sqlite3.connect(str(self.state_db))
        try:
            conn.execute(
                "INSERT INTO notification_claims "
                "(event_key, team_id, approval_digest, status, claimed_at) "
                "VALUES (?, ?, ?, 'pending', '2026-01-01T00:00:00+00:00')",
                (self.key, FIXTURE_TEAM_ID, self.digest),
            )
            conn.commit()
        finally:
            conn.close()

        # An unbound pending claim cannot prove non-delivery: resend is refused.
        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError):
            self._resend(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertEqual(calls, [])

        other_scope = _make_scope(message_ts="1700000077.000200")
        other_digest = _seed_event(self.state_db, other_scope, status="completed")
        result = self._send(
            _make_fake_transport(scope=other_scope),
            scope=other_scope,
            approval_digest=other_digest,
        )
        self.assertEqual(result.status, "sent")

    def test_cli_resend_unsent_requires_both_consent_flags(self) -> None:
        self._interrupt_before_delivery()

        for flags in (
            ("--resend-unsent",),
            ("--resend-unsent", "--approve-notify"),
            ("--resend-unsent", "--approve-resend"),
            ("--resend-unsent", "--approve-notify", "--approve-resend", "--send"),
            ("--resend-unsent", "--approve-notify", "--approve-resend", "--reconcile"),
        ):
            with self.subTest(flags=flags):
                calls: list[dict[str, Any]] = []
                stderr = io.StringIO()
                code = main(
                    self._cli_args(*flags),
                    env=self.env,
                    transport=_make_fake_transport(scope=self.scope, calls=calls),
                    stdout=io.StringIO(),
                    stderr=stderr,
                )
                self.assertEqual(code, 2, stderr.getvalue())
                self.assertEqual(calls, [])
        self.assertEqual(self._claim_row(), ("pending", None, None))

        # --send alone never turns into a resend of a held claim.
        send_calls: list[dict[str, Any]] = []
        send_code = main(
            self._cli_args("--send", "--approve-notify", "--approve-resend"),
            env=self.env,
            transport=_make_fake_transport(scope=self.scope, calls=send_calls),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        self.assertEqual(send_code, 1)
        self.assertEqual(send_calls, [])

        ok_calls: list[dict[str, Any]] = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = main(
            self._cli_args("--resend-unsent", "--approve-notify", "--approve-resend"),
            env=self.env,
            transport=_make_fake_transport(scope=self.scope, calls=ok_calls),
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(self._posts(ok_calls), 1)
        data = json.loads(stdout.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "sent")

    def _found_readback(self) -> dict[str, Any]:
        return {
            "ok": True,
            "messages": [
                {
                    "type": "message",
                    "channel": self.scope.channel,
                    "thread_ts": self.scope.parent_ts,
                    "ts": "1700000009.000900",
                    "user": "U90000001",
                    "text": self.preview["outgoing_text"],
                }
            ],
        }

    def test_reconcile_missing_receipt_in_other_receipt_db_is_not_known_not_sent(
        self,
    ) -> None:
        # The post is interrupted mid-flight with its receipt in a separate
        # receipt database: the outcome is ambiguous, not known-not-sent.
        receipts = self.root / "receipts.sqlite3"
        with self.assertRaises(KeyboardInterrupt):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=KeyboardInterrupt()
                ),
                receipt_db=receipts,
            )
        self.assertEqual(self._claim_row(), ("pending", None, None))

        # Reconciling against a database the claim is not bound to finds no
        # receipt there; that absence proves nothing about delivery.
        for other_db in (None, self.root / "other-receipts.sqlite3"):
            with self.subTest(other_db=other_db):
                calls: list[dict[str, Any]] = []
                with self.assertRaises(PendingNotifyError) as ctx:
                    self._reconcile(
                        _make_fake_transport(scope=self.scope, calls=calls),
                        receipt_db=other_db,
                    )
                self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
                self.assertEqual(self._posts(calls), 0)
                self.assertEqual(self._claim_row(), ("pending", None, None))

        # The bound receipt database still reconciles via readback, no post.
        reconcile_calls: list[dict[str, Any]] = []
        result = self._reconcile(
            _make_fake_transport(
                scope=self.scope,
                readback_response_override=self._found_readback(),
                calls=reconcile_calls,
            ),
            receipt_db=receipts,
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(self._posts(reconcile_calls), 0)
        self.assertEqual(self._claim_row(), ("sent", "1700000009.000900", None))

    def test_reconcile_unbound_pending_claim_is_not_known_not_sent(self) -> None:
        self._interrupt_before_delivery()
        self._execute("UPDATE notification_claims SET receipt_binding = NULL;")

        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError) as ctx:
            self._reconcile(_make_fake_transport(scope=self.scope, calls=calls))
        self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
        self.assertEqual(self._posts(calls), 0)
        self.assertEqual(self._claim_row(), ("pending", None, None))

    def test_reconcile_unknown_hold_with_other_receipt_db_stays_unknown(self) -> None:
        with self.assertRaises(NotifyTransportError):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=TimeoutError("timed out")
                )
            )
        held = ("unknown", None, "notify_outcome_unknown")
        self.assertEqual(self._claim_row(), held)

        calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError) as ctx:
            self._reconcile(
                _make_fake_transport(scope=self.scope, calls=calls),
                receipt_db=self.root / "other-receipts.sqlite3",
            )
        self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
        self.assertEqual(self._posts(calls), 0)
        self.assertEqual(self._claim_row(), held)
        self.assertEqual(self._receipt_row(), ("pending", None))

    def test_not_sent_marker_cannot_downgrade_unknown_hold(self) -> None:
        with self.assertRaises(NotifyTransportError):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=TimeoutError("timed out")
                )
            )
        held = ("unknown", None, "notify_outcome_unknown")
        self.assertEqual(self._claim_row(), held)

        for marker in ("post_not_attempted", "slack_rejected"):
            with self.subTest(marker=marker):
                _finish_notification(
                    self.state_db,
                    key=self.key,
                    status="pending",
                    message_ts=None,
                    error=marker,
                )
                self.assertEqual(self._claim_row(), held)

    def test_concurrent_recovery_failing_before_post_keeps_unknown_hold(self) -> None:
        # One actor posts and times out: the outcome is unknown.
        with self.assertRaises(NotifyTransportError):
            self._send(
                _make_fake_transport(
                    scope=self.scope, post_exception=TimeoutError("timed out")
                )
            )
        held = ("unknown", None, "notify_outcome_unknown")
        self.assertEqual(self._claim_row(), held)

        # A concurrent actor that took over the same unmarked claim earlier
        # now fails before posting. Its own attempt was not sent, but that
        # must not turn the recorded unknown outcome into known-not-sent.
        stale_calls: list[dict[str, Any]] = []
        with mock.patch(
            "agency.chat._claim_pending",
            side_effect=sqlite3.OperationalError("private-ledger-detail"),
        ):
            with self.assertRaises(PendingNotifyError):
                _send_claimed_notification(
                    state_db=self.state_db,
                    receipt_db=self.state_db,
                    key=self.key,
                    scope=self.scope,
                    team_id=FIXTURE_TEAM_ID,
                    timeout=DEFAULT_TIMEOUT,
                    transport=_make_fake_transport(
                        scope=self.scope, calls=stale_calls
                    ),
                    token=FIXTURE_TOKEN,
                )
        self.assertEqual(self._posts(stale_calls), 0)
        self.assertEqual(self._claim_row(), held)

        # The unknown hold still refuses any resend and keeps its receipt.
        resend_calls: list[dict[str, Any]] = []
        with self.assertRaises(PendingNotifyError) as ctx:
            self._resend(_make_fake_transport(scope=self.scope, calls=resend_calls))
        self.assertNotIsInstance(ctx.exception, NotSentNotifyError)
        self.assertEqual(resend_calls, [])
        self.assertEqual(self._receipt_row(), ("pending", None))

        # Readback remains the only way to clear it.
        reconcile_calls: list[dict[str, Any]] = []
        result = self._reconcile(
            _make_fake_transport(
                scope=self.scope,
                readback_response_override=self._found_readback(),
                calls=reconcile_calls,
            )
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(self._posts(reconcile_calls), 0)

    def _cli_args(self, *flags: str) -> list[str]:
        return [
            *flags,
            "--state-db",
            str(self.state_db),
            "--channel",
            self.scope.channel,
            "--parent-ts",
            self.scope.parent_ts,
            "--message-ts",
            self.scope.message_ts,
            "--sender",
            self.scope.sender,
            "--team-id",
            FIXTURE_TEAM_ID,
            "--approval-digest",
            self.digest,
        ]


if __name__ == "__main__":
    unittest.main()
