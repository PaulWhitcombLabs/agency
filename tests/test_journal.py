import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import agency
from agency.journal import Journal, JournalError


ROOT = str(Path(agency.__file__).resolve().parent.parent)
CLAIM_SCRIPT = (
    "import sys\n"
    "from agency.journal import Journal\n"
    "print(Journal(sys.argv[1], 'demo').claim('run-1', 'builder', 'digest-1'))\n"
)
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


class JournalCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "journal.sqlite")
        self.journal = Journal(self.path, "demo")

    def reopened(self, project="demo"):
        return Journal(self.path, project)


class StorageTests(JournalCase):
    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_file_is_private(self):
        self.journal.remember("goal", "ship")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        for name in os.listdir(os.path.dirname(self.path)):
            mode = os.stat(os.path.join(os.path.dirname(self.path), name)).st_mode
            self.assertEqual(stat.S_IMODE(mode), 0o600, name)

    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_private_despite_umask(self):
        other = os.path.join(os.path.dirname(self.path), "other.sqlite")
        previous = os.umask(0o277)
        try:
            Journal(other, "demo")
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(os.stat(other).st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_widened_file_is_refused(self):
        self.journal.remember("goal", "ship")
        os.chmod(self.path, 0o644)
        with self.assertRaises(JournalError):
            self.reopened()
        with self.assertRaises(JournalError):
            self.journal.recall("goal")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)  # never silently repaired

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "needs symlinks")
    def test_symlink_is_refused(self):
        link = os.path.join(os.path.dirname(self.path), "link.sqlite")
        os.symlink(self.path, link)
        with self.assertRaises(JournalError):
            Journal(link, "demo")

    def test_missing_folder_is_not_created(self):
        missing = os.path.join(os.path.dirname(self.path), "absent", "journal.sqlite")
        with self.assertRaises(OSError):
            Journal(missing, "demo")
        self.assertFalse(os.path.exists(os.path.dirname(missing)))

    def test_deleted_file_is_not_recreated(self):
        os.remove(self.path)
        with self.assertRaises((JournalError, OSError)):
            self.journal.remember("goal", "ship")
        self.assertFalse(os.path.exists(self.path))

    def test_offline(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("process")):
            journal = self.reopened()
            journal.remember("goal", "ship")
            self.assertEqual(journal.claim("run-1", "builder", "digest-1"), "start")
            journal.finish("run-1", "builder", "digest-1", "built")
            self.assertEqual(journal.result("run-1", "builder", "digest-1"), "built")

    def test_invalid_arguments(self):
        for project in ("", None, 7):
            with self.assertRaises(JournalError):
                Journal(self.path, project)
        for call in (lambda: self.journal.remember("", "value"),
                     lambda: self.journal.remember("key", None),
                     lambda: self.journal.remember(3, "value"),
                     lambda: self.journal.recall(""),
                     lambda: self.journal.context("goal"),
                     lambda: self.journal.claim("", "builder", "digest-1"),
                     lambda: self.journal.claim("run-1", "", "digest-1"),
                     lambda: self.journal.claim("run-1", "builder", "")):
            with self.assertRaises(JournalError):
                call()


class MemoryTests(JournalCase):
    def test_remember_and_recall(self):
        self.assertIsNone(self.journal.recall("goal"))
        self.journal.remember("goal", "ship")
        self.assertEqual(self.journal.recall("goal"), "ship")

    def test_remember_never_overwrites(self):
        self.journal.remember("goal", "ship")
        self.journal.remember("goal", "ship")  # an identical repeat is a harmless retry
        with self.assertRaises(JournalError):
            self.journal.remember("goal", "stall")
        self.assertEqual(self.journal.recall("goal"), "ship")
        self.assertEqual(len(self.journal.history("goal")), 1)

    def test_corrections_keep_history(self):
        self.journal.remember("goal", "ship")
        self.assertEqual(self.journal.correct("goal", "ship safely", "review finding"), 2)
        self.assertEqual(self.journal.correct("goal", "ship tested", "second finding"), 3)
        self.assertEqual(self.journal.recall("goal"), "ship tested")
        history = self.journal.history("goal")
        self.assertEqual([entry["revision"] for entry in history], [1, 2, 3])
        self.assertEqual([entry["value"] for entry in history],
                         ["ship", "ship safely", "ship tested"])
        self.assertEqual([entry["reason"] for entry in history][1:],
                         ["review finding", "second finding"])
        self.assertTrue(all(isinstance(entry["at"], str) and entry["at"] for entry in history))
        self.assertEqual(self.journal.history("unknown"), [])

    def test_correction_needs_reason_and_existing_key(self):
        with self.assertRaises(JournalError):
            self.journal.correct("goal", "ship", "no original")
        self.journal.remember("goal", "ship")
        for reason in ("", "   ", None):
            with self.assertRaises(JournalError):
                self.journal.correct("goal", "stall", reason)
        self.assertEqual(self.journal.recall("goal"), "ship")
        self.assertEqual(len(self.journal.history("goal")), 1)

    def test_context_is_current_values_only(self):
        self.journal.remember("goal", "ship")
        self.journal.remember("scope", "journal")
        self.journal.correct("goal", "ship tested", "review finding")
        self.assertEqual(self.journal.context(["goal", "scope"]),
                         {"goal": "ship tested", "scope": "journal"})
        self.assertEqual(self.journal.context([]), {})
        with self.assertRaises(JournalError):
            self.journal.context(["goal", "absent"])

    def test_stale_handle_reads_current_value(self):
        stale = self.reopened()
        self.journal.remember("goal", "ship")
        self.assertEqual(stale.recall("goal"), "ship")
        self.journal.correct("goal", "ship tested", "review finding")
        self.assertEqual(stale.context(["goal"]), {"goal": "ship tested"})
        self.assertEqual(stale.correct("goal", "ship reviewed", "later finding"), 3)

    def test_projects_are_separate(self):
        other = self.reopened("other")
        self.journal.remember("goal", "ship")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        self.assertIsNone(other.recall("goal"))
        self.assertEqual(other.history("goal"), [])
        with self.assertRaises(JournalError):
            other.correct("goal", "stall", "wrong project")
        other.remember("goal", "explore")
        self.assertEqual(other.claim("run-1", "builder", "digest-2"), "start")
        self.assertEqual(self.journal.recall("goal"), "ship")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "pending")

    def test_restart_keeps_memory(self):
        self.journal.remember("goal", "ship")
        self.journal.correct("goal", "ship tested", "review finding")
        restarted = self.reopened()
        self.assertEqual(restarted.recall("goal"), "ship tested")
        self.assertEqual(len(restarted.history("goal")), 2)

    def test_credentials_are_never_stored(self):
        self.journal.remember("goal", "ship")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        for secret in FAKE_SECRETS:
            for call in (lambda: self.journal.remember("note", secret),
                         lambda: self.journal.remember(secret, "note"),
                         lambda: self.journal.correct("goal", secret, "review finding"),
                         lambda: self.journal.correct("goal", "stall", secret),
                         lambda: self.journal.claim("run-2", "builder", secret),
                         lambda: self.journal.finish("run-1", "builder", "digest-1", secret),
                         lambda: self.journal.resolve("run-1", "builder", "digest-1",
                                                      output=secret)):
                with self.assertRaises(JournalError):
                    call()
        self.assertIsNone(self.journal.recall("note"))
        self.assertEqual(len(self.journal.history("goal")), 1)
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "pending")
        with open(self.path, "rb") as stored:
            content = stored.read()
        for secret in FAKE_SECRETS:
            self.assertNotIn(secret.encode(), content)

    def test_refusal_does_not_echo_the_value(self):
        with self.assertRaises(JournalError) as caught:
            self.journal.remember("note", FAKE_SECRETS[1])
        self.assertNotIn("synthetic-value-1", str(caught.exception))


class CheckpointTests(JournalCase):
    def test_claim_finish_result(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "pending")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "done")
        self.assertEqual(self.journal.result("run-1", "builder", "digest-1"), "built")

    def test_roles_and_runs_are_separate(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        self.assertEqual(self.journal.claim("run-1", "reviewer", "digest-1"), "start")
        self.assertEqual(self.journal.claim("run-2", "builder", "digest-1"), "start")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        self.assertEqual(self.journal.claim("run-1", "reviewer", "digest-1"), "pending")
        self.assertEqual(self.journal.claim("run-2", "builder", "digest-1"), "pending")

    def test_changed_digest_is_rejected(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        for call in (lambda: self.journal.claim("run-1", "builder", "digest-2"),
                     lambda: self.journal.finish("run-1", "builder", "digest-2", "built"),
                     lambda: self.journal.resolve("run-1", "builder", "digest-2", output="built"),
                     lambda: self.journal.result("run-1", "builder", "digest-2")):
            with self.assertRaises(JournalError):
                call()
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "pending")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        with self.assertRaises(JournalError):
            self.journal.claim("run-1", "builder", "digest-2")
        with self.assertRaises(JournalError):
            self.journal.result("run-1", "builder", "digest-2")
        self.assertEqual(self.journal.result("run-1", "builder", "digest-1"), "built")

    def test_result_requires_completion(self):
        with self.assertRaises(JournalError):
            self.journal.result("run-1", "builder", "digest-1")
        self.journal.claim("run-1", "builder", "digest-1")
        with self.assertRaises(JournalError):
            self.journal.result("run-1", "builder", "digest-1")

    def test_unclaimed_run_cannot_be_completed(self):
        with self.assertRaises(JournalError):
            self.journal.finish("run-1", "builder", "digest-1", "built")
        with self.assertRaises(JournalError):
            self.journal.resolve("run-1", "builder", "digest-1", output="built")
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")

    def test_completed_output_is_never_overwritten(self):
        self.journal.claim("run-1", "builder", "digest-1")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        self.journal.finish("run-1", "builder", "digest-1", "built")  # identical retry
        self.journal.resolve("run-1", "builder", "digest-1", output="built")
        with self.assertRaises(JournalError):
            self.journal.finish("run-1", "builder", "digest-1", "rebuilt")
        with self.assertRaises(JournalError):
            self.journal.resolve("run-1", "builder", "digest-1", output="rebuilt")
        self.assertEqual(self.journal.result("run-1", "builder", "digest-1"), "built")

    def test_stale_attempt_is_never_taken_over(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        other = self.reopened()
        for _ in range(3):  # no timeout or retry count turns an unknown attempt into a new start
            self.assertEqual(other.claim("run-1", "builder", "digest-1"), "pending")
        with self.assertRaises(JournalError):  # only the claimant may finish
            other.finish("run-1", "builder", "digest-1", "taken over")
        self.assertEqual(other.claim("run-1", "builder", "digest-1"), "pending")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        self.assertEqual(other.result("run-1", "builder", "digest-1"), "built")

    def test_restart_recovers_by_resolve_without_resend(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        restarted = self.reopened()  # the claimant stopped before recording an outcome
        self.assertEqual(restarted.claim("run-1", "builder", "digest-1"), "pending")
        with self.assertRaises(JournalError):
            restarted.result("run-1", "builder", "digest-1")
        with self.assertRaises(JournalError):
            restarted.finish("run-1", "builder", "digest-1", "guessed")
        restarted.resolve("run-1", "builder", "digest-1", output="verified")
        self.assertEqual(restarted.claim("run-1", "builder", "digest-1"), "done")
        self.assertEqual(restarted.result("run-1", "builder", "digest-1"), "verified")
        with self.assertRaises(JournalError):  # the late original cannot replace the recovery
            self.journal.finish("run-1", "builder", "digest-1", "late")
        self.assertEqual(self.journal.result("run-1", "builder", "digest-1"), "verified")

    def test_restart_keeps_completed_run(self):
        self.journal.claim("run-1", "builder", "digest-1")
        self.journal.finish("run-1", "builder", "digest-1", "built")
        restarted = self.reopened()
        self.assertEqual(restarted.claim("run-1", "builder", "digest-1"), "done")
        self.assertEqual(restarted.result("run-1", "builder", "digest-1"), "built")

    def test_resolve_takes_output_by_keyword_only(self):
        self.journal.claim("run-1", "builder", "digest-1")
        with self.assertRaises(TypeError):
            self.journal.resolve("run-1", "builder", "digest-1", "built")


class RaceTests(JournalCase):
    def test_one_thread_starts(self):
        statuses = in_threads(8, lambda _: self.reopened().claim("run-1", "builder", "digest-1"))
        self.assertEqual(sorted(statuses), ["pending"] * 7 + ["start"])

    def test_one_process_starts(self):
        environment = dict(os.environ, PYTHONPATH=ROOT)
        workers = [subprocess.Popen([sys.executable, "-c", CLAIM_SCRIPT, self.path],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=environment) for _ in range(6)]
        outcomes = [worker.communicate(timeout=120) for worker in workers]
        self.assertEqual([worker.returncode for worker in workers], [0] * 6,
                         [errors for _, errors in outcomes])
        self.assertEqual(sorted(out.strip() for out, _ in outcomes), ["pending"] * 5 + ["start"])
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "pending")

    def test_one_thread_remembers(self):
        results = in_threads(8, lambda i: self.reopened().remember("goal", f"value {i}"))
        winners = [i for i, result in enumerate(results) if result is None]
        self.assertEqual(len(winners), 1, results)
        self.assertTrue(all(isinstance(result, JournalError)
                            for i, result in enumerate(results) if i not in winners))
        self.assertEqual(self.journal.recall("goal"), f"value {winners[0]}")
        self.assertEqual(len(self.journal.history("goal")), 1)

    def test_racing_corrections_get_distinct_revisions(self):
        self.journal.remember("goal", "ship")
        revisions = in_threads(
            8, lambda i: self.reopened().correct("goal", f"value {i}", f"finding {i}"))
        self.assertEqual(sorted(revisions), list(range(2, 10)))
        history = self.journal.history("goal")
        self.assertEqual([entry["revision"] for entry in history], list(range(1, 10)))
        last = revisions.index(9)
        self.assertEqual(self.journal.recall("goal"), f"value {last}")
        self.assertEqual(history[-1]["reason"], f"finding {last}")

    def test_racing_completions_keep_one_output(self):
        self.assertEqual(self.journal.claim("run-1", "builder", "digest-1"), "start")
        results = in_threads(6, lambda i: self.reopened().resolve(
            "run-1", "builder", "digest-1", output=f"verified {i}"))
        winners = [i for i, result in enumerate(results) if result is None]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(self.journal.result("run-1", "builder", "digest-1"),
                         f"verified {winners[0]}")


if __name__ == "__main__":
    unittest.main()
