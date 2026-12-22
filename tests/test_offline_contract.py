"""Cross-feature no-account offline acceptance tests with an empty environment.

Verifies that offline diagnostics, the guided tutorial, and all preview modes
work with an empty environment and no accounts, that nonconsented live
transfers are blocked before touching sockets or subprocesses, and that Slack
missing-credential paths fail cleanly without reading real secrets.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agency import chat, develop, dispatch, doctor, inbox, journal, memory, pull, remote, team, tutorial


def _forbid_socket(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("external socket connection is forbidden in offline contract tests")


def _forbid_subprocess(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("external subprocess launch is forbidden in offline contract tests")


@contextlib.contextmanager
def _offline_sandbox():
    """Run with an empty environment and hard guards on sockets and subprocesses."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=_forbid_socket))
        stack.enter_context(patch.object(socket.socket, "connect_ex", side_effect=_forbid_socket))
        stack.enter_context(patch.object(socket, "create_connection", side_effect=_forbid_socket))
        stack.enter_context(patch.object(subprocess, "Popen", side_effect=_forbid_subprocess))
        stack.enter_context(patch.object(subprocess, "run", side_effect=_forbid_subprocess))
        yield


class OfflineContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agency-offline-contract-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)

    def _sample_scope(self) -> inbox.InboxScope:
        return inbox.InboxScope(
            channel="C123456789",
            parent_ts="1700000000.000100",
            message_ts="1700000001.000200",
            sender="U123456789",
        )

    def _sample_pull_request(self) -> pull.Request:
        return pull.Request(
            repo=str(self.tmp_dir),
            target="example/demo-repo",
            base="main",
            base_sha="a" * 40,
            branch="agency/offline-check",
            revision="b" * 40,
            title="Move validation hint beside Message field",
        )

    def test_doctor_and_tutorial_succeed_with_empty_environment(self) -> None:
        with _offline_sandbox():
            diag = doctor.diagnose()
            self.assertTrue(diag["ready"])
            self.assertEqual(doctor.exit_code(diag), doctor.EXIT_READY)
            offline_feature = next(f for f in diag["features"] if f["name"] == "offline")
            self.assertEqual(offline_feature["status"], doctor.READY)

            report = tutorial.run_tutorial()
            self.assertEqual(report["mode"], "offline-tutorial")
            self.assertTrue(report["provider"]["simulated"])
            self.assertFalse(report["provider"]["network"])
            self.assertFalse(report["provider"]["subprocess"])
            self.assertTrue(report["verification"]["passed"])
            self.assertTrue(all(report["verification"]["checks"].values()))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = tutorial.main(["--json"])
            self.assertEqual(code, 0)
            cli_report = json.loads(out.getvalue())
            self.assertTrue(cli_report["verification"]["passed"])

    def test_cross_feature_previews_work_offline(self) -> None:
        with _offline_sandbox():
            # Team preview (API and CLI)
            team_preview = team.coordinate(
                "Update blank-message hint",
                team="build",
                provider="claude",
                live=False,
                approved=False,
            )
            self.assertEqual(team_preview["status"], "preview")
            self.assertFalse(team_preview["executed"])

            team_out = io.StringIO()
            with contextlib.redirect_stdout(team_out):
                team_code = team.main(["Update blank-message hint", "--team", "build", "--provider", "claude"])
            self.assertEqual(team_code, 0)
            self.assertEqual(json.loads(team_out.getvalue())["status"], "preview")

            # Memory preview (note values stay hidden)
            db_path = self.tmp_dir / "memory.db"
            store = journal.Journal(str(db_path), "support-portal")
            note_value = "Place validation hint beside the Message field."
            store.remember("hint-placement", note_value)
            mem_preview = memory.run(
                store,
                "Update blank-message hint",
                run_id="offline-preview-1",
                team="build",
                provider="claude",
                keys=("hint-placement",),
                live=False,
                approved=False,
            )
            self.assertEqual(mem_preview["status"], "preview")
            self.assertFalse(mem_preview["executed"])
            self.assertNotIn(note_value, json.dumps(mem_preview))

            # Develop preview
            dev_preview = develop.develop(
                repo=self.tmp_dir,
                revision="0" * 40,
                file_path="app/form.py",
                request="Move validation hint beside Message",
                provider="neon",
                reviewer="claude",
                output=self.tmp_dir / "out.patch",
                approve=False,
            )
            self.assertEqual(dev_preview["status"], "preview")
            self.assertFalse(dev_preview["approved"])
            self.assertFalse(dev_preview["saved"])
            self.assertFalse(dev_preview["applied"])

            # Pull preview
            pull_preview = pull.preview(self._sample_pull_request())
            self.assertEqual(pull_preview["merge"], "never")
            self.assertEqual(len(pull_preview["approval"]), 64)

            # Chat notification preview
            chat_preview = chat.preview_notification(
                channel="C123456789",
                job_id="job-offline-1",
                text="Verification complete",
            )
            self.assertEqual(chat_preview["mode"], "preview")
            self.assertEqual(chat_preview["outgoing_text"], "[job:job-offline-1] Verification complete")
            self.assertEqual(len(chat_preview["payload_hash"]), 64)

    def test_nonconsented_live_transfers_are_blocked(self) -> None:
        scope = self._sample_scope()
        pull_req = self._sample_pull_request()

        with _offline_sandbox():
            # Team live without approval
            team_refused = team.coordinate(
                "Update blank-message hint",
                team="build",
                provider="claude",
                live=True,
                approved=False,
            )
            self.assertEqual(team_refused["status"], "refused")
            self.assertFalse(team_refused["executed"])

            # Memory live without approval
            store = journal.Journal(str(self.tmp_dir / "memory-refused.db"), "support-portal")
            mem_refused = memory.run(
                store,
                "Update blank-message hint",
                run_id="offline-refused-1",
                team="build",
                provider="claude",
                live=True,
                approved=False,
            )
            self.assertEqual(mem_refused["status"], "refused")
            self.assertFalse(mem_refused["executed"])

            # Pull delivery without matching approval digest
            with self.assertRaises(pull.PullError) as pull_ctx:
                pull.deliver(pull_req, approval="0" * 64)
            self.assertEqual(pull_ctx.exception.stage, pull.NOTHING)

            # Remote SSH transport without approval (API and CLI)
            with self.assertRaises(remote.RemoteError):
                remote.run_remote(
                    host="workstation",
                    provider="claude",
                    request="Summarize diff",
                    approve=False,
                )
            remote_err = io.StringIO()
            remote_code = remote.main(
                ["--host", "workstation", "--provider", "claude", "--request", "Summarize diff"],
                stdout=io.StringIO(),
                stderr=remote_err,
            )
            self.assertEqual(remote_code, 1)
            self.assertIn("--approve", remote_err.getvalue())

            # Chat outbound send without approval
            with self.assertRaises(chat.ValidationError):
                chat.send_notification(
                    db_path=self.tmp_dir / "chat-unapproved.db",
                    channel="C123456789",
                    job_id="job-offline-2",
                    text="Should not send",
                    approved=False,
                    env={},
                )

            # Inbox inbound read without consent (API and CLI)
            with self.assertRaises(inbox.InboxError) as inbox_no_consent_ctx:
                inbox.fetch_inbound_message(scope=scope, token="", approve_read=False)
            self.assertIn("approve_read=True", str(inbox_no_consent_ctx.exception))

            inbox_err = io.StringIO()
            inbox_code = inbox.main(
                [
                    "--channel", scope.channel,
                    "--parent-ts", scope.parent_ts,
                    "--message-ts", scope.message_ts,
                    "--sender", scope.sender,
                ],
                env={},
                stdout=io.StringIO(),
                stderr=inbox_err,
            )
            self.assertEqual(inbox_code, 2)
            self.assertIn("--approve", inbox_err.getvalue())

            # Dispatch read without consent
            with self.assertRaises(dispatch.ConsentError):
                dispatch.fetch_for_review(scope=scope, token="", approve_read=False)

            # Dispatch send without consent
            with self.assertRaises(dispatch.ConsentError):
                dispatch.dispatch_approved(
                    scope=scope,
                    text="Reviewed prompt text",
                    host="workstation",
                    provider="claude",
                    approval_digest="0" * 64,
                    hosts={"workstation": 1},
                    capacity_db=self.tmp_dir / "capacity.db",
                    state_db=self.tmp_dir / "dispatch.db",
                    approve_send=False,
                )

            # Dispatch send with mismatched approval digest
            with self.assertRaises(dispatch.ApprovalDigestError):
                dispatch.dispatch_approved(
                    scope=scope,
                    text="Reviewed prompt text",
                    host="workstation",
                    provider="claude",
                    approval_digest="0" * 64,
                    hosts={"workstation": 1},
                    capacity_db=self.tmp_dir / "capacity.db",
                    state_db=self.tmp_dir / "dispatch.db",
                    approve_send=True,
                )

    def test_slack_missing_credentials_fail_without_network_or_secrets(self) -> None:
        scope = self._sample_scope()
        chat_db = self.tmp_dir / "chat-nocreds.db"

        with _offline_sandbox():
            self.assertNotIn(chat.TOKEN_ENV_VAR, os.environ)

            # Outbound Slack send with missing token
            with self.assertRaises(chat.AuthError) as send_ctx:
                chat.send_notification(
                    db_path=chat_db,
                    channel=scope.channel,
                    job_id="job-nocreds-1",
                    text="Status update",
                    approved=True,
                )
            self.assertIn(chat.TOKEN_ENV_VAR, str(send_ctx.exception))

            # Outbound Slack reconcile with missing token
            with self.assertRaises(chat.AuthError) as reconcile_ctx:
                chat.reconcile_notification(
                    db_path=chat_db,
                    channel=scope.channel,
                    job_id="job-nocreds-1",
                    text="Status update",
                )
            self.assertIn(chat.TOKEN_ENV_VAR, str(reconcile_ctx.exception))

            # Outbound Slack CLI with missing token
            chat_err = io.StringIO()
            with contextlib.redirect_stderr(chat_err):
                chat_code = chat.main(
                    [
                        "--db", str(chat_db),
                        "--channel", scope.channel,
                        "--job", "job-nocreds-1",
                        "--text", "Status update",
                        "--send",
                        "--approve",
                    ],
                    env={},
                )
            self.assertEqual(chat_code, 1)
            self.assertIn(chat.TOKEN_ENV_VAR, chat_err.getvalue())

            # Inbound Slack read with missing token (API and CLI)
            with self.assertRaises(inbox.InboxError) as inbox_ctx:
                inbox.fetch_inbound_message(scope=scope, token="", approve_read=True)
            self.assertIn(inbox.TOKEN_ENV_VAR, str(inbox_ctx.exception))

            inbox_err = io.StringIO()
            inbox_code = inbox.main(
                [
                    "--read",
                    "--approve",
                    "--channel", scope.channel,
                    "--parent-ts", scope.parent_ts,
                    "--message-ts", scope.message_ts,
                    "--sender", scope.sender,
                ],
                env={},
                stdout=io.StringIO(),
                stderr=inbox_err,
            )
            self.assertEqual(inbox_code, 2)
            self.assertIn(inbox.TOKEN_ENV_VAR, inbox_err.getvalue())

            # Dispatch review fetch with missing token
            with self.assertRaises(dispatch.DispatchError) as dispatch_ctx:
                dispatch.fetch_for_review(scope=scope, token="", approve_read=True)
            self.assertIn(inbox.TOKEN_ENV_VAR, str(dispatch_ctx.exception))


if __name__ == "__main__":
    unittest.main()
