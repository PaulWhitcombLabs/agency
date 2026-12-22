"""Offline end-to-end synthetic thread journey tests.

Exercises the real ``agency.dispatch``, ``agency.notify``, ``agency.chat``,
``agency.inbox``, and ``agency.capacity`` modules with injected Slack and remote
transports (no network access and no real credentials).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agency.capacity import NoCapacityError, allocate, release
from agency.chat import TransportError, format_outgoing_text
from agency.dispatch import (
    ApprovalDigestError,
    ConsentError,
    DispatchError,
    ReplayError,
    compute_approval_digest,
    dispatch_approved,
    event_key,
    fetch_for_review,
)
from agency.inbox import InboxScope
from agency.notify import (
    COMPLETION_TEXT,
    DuplicateNotifyError,
    NotifyConsentError,
    NotifyDigestError,
    NotifyError,
    NotifyTransportError,
    PendingNotifyError,
    UnknownHoldError,
    WorkspaceMismatchError,
    notify_completion,
    reconcile_completion_notification,
)
from agency.remote import RemoteError

SYNTHETIC_TOKEN = "synthetic-test-token"
SYNTHETIC_TEAM = "T01234567"
OTHER_TEAM = "T99999999"
SYNTHETIC_BOT_USER = "U99999999"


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


class _SimulatedSlack:
    """In-memory Slack transport for inbox, auth.test, notify, and chat."""

    def __init__(
        self,
        *,
        scope: InboxScope,
        inbound_text: str,
        team_id: str = SYNTHETIC_TEAM,
        bot_user_id: str = SYNTHETIC_BOT_USER,
        post_ts: str = "1700000002.000300",
        fail_post_after_delivery: bool = False,
    ) -> None:
        self.scope = scope
        self.inbound_text = inbound_text
        self.team_id = team_id
        self.bot_user_id = bot_user_id
        self.post_ts = post_ts
        self.fail_post_after_delivery = fail_post_after_delivery

        self.team_lookup_calls: list[dict[str, Any]] = []
        self.inbox_calls: list[dict[str, Any]] = []
        self.chat_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

        self._original_message: dict[str, Any] = {
            "type": "message",
            "user": scope.sender,
            "text": inbound_text,
            "ts": scope.message_ts,
            "thread_ts": scope.parent_ts,
            "channel": scope.channel,
            "team": team_id,
        }
        self._thread_messages: list[dict[str, Any]] = [self._original_message]

    def team_lookup(self, token: str, timeout: float, max_bytes: int) -> str:
        self.team_lookup_calls.append({"timeout": timeout, "max_bytes": max_bytes})
        return self.team_id

    def inbox_transport(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, bytes]:
        self.inbox_calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes})
        payload = {
            "ok": True,
            "team_id": self.team_id,
            "messages": [self._original_message],
        }
        return 200, json.dumps(payload).encode("utf-8")

    def chat_transport(
        self,
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        self.chat_calls.append({"method": method, "payload": dict(payload)})

        if method == "auth.test":
            return {
                "ok": True,
                "team_id": self.team_id,
                "user_id": self.bot_user_id,
            }

        if method == "conversations.replies":
            if "oldest" in payload and "latest" in payload:
                return {
                    "ok": True,
                    "team_id": self.team_id,
                    "messages": [self._original_message],
                }
            return {
                "ok": True,
                "team_id": self.team_id,
                "messages": list(self._thread_messages),
            }

        if method == "chat.postMessage":
            self.post_calls.append(dict(payload))
            posted = {
                "type": "message",
                "user": self.bot_user_id,
                "text": payload["text"],
                "ts": self.post_ts,
                "thread_ts": payload.get("thread_ts"),
                "channel": payload["channel"],
                "team": self.team_id,
            }
            self._thread_messages.append(posted)
            if self.fail_post_after_delivery:
                raise TransportError("simulated Slack response timeout after delivery")
            return {
                "ok": True,
                "channel": payload["channel"],
                "ts": self.post_ts,
                "message": {
                    "text": payload["text"],
                    "thread_ts": payload.get("thread_ts"),
                    "user": self.bot_user_id,
                },
            }

        raise AssertionError(f"Unexpected Slack API method: {method!r}")


class TestThreadJourney(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "state.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"
        self.receipt_db = self.root / "receipts.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_complete_synthetic_journey_with_binding_no_leakage_and_replay_safety(
        self,
    ) -> None:
        scope = _make_scope()
        key = event_key(scope)
        inbound_text = "SYNTHETIC_INBOUND_PROMPT_MARKER_99: summarize status"
        model_reply = "SYNTHETIC_MODEL_REPLY_MARKER_42: all checks green"
        slack = _SimulatedSlack(scope=scope, inbound_text=inbound_text)
        remote_calls: list[dict[str, Any]] = []

        def fake_remote(**kwargs: Any) -> str:
            remote_calls.append(dict(kwargs))
            return model_reply

        with (
            mock.patch("urllib.request.build_opener") as mock_opener,
            mock.patch("subprocess.Popen") as mock_popen,
        ):
            # 1. Explicit read-only fetch binds scope, text, host, provider, and team.
            review = fetch_for_review(
                scope=scope,
                token=SYNTHETIC_TOKEN,
                approve_read=True,
                host="worker-a",
                provider="claude",
                expected_team_id=SYNTHETIC_TEAM,
                transport=slack.inbox_transport,
                team_lookup=slack.team_lookup,
            )
            self.assertTrue(review.ok)
            self.assertTrue(review.review_only)
            self.assertEqual(review.text, inbound_text)
            self.assertEqual(review.team_id, SYNTHETIC_TEAM)
            self.assertIsNotNone(review.approval_digest)
            assert review.approval_digest is not None

            # 2. Reject changed text before any remote action or state mutation.
            with self.assertRaises(ApprovalDigestError):
                dispatch_approved(
                    scope=scope,
                    text=inbound_text + " (altered)",
                    host="worker-a",
                    provider="claude",
                    approval_digest=review.approval_digest,
                    hosts={"worker-a": 1, "worker-b": 1},
                    capacity_db=self.capacity_db,
                    state_db=self.state_db,
                    approve_send=True,
                    expected_team_id=SYNTHETIC_TEAM,
                    remote_runner=fake_remote,
                )
            self.assertEqual(remote_calls, [])

            # 3. Reject other workspace before any remote action.
            with self.assertRaises(ApprovalDigestError):
                dispatch_approved(
                    scope=scope,
                    text=review.text,
                    host="worker-a",
                    provider="claude",
                    approval_digest=review.approval_digest,
                    hosts={"worker-a": 1, "worker-b": 1},
                    capacity_db=self.capacity_db,
                    state_db=self.state_db,
                    approve_send=True,
                    expected_team_id=OTHER_TEAM,
                    remote_runner=fake_remote,
                )
            self.assertEqual(remote_calls, [])

            # 4. Approved remote dispatch executes exactly once.
            result = dispatch_approved(
                scope=scope,
                text=review.text,
                host="worker-a",
                provider="claude",
                approval_digest=review.approval_digest,
                hosts={"worker-a": 1, "worker-b": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                expected_team_id=SYNTHETIC_TEAM,
                remote_runner=fake_remote,
            )
            self.assertTrue(result.ok)
            self.assertTrue(result.notification_eligible)
            self.assertEqual(result.reply, model_reply)
            self.assertEqual(len(remote_calls), 1)
            self.assertEqual(remote_calls[0]["request"], inbound_text)

            # 5. Replay of dispatch is blocked even if target host changes.
            alt_digest = compute_approval_digest(
                scope=scope,
                text=review.text,
                host="worker-b",
                provider="claude",
                expected_team_id=SYNTHETIC_TEAM,
            )
            with self.assertRaises(ReplayError):
                dispatch_approved(
                    scope=scope,
                    text=review.text,
                    host="worker-b",
                    provider="claude",
                    approval_digest=alt_digest,
                    hosts={"worker-a": 1, "worker-b": 1},
                    capacity_db=self.capacity_db,
                    state_db=self.state_db,
                    approve_send=True,
                    expected_team_id=SYNTHETIC_TEAM,
                    remote_runner=fake_remote,
                )
            self.assertEqual(len(remote_calls), 1)

            # 6. Notify requires separate explicit consent and matching workspace.
            with self.assertRaises(NotifyConsentError):
                notify_completion(
                    state_db=self.state_db,
                    receipt_db=self.receipt_db,
                    scope=scope,
                    expected_team_id=SYNTHETIC_TEAM,
                    approval_digest=review.approval_digest,
                    approve_notify=False,
                    transport=slack.chat_transport,
                    env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
                )
            with self.assertRaises(WorkspaceMismatchError):
                notify_completion(
                    state_db=self.state_db,
                    receipt_db=self.receipt_db,
                    scope=scope,
                    expected_team_id=OTHER_TEAM,
                    approval_digest=review.approval_digest,
                    approve_notify=True,
                    transport=slack.chat_transport,
                    env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
                )
            self.assertEqual(slack.post_calls, [])

            # 7. Approved completion notification posts exactly once to same parent.
            notify_result = notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
            self.assertTrue(notify_result.ok)
            self.assertEqual(notify_result.status, "sent")
            self.assertEqual(notify_result.channel, scope.channel)
            self.assertEqual(notify_result.thread_ts, scope.parent_ts)
            self.assertEqual(len(slack.post_calls), 1)
            self.assertEqual(slack.post_calls[0]["channel"], scope.channel)
            self.assertEqual(slack.post_calls[0]["thread_ts"], scope.parent_ts)

            # 8. No model reply, inbound prompt, or raw scope identifier leakage
            # in posted message or receipt; opaque correlation token only.
            expected_job_id = (
                "notify:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
            )
            expected_text = format_outgoing_text(expected_job_id, COMPLETION_TEXT)
            posted_text = slack.post_calls[0]["text"]
            self.assertEqual(notify_result.event_key, key)
            self.assertEqual(notify_result.outgoing_text, expected_text)
            self.assertEqual(posted_text, expected_text)
            self.assertNotIn(model_reply, posted_text)
            self.assertNotIn(inbound_text, posted_text)
            self.assertNotIn(key, posted_text)
            self.assertNotIn(scope.channel, posted_text)
            self.assertNotIn(scope.sender, posted_text)
            self.assertNotIn(scope.parent_ts, posted_text)
            self.assertNotIn(scope.message_ts, posted_text)

            conn = sqlite3.connect(str(self.receipt_db))
            try:
                receipt_row = conn.execute(
                    "SELECT status, thread_ts, job_id, outgoing_text FROM chat_receipts"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(
                receipt_row,
                ("sent", scope.parent_ts, expected_job_id, expected_text),
            )

            # Local state ledger keys remain unchanged.
            state_conn = sqlite3.connect(str(self.state_db))
            try:
                claim_row = state_conn.execute(
                    "SELECT event_key, status FROM notification_claims WHERE event_key = ?",
                    (key,),
                ).fetchone()
            finally:
                state_conn.close()
            self.assertEqual(claim_row, (key, "sent"))

            # 9. Replay of completion notification is blocked with no extra post.
            with self.assertRaises(DuplicateNotifyError):
                notify_completion(
                    state_db=self.state_db,
                    receipt_db=self.receipt_db,
                    scope=scope,
                    expected_team_id=SYNTHETIC_TEAM,
                    approval_digest=review.approval_digest,
                    approve_notify=True,
                    transport=slack.chat_transport,
                    env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
                )
            self.assertEqual(len(slack.post_calls), 1)

            mock_opener.assert_not_called()
            mock_popen.assert_not_called()

    def test_fetch_and_notify_reject_other_workspace_at_transport(self) -> None:
        scope = _make_scope()
        wrong_slack = _SimulatedSlack(
            scope=scope,
            inbound_text="Synthetic request.",
            team_id=OTHER_TEAM,
        )

        # Fetch rejects workspace mismatch before reading conversations.replies.
        with self.assertRaises(DispatchError):
            fetch_for_review(
                scope=scope,
                token=SYNTHETIC_TOKEN,
                approve_read=True,
                host="worker-a",
                provider="claude",
                expected_team_id=SYNTHETIC_TEAM,
                transport=wrong_slack.inbox_transport,
                team_lookup=wrong_slack.team_lookup,
            )
        self.assertEqual(wrong_slack.inbox_calls, [])

        # Even after a valid dispatch in SYNTHETIC_TEAM, notify rejects OTHER_TEAM auth.test.
        digest = compute_approval_digest(
            scope=scope,
            text="Synthetic request.",
            host="worker-a",
            provider="claude",
            expected_team_id=SYNTHETIC_TEAM,
        )
        dispatch_approved(
            scope=scope,
            text="Synthetic request.",
            host="worker-a",
            provider="claude",
            approval_digest=digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id=SYNTHETIC_TEAM,
            remote_runner=lambda **kw: "synthetic reply",
        )
        with self.assertRaises(WorkspaceMismatchError):
            notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=digest,
                approve_notify=True,
                transport=wrong_slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(wrong_slack.post_calls, [])

    def test_simulated_remote_transport_failure_holds_slot_and_blocks_notify(
        self,
    ) -> None:
        scope = _make_scope()
        key = event_key(scope)
        inbound_text = "Run synthetic verification."
        slack = _SimulatedSlack(scope=scope, inbound_text=inbound_text)
        remote_calls: list[dict[str, Any]] = []

        review = fetch_for_review(
            scope=scope,
            token=SYNTHETIC_TOKEN,
            approve_read=True,
            host="worker-a",
            provider="claude",
            expected_team_id=SYNTHETIC_TEAM,
            transport=slack.inbox_transport,
            team_lookup=slack.team_lookup,
        )
        assert review.approval_digest is not None

        def failing_remote(**kwargs: Any) -> str:
            remote_calls.append(dict(kwargs))
            raise RemoteError("simulated remote transport failure")

        with self.assertRaises(DispatchError):
            dispatch_approved(
                scope=scope,
                text=review.text,
                host="worker-a",
                provider="claude",
                approval_digest=review.approval_digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                expected_team_id=SYNTHETIC_TEAM,
                remote_runner=failing_remote,
            )
        self.assertEqual(len(remote_calls), 1)

        # Capacity slot stays held until explicit verified release.
        with self.assertRaises(NoCapacityError):
            allocate(self.capacity_db, "other-job", {"worker-a": 1}, ["worker-a"])

        # Replay of the failed event is blocked.
        with self.assertRaises(ReplayError):
            dispatch_approved(
                scope=scope,
                text=review.text,
                host="worker-a",
                provider="claude",
                approval_digest=review.approval_digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                expected_team_id=SYNTHETIC_TEAM,
                remote_runner=failing_remote,
            )
        self.assertEqual(len(remote_calls), 1)

        # Completion notification is refused while event is on unknown hold.
        with self.assertRaises(UnknownHoldError):
            notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(slack.post_calls, [])

        # Explicit verified release frees the capacity slot.
        release(self.capacity_db, f"dispatch:{key}", "worker-a", verified=True)

    def test_simulated_slack_transport_failure_holds_and_reconciles_without_resend(
        self,
    ) -> None:
        scope = _make_scope()
        inbound_text = "Summarize synthetic build."
        slack = _SimulatedSlack(
            scope=scope,
            inbound_text=inbound_text,
            fail_post_after_delivery=True,
        )

        review = fetch_for_review(
            scope=scope,
            token=SYNTHETIC_TOKEN,
            approve_read=True,
            host="worker-a",
            provider="claude",
            expected_team_id=SYNTHETIC_TEAM,
            transport=slack.inbox_transport,
            team_lookup=slack.team_lookup,
        )
        assert review.approval_digest is not None

        dispatch_approved(
            scope=scope,
            text=review.text,
            host="worker-a",
            provider="claude",
            approval_digest=review.approval_digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id=SYNTHETIC_TEAM,
            remote_runner=lambda **kw: "SYNTHETIC_REPLY_NEVER_SENT",
        )

        # Simulated transport failure leaves an ambiguous hold (one post attempted).
        with self.assertRaises(NotifyTransportError):
            notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(len(slack.post_calls), 1)

        # Blind resend is blocked by pending/unknown hold.
        with self.assertRaises(PendingNotifyError):
            notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(len(slack.post_calls), 1)

        # Reconcile requires explicit read consent before any transport readback.
        chat_calls_before = len(slack.chat_calls)
        with self.assertRaises(NotifyConsentError):
            reconcile_completion_notification(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_read=False,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(len(slack.chat_calls), chat_calls_before)
        self.assertEqual(len(slack.post_calls), 1)

        # Reconcile verifies delivery via readback without resending.
        reconciled = reconcile_completion_notification(
            state_db=self.state_db,
            receipt_db=self.receipt_db,
            scope=scope,
            expected_team_id=SYNTHETIC_TEAM,
            approval_digest=review.approval_digest,
            approve_read=True,
            transport=slack.chat_transport,
            env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
        )
        self.assertTrue(reconciled.ok)
        self.assertEqual(reconciled.status, "sent")
        self.assertEqual(reconciled.message_ts, slack.post_ts)
        self.assertEqual(reconciled.thread_ts, scope.parent_ts)
        self.assertEqual(len(slack.post_calls), 1)
        key = event_key(scope)
        expected_job_id = (
            "notify:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        )
        expected_text = format_outgoing_text(expected_job_id, COMPLETION_TEXT)
        posted_text = slack.post_calls[0]["text"]
        self.assertEqual(reconciled.event_key, key)
        self.assertEqual(reconciled.outgoing_text, expected_text)
        self.assertEqual(posted_text, expected_text)
        self.assertNotIn(key, posted_text)
        self.assertNotIn(scope.channel, posted_text)
        self.assertNotIn(scope.sender, posted_text)
        self.assertNotIn(scope.parent_ts, posted_text)
        self.assertNotIn(scope.message_ts, posted_text)

    def test_missing_consents_block_fetch_and_dispatch(self) -> None:
        scope = _make_scope()
        slack = _SimulatedSlack(scope=scope, inbound_text="Synthetic text.")
        with self.assertRaises(ConsentError):
            fetch_for_review(
                scope=scope,
                token=SYNTHETIC_TOKEN,
                approve_read=False,
                expected_team_id=SYNTHETIC_TEAM,
                transport=slack.inbox_transport,
                team_lookup=slack.team_lookup,
            )
        self.assertEqual(slack.team_lookup_calls, [])
        self.assertEqual(slack.inbox_calls, [])

    def test_notify_fails_closed_when_original_message_changes_after_dispatch(
        self,
    ) -> None:
        scope = _make_scope()
        inbound_text = "SYNTHETIC_ORIGINAL_TEXT_101"
        slack = _SimulatedSlack(scope=scope, inbound_text=inbound_text)

        review = fetch_for_review(
            scope=scope,
            token=SYNTHETIC_TOKEN,
            approve_read=True,
            host="worker-a",
            provider="claude",
            expected_team_id=SYNTHETIC_TEAM,
            transport=slack.inbox_transport,
            team_lookup=slack.team_lookup,
        )
        assert review.approval_digest is not None

        dispatch_approved(
            scope=scope,
            text=review.text,
            host="worker-a",
            provider="claude",
            approval_digest=review.approval_digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id=SYNTHETIC_TEAM,
            remote_runner=lambda **kw: "synthetic reply",
        )

        # Mutate the Slack message text after dispatch without changing scope.
        slack._original_message["text"] = "SYNTHETIC_CHANGED_TEXT_202"

        with self.assertRaises(NotifyDigestError):
            notify_completion(
                state_db=self.state_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(slack.post_calls, [])

    def test_notify_fails_closed_when_completed_ledger_missing_host_or_provider(
        self,
    ) -> None:
        scope = _make_scope()
        key = event_key(scope)
        inbound_text = "SYNTHETIC_METADATA_CHECK_303"
        slack = _SimulatedSlack(scope=scope, inbound_text=inbound_text)

        review = fetch_for_review(
            scope=scope,
            token=SYNTHETIC_TOKEN,
            approve_read=True,
            host="worker-a",
            provider="claude",
            expected_team_id=SYNTHETIC_TEAM,
            transport=slack.inbox_transport,
            team_lookup=slack.team_lookup,
        )
        assert review.approval_digest is not None

        dispatch_approved(
            scope=scope,
            text=review.text,
            host="worker-a",
            provider="claude",
            approval_digest=review.approval_digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id=SYNTHETIC_TEAM,
            remote_runner=lambda **kw: "synthetic reply",
        )

        # Current schema CHECK constraints must reject empty host or provider.
        conn = sqlite3.connect(str(self.state_db))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE event_claims SET host = '' WHERE event_key = ?",
                    (key,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE event_claims SET provider = '' WHERE event_key = ?",
                    (key,),
                )
            conn.rollback()
        finally:
            conn.close()

        # Case 1: Isolated legacy ledger with empty host must fail closed before action.
        legacy_empty_host_db = self.root / "legacy_empty_host_state.sqlite3"
        legacy_empty_host_db.touch(mode=0o600)
        conn = sqlite3.connect(str(legacy_empty_host_db))
        try:
            conn.execute(
                "CREATE TABLE event_claims ("
                "event_key TEXT PRIMARY KEY, "
                "host TEXT NOT NULL, "
                "provider TEXT NOT NULL, "
                "approval_digest TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "claimed_at TEXT NOT NULL, "
                "finished_at TEXT, "
                "error TEXT, "
                "team_id TEXT)"
            )
            conn.execute(
                "INSERT INTO event_claims "
                "(event_key, host, provider, approval_digest, status, claimed_at, team_id) "
                "VALUES (?, '', 'claude', ?, 'completed', '2026-01-01T00:00:00+00:00', ?)",
                (key, review.approval_digest, SYNTHETIC_TEAM),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(NotifyError):
            notify_completion(
                state_db=legacy_empty_host_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(slack.chat_calls, [])
        self.assertEqual(slack.post_calls, [])

        # Case 2: Isolated legacy ledger with empty provider must fail closed before action.
        legacy_empty_provider_db = self.root / "legacy_empty_provider_state.sqlite3"
        legacy_empty_provider_db.touch(mode=0o600)
        conn = sqlite3.connect(str(legacy_empty_provider_db))
        try:
            conn.execute(
                "CREATE TABLE event_claims ("
                "event_key TEXT PRIMARY KEY, "
                "host TEXT NOT NULL, "
                "provider TEXT NOT NULL, "
                "approval_digest TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "claimed_at TEXT NOT NULL, "
                "finished_at TEXT, "
                "error TEXT, "
                "team_id TEXT)"
            )
            conn.execute(
                "INSERT INTO event_claims "
                "(event_key, host, provider, approval_digest, status, claimed_at, team_id) "
                "VALUES (?, 'worker-a', '', ?, 'completed', '2026-01-01T00:00:00+00:00', ?)",
                (key, review.approval_digest, SYNTHETIC_TEAM),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(NotifyError):
            notify_completion(
                state_db=legacy_empty_provider_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(slack.chat_calls, [])
        self.assertEqual(slack.post_calls, [])

        # Case 3: Legacy event_claims schema lacking host/provider columns must fail closed.
        legacy_db = self.root / "legacy_state.sqlite3"
        legacy_db.touch(mode=0o600)
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.execute(
                "CREATE TABLE event_claims ("
                "event_key TEXT PRIMARY KEY, "
                "approval_digest TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "team_id TEXT)"
            )
            conn.execute(
                "INSERT INTO event_claims (event_key, approval_digest, status, team_id) "
                "VALUES (?, ?, 'completed', ?)",
                (key, review.approval_digest, SYNTHETIC_TEAM),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(NotifyError):
            notify_completion(
                state_db=legacy_db,
                receipt_db=self.receipt_db,
                scope=scope,
                expected_team_id=SYNTHETIC_TEAM,
                approval_digest=review.approval_digest,
                approve_notify=True,
                transport=slack.chat_transport,
                env={"SLACK_BOT_TOKEN": SYNTHETIC_TOKEN},
            )
        self.assertEqual(slack.chat_calls, [])
        self.assertEqual(slack.post_calls, [])


if __name__ == "__main__":
    unittest.main()
