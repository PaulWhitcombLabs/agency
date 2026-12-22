import os
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from agency.queue import MAX_OUTPUT_BYTES, Queue, QueueError


# Synthetic look-alikes, assembled at runtime so no literal credential shape is stored here.
FAKE_SECRETS = (
    "-----BEGIN " + "PRIVATE KEY-----",
    "pass" + "word = " + "synthetic-value-1",
    "api" + "_key: " + "synthetic-value-2",
    "Bear" + "er " + "a" * 24,
    "sk" + "-" + "b" * 24,
)


def in_threads(count, work):
    """Run work(index) in parallel threads released together; return results in order."""
    gate, results = threading.Barrier(count), [None] * count

    def body(index):
        gate.wait()
        try:
            results[index] = work(index)
        except Exception as error:  # surfaced to the assertion in the caller
            results[index] = error

    threads = [threading.Thread(target=body, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


class QueueCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "queue.sqlite")
        self.queue = Queue(self.path)

    def reopened(self, **kwargs):
        return Queue(self.path, **kwargs)


class StorageTests(QueueCase):
    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_file_is_private(self):
        self.queue.enqueue("job-1", "digest-1")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        for name in os.listdir(os.path.dirname(self.path)):
            mode = os.stat(os.path.join(os.path.dirname(self.path), name)).st_mode
            self.assertEqual(stat.S_IMODE(mode), 0o600, name)

    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_private_despite_umask(self):
        other = os.path.join(os.path.dirname(self.path), "other.sqlite")
        previous = os.umask(0o277)
        try:
            Queue(other)
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(os.stat(other).st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_widened_file_is_refused(self):
        self.queue.enqueue("job-1", "digest-1")
        os.chmod(self.path, 0o644)
        with self.assertRaises(QueueError):
            self.reopened()
        with self.assertRaises(QueueError):
            self.queue.status("job-1")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "needs symlinks")
    def test_symlink_is_refused(self):
        link = os.path.join(os.path.dirname(self.path), "link.sqlite")
        os.symlink(self.path, link)
        with self.assertRaises(QueueError):
            Queue(link)

    def test_missing_folder_is_not_created(self):
        missing = os.path.join(os.path.dirname(self.path), "absent", "queue.sqlite")
        with self.assertRaises(OSError):
            Queue(missing)
        self.assertFalse(os.path.exists(os.path.dirname(missing)))

    def test_deleted_file_is_not_recreated(self):
        os.remove(self.path)
        with self.assertRaises((QueueError, OSError)):
            self.queue.enqueue("job-1", "digest-1")
        self.assertFalse(os.path.exists(self.path))

    def test_offline_no_network_or_commands(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("process")):
            q = self.reopened()
            q.enqueue("job-1", "digest-1")
            lease = q.claim("job-1")
            q.complete("job-1", lease, "done")
            self.assertEqual(
                q.status("job-1"),
                {"job_id": "job-1", "digest": "digest-1", "status": "completed", "output": "done"},
            )


class StateMachineTests(QueueCase):
    def test_enqueue_idempotent_and_conflict(self):
        first = self.queue.enqueue("job-1", "digest-1")
        self.assertEqual(
            first,
            {"job_id": "job-1", "digest": "digest-1", "status": "ready", "output": None},
        )
        again = self.queue.enqueue("job-1", "digest-1")
        self.assertEqual(again, first)
        with self.assertRaises(QueueError):
            self.queue.enqueue("job-1", "digest-2")
        self.assertEqual(self.queue.status("job-1"), first)

    def test_enqueue_idempotent_preserves_progressed_state(self):
        self.queue.enqueue("job-1", "digest-1")
        lease = self.queue.claim("job-1")
        self.assertEqual(self.queue.enqueue("job-1", "digest-1")["status"], "running")
        self.queue.complete("job-1", lease, "ok")
        self.assertEqual(
            self.queue.enqueue("job-1", "digest-1"),
            {"job_id": "job-1", "digest": "digest-1", "status": "completed", "output": "ok"},
        )

    def test_claim_complete_lifecycle(self):
        self.queue.enqueue("job-1", "digest-1")
        lease = self.queue.claim("job-1")
        self.assertIsInstance(lease, str)
        self.assertTrue(len(lease) >= 16)
        self.assertEqual(
            self.queue.status("job-1"),
            {"job_id": "job-1", "digest": "digest-1", "status": "running", "output": None},
        )
        with self.assertRaises(QueueError):
            self.queue.claim("job-1")
        self.queue.complete("job-1", lease, "result-1")
        self.assertEqual(
            self.queue.status("job-1"),
            {"job_id": "job-1", "digest": "digest-1", "status": "completed", "output": "result-1"},
        )
        with self.assertRaises(QueueError):
            self.queue.claim("job-1")

    def test_hold_and_resolve_flows(self):
        self.queue.enqueue("job-1", "digest-1")
        lease1 = self.queue.claim("job-1")
        self.queue.hold("job-1", lease1)
        self.assertEqual(
            self.queue.status("job-1"),
            {"job_id": "job-1", "digest": "digest-1", "status": "held", "output": None},
        )
        # Held job cannot be claimed, completed, or held again.
        with self.assertRaises(QueueError):
            self.queue.claim("job-1")
        with self.assertRaises(QueueError):
            self.queue.complete("job-1", lease1, "late")
        with self.assertRaises(QueueError):
            self.queue.hold("job-1", lease1)

        # Manual reconciliation back to ready.
        self.queue.resolve("job-1", confirmed_unsent=True)
        self.assertEqual(self.queue.status("job-1")["status"], "ready")

        lease2 = self.queue.claim("job-1")
        self.assertNotEqual(lease1, lease2)
        # Manual reconciliation directly from running to completed.
        self.queue.resolve("job-1", output="verified-output")
        self.assertEqual(
            self.queue.status("job-1"),
            {
                "job_id": "job-1",
                "digest": "digest-1",
                "status": "completed",
                "output": "verified-output",
            },
        )

    def test_resolve_only_running_or_held_and_validates_args(self):
        self.queue.enqueue("job-1", "digest-1")
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", confirmed_unsent=True)
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", output="premature")

        lease = self.queue.claim("job-1")
        with self.assertRaises(TypeError):
            self.queue.resolve("job-1", True)
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1")
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", confirmed_unsent=True, output="both")
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", confirmed_unsent="yes")

        self.queue.complete("job-1", lease, "done")
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", confirmed_unsent=True)
        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", output="overwrite")

    def test_unknown_job_is_rejected(self):
        for call in (
            lambda: self.queue.status("missing"),
            lambda: self.queue.claim("missing"),
            lambda: self.queue.complete("missing", "lease-1", "out"),
            lambda: self.queue.hold("missing", "lease-1"),
            lambda: self.queue.resolve("missing", confirmed_unsent=True),
        ):
            with self.assertRaises(QueueError):
                call()

    def test_bounded_outputs_and_no_credentials(self):
        self.queue.enqueue("job-1", "digest-1")
        lease = self.queue.claim("job-1")
        oversized = "x" * (MAX_OUTPUT_BYTES + 1)
        with self.assertRaises(QueueError) as caught:
            self.queue.complete("job-1", lease, oversized)
        self.assertNotIn("xxxx", str(caught.exception))
        self.assertEqual(self.queue.status("job-1")["status"], "running")

        with self.assertRaises(QueueError):
            self.queue.resolve("job-1", output=oversized)
        self.assertEqual(self.queue.status("job-1")["status"], "running")

        for secret in FAKE_SECRETS:
            with self.assertRaises(QueueError) as caught:
                self.queue.complete("job-1", lease, secret)
            self.assertNotIn(secret, str(caught.exception))

        # Exact boundary is allowed.
        exact = "a" * MAX_OUTPUT_BYTES
        self.queue.complete("job-1", lease, exact)
        self.assertEqual(len(self.queue.status("job-1")["output"]), MAX_OUTPUT_BYTES)

    def test_invalid_arguments(self):
        with self.assertRaises(QueueError):
            Queue(self.path, max_output_bytes=0)
        with self.assertRaises(QueueError):
            Queue(self.path, max_output_bytes=True)
        for call in (
            lambda: self.queue.enqueue("", "digest-1"),
            lambda: self.queue.enqueue("job-1", ""),
            lambda: self.queue.enqueue(1, "digest-1"),
            lambda: self.queue.claim(""),
            lambda: self.queue.status(""),
        ):
            with self.assertRaises(QueueError):
                call()


class StressAndFencingTests(QueueCase):
    def test_concurrent_claim_single_winner(self):
        self.queue.enqueue("job-race", "digest-race")
        results = in_threads(12, lambda _: self.reopened().claim("job-race"))
        leases = [r for r in results if isinstance(r, str)]
        errors = [r for r in results if isinstance(r, QueueError)]
        self.assertEqual(len(leases), 1, results)
        self.assertEqual(len(errors), 11, results)
        self.assertEqual(self.queue.status("job-race")["status"], "running")

    def test_replay_after_restart(self):
        self.queue.enqueue("job-1", "digest-1")
        lease = self.queue.claim("job-1")

        # Restarted instance sees running state with no automatic expiry or retry.
        restarted = self.reopened()
        self.assertEqual(restarted.status("job-1")["status"], "running")
        with self.assertRaises(QueueError):
            restarted.claim("job-1")

        # Re-enqueue with same digest is idempotent after restart.
        self.assertEqual(restarted.enqueue("job-1", "digest-1")["status"], "running")

        # Original lease still works if holder resumes, or operator can hold/resolve.
        restarted.complete("job-1", lease, "survived-restart")
        again = self.reopened()
        self.assertEqual(
            again.status("job-1"),
            {
                "job_id": "job-1",
                "digest": "digest-1",
                "status": "completed",
                "output": "survived-restart",
            },
        )

    def test_stale_result_fencing_after_requeue_and_resolve(self):
        self.queue.enqueue("job-1", "digest-1")
        lease1 = self.queue.claim("job-1")

        # Operator confirms unsent and returns job to ready; second worker claims it.
        self.reopened().resolve("job-1", confirmed_unsent=True)
        lease2 = self.reopened().claim("job-1")
        self.assertNotEqual(lease1, lease2)

        # Late worker 1 cannot complete or hold using its stale lease.
        with self.assertRaises(QueueError):
            self.queue.complete("job-1", lease1, "stale-output")
        with self.assertRaises(QueueError):
            self.queue.hold("job-1", lease1)
        self.assertEqual(self.queue.status("job-1")["status"], "running")

        # Active worker 2 completes cleanly.
        self.reopened().complete("job-1", lease2, "fresh-output")
        self.assertEqual(self.queue.status("job-1")["output"], "fresh-output")

        # Even a duplicate late completion with lease2 is rejected once completed.
        with self.assertRaises(QueueError):
            self.reopened().complete("job-1", lease2, "duplicate-output")
        self.assertEqual(self.queue.status("job-1")["output"], "fresh-output")


class FailureOutcomeTests(QueueCase):
    def test_policy_failed_requires_running_and_valid_lease(self):
        self.queue.enqueue("job-1", "digest-1")
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="policy_failed", evidence="denied", lease="no-lease")

        lease = self.queue.claim("job-1")
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="policy_failed", evidence="denied")
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="policy_failed", evidence="denied", lease="wrong-lease")
        self.assertEqual(self.queue.status("job-1")["status"], "running")

        failed = self.queue.fail(
            "job-1",
            kind="policy_failed",
            evidence="policy check rejected request",
            lease=lease,
        )
        expected = {
            "job_id": "job-1",
            "digest": "digest-1",
            "status": "failed",
            "output": None,
            "kind": "policy_failed",
            "evidence": "policy check rejected request",
        }
        self.assertEqual(failed, expected)
        self.assertEqual(self.reopened().status("job-1"), expected)
        self.assertEqual(self.queue.enqueue("job-1", "digest-1"), expected)

        for call in (
            lambda: self.queue.claim("job-1"),
            lambda: self.queue.complete("job-1", lease, "late"),
            lambda: self.queue.hold("job-1", lease),
            lambda: self.queue.resolve("job-1", confirmed_unsent=True),
            lambda: self.queue.resolve("job-1", output="late"),
            lambda: self.queue.fail("job-1", kind="policy_failed", evidence="again", lease=lease),
            lambda: self.queue.fail("job-1", kind="recovered_failed", evidence="again"),
            lambda: self.queue.enqueue("job-1", "digest-2"),
        ):
            with self.assertRaises(QueueError):
                call()
        self.assertEqual(self.queue.status("job-1"), expected)

    def test_recovered_failed_requires_held_and_no_lease(self):
        self.queue.enqueue("job-1", "digest-1")
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="recovered_failed", evidence="manual review")

        lease = self.queue.claim("job-1")
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="recovered_failed", evidence="manual review")

        self.queue.hold("job-1", lease)
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="recovered_failed", evidence="manual review", lease=lease)
        with self.assertRaises(QueueError):
            self.queue.fail("job-1", kind="policy_failed", evidence="policy", lease=lease)
        self.assertEqual(self.queue.status("job-1")["status"], "held")

        failed = self.queue.fail(
            "job-1",
            kind="recovered_failed",
            evidence="operator confirmed permanent failure",
        )
        expected = {
            "job_id": "job-1",
            "digest": "digest-1",
            "status": "failed",
            "output": None,
            "kind": "recovered_failed",
            "evidence": "operator confirmed permanent failure",
        }
        self.assertEqual(failed, expected)
        self.assertEqual(self.reopened().status("job-1"), expected)

        for call in (
            lambda: self.queue.claim("job-1"),
            lambda: self.queue.complete("job-1", lease, "late"),
            lambda: self.queue.resolve("job-1", confirmed_unsent=True),
            lambda: self.queue.resolve("job-1", output="late"),
            lambda: self.queue.fail("job-1", kind="recovered_failed", evidence="overwrite"),
        ):
            with self.assertRaises(QueueError):
                call()
        self.assertEqual(self.queue.status("job-1"), expected)

    def test_fail_validates_kind_evidence_and_bounds(self):
        self.queue.enqueue("job-1", "digest-1")
        lease = self.queue.claim("job-1")

        for call in (
            lambda: self.queue.fail("missing", kind="policy_failed", evidence="ev", lease=lease),
            lambda: self.queue.fail("job-1", kind="other", evidence="ev", lease=lease),
            lambda: self.queue.fail("job-1", kind="", evidence="ev", lease=lease),
            lambda: self.queue.fail("job-1", kind="policy_failed", evidence="", lease=lease),
            lambda: self.queue.fail("job-1", kind="policy_failed", evidence="   ", lease=lease),
            lambda: self.queue.fail("job-1", kind="policy_failed", evidence=123, lease=lease),
        ):
            with self.assertRaises(QueueError):
                call()

        oversized = "e" * (MAX_OUTPUT_BYTES + 1)
        with self.assertRaises(QueueError) as caught:
            self.queue.fail("job-1", kind="policy_failed", evidence=oversized, lease=lease)
        self.assertNotIn("eeee", str(caught.exception))
        self.assertEqual(self.queue.status("job-1")["status"], "running")

        for secret in FAKE_SECRETS:
            with self.assertRaises(QueueError) as caught:
                self.queue.fail("job-1", kind="policy_failed", evidence=secret, lease=lease)
            self.assertNotIn(secret, str(caught.exception))

        exact = "e" * MAX_OUTPUT_BYTES
        failed = self.queue.fail("job-1", kind="policy_failed", evidence=exact, lease=lease)
        self.assertEqual(len(failed["evidence"]), MAX_OUTPUT_BYTES)

    def test_existing_db_schema_compatibility(self):
        legacy_path = os.path.join(os.path.dirname(self.path), "legacy.sqlite")
        fd = os.open(legacy_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                """CREATE TABLE jobs (
                    job_id TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('ready', 'running', 'held', 'completed')),
                    lease TEXT,
                    output TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL)"""
            )
            now = "2026-01-01T00:00:00Z"
            conn.executemany(
                "INSERT INTO jobs (job_id, digest, status, lease, output, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("j-ready", "d-ready", "ready", None, None, now, now),
                    ("j-run", "d-run", "running", "lease-run-00000001", None, now, now),
                    ("j-held", "d-held", "held", None, None, now, now),
                    ("j-done", "d-done", "completed", None, "ok", now, now),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        q = Queue(legacy_path)
        self.assertEqual(
            q.status("j-ready"),
            {"job_id": "j-ready", "digest": "d-ready", "status": "ready", "output": None},
        )
        self.assertEqual(
            q.status("j-done"),
            {"job_id": "j-done", "digest": "d-done", "status": "completed", "output": "ok"},
        )

        # Migrated running and held jobs can transition to terminal failed outcomes.
        run_failed = q.fail("j-run", kind="policy_failed", evidence="legacy-policy", lease="lease-run-00000001")
        self.assertEqual(run_failed["status"], "failed")
        self.assertEqual(run_failed["kind"], "policy_failed")
        self.assertEqual(run_failed["evidence"], "legacy-policy")

        held_failed = q.fail("j-held", kind="recovered_failed", evidence="legacy-manual")
        self.assertEqual(held_failed["status"], "failed")
        self.assertEqual(held_failed["kind"], "recovered_failed")
        self.assertEqual(held_failed["evidence"], "legacy-manual")

        # Existing ready job still works normally.
        lease = q.claim("j-ready")
        q.complete("j-ready", lease, "migrated-ok")
        self.assertEqual(
            q.status("j-ready"),
            {"job_id": "j-ready", "digest": "d-ready", "status": "completed", "output": "migrated-ok"},
        )


if __name__ == "__main__":
    unittest.main()
