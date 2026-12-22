"""Crash-before-acknowledgment test for agency.supervise.supervise.

A synthetic isolated child process writes one side-effect counter byte and then
terminates itself before acknowledging. After a restart (a second supervise call
over the same state and capacity ledger) the role must not be dispatched again,
its slot must stay held, and only explicit manual evidence may recover it.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agency import capacity
from agency.supervise import SuperviseError, preview, recover, supervise

RUN_ID = "crash-run"

_CHILD_SOURCE = """\
import os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, b"x")
os.fsync(fd)
os.close(fd)
os._exit(17)  # exit before any acknowledgment is written
print("ACK")
"""


def _spec() -> dict:
    roles = ["planner", "builder", "tester", "reviewer", "researcher",
             "architect", "debugger", "writer", "analyst", "auditor"]
    return {
        "request": "Synthetic crash check",
        "project": "demo-proj",
        "team": "build",
        "routes": [{
            "provider": "neon", "host": "local", "roles": roles,
            "slots": 1, "used": 0, "available": True, "cost": 0,
        }],
        "entries": [],
    }


def _claims(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {str(j): str(s) for j, _h, s in
                conn.execute("SELECT job, host, status FROM claims")}
    finally:
        conn.close()


class RunnerCrashBeforeAckTests(unittest.TestCase):
    def test_crash_before_ack_holds_slot_and_needs_manual_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            counter = tmp_path / "counter.bin"
            child = tmp_path / "child.py"
            child.write_text(_CHILD_SOURCE, encoding="utf-8")

            dispatched: list[str] = []
            exit_codes: list[int] = []

            def crashing_runner(role, provider, host, prompt, timeout) -> str:
                dispatched.append(role)
                proc = subprocess.run(
                    [sys.executable, "-I", str(child), str(counter)],
                    cwd=tmp, env={}, capture_output=True, text=True,
                    timeout=30, check=False,
                )
                exit_codes.append(proc.returncode)
                if "ACK" not in proc.stdout:
                    raise RuntimeError("child exited before acknowledgment")
                return "unreachable"

            spec = _spec()
            digest = preview(spec, run_id=RUN_ID, timeout=120)["digest"]

            def run(runner):
                return supervise(
                    spec, run_id=RUN_ID, state=state_path, capacity_db=cap_db,
                    approval=digest, timeout=120, parallel=1, runner=runner,
                )

            # First run: child writes counter then dies before ack.
            first = run(crashing_runner)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(exit_codes, [17])
            self.assertEqual(counter.read_bytes(), b"x")
            crashed = dispatched[0]
            self.assertEqual(first["status"], "held")
            self.assertEqual(first["roles"][crashed]["status"], "unknown")
            self.assertTrue(first["roles"][crashed]["claim_held"])
            job = f"{RUN_ID}:{crashed}"
            self.assertEqual(_claims(cap_db).get(job), "active")

            # Restart: same state and ledger; any dispatch is a failure.
            def forbidden_runner(*args, **kwargs):
                raise AssertionError("duplicate dispatch after restart")

            second = run(forbidden_runner)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(counter.read_bytes(), b"x")  # no duplicate effect
            self.assertEqual(second["status"], "held")
            self.assertEqual(second["roles"][crashed]["status"], "unknown")
            self.assertTrue(second["roles"][crashed]["claim_held"])
            self.assertEqual(_claims(cap_db).get(job), "active")
            self.assertNotIn("evidence", second["roles"][crashed])

            # Slot (capacity 1) is still held: new allocation must be refused.
            with self.assertRaises(capacity.NoCapacityError):
                capacity.allocate(cap_db, "probe-job", {"local": 1}, ["local"])
            self.assertNotIn("probe-job", _claims(cap_db))

            # Recovery needs explicit confirmation, evidence, and the right digest.
            def attempt(**overrides):
                kwargs = dict(run_id=RUN_ID, role=crashed, digest=digest,
                              evidence="Operator verified child exit and counter",
                              confirm=True)
                kwargs.update(overrides)
                return recover(state_path, cap_db, **kwargs)

            for bad in (
                {"confirm": False},
                {"evidence": ""},
                {"evidence": "   "},
                {"digest": "0" * 64},
                {"run_id": "other-run"},
            ):
                with self.subTest(bad=bad), self.assertRaises(SuperviseError):
                    attempt(**bad)
            self.assertEqual(_claims(cap_db).get(job), "active")

            # Still unrecovered and nothing re-dispatched after rejections.
            third = run(forbidden_runner)
            self.assertEqual(third["roles"][crashed]["status"], "unknown")

            # Explicit manual evidence recovers and releases the slot.
            rec = attempt()
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertFalse(rec["claim_held"])
            self.assertEqual(_claims(cap_db).get(job), "released")
            self.assertEqual(counter.read_bytes(), b"x")

            # A second recovery of the same role is refused.
            with self.assertRaises(SuperviseError):
                attempt()

            after = run(forbidden_runner)
            self.assertEqual(after["roles"][crashed]["status"], "recovered_failed")
            self.assertEqual(after["status"], "failed")
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(counter.read_bytes(), b"x")


if __name__ == "__main__":
    unittest.main()
