"""Synthetic unit tests for agency.capacity."""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agency import capacity

from agency.capacity import (
    CapacityError,
    DuplicateJobError,
    InvalidCapacityError,
    NoCapacityError,
    ReleaseError,
    allocate,
    main,
    parse_slots,
    release,
)


class CapacityLedgerTests(unittest.TestCase):
    """Tests for local SQLite durable slot allocation and release."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "capacity.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_allocate_least_busy_relative_to_capacity(self) -> None:
        hosts = {"local": 4, "remote": 2}
        eligible = ["local", "remote"]

        first = allocate(self.db, "job-1", hosts, eligible)
        self.assertEqual(first, "local")

        # local is 1/4 (0.25), remote is 0/2 (0.0) -> remote
        second = allocate(self.db, "job-2", hosts, eligible)
        self.assertEqual(second, "remote")

        # local is 1/4 (0.25), remote is 1/2 (0.5) -> local
        third = allocate(self.db, "job-3", hosts, eligible)
        self.assertEqual(third, "local")

        # local is 2/4 (0.5), remote is 1/2 (0.5) -> remote has fewer active (1 < 2)
        fourth = allocate(self.db, "job-4", hosts, eligible)
        self.assertEqual(fourth, "remote")

    def test_fail_hold_when_full_and_no_silent_fallback(self) -> None:
        hosts = {"local": 1, "remote": 2}
        # Only local is eligible; remote must not be used as a silent fallback.
        self.assertEqual(allocate(self.db, "job-1", hosts, ["local"]), "local")
        with self.assertRaises(NoCapacityError):
            allocate(self.db, "job-2", hosts, ["local"])

    def test_local_aliases_share_one_capacity(self) -> None:
        aliases = ("local", "localhost", "127.0.0.1", "::1", "LocalHost")
        for index, held in enumerate(aliases):
            for wanted in aliases:
                with self.subTest(held=held, wanted=wanted):
                    db = Path(self._tmp.name) / f"{index}-{aliases.index(wanted)}.sqlite3"
                    self.assertEqual(allocate(db, "manual", {held: 1}, [held]), held)
                    with self.assertRaises(NoCapacityError):
                        allocate(db, "job", {wanted: 1}, [wanted])
                    # The claim keeps the name it was made under, so release still matches.
                    release(db, "manual", held, verified=True)
                    self.assertEqual(allocate(db, "job", {wanted: 1}, [wanted]), wanted)

    def test_smallest_limit_applies_across_local_aliases(self) -> None:
        hosts = {"local": 4, "localhost": 1}
        allocate(self.db, "job-1", hosts, ["localhost"])
        with self.assertRaises(NoCapacityError):
            allocate(self.db, "job-2", hosts, ["local"])

    def test_remote_hosts_keep_separate_capacity(self) -> None:
        hosts = {"localhost": 1, "build-box": 1, "Build-Box": 1}
        for index, host in enumerate(hosts):
            self.assertEqual(allocate(self.db, f"job-{index}", hosts, [host]), host)

    def test_unknown_eligible_host_raises_without_silent_fallback(self) -> None:
        hosts = {"local": 2}
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", hosts, ["local", "remote"])

    def test_duplicate_active_job_rejected(self) -> None:
        hosts = {"local": 2}
        self.assertEqual(allocate(self.db, "job-dup", hosts, ["local"]), "local")
        with self.assertRaises(DuplicateJobError):
            allocate(self.db, "job-dup", hosts, ["local"])

    def test_release_requires_verified_and_matching_host(self) -> None:
        hosts = {"local": 1, "remote": 1}
        host = allocate(self.db, "job-1", hosts, ["local", "remote"])
        other = "remote" if host == "local" else "local"

        with self.assertRaises(ReleaseError):
            release(self.db, "job-1", host, verified=False)

        with self.assertRaises(ReleaseError):
            release(self.db, "job-1", other, verified=True)

        with self.assertRaises(ReleaseError):
            release(self.db, "job-unknown", host, verified=True)

        release(self.db, "job-1", host, verified=True)

        # Double release is rejected.
        with self.assertRaises(ReleaseError):
            release(self.db, "job-1", host, verified=True)

    def test_no_reuse_of_completed_job_ids(self) -> None:
        hosts = {"local": 1}
        host = allocate(self.db, "job-once", hosts, ["local"])
        release(self.db, "job-once", host, verified=True)

        # Slot is free for a new job ID...
        self.assertEqual(allocate(self.db, "job-next", hosts, ["local"]), "local")
        release(self.db, "job-next", "local", verified=True)

        # ...but the completed job ID cannot be reused.
        with self.assertRaises(DuplicateJobError):
            allocate(self.db, "job-once", hosts, ["local"])

    def test_no_blind_timeout_expiry(self) -> None:
        hosts = {"local": 1}
        allocate(self.db, "job-old", hosts, ["local"])

        # Backdate claimed_at to simulate a very old unverified claim.
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(
                "UPDATE claims SET claimed_at = ? WHERE job = ?",
                ("2000-01-01T00:00:00+00:00", "job-old"),
            )
            conn.commit()
        finally:
            conn.close()

        # Claim must still hold; no blind expiry.
        with self.assertRaises(NoCapacityError):
            allocate(self.db, "job-new", hosts, ["local"])

    def test_invalid_weights_and_inputs(self) -> None:
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", {}, ["local"])
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", {"local": 0}, ["local"])
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", {"local": -2}, ["local"])
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", {"local": True}, ["local"])  # type: ignore[dict-item]
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "job-1", {"local": 1}, [])
        with self.assertRaises(InvalidCapacityError):
            allocate(self.db, "   ", {"local": 1}, ["local"])
        with self.assertRaises(InvalidCapacityError):
            parse_slots(["local=0"])
        with self.assertRaises(InvalidCapacityError):
            parse_slots(["local=-1"])
        with self.assertRaises(InvalidCapacityError):
            parse_slots(["local=abc"])
        with self.assertRaises(InvalidCapacityError):
            parse_slots(["local"])
        with self.assertRaises(InvalidCapacityError):
            parse_slots(["local=1", "local=2"])

    def test_two_concurrent_selectors_atomic_single_slot(self) -> None:
        hosts = {"local": 1}
        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(job_id: str) -> None:
            barrier.wait()
            try:
                chosen = allocate(self.db, job_id, hosts, ["local"])
                with lock:
                    results.append(chosen)
            except CapacityError as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker, args=("job-a",))
        t2 = threading.Thread(target=worker, args=("job-b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(results, ["local"])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], NoCapacityError)

    def test_two_concurrent_selectors_same_job_id(self) -> None:
        hosts = {"local": 2, "remote": 2}
        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                chosen = allocate(self.db, "job-same", hosts, ["local", "remote"])
                with lock:
                    results.append(chosen)
            except CapacityError as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], DuplicateJobError)

    def test_cli_claim_and_release(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(
                [
                    "--db",
                    str(self.db),
                    "claim",
                    "job-cli-1",
                    "--slots",
                    "local=2",
                    "remote=1",
                    "--eligible",
                    "local",
                    "remote",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        claimed_host = out.getvalue().strip()
        self.assertIn(claimed_host, {"local", "remote"})

        # Release without --verified fails.
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--db", str(self.db), "release", "job-cli-1", claimed_host])
        self.assertNotEqual(code, 0)
        self.assertIn("verified", err.getvalue().lower())

        # Release with --verified succeeds.
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(
                [
                    "--db",
                    str(self.db),
                    "release",
                    "job-cli-1",
                    claimed_host,
                    "--verified",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())

    @unittest.skipIf(os.name != "posix", "POSIX file permissions required")
    def test_db_created_with_private_0600_mode(self) -> None:
        allocate(self.db, "job-mode", {"local": 1}, ["local"])
        mode = stat.S_IMODE(os.lstat(self.db).st_mode)
        self.assertEqual(mode, 0o600)

    @unittest.skipIf(os.name != "posix", "POSIX file permissions required")
    def test_rejects_unsafe_existing_db_permissions(self) -> None:
        self.db.write_bytes(b"")
        os.chmod(self.db, 0o644)
        with self.assertRaises(CapacityError):
            allocate(self.db, "job-unsafe", {"local": 1}, ["local"])
        with self.assertRaises(CapacityError):
            release(self.db, "job-unsafe", "local", verified=True)

    @unittest.skipIf(os.name != "posix", "POSIX symlinks required")
    def test_rejects_symlink_and_dangling_symlink_db_paths(self) -> None:
        target = Path(self._tmp.name) / "real.sqlite3"
        target.write_bytes(b"")
        os.chmod(target, 0o600)
        symlink_path = Path(self._tmp.name) / "link.sqlite3"
        os.symlink(target, symlink_path)

        dangling_path = Path(self._tmp.name) / "dangling.sqlite3"
        os.symlink(Path(self._tmp.name) / "missing.sqlite3", dangling_path)

        for bad_path in (symlink_path, dangling_path):
            with self.assertRaises(CapacityError):
                allocate(bad_path, "job-link", {"local": 1}, ["local"])

    def test_open_ledger_fails_closed_when_file_missing(self) -> None:
        with mock.patch.object(capacity, "_create_private", return_value=None):
            with self.assertRaises(CapacityError):
                allocate(self.db, "job-missing", {"local": 1}, ["local"])
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
