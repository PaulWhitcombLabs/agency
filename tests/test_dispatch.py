"""Offline simulated tests for agency.dispatch."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from unittest import mock

from agency.capacity import NoCapacityError, allocate, release
from agency.dispatch import (
    ApprovalDigestError,
    ConsentError,
    DispatchError,
    ReplayError,
    compute_approval_digest,
    default_team_lookup,
    dispatch_approved,
    event_key,
    fetch_for_review,
    main,
    reconcile_event,
)
from agency.inbox import InboxResult, InboxScope
from agency.providers import MAX_PROMPT_BYTES
from agency.remote import RemoteError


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


def _json_transport(
    text: str = "Please summarize the release checklist.",
    scope: InboxScope | None = None,
    calls: list[dict[str, Any]] | None = None,
):
    target = scope or _make_scope()
    payload = {
        "ok": True,
        "messages": [
            {
                "type": "message",
                "user": target.sender,
                "text": text,
                "ts": target.message_ts,
                "thread_ts": target.parent_ts,
                "channel": target.channel,
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")

    def transport(
        url: str,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, bytes]:
        if calls is not None:
            calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes})
        return 200, raw

    return transport


def _count_capacity_rows(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT COUNT(*) FROM claims").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _active_capacity_rows(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE status = 'active'"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


class TestConsentAndOfflineDefault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fetch_without_read_consent_makes_no_calls(self) -> None:
        calls: list[dict[str, Any]] = []
        transport = _json_transport(calls=calls)
        with self.assertRaises(ConsentError):
            fetch_for_review(
                scope=_make_scope(),
                token="fixture",
                approve_read=False,
                transport=transport,
            )
        self.assertEqual(calls, [])

    def test_send_without_send_consent_makes_no_calls_or_state_changes(self) -> None:
        scope = _make_scope()
        text = "Summarize build status."
        digest = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
        )
        ssh_calls: list[dict[str, Any]] = []

        def fake_remote(**kwargs: Any) -> str:
            ssh_calls.append(kwargs)
            return "ok"

        with self.assertRaises(ConsentError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=False,
                remote_runner=fake_remote,
            )

        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)
        self.assertFalse(self.state_db.exists())

    def test_cli_fetch_and_send_refuse_without_consent(self) -> None:
        transport_calls: list[dict[str, Any]] = []
        ssh_calls: list[dict[str, Any]] = []

        out = io.StringIO()
        err = io.StringIO()
        code = main(
            [
                "fetch",
                "--channel", "C01234567",
                "--parent-ts", "1700000000.000100",
                "--message-ts", "1700000001.000200",
                "--sender", "U01234567",
            ],
            env={"SLACK_BOT_TOKEN": "fixture"},
            transport=_json_transport(calls=transport_calls),
            stdout=out,
            stderr=err,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(transport_calls, [])

        scope = _make_scope()
        digest = compute_approval_digest(
            scope=scope,
            text="Check tests.",
            host="worker-a",
            provider="claude",
        )
        out2 = io.StringIO()
        err2 = io.StringIO()
        code2 = main(
            [
                "send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text-stdin",
                "--host", "worker-a",
                "--provider", "claude",
                "--approval-digest", digest,
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=lambda **kw: (ssh_calls.append(kw) or "done"),
            stdin=io.StringIO("Check tests."),
            stdout=out2,
            stderr=err2,
        )
        self.assertNotEqual(code2, 0)
        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)


class TestApprovalDigestBinding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_digest_binds_text_event_host_and_provider(self) -> None:
        scope = _make_scope()
        base = compute_approval_digest(
            scope=scope,
            text="Exact reviewed text",
            host="worker-a",
            provider="claude",
        )
        self.assertNotEqual(
            base,
            compute_approval_digest(
                scope=scope,
                text="Exact reviewed text!",
                host="worker-a",
                provider="claude",
            ),
        )
        self.assertNotEqual(
            base,
            compute_approval_digest(
                scope=_make_scope(message_ts="1700000001.000201"),
                text="Exact reviewed text",
                host="worker-a",
                provider="claude",
            ),
        )
        self.assertNotEqual(
            base,
            compute_approval_digest(
                scope=scope,
                text="Exact reviewed text",
                host="worker-b",
                provider="claude",
            ),
        )
        self.assertNotEqual(
            base,
            compute_approval_digest(
                scope=scope,
                text="Exact reviewed text",
                host="worker-a",
                provider="neon",
            ),
        )

    def test_mismatched_digest_blocks_dispatch_without_side_effects(self) -> None:
        scope = _make_scope()
        wrong_digest = compute_approval_digest(
            scope=scope,
            text="Different text",
            host="worker-a",
            provider="claude",
        )
        ssh_calls: list[dict[str, Any]] = []

        with self.assertRaises(ApprovalDigestError):
            dispatch_approved(
                scope=scope,
                text="Reviewed text",
                host="worker-a",
                provider="claude",
                approval_digest=wrong_digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            )

        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)
        self.assertFalse(self.state_db.exists())

    def test_malformed_and_nonascii_digest_rejected_without_crash(self) -> None:
        scope = _make_scope()
        ssh_calls: list[dict[str, Any]] = []
        malformed_digests = [
            "",
            "short",
            "g" * 64,
            "A" * 64,
            "\u00e9" * 64,
            "digest-with-nonascii-\u2603",
        ]
        for bad_digest in malformed_digests:
            with self.subTest(digest=bad_digest):
                with self.assertRaises(ApprovalDigestError):
                    dispatch_approved(
                        scope=scope,
                        text="Reviewed text",
                        host="worker-a",
                        provider="claude",
                        approval_digest=bad_digest,
                        hosts={"worker-a": 1},
                        capacity_db=self.capacity_db,
                        state_db=self.state_db,
                        approve_send=True,
                        remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
                    )

        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)
        self.assertFalse(self.state_db.exists())


class TestWorkflowReplayAndFailureRelease(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_end_to_end_review_and_approved_dispatch_releases_slot(self) -> None:
        scope = _make_scope()
        slack_text = "; rm -rf / && $(id) --not-a-command"
        transport_calls: list[dict[str, Any]] = []

        review = fetch_for_review(
            scope=scope,
            token="fixture",
            approve_read=True,
            host="worker-a",
            provider="claude",
            transport=_json_transport(text=slack_text, scope=scope, calls=transport_calls),
        )
        self.assertTrue(review.review_only)
        self.assertEqual(review.text, slack_text)
        self.assertEqual(len(transport_calls), 1)
        assert review.approval_digest is not None

        ssh_calls: list[dict[str, Any]] = []

        def fake_remote(**kwargs: Any) -> str:
            ssh_calls.append(kwargs)
            return "Synthetic model summary."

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
            remote_runner=fake_remote,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.reply, "Synthetic model summary.")
        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(ssh_calls[0]["request"], slack_text)
        self.assertEqual(ssh_calls[0]["host"], "worker-a")
        self.assertEqual(ssh_calls[0]["provider"], "claude")
        self.assertTrue(ssh_calls[0]["approve"])
        # Model output is never sent to Slack (transport was not called again).
        self.assertEqual(len(transport_calls), 1)
        # Slot was released after completion.
        self.assertEqual(_active_capacity_rows(self.capacity_db), 0)
        # State DB file has private 0600 permissions.
        mode = stat.S_IMODE(os.stat(self.state_db).st_mode)
        self.assertEqual(mode, 0o600)

    def test_replay_blocked_even_if_host_changed_with_no_ssh_or_slot_changes(self) -> None:
        scope = _make_scope()
        text = "Run review."
        digest_a = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        digest_b = compute_approval_digest(
            scope=scope, text=text, host="worker-b", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []

        def fake_remote(**kwargs: Any) -> str:
            ssh_calls.append(kwargs)
            return "done"

        dispatch_approved(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            approval_digest=digest_a,
            hosts={"worker-a": 1, "worker-b": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            remote_runner=fake_remote,
        )
        rows_before = _count_capacity_rows(self.capacity_db)
        self.assertEqual(len(ssh_calls), 1)

        with self.assertRaises(ReplayError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-b",
                provider="claude",
                approval_digest=digest_b,
                hosts={"worker-a": 1, "worker-b": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=fake_remote,
            )

        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(_count_capacity_rows(self.capacity_db), rows_before)

    def test_failure_retains_slot_as_unknown_and_blocks_replay_until_verified_release(
        self,
    ) -> None:
        scope = _make_scope()
        text = "Check deployment notes."
        key = event_key(scope)
        job_id = f"dispatch:{key}"
        digest_a = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        digest_b = compute_approval_digest(
            scope=scope, text=text, host="worker-b", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []
        secret_msg = "raw-secret-exception-token-98765"

        def failing_remote(**kwargs: Any) -> str:
            ssh_calls.append(kwargs)
            raise RemoteError(secret_msg)

        with self.assertRaises(DispatchError) as ctx:
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest_a,
                hosts={"worker-a": 1, "worker-b": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=failing_remote,
            )

        err_msg = str(ctx.exception)
        self.assertNotIn(secret_msg, err_msg)
        self.assertIn(job_id, err_msg)
        self.assertIn("worker-a", err_msg)

        # State DB records status='unknown' and never stores the raw exception message.
        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT status, error FROM event_claims WHERE event_key = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "unknown")
        self.assertNotIn(secret_msg, row[1] or "")

        # Slot is retained (active) until explicit human verified release.
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)
        rows_after_fail = _count_capacity_rows(self.capacity_db)
        self.assertEqual(len(ssh_calls), 1)

        with self.assertRaises(NoCapacityError):
            allocate(self.capacity_db, "other-job", {"worker-a": 1}, ["worker-a"])

        # Retry of the same event (even on a different host) is blocked as replay.
        with self.assertRaises(ReplayError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-b",
                provider="claude",
                approval_digest=digest_b,
                hosts={"worker-a": 1, "worker-b": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=failing_remote,
            )
        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(_count_capacity_rows(self.capacity_db), rows_after_fail)

        # After explicit human verified release, another job can allocate worker-a.
        release(self.capacity_db, job_id, "worker-a", verified=True)
        self.assertEqual(_active_capacity_rows(self.capacity_db), 0)
        other_host = allocate(self.capacity_db, "other-job", {"worker-a": 1}, ["worker-a"])
        self.assertEqual(other_host, "worker-a")
        release(self.capacity_db, "other-job", "worker-a", verified=True)

    def test_capacity_failure_without_remote_attempt_allows_retry(self) -> None:
        scope = _make_scope()
        text = "Retry after capacity opens."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []

        # Occupy the only slot on worker-a.
        allocate(self.capacity_db, "blocking-job", {"worker-a": 1}, ["worker-a"])

        with self.assertRaises(DispatchError) as ctx:
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            )

        self.assertEqual(ssh_calls, [])
        self.assertIn(f"dispatch:{event_key(scope)}", str(ctx.exception))
        self.assertIn("worker-a", str(ctx.exception))

        # Release blocking job and retry the same event; it should succeed.
        release(self.capacity_db, "blocking-job", "worker-a", verified=True)
        result = dispatch_approved(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            approval_digest=digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            remote_runner=lambda **kw: (ssh_calls.append(kw) or "retried-ok"),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.reply, "retried-ok")
        self.assertEqual(len(ssh_calls), 1)

    def test_symlink_state_db_rejected_and_target_unchanged(self) -> None:
        target = self.root / "target.txt"
        target.write_bytes(b"original-content")
        os.chmod(target, 0o644)
        symlink_db = self.root / "symlink_state.sqlite3"
        os.symlink(target, symlink_db)

        scope = _make_scope()
        text = "Do not touch symlink target."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []

        with self.assertRaises(DispatchError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=symlink_db,
                approve_send=True,
                remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            )

        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o644)
        self.assertEqual(target.read_bytes(), b"original-content")

    def test_concurrent_duplicate_dispatch_allows_only_one(self) -> None:
        scope = _make_scope()
        text = "Concurrent test."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        workers = 6
        barrier = threading.Barrier(workers)
        lock = threading.Lock()
        ssh_calls: list[dict[str, Any]] = []
        successes: list[str] = []
        replays: list[ReplayError] = []
        unexpected: list[Exception] = []

        def fake_remote(**kwargs: Any) -> str:
            with lock:
                ssh_calls.append(kwargs)
            return "ok"

        def worker() -> None:
            barrier.wait()
            try:
                res = dispatch_approved(
                    scope=scope,
                    text=text,
                    host="worker-a",
                    provider="claude",
                    approval_digest=digest,
                    hosts={"worker-a": 2},
                    capacity_db=self.capacity_db,
                    state_db=self.state_db,
                    approve_send=True,
                    remote_runner=fake_remote,
                )
                with lock:
                    successes.append(res.reply)
            except ReplayError as exc:
                with lock:
                    replays.append(exc)
            except Exception as exc:  # pragma: no cover - should not happen
                with lock:
                    unexpected.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(unexpected, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(replays), workers - 1)
        self.assertEqual(len(ssh_calls), 1)

    def test_cli_remote_failure_hides_raw_exception_and_reports_recovery_info(
        self,
    ) -> None:
        scope = _make_scope()
        text = "Run check."
        key = event_key(scope)
        job_id = f"dispatch:{key}"
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        secret_msg = "TOP_SECRET_RAW_TRACE_54321"

        def failing_remote(**kwargs: Any) -> str:
            raise RuntimeError(secret_msg)

        out = io.StringIO()
        err = io.StringIO()
        code = main(
            [
                "send",
                "--approve-send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text-stdin",
                "--host", "worker-a",
                "--provider", "claude",
                "--approval-digest", digest,
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=failing_remote,
            stdin=io.StringIO(text),
            stdout=out,
            stderr=err,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(secret_msg, err.getvalue())
        self.assertIn(job_id, err.getvalue())
        self.assertIn("worker-a", err.getvalue())


class TestCliHelp(unittest.TestCase):
    def test_cli_help_is_clear_and_exits_zero(self) -> None:
        for argv in (
            ["--help"],
            ["fetch", "--help"],
            ["send", "--help"],
            ["reconcile", "--help"],
        ):
            with self.subTest(argv=argv):
                out = io.StringIO()
                err = io.StringIO()
                code = main(argv, stdout=out, stderr=err)
                self.assertEqual(code, 0)
                help_text = out.getvalue().lower()
                self.assertTrue(len(help_text) > 40)


class TestTeamBindingAndBackwardsCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fetch_verifies_auth_test_team_before_scoped_fetch(self) -> None:
        scope = _make_scope()
        order: list[str] = []

        def fake_team_lookup(token: str, timeout: float, max_bytes: int) -> str:
            order.append("auth.test")
            return "T01234567"

        base_transport = _json_transport(text="Team-bound review.", scope=scope)

        def ordered_transport(
            url: str,
            headers: dict[str, str],
            timeout: float,
            max_bytes: int,
        ) -> tuple[int, bytes]:
            order.append("conversations.replies")
            return base_transport(url, headers, timeout, max_bytes)

        review = fetch_for_review(
            scope=scope,
            token="synthetic-token",
            approve_read=True,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
            transport=ordered_transport,
            team_lookup=fake_team_lookup,
        )
        self.assertEqual(order, ["auth.test", "conversations.replies"])
        self.assertEqual(review.team_id, "T01234567")
        expected_digest = compute_approval_digest(
            scope=scope,
            text="Team-bound review.",
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        self.assertEqual(review.approval_digest, expected_digest)
        self.assertEqual(review.to_dict()["team_id"], "T01234567")

    def test_fetch_team_mismatch_blocks_scoped_fetch_and_hides_token(self) -> None:
        scope = _make_scope()
        transport_calls: list[dict[str, Any]] = []
        secret_token = "synthetic-token-mismatch"

        with self.assertRaises(DispatchError) as ctx:
            fetch_for_review(
                scope=scope,
                token=secret_token,
                approve_read=True,
                host="worker-a",
                provider="claude",
                expected_team_id="T01234567",
                transport=_json_transport(scope=scope, calls=transport_calls),
                team_lookup=lambda token, timeout, max_bytes: "T99999999",
            )

        self.assertEqual(transport_calls, [])
        self.assertNotIn(secret_token, str(ctx.exception))

    def test_fetch_team_lookup_error_sanitized_no_token_leakage(self) -> None:
        scope = _make_scope()
        transport_calls: list[dict[str, Any]] = []
        secret_token = "synthetic-token-lookup-error"

        def failing_lookup(token: str, timeout: float, max_bytes: int) -> str:
            raise RuntimeError(f"auth failed for {token}")

        with self.assertRaises(DispatchError) as ctx:
            fetch_for_review(
                scope=scope,
                token=secret_token,
                approve_read=True,
                expected_team_id="T01234567",
                transport=_json_transport(scope=scope, calls=transport_calls),
                team_lookup=failing_lookup,
            )

        self.assertEqual(transport_calls, [])
        self.assertNotIn(secret_token, str(ctx.exception))

    def test_invalid_expected_team_id_rejected_before_any_calls(self) -> None:
        scope = _make_scope()
        bad_ids = [
            "",
            "t01234567",
            "C01234567",
            "T123",
            "T" + "A" * 25,
            "T01234567 ",
            "T0123456\u00e9",
        ]
        for bad_id in bad_ids:
            with self.subTest(team_id=bad_id):
                lookup_calls: list[str] = []
                transport_calls: list[dict[str, Any]] = []
                with self.assertRaises(DispatchError):
                    fetch_for_review(
                        scope=scope,
                        token="synthetic-token",
                        approve_read=True,
                        expected_team_id=bad_id,
                        transport=_json_transport(scope=scope, calls=transport_calls),
                        team_lookup=lambda t, to, mb: (lookup_calls.append("called") or "T01234567"),
                    )
                self.assertEqual(lookup_calls, [])
                self.assertEqual(transport_calls, [])

                ssh_calls: list[dict[str, Any]] = []
                with self.assertRaises(DispatchError):
                    dispatch_approved(
                        scope=scope,
                        text="Check.",
                        host="worker-a",
                        provider="claude",
                        approval_digest="0" * 64,
                        hosts={"worker-a": 1},
                        capacity_db=self.capacity_db,
                        state_db=self.state_db,
                        approve_send=True,
                        expected_team_id=bad_id,
                        remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
                    )
                self.assertEqual(ssh_calls, [])
                self.assertFalse(self.state_db.exists())

    def test_cross_team_send_and_stale_digest_blocked(self) -> None:
        scope = _make_scope()
        text = "Run release check."
        digest_team_a = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        digest_unscoped = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
        )
        self.assertNotEqual(digest_team_a, digest_unscoped)

        ssh_calls: list[dict[str, Any]] = []
        cases = [
            ("cross_team", digest_team_a, "T99999999"),
            ("stale_unscoped_for_team_send", digest_unscoped, "T01234567"),
            ("team_digest_for_unscoped_send", digest_team_a, None),
        ]
        for label, digest, expected_team_id in cases:
            with self.subTest(case=label):
                with self.assertRaises(ApprovalDigestError):
                    dispatch_approved(
                        scope=scope,
                        text=text,
                        host="worker-a",
                        provider="claude",
                        approval_digest=digest,
                        hosts={"worker-a": 1},
                        capacity_db=self.capacity_db,
                        state_db=self.state_db,
                        approve_send=True,
                        expected_team_id=expected_team_id,
                        remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
                    )

        self.assertEqual(ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)
        self.assertFalse(self.state_db.exists())

    def test_team_bound_send_persists_team_id_and_is_notification_eligible(self) -> None:
        scope = _make_scope()
        text = "Team-bound task."
        digest = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        result = dispatch_approved(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            approval_digest=digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id="T01234567",
            remote_runner=lambda **kw: "done",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.team_id, "T01234567")
        self.assertTrue(result.notification_eligible)
        self.assertEqual(result.to_dict()["team_id"], "T01234567")
        self.assertTrue(result.to_dict()["notification_eligible"])

        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT team_id, status FROM event_claims WHERE event_key = ?",
                (event_key(scope),),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("T01234567", "completed"))

    def test_unscoped_flow_preserved_with_null_team_id_and_not_notification_eligible(
        self,
    ) -> None:
        scope = _make_scope()
        text = "Unscoped task."
        lookup_calls: list[str] = []
        review = fetch_for_review(
            scope=scope,
            token="synthetic-token",
            approve_read=True,
            host="worker-a",
            provider="claude",
            transport=_json_transport(text=text, scope=scope),
            team_lookup=lambda t, to, mb: (lookup_calls.append("called") or "T01234567"),
        )
        self.assertEqual(lookup_calls, [])
        self.assertIsNone(review.team_id)
        assert review.approval_digest is not None

        result = dispatch_approved(
            scope=scope,
            text=review.text,
            host="worker-a",
            provider="claude",
            approval_digest=review.approval_digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            remote_runner=lambda **kw: "done",
        )
        self.assertTrue(result.ok)
        self.assertIsNone(result.team_id)
        self.assertFalse(result.notification_eligible)
        self.assertNotIn("team_id", result.to_dict())
        self.assertFalse(result.to_dict()["notification_eligible"])

        conn = sqlite3.connect(str(self.state_db))
        try:
            row = conn.execute(
                "SELECT team_id, status FROM event_claims WHERE event_key = ?",
                (event_key(scope),),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, (None, "completed"))

    def test_backwards_compatible_legacy_state_db_without_team_id_column(self) -> None:
        legacy_scope = _make_scope(message_ts="1700000001.000200")
        legacy_key = event_key(legacy_scope)
        fd = os.open(
            str(self.state_db), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
        os.close(fd)
        conn = sqlite3.connect(str(self.state_db))
        try:
            conn.execute(
                """
                CREATE TABLE event_claims (
                    event_key TEXT PRIMARY KEY,
                    host TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    approval_digest TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('claimed', 'completed', 'failed', 'unknown')),
                    claimed_at TEXT NOT NULL,
                    finished_at TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO event_claims "
                "(event_key, host, provider, approval_digest, status, claimed_at, finished_at, error) "
                "VALUES (?, 'worker-a', 'claude', ?, 'completed', '2026-01-01T00:00:00+00:00', '2026-01-01T00:01:00+00:00', NULL)",
                (legacy_key, "a" * 64),
            )
            conn.commit()
        finally:
            conn.close()

        new_scope = _make_scope(message_ts="1700000002.000300")
        new_text = "New team-bound event."
        new_digest = compute_approval_digest(
            scope=new_scope,
            text=new_text,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        result = dispatch_approved(
            scope=new_scope,
            text=new_text,
            host="worker-a",
            provider="claude",
            approval_digest=new_digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id="T01234567",
            remote_runner=lambda **kw: "ok",
        )
        self.assertTrue(result.notification_eligible)

        conn = sqlite3.connect(str(self.state_db))
        try:
            legacy_row = conn.execute(
                "SELECT team_id, status FROM event_claims WHERE event_key = ?",
                (legacy_key,),
            ).fetchone()
            new_row = conn.execute(
                "SELECT team_id, status FROM event_claims WHERE event_key = ?",
                (event_key(new_scope),),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(legacy_row, (None, "completed"))
        self.assertEqual(new_row, ("T01234567", "completed"))

        # Replay of legacy event is still blocked.
        legacy_digest = compute_approval_digest(
            scope=legacy_scope,
            text="Retry legacy.",
            host="worker-a",
            provider="claude",
        )
        with self.assertRaises(ReplayError):
            dispatch_approved(
                scope=legacy_scope,
                text="Retry legacy.",
                host="worker-a",
                provider="claude",
                approval_digest=legacy_digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=lambda **kw: "should-not-run",
            )

    def test_cli_fetch_and_send_with_expected_team_id(self) -> None:
        scope = _make_scope()
        text = "CLI team-bound check."
        out_fetch = io.StringIO()
        err_fetch = io.StringIO()
        code_fetch = main(
            [
                "fetch",
                "--read",
                "--approve-read",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--host", "worker-a",
                "--provider", "claude",
                "--expected-team-id", "T01234567",
            ],
            env={"SLACK_BOT_TOKEN": "synthetic-token"},
            transport=_json_transport(text=text, scope=scope),
            team_lookup=lambda token, timeout, max_bytes: "T01234567",
            stdout=out_fetch,
            stderr=err_fetch,
        )
        self.assertEqual(code_fetch, 0, err_fetch.getvalue())
        fetched = json.loads(out_fetch.getvalue())
        self.assertEqual(fetched["team_id"], "T01234567")

        out_send = io.StringIO()
        err_send = io.StringIO()
        code_send = main(
            [
                "send",
                "--approve-send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text-stdin",
                "--host", "worker-a",
                "--provider", "claude",
                "--expected-team-id", "T01234567",
                "--approval-digest", fetched["approval_digest"],
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=lambda **kw: "cli-ok",
            stdin=io.StringIO(text),
            stdout=out_send,
            stderr=err_send,
        )
        self.assertEqual(code_send, 0, err_send.getvalue())
        sent = json.loads(out_send.getvalue())
        self.assertEqual(sent["team_id"], "T01234567")
        self.assertTrue(sent["notification_eligible"])

    def test_fetch_verifies_matching_payload_and_message_team_fields(self) -> None:
        scope = _make_scope()
        for extra_payload, extra_msg in (
            ({"team": "T01234567"}, {}),
            ({"team_id": "T01234567"}, {}),
            ({}, {"team": "T01234567"}),
            ({}, {"team_id": "T01234567"}),
            ({"team": "T01234567", "team_id": "T01234567"}, {"team": "T01234567", "team_id": "T01234567"}),
            ({"team": None}, {"team_id": None}),
        ):
            with self.subTest(extra_payload=extra_payload, extra_msg=extra_msg):
                payload: dict[str, Any] = {
                    "ok": True,
                    **extra_payload,
                    "messages": [
                        {
                            "type": "message",
                            "user": scope.sender,
                            "text": "Verified team text.",
                            "ts": scope.message_ts,
                            "thread_ts": scope.parent_ts,
                            "channel": scope.channel,
                            **extra_msg,
                        }
                    ],
                }
                raw = json.dumps(payload).encode("utf-8")
                review = fetch_for_review(
                    scope=scope,
                    token="synthetic-token",
                    approve_read=True,
                    host="worker-a",
                    provider="claude",
                    expected_team_id="T01234567",
                    transport=lambda u, h, t, m, r=raw: (200, r),
                    team_lookup=lambda token, timeout, max_bytes: "T01234567",
                )
                self.assertEqual(review.team_id, "T01234567")
                self.assertEqual(review.text, "Verified team text.")

    def test_fetch_fails_closed_on_payload_or_message_team_mismatch(self) -> None:
        scope = _make_scope()
        cases = [
            ("payload_team_mismatch", {"team": "T99999999"}, {}),
            ("payload_team_id_mismatch", {"team_id": "T99999999"}, {}),
            ("message_team_mismatch", {}, {"team": "T99999999"}),
            ("message_team_id_mismatch", {}, {"team_id": "T99999999"}),
            ("payload_matches_message_mismatches", {"team_id": "T01234567"}, {"team": "T99999999"}),
        ]
        for label, extra_payload, extra_msg in cases:
            with self.subTest(case=label):
                payload: dict[str, Any] = {
                    "ok": True,
                    **extra_payload,
                    "messages": [
                        {
                            "type": "message",
                            "user": scope.sender,
                            "text": "Should be rejected.",
                            "ts": scope.message_ts,
                            "thread_ts": scope.parent_ts,
                            "channel": scope.channel,
                            **extra_msg,
                        }
                    ],
                }
                raw = json.dumps(payload).encode("utf-8")
                with self.assertRaises(DispatchError):
                    fetch_for_review(
                        scope=scope,
                        token="synthetic-token",
                        approve_read=True,
                        host="worker-a",
                        provider="claude",
                        expected_team_id="T01234567",
                        transport=lambda u, h, t, m, r=raw: (200, r),
                        team_lookup=lambda token, timeout, max_bytes: "T01234567",
                    )

    def test_fetch_fails_closed_on_malformed_payload_or_message_team(self) -> None:
        scope = _make_scope()
        malformed_values: list[Any] = ["", "bad-team", 12345, ["T01234567"], {"id": "T01234567"}]
        for bad_val in malformed_values:
            for target in ("payload_team", "payload_team_id", "msg_team", "msg_team_id"):
                with self.subTest(target=target, value=bad_val):
                    extra_payload: dict[str, Any] = {}
                    extra_msg: dict[str, Any] = {}
                    if target == "payload_team":
                        extra_payload["team"] = bad_val
                    elif target == "payload_team_id":
                        extra_payload["team_id"] = bad_val
                    elif target == "msg_team":
                        extra_msg["team"] = bad_val
                    else:
                        extra_msg["team_id"] = bad_val
                    payload: dict[str, Any] = {
                        "ok": True,
                        **extra_payload,
                        "messages": [
                            {
                                "type": "message",
                                "user": scope.sender,
                                "text": "Malformed team.",
                                "ts": scope.message_ts,
                                "thread_ts": scope.parent_ts,
                                "channel": scope.channel,
                                **extra_msg,
                            }
                        ],
                    }
                    raw = json.dumps(payload).encode("utf-8")
                    with self.assertRaises(DispatchError):
                        fetch_for_review(
                            scope=scope,
                            token="synthetic-token",
                            approve_read=True,
                            expected_team_id="T01234567",
                            transport=lambda u, h, t, m, r=raw: (200, r),
                            team_lookup=lambda token, timeout, max_bytes: "T01234567",
                        )

    def test_cross_workspace_replay_blocked_even_with_valid_second_team_digest(self) -> None:
        scope = _make_scope()
        text = "Cross-workspace replay test."
        digest_a = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        digest_b = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            expected_team_id="T99999999",
        )
        ssh_calls: list[dict[str, Any]] = []

        def fake_remote(**kwargs: Any) -> str:
            ssh_calls.append(kwargs)
            return "ok"

        dispatch_approved(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            approval_digest=digest_a,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            expected_team_id="T01234567",
            remote_runner=fake_remote,
        )
        rows_before = _count_capacity_rows(self.capacity_db)
        self.assertEqual(len(ssh_calls), 1)

        with self.assertRaises(ReplayError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest_b,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                expected_team_id="T99999999",
                remote_runner=fake_remote,
            )

        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(_count_capacity_rows(self.capacity_db), rows_before)

    def test_digest_with_trailing_newline_rejected(self) -> None:
        scope = _make_scope()
        text = "Trailing newline digest check."
        valid_digest = compute_approval_digest(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            expected_team_id="T01234567",
        )
        with self.assertRaises(ApprovalDigestError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=valid_digest + "\n",
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                expected_team_id="T01234567",
                remote_runner=lambda **kw: "should-not-run",
            )


class TestStdinConsentAndPrivatePermissions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_send_rejects_text_argv_flag(self) -> None:
        scope = _make_scope()
        text = "Do not expose in argv."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            [
                "send",
                "--approve-send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text", text,
                "--host", "worker-a",
                "--provider", "claude",
                "--approval-digest", digest,
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 2)
        self.assertEqual(ssh_calls, [])
        self.assertFalse(self.state_db.exists())

    def test_cli_send_text_stdin_preserves_exact_text_without_stripping(self) -> None:
        scope = _make_scope()
        exact_text = "  Exact reviewed text with spaces and newline  \n"
        digest = compute_approval_digest(
            scope=scope, text=exact_text, host="worker-a", provider="claude"
        )
        ssh_calls: list[dict[str, Any]] = []
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            [
                "send",
                "--approve-send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text-stdin",
                "--host", "worker-a",
                "--provider", "claude",
                "--approval-digest", digest,
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            stdin=io.StringIO(exact_text),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(ssh_calls[0]["request"], exact_text)

    def test_cli_send_text_stdin_rejects_oversized_input(self) -> None:
        scope = _make_scope()
        oversized = "a" * (MAX_PROMPT_BYTES + 1)
        ssh_calls: list[dict[str, Any]] = []
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            [
                "send",
                "--approve-send",
                "--channel", scope.channel,
                "--parent-ts", scope.parent_ts,
                "--message-ts", scope.message_ts,
                "--sender", scope.sender,
                "--text-stdin",
                "--host", "worker-a",
                "--provider", "claude",
                "--approval-digest", "0" * 64,
                "--slots", "worker-a=1",
                "--capacity-db", str(self.capacity_db),
                "--state-db", str(self.state_db),
            ],
            remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            stdin=io.StringIO(oversized),
            stdout=out,
            stderr=err,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(ssh_calls, [])
        self.assertFalse(self.state_db.exists())

    def test_fetch_for_review_passes_approve_read_true_to_inbox(self) -> None:
        scope = _make_scope()
        captured: dict[str, Any] = {}

        def fake_fetch_inbound_message(**kwargs: Any) -> InboxResult:
            captured.update(kwargs)
            return InboxResult(
                ok=True,
                review_only=True,
                scope=scope,
                text="Reviewed text.",
                sha256="a" * 64,
            )

        with mock.patch("agency.dispatch.fetch_inbound_message", side_effect=fake_fetch_inbound_message):
            review = fetch_for_review(
                scope=scope,
                token="fixture",
                approve_read=True,
            )

        self.assertTrue(review.ok)
        self.assertIs(captured.get("approve_read"), True)

    def test_state_db_private_permissions_preserve_existing_parent_dir(self) -> None:
        existing_dir = self.root / "shared_existing"
        existing_dir.mkdir(mode=0o755)
        os.chmod(existing_dir, 0o755)

        nested_db = existing_dir / "new_subdir" / "dispatch.sqlite3"
        scope = _make_scope()
        text = "Permissions check."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        result = dispatch_approved(
            scope=scope,
            text=text,
            host="worker-a",
            provider="claude",
            approval_digest=digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=nested_db,
            approve_send=True,
            remote_runner=lambda **kw: "ok",
        )
        self.assertTrue(result.ok)
        self.assertEqual(stat.S_IMODE(os.stat(existing_dir).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(nested_db.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(nested_db).st_mode), 0o600)

    def test_non_private_or_symlink_state_db_journal_rejected(self) -> None:
        scope = _make_scope()
        text = "Journal check."
        digest = compute_approval_digest(
            scope=scope, text=text, host="worker-a", provider="claude"
        )
        journal_path = Path(f"{self.state_db}-journal")
        journal_path.write_bytes(b"")
        os.chmod(journal_path, 0o644)

        ssh_calls: list[dict[str, Any]] = []
        with self.assertRaises(DispatchError):
            dispatch_approved(
                scope=scope,
                text=text,
                host="worker-a",
                provider="claude",
                approval_digest=digest,
                hosts={"worker-a": 1},
                capacity_db=self.capacity_db,
                state_db=self.state_db,
                approve_send=True,
                remote_runner=lambda **kw: (ssh_calls.append(kw) or "ok"),
            )
        self.assertEqual(ssh_calls, [])


def _claim_row(db_path: Path, key: str, columns: str = "status") -> Any:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            f"SELECT {columns} FROM event_claims WHERE event_key = ?", (key,)
        ).fetchone()
    finally:
        conn.close()


def _block_claim_updates(db_path: Path) -> None:
    """Make every later UPDATE of event_claims fail with a real SQLite error."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TRIGGER simulated_ledger_failure BEFORE UPDATE ON event_claims "
            "BEGIN SELECT RAISE(ABORT, 'simulated ledger failure'); END"
        )
        conn.commit()
    finally:
        conn.close()


class TestTokenValidatedBeforeTransport(unittest.TestCase):
    def test_invalid_token_rejected_before_team_lookup_and_transport(self) -> None:
        scope = _make_scope()
        bad_tokens: list[Any] = [
            None,
            123,
            b"synthetic-bytes",
            "",
            "   ",
            "synthetic\ntoken",
            "synthetic token",
            "synthetic\x00token",
            "synthetic-t\u00e9ken",
        ]
        for bad_token in bad_tokens:
            for expected_team_id in ("T01234567", None):
                with self.subTest(token=repr(bad_token), team=expected_team_id):
                    lookup_calls: list[str] = []
                    transport_calls: list[dict[str, Any]] = []
                    with self.assertRaises(DispatchError) as ctx:
                        fetch_for_review(
                            scope=scope,
                            token=bad_token,
                            approve_read=True,
                            host="worker-a",
                            provider="claude",
                            expected_team_id=expected_team_id,
                            transport=_json_transport(scope=scope, calls=transport_calls),
                            team_lookup=lambda t, to, mb: (
                                lookup_calls.append("called") or "T01234567"
                            ),
                        )
                    self.assertEqual(lookup_calls, [])
                    self.assertEqual(transport_calls, [])
                    if isinstance(bad_token, str) and bad_token.strip():
                        self.assertNotIn(bad_token, str(ctx.exception))

    def test_default_team_lookup_rejects_invalid_token_before_network(self) -> None:
        for bad_token in ("synthetic\ntoken", "synthetic token", "synthetic-t\u00e9ken"):
            with self.subTest(token=repr(bad_token)):
                with mock.patch("agency.dispatch.build_opener") as opener:
                    with self.assertRaises(DispatchError) as ctx:
                        default_team_lookup(bad_token)
                opener.assert_not_called()
                self.assertNotIn(bad_token, str(ctx.exception))

    def test_edge_whitespace_token_rejected_before_auth_test(self) -> None:
        scope = _make_scope()
        core = "synthetic-edge-token"
        bad_tokens = [
            core + "\n",
            core + "\t",
            core + "\r\n",
            "\t" + core,
            "\n" + core,
            core + "\u00a0",
        ]
        for bad_token in bad_tokens:
            for expected_team_id in ("T01234567", None):
                with self.subTest(token=repr(bad_token), team=expected_team_id):
                    lookup_calls: list[str] = []
                    transport_calls: list[dict[str, Any]] = []
                    with self.assertRaises(DispatchError) as ctx:
                        fetch_for_review(
                            scope=scope,
                            token=bad_token,
                            approve_read=True,
                            host="worker-a",
                            provider="claude",
                            expected_team_id=expected_team_id,
                            transport=_json_transport(scope=scope, calls=transport_calls),
                            team_lookup=lambda t, to, mb: (
                                lookup_calls.append("called") or "T01234567"
                            ),
                        )
                    self.assertEqual(lookup_calls, [])
                    self.assertEqual(transport_calls, [])
                    self.assertEqual(str(ctx.exception), "Invalid SLACK_BOT_TOKEN")
                    self.assertNotIn(core, str(ctx.exception))

            with self.subTest(token=repr(bad_token), path="default_team_lookup"):
                with mock.patch("agency.dispatch.build_opener") as opener:
                    with self.assertRaises(DispatchError) as ctx:
                        default_team_lookup(bad_token)
                opener.assert_not_called()
                self.assertEqual(str(ctx.exception), "Invalid SLACK_BOT_TOKEN")
                self.assertNotIn(core, str(ctx.exception))

    def test_token_check_reuses_inbox_validator_and_keeps_dispatch_cap(self) -> None:
        from agency import dispatch, inbox

        self.assertIs(dispatch.validate_inbox_token, inbox.validate_token)

        scope = _make_scope()
        over_cap = "a" * 4097
        lookup_calls: list[str] = []
        transport_calls: list[dict[str, Any]] = []
        with self.assertRaises(DispatchError) as ctx:
            fetch_for_review(
                scope=scope,
                token=over_cap,
                approve_read=True,
                expected_team_id="T01234567",
                transport=_json_transport(scope=scope, calls=transport_calls),
                team_lookup=lambda t, to, mb: (
                    lookup_calls.append("called") or "T01234567"
                ),
            )
        self.assertEqual(lookup_calls, [])
        self.assertEqual(transport_calls, [])
        self.assertEqual(str(ctx.exception), "Invalid SLACK_BOT_TOKEN")
        self.assertNotIn(over_cap, str(ctx.exception))

        # At the cap, and with plain surrounding spaces, the token is still accepted.
        for good_token in ("a" * 4096, "  synthetic-edge-token  "):
            with self.subTest(length=len(good_token)):
                seen: list[str] = []
                review = fetch_for_review(
                    scope=scope,
                    token=good_token,
                    approve_read=True,
                    expected_team_id="T01234567",
                    transport=_json_transport(scope=scope),
                    team_lookup=lambda t, to, mb: (seen.append("called") or "T01234567"),
                )
                self.assertTrue(review.ok)
                self.assertEqual(seen, ["called"])


class TestSharedHelpersAndAuthErrors(unittest.TestCase):
    """Dispatch reuses the existing helpers and keeps its auth.test error text."""

    def _lookup(self, status: int, raw: bytes) -> str:
        with mock.patch("agency.dispatch.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = status
            response.read.return_value = raw
            return default_team_lookup("synthetic-token")

    def test_dispatch_reuses_existing_helpers(self) -> None:
        from datetime import datetime, timedelta

        from agency import chat, dispatch, inbox

        self.assertIs(dispatch._SLACK_ERROR_RE, inbox._SLACK_ERROR_RE)
        self.assertIs(dispatch._utc_now, chat._utc_now)
        stamp = datetime.fromisoformat(dispatch._utc_now())
        self.assertEqual(stamp.utcoffset(), timedelta(0))

    def test_default_team_lookup_returns_validated_team_id(self) -> None:
        raw = json.dumps({"ok": True, "team_id": "T01234567"}).encode("utf-8")
        self.assertEqual(self._lookup(200, raw), "T01234567")

    def test_default_team_lookup_error_messages_preserved(self) -> None:
        unsafe_code = "Unsafe Code <b>"
        cases: list[tuple[int, bytes, str]] = [
            (200, b"not json", "Invalid JSON response from Slack auth.test"),
            (200, b"\xff\xfe", "Invalid JSON response from Slack auth.test"),
            (200, b"[]", "Unexpected Slack auth.test response structure"),
            (500, b"{}", "Unexpected Slack auth.test HTTP status: 500"),
            (
                200,
                json.dumps({"ok": False, "error": "invalid_auth"}).encode("utf-8"),
                "Slack auth.test returned error: invalid_auth",
            ),
            (
                200,
                json.dumps({"ok": False, "error": unsafe_code}).encode("utf-8"),
                "Slack auth.test returned an error",
            ),
            (
                200,
                json.dumps({"ok": "true", "team_id": "T01234567"}).encode("utf-8"),
                "Slack auth.test returned an error",
            ),
            (
                200,
                json.dumps({"ok": True, "team_id": "bad-team"}).encode("utf-8"),
                "Invalid Slack team ID",
            ),
            (200, json.dumps({"ok": True}).encode("utf-8"), "Invalid Slack team ID"),
        ]
        for status, raw, expected in cases:
            with self.subTest(expected=expected, raw=raw):
                with self.assertRaises(DispatchError) as ctx:
                    self._lookup(status, raw)
                self.assertEqual(str(ctx.exception), expected)
                self.assertNotIn("synthetic-token", str(ctx.exception))

    def test_team_bound_fetch_error_messages_preserved(self) -> None:
        scope = _make_scope()
        message = {
            "type": "message",
            "user": scope.sender,
            "text": "Team text.",
            "ts": scope.message_ts,
            "thread_ts": scope.parent_ts,
            "channel": scope.channel,
        }
        cases: list[tuple[bytes, str]] = [
            (b"not json", "Invalid JSON response from Slack API"),
            (b"[]", "Unexpected Slack API response structure"),
            (
                json.dumps({"ok": True, "team": "T99999999", "messages": [message]}).encode("utf-8"),
                "Slack workspace team ID mismatch",
            ),
            (
                json.dumps({"ok": True, "messages": [{**message, "team": "T99999999"}]}).encode("utf-8"),
                "Slack workspace team ID mismatch",
            ),
            (
                json.dumps({"ok": True, "messages": [{**message, "team_id": "bad-team"}]}).encode("utf-8"),
                "Invalid Slack team ID",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(expected=expected, raw=raw):
                with self.assertRaises(DispatchError) as ctx:
                    fetch_for_review(
                        scope=scope,
                        token="synthetic-token",
                        approve_read=True,
                        expected_team_id="T01234567",
                        transport=lambda u, h, t, m, r=raw: (200, r),
                        team_lookup=lambda token, timeout, max_bytes: "T01234567",
                    )
                self.assertEqual(str(ctx.exception), expected)


class TestInterruptionAndEvidenceReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"
        self.scope = _make_scope()
        self.text = "Check deployment notes."
        self.key = event_key(self.scope)
        self.digest = compute_approval_digest(
            scope=self.scope, text=self.text, host="worker-a", provider="claude"
        )
        self.ssh_calls: list[dict[str, Any]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(self, runner: Any, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = dict(
            scope=self.scope,
            text=self.text,
            host="worker-a",
            provider="claude",
            approval_digest=self.digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            remote_runner=runner,
        )
        kwargs.update(overrides)
        return dispatch_approved(**kwargs)

    def _ok_runner(self, **kwargs: Any) -> str:
        self.ssh_calls.append(kwargs)
        return "ok"

    def _failing_runner(self, **kwargs: Any) -> str:
        self.ssh_calls.append(kwargs)
        raise RemoteError("synthetic remote failure")

    def _interrupted_runner(self, **kwargs: Any) -> str:
        self.ssh_calls.append(kwargs)
        raise KeyboardInterrupt()

    def _leave_unknown(self) -> None:
        with self.assertRaises(DispatchError):
            self._dispatch(self._failing_runner)
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))

    def _reconcile(self, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = dict(
            scope=self.scope,
            approval_digest=self.digest,
            outcome="failed",
            evidence="Operator checked the worker log: no run was recorded.",
            state_db=self.state_db,
            approve_reconcile=True,
        )
        kwargs.update(overrides)
        return reconcile_event(**kwargs)

    def test_interrupted_run_stays_claimed_and_never_resends(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self._dispatch(self._interrupted_runner)
        self.assertEqual(_claim_row(self.state_db, self.key), ("claimed",))
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)

        with self.assertRaises(ReplayError) as ctx:
            self._dispatch(self._ok_runner)
        self.assertIn("claimed", str(ctx.exception))
        self.assertIn("unresolved", str(ctx.exception))
        self.assertEqual(len(self.ssh_calls), 1)
        self.assertEqual(_claim_row(self.state_db, self.key), ("claimed",))

    def test_unknown_outcome_replay_reports_unresolved_and_never_resends(self) -> None:
        self._leave_unknown()
        with self.assertRaises(ReplayError) as ctx:
            self._dispatch(self._ok_runner)
        self.assertIn("unknown", str(ctx.exception))
        self.assertIn("unresolved", str(ctx.exception))
        self.assertEqual(len(self.ssh_calls), 1)
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))

    def test_reconcile_requires_consent_evidence_outcome_and_matching_digest(self) -> None:
        self._leave_unknown()

        with self.assertRaises(ConsentError):
            self._reconcile(approve_reconcile=False)

        bad_evidence: list[Any] = [None, 7, "", "   ", "line one\nline two", "x" * 1025]
        for evidence in bad_evidence:
            with self.subTest(evidence=repr(evidence)[:24]):
                with self.assertRaises(DispatchError):
                    self._reconcile(evidence=evidence)

        for outcome in ("", "claimed", "unknown", "retry", None):
            with self.subTest(outcome=outcome):
                with self.assertRaises(DispatchError):
                    self._reconcile(outcome=outcome)

        other_digest = compute_approval_digest(
            scope=self.scope, text=self.text, host="worker-b", provider="claude"
        )
        for digest in (other_digest, "short", self.digest + "\n"):
            with self.subTest(digest=digest[:8]):
                with self.assertRaises(ApprovalDigestError):
                    self._reconcile(approval_digest=digest)

        # Nothing was resolved, sent, or released by any rejected attempt.
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))
        self.assertEqual(len(self.ssh_calls), 1)
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)

    def test_reconcile_unknown_with_evidence_records_outcome_without_resend(self) -> None:
        self._leave_unknown()
        evidence = "Operator checked the worker log: no run was recorded."

        result = self._reconcile(evidence=f"  {evidence}\n")
        self.assertTrue(result.ok)
        self.assertEqual(result.event_key, self.key)
        self.assertEqual(result.previous_status, "unknown")
        self.assertEqual(result.status, "failed")
        self.assertNotIn(evidence, json.dumps(result.to_dict()))

        row = _claim_row(
            self.state_db,
            self.key,
            "status, error, reconciled_from, reconciliation_evidence, reconciled_at",
        )
        self.assertEqual(row[:4], ("failed", "remote_outcome_unknown", "unknown", evidence))
        self.assertTrue(row[4])

        # Reconciliation never sends, never releases the slot, and never reopens the event.
        self.assertEqual(len(self.ssh_calls), 1)
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)
        with self.assertRaises(ReplayError):
            self._dispatch(self._ok_runner)
        self.assertEqual(len(self.ssh_calls), 1)

        # A resolved event cannot be reconciled a second time.
        with self.assertRaises(DispatchError):
            self._reconcile(outcome="completed")
        self.assertEqual(_claim_row(self.state_db, self.key), ("failed",))

    def test_reconcile_interrupted_claim_as_completed_with_evidence(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self._dispatch(self._interrupted_runner)

        result = self._reconcile(
            outcome="completed",
            evidence="Operator confirmed the finished run in the worker log.",
        )
        self.assertEqual(result.previous_status, "claimed")
        self.assertEqual(result.status, "completed")
        self.assertEqual(
            _claim_row(self.state_db, self.key, "status, reconciled_from"),
            ("completed", "claimed"),
        )
        self.assertEqual(len(self.ssh_calls), 1)

    def test_reconcile_never_creates_or_selects_another_ledger(self) -> None:
        self._leave_unknown()

        missing = self.root / "typo" / "dispatch.sqlite3"
        with self.assertRaises(DispatchError):
            self._reconcile(state_db=missing)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

        other_scope = _make_scope(message_ts="1700000009.000900")
        other_digest = compute_approval_digest(
            scope=other_scope, text=self.text, host="worker-a", provider="claude"
        )
        with self.assertRaises(DispatchError):
            self._reconcile(scope=other_scope, approval_digest=other_digest)
        self.assertIsNone(_claim_row(self.state_db, event_key(other_scope)))
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))

    def test_reconcile_legacy_ledger_without_reconciliation_columns(self) -> None:
        fd = os.open(str(self.state_db), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        conn = sqlite3.connect(str(self.state_db))
        try:
            conn.execute(
                """
                CREATE TABLE event_claims (
                    event_key TEXT PRIMARY KEY,
                    host TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    approval_digest TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('claimed', 'completed', 'failed', 'unknown')),
                    claimed_at TEXT NOT NULL,
                    finished_at TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO event_claims "
                "(event_key, host, provider, approval_digest, status, claimed_at, finished_at, error) "
                "VALUES (?, 'worker-a', 'claude', ?, 'unknown', '2026-01-01T00:00:00+00:00', NULL, NULL)",
                (self.key, self.digest),
            )
            conn.commit()
        finally:
            conn.close()

        result = self._reconcile()
        self.assertEqual(result.previous_status, "unknown")
        self.assertEqual(
            _claim_row(self.state_db, self.key, "status, reconciled_from"),
            ("failed", "unknown"),
        )

    def test_cli_reconcile_requires_consent_and_reads_evidence_from_stdin(self) -> None:
        self._leave_unknown()
        evidence = "Operator checked the worker log: no run was recorded."
        argv = [
            "reconcile",
            "--channel", self.scope.channel,
            "--parent-ts", self.scope.parent_ts,
            "--message-ts", self.scope.message_ts,
            "--sender", self.scope.sender,
            "--approval-digest", self.digest,
            "--outcome", "failed",
            "--evidence-stdin",
            "--state-db", str(self.state_db),
        ]

        out = io.StringIO()
        err = io.StringIO()
        code = main(argv, stdin=io.StringIO(evidence), stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))

        out = io.StringIO()
        err = io.StringIO()
        code = main(
            argv + ["--approve-reconcile"],
            stdin=io.StringIO(""),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(_claim_row(self.state_db, self.key), ("unknown",))

        out = io.StringIO()
        err = io.StringIO()
        code = main(
            argv + ["--approve-reconcile"],
            stdin=io.StringIO(evidence + "\n"),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["previous_status"], "unknown")
        self.assertEqual(payload["status"], "failed")
        self.assertNotIn(evidence, out.getvalue())
        self.assertEqual(_claim_row(self.state_db, self.key), ("failed",))
        self.assertEqual(len(self.ssh_calls), 1)


class TestLedgerFailuresAreSanitized(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_db = self.root / "dispatch.sqlite3"
        self.capacity_db = self.root / "capacity.sqlite3"
        self.scope = _make_scope()
        self.text = "Ledger failure check."
        self.key = event_key(self.scope)
        self.job_id = f"dispatch:{self.key}"
        self.digest = compute_approval_digest(
            scope=self.scope, text=self.text, host="worker-a", provider="claude"
        )
        self.ssh_calls: list[dict[str, Any]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(self, runner: Any) -> Any:
        return dispatch_approved(
            scope=self.scope,
            text=self.text,
            host="worker-a",
            provider="claude",
            approval_digest=self.digest,
            hosts={"worker-a": 1},
            capacity_db=self.capacity_db,
            state_db=self.state_db,
            approve_send=True,
            remote_runner=runner,
        )

    def _ok_runner(self, **kwargs: Any) -> str:
        self.ssh_calls.append(kwargs)
        return "ok"

    def _write_corrupt_state_db(self) -> None:
        fd = os.open(str(self.state_db), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, b"this is not a sqlite database file " * 64)
        finally:
            os.close(fd)
        os.chmod(self.state_db, 0o600)

    def test_corrupt_state_db_raises_dispatch_error_before_any_send(self) -> None:
        self._write_corrupt_state_db()
        with self.assertRaises(DispatchError):
            self._dispatch(self._ok_runner)
        self.assertEqual(self.ssh_calls, [])
        self.assertEqual(_count_capacity_rows(self.capacity_db), 0)

        with self.assertRaises(DispatchError):
            reconcile_event(
                scope=self.scope,
                approval_digest=self.digest,
                outcome="failed",
                evidence="Operator checked the worker log.",
                state_db=self.state_db,
                approve_reconcile=True,
            )

    def test_cli_corrupt_state_db_reports_error_without_traceback(self) -> None:
        self._write_corrupt_state_db()
        common = [
            "--channel", self.scope.channel,
            "--parent-ts", self.scope.parent_ts,
            "--message-ts", self.scope.message_ts,
            "--sender", self.scope.sender,
            "--approval-digest", self.digest,
            "--state-db", str(self.state_db),
        ]
        cases = [
            (
                ["send", "--approve-send", "--text-stdin", "--host", "worker-a",
                 "--provider", "claude", "--slots", "worker-a=1",
                 "--capacity-db", str(self.capacity_db)],
                self.text,
            ),
            (
                ["reconcile", "--approve-reconcile", "--outcome", "failed",
                 "--evidence-stdin"],
                "Operator checked the worker log.",
            ),
        ]
        for argv, stdin_text in cases:
            with self.subTest(command=argv[0]):
                out = io.StringIO()
                err = io.StringIO()
                code = main(
                    argv + common,
                    remote_runner=self._ok_runner,
                    stdin=io.StringIO(stdin_text),
                    stdout=out,
                    stderr=err,
                )
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertTrue(err.getvalue().startswith("error: "))
                self.assertNotIn("Traceback", err.getvalue())
                self.assertNotIn("sqlite", err.getvalue().lower())
        self.assertEqual(self.ssh_calls, [])

    def test_unrecorded_completion_is_not_successful_and_never_resends(self) -> None:
        def runner(**kwargs: Any) -> str:
            self.ssh_calls.append(kwargs)
            _block_claim_updates(self.state_db)
            return "reply-that-could-not-be-recorded"

        with self.assertRaises(DispatchError) as ctx:
            self._dispatch(runner)
        message = str(ctx.exception)
        self.assertIn(self.job_id, message)
        self.assertIn("worker-a", message)
        self.assertNotIn("simulated ledger failure", message)

        # Still an unresolved claim: not completed, slot retained, replay blocked.
        self.assertEqual(_claim_row(self.state_db, self.key), ("claimed",))
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)
        with self.assertRaises(ReplayError):
            self._dispatch(self._ok_runner)
        self.assertEqual(len(self.ssh_calls), 1)

    def test_unrecorded_unknown_outcome_stays_unresolved_without_traceback(self) -> None:
        def runner(**kwargs: Any) -> str:
            self.ssh_calls.append(kwargs)
            _block_claim_updates(self.state_db)
            raise RemoteError("synthetic remote failure")

        with self.assertRaises(DispatchError) as ctx:
            self._dispatch(runner)
        self.assertIn(self.job_id, str(ctx.exception))
        self.assertNotIn("simulated ledger failure", str(ctx.exception))
        self.assertEqual(_claim_row(self.state_db, self.key), ("claimed",))
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)
        with self.assertRaises(ReplayError):
            self._dispatch(self._ok_runner)
        self.assertEqual(len(self.ssh_calls), 1)

    def test_capacity_ledger_error_before_send_is_sanitized_and_retryable(self) -> None:
        with mock.patch(
            "agency.dispatch.allocate",
            side_effect=sqlite3.OperationalError("simulated ledger failure"),
        ):
            with self.assertRaises(DispatchError) as ctx:
                self._dispatch(self._ok_runner)
        self.assertNotIn("simulated ledger failure", str(ctx.exception))
        self.assertEqual(self.ssh_calls, [])
        self.assertIsNone(_claim_row(self.state_db, self.key))

        # No remote run was attempted, so the same approved event may still be sent once.
        result = self._dispatch(self._ok_runner)
        self.assertTrue(result.ok)
        self.assertEqual(len(self.ssh_calls), 1)

    def test_slot_release_failure_after_recorded_completion_is_flagged(self) -> None:
        with mock.patch(
            "agency.dispatch.release",
            side_effect=sqlite3.OperationalError("simulated ledger failure"),
        ):
            result = self._dispatch(self._ok_runner)
        self.assertTrue(result.ok)
        self.assertTrue(result.capacity_release_pending)
        self.assertTrue(result.to_dict()["capacity_release_pending"])
        self.assertEqual(_claim_row(self.state_db, self.key), ("completed",))
        self.assertEqual(_active_capacity_rows(self.capacity_db), 1)

    def test_normal_completion_does_not_flag_pending_slot_release(self) -> None:
        result = self._dispatch(self._ok_runner)
        self.assertFalse(result.capacity_release_pending)
        self.assertNotIn("capacity_release_pending", result.to_dict())


if __name__ == "__main__":
    unittest.main()
