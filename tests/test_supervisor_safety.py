"""Safety and failure-injection tests for agency.supervise.

Covers:
- Cross-process fail-closed lock serializing same-run supervisors.
- Durable agency.queue.Queue claim BEFORE slot allocation and network send.
- Real subprocess supervisor abrupt exit (os._exit) converting running roles
  to held manual reconciliation (with active, released, or missing slots) and
  never silently redispatching on restart.
- Completion BEFORE slot release with idempotent stranded-slot reconciliation
  after crash (no blind second send, no stranded slot).
- Explicit evidence-based recovery while blocking arbitrary output injection.
- Pre-send policy enforcement, rejection of unbound callables and unknown keys,
  and declarative policy rules (required, forbidden, instructions, revisions).
- Approval digest binding role, host, provider, context, and remote consent.
- Live approval bound to one state/capacity-ledger pair per run_id: replay from
  a fresh state path and cross-project reuse of a run_id are refused before any
  dispatch, and recovery never releases a claim the state does not own.
- An existing capacity ledger whose claims cannot be read (locked, corrupt, or
  incompatible) fails closed instead of reading as "no claim": zero sends, no
  state loss, and normal restart/recovery once the ledger is readable again.
- Queue failures surfacing through the CLI are reported as JSON errors.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

from agency import capacity
from agency import supervise as supervise_mod
from agency.queue import Queue, QueueError
from agency.supervise import (
    PolicyViolationError,
    SuperviseError,
    main,
    preview,
    recover,
    supervise,
)

_REAL_CONNECT = sqlite3.connect


def _spec(
    *,
    request: str = "Safety test request",
    host: str = "local",
    slots: int = 2,
) -> dict:
    roles = [
        "planner",
        "builder",
        "tester",
        "reviewer",
        "researcher",
        "architect",
        "debugger",
        "writer",
        "analyst",
        "auditor",
    ]
    return {
        "request": request,
        "project": "safety-proj",
        "team": "build",
        "routes": [
            {
                "provider": "neon",
                "host": host,
                "roles": roles,
                "slots": slots,
                "used": 0,
                "available": True,
                "cost": 0,
            }
        ],
        "entries": [
            {
                "id": "ctx-planner",
                "project": "safety-proj",
                "roles": ["planner"],
                "text": "Planner context for safety test",
            }
        ],
    }


def _claims(db_path: Path) -> dict[str, tuple[str, str]]:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT job, host, status FROM claims").fetchall()
        return {str(j): (str(h), str(s)) for j, h, s in rows}
    finally:
        conn.close()


def _queue_path(state_path: Path) -> Path:
    return Path(f"{state_path}.queue.db")


class SupervisorLockTests(unittest.TestCase):
    def test_cross_process_same_run_lock_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            ready_file = tmp_path / "ready.flag"
            spec_path = tmp_path / "spec.json"
            spec = _spec()
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            digest = preview(spec, run_id="lock-run", timeout=120)["digest"]

            holder_script = tmp_path / "holder.py"
            holder_script.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "from pathlib import Path",
                        "from agency.supervise import supervise",
                        "spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))",
                        "ready = Path(sys.argv[4])",
                        "def slow_runner(role, provider, host, prompt, timeout):",
                        "    ready.write_text('locked', encoding='utf-8')",
                        "    time.sleep(5)",
                        "    return 'ok'",
                        "supervise(spec, run_id='lock-run', state=sys.argv[2], capacity_db=sys.argv[3], approval=sys.argv[5], timeout=120, parallel=1, runner=slow_runner)",
                    ]
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            with subprocess.Popen(
                [
                    sys.executable,
                    str(holder_script),
                    str(spec_path),
                    str(state_path),
                    str(cap_db),
                    str(ready_file),
                    digest,
                ],
                cwd=tmp,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    deadline = time.monotonic() + 10.0
                    while not ready_file.exists() and time.monotonic() < deadline:
                        if proc.poll() is not None:
                            _, err = proc.communicate(timeout=5)
                            self.fail(f"holder exited early: {err}")
                        time.sleep(0.05)
                    self.assertTrue(ready_file.exists(), "holder did not acquire lock in time")

                    called: list[str] = []

                    def forbidden_runner(*args, **kwargs):
                        called.append("called")
                        return "should-not-run"

                    with self.assertRaises(SuperviseError):
                        supervise(
                            spec,
                            run_id="lock-run",
                            state=state_path,
                            capacity_db=cap_db,
                            approval=digest,
                            timeout=120,
                            parallel=1,
                            runner=forbidden_runner,
                        )
                    self.assertEqual(called, [])
                finally:
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5)
                    finally:
                        if proc.stdout is not None:
                            proc.stdout.close()
                        if proc.stderr is not None:
                            proc.stderr.close()


class SupervisorCrashAndReconciliationTests(unittest.TestCase):
    def test_durable_queue_claim_happens_before_slot_and_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec()
            digest = preview(spec, run_id="order-run", timeout=120)["digest"]

            events: list[str] = []
            real_claim = Queue.claim
            real_allocate = capacity.allocate

            def traced_claim(self_q, job_id):
                events.append(f"claim:{job_id}")
                return real_claim(self_q, job_id)

            def traced_allocate(db, job, hosts, eligible):
                events.append(f"allocate:{job}")
                return real_allocate(db, job, hosts, eligible)

            def traced_runner(role, provider, host, prompt, timeout):
                events.append(f"send:order-run:{role}")
                return f"done-{role}"

            with (
                patch.object(Queue, "claim", traced_claim),
                patch("agency.supervise.capacity.allocate", side_effect=traced_allocate),
            ):
                res = supervise(
                    spec,
                    run_id="order-run",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    runner=traced_runner,
                )

            self.assertEqual(res["status"], "completed")
            # For planner, claim must precede allocate, which must precede send
            c_idx = events.index("claim:order-run:planner")
            a_idx = events.index("allocate:order-run:planner")
            s_idx = events.index("send:order-run:planner")
            self.assertLess(c_idx, a_idx)
            self.assertLess(a_idx, s_idx)

    def test_subprocess_supervisor_abrupt_exit_holds_without_duplicate_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            counter = tmp_path / "counter.bin"
            spec_path = tmp_path / "spec.json"
            spec = _spec(slots=1)
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            digest = preview(spec, run_id="abrupt-run", timeout=120)["digest"]

            crash_script = tmp_path / "crash_supervisor.py"
            crash_script.write_text(
                "\n".join(
                    [
                        "import json, os, sys",
                        "from pathlib import Path",
                        "from agency.supervise import supervise",
                        "spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))",
                        "counter = sys.argv[4]",
                        "def abrupt_runner(role, provider, host, prompt, timeout):",
                        "    fd = os.open(counter, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)",
                        "    os.write(fd, b'1')",
                        "    os.fsync(fd)",
                        "    os.close(fd)",
                        "    os._exit(42)",
                        "supervise(spec, run_id='abrupt-run', state=sys.argv[2], capacity_db=sys.argv[3], approval=sys.argv[5], timeout=120, parallel=1, runner=abrupt_runner)",
                    ]
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            proc = subprocess.run(
                [
                    sys.executable,
                    str(crash_script),
                    str(spec_path),
                    str(state_path),
                    str(cap_db),
                    str(counter),
                    digest,
                ],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 42, proc.stderr)
            self.assertEqual(counter.read_bytes(), b"1")

            # Restart: must convert running role to held manual reconciliation, no duplicate send
            def forbidden_runner(*args, **kwargs):
                raise AssertionError("must not redispatch crashed running role")

            res = supervise(
                spec,
                run_id="abrupt-run",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=forbidden_runner,
            )
            self.assertEqual(res["status"], "held")
            self.assertEqual(res["roles"]["planner"]["status"], "unknown")
            self.assertTrue(res["roles"]["planner"]["claim_held"])
            self.assertEqual(counter.read_bytes(), b"1")

            # Arbitrary output injection during recovery must be blocked
            with self.assertRaises(SuperviseError):
                recover(
                    state_path,
                    cap_db,
                    run_id="abrupt-run",
                    role="planner",
                    digest=digest,
                    evidence="Verified subprocess exited",
                    confirm=True,
                    output="injected-output",
                )

            # Explicit evidence-based recovery without output succeeds and releases slot
            rec = recover(
                state_path,
                cap_db,
                run_id="abrupt-run",
                role="planner",
                digest=digest,
                evidence="Verified subprocess exited with code 42",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertFalse(rec["claim_held"])
            self.assertEqual(_claims(cap_db).get("abrupt-run:planner"), ("local", "released"))

    def test_restarted_running_role_with_missing_or_released_slot_still_held(self) -> None:
        for slot_mode in ("missing", "released"):
            with self.subTest(slot_mode=slot_mode), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_path = tmp_path / "state.json"
                cap_db = tmp_path / "capacity.db"
                spec = _spec(slots=1)
                digest = preview(spec, run_id="slot-run", timeout=120)["digest"]

                # Simulate crash after Queue.claim() with missing or already-released slot
                q = Queue(_queue_path(state_path))
                for w in preview(spec, run_id="slot-run", timeout=120)["assembled"]["workers"]:
                    q.enqueue(f"slot-run:{w['role']}", digest)
                q.claim("slot-run:planner")

                if slot_mode == "released":
                    capacity.allocate(cap_db, "slot-run:planner", {"local": 1}, ["local"])
                    capacity.release(cap_db, "slot-run:planner", "local", verified=True)

                def forbidden_runner(*args, **kwargs):
                    raise AssertionError("must not redispatch running role")

                res = supervise(
                    spec,
                    run_id="slot-run",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    runner=forbidden_runner,
                )
                self.assertEqual(res["status"], "held")
                self.assertEqual(res["roles"]["planner"]["status"], "unknown")

                # Explicit evidence recovery works even when slot was missing or already released
                rec = recover(
                    state_path,
                    cap_db,
                    run_id="slot-run",
                    role="planner",
                    digest=digest,
                    evidence=f"Reconciled with {slot_mode} slot",
                    confirm=True,
                )
                self.assertEqual(rec["status"], "recovered_failed")
                self.assertFalse(rec["claim_held"])

    def test_completion_before_release_reconciles_stranded_slot_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="strand-run", timeout=120)["digest"]

            # Simulate crash AFTER Queue.complete() and BEFORE capacity.release()
            q = Queue(_queue_path(state_path))
            for w in preview(spec, run_id="strand-run", timeout=120)["assembled"]["workers"]:
                q.enqueue(f"strand-run:{w['role']}", digest)
            lease = q.claim("strand-run:planner")
            capacity.allocate(cap_db, "strand-run:planner", {"local": 1}, ["local"])
            q.complete("strand-run:planner", lease, "completed-plan-output")

            # Verify slot is currently stranded (active)
            self.assertEqual(_claims(cap_db).get("strand-run:planner"), ("local", "active"))

            ran: list[str] = []

            def runner(role, provider, host, prompt, timeout):
                ran.append(role)
                return f"ok-{role}"

            res = supervise(
                spec,
                run_id="strand-run",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=runner,
            )
            self.assertEqual(res["status"], "completed")
            # Planner must NOT be re-sent
            self.assertNotIn("planner", ran)
            # Stranded slot must have been idempotently released
            self.assertEqual(_claims(cap_db).get("strand-run:planner"), ("local", "released"))


def _ok_runner(calls: list[str]):
    def runner(role, provider, host, prompt, timeout):
        calls.append(role)
        return f"ok-{role}"

    return runner


def _failing_runner(role, provider, host, prompt, timeout):
    raise RuntimeError("ambiguous failure")


class SupervisorLedgerContextBindingTests(unittest.TestCase):
    """A live approval is bound to one state/ledger pair per run_id."""

    def test_same_approval_with_fresh_state_path_is_refused_on_same_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_a = tmp_path / "a" / "state.json"
            state_b = tmp_path / "b" / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec()
            digest = preview(spec, run_id="replay-run", timeout=120)["digest"]

            calls: list[str] = []
            first = supervise(
                spec,
                run_id="replay-run",
                state=state_a,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                runner=_ok_runner(calls),
            )
            self.assertEqual(first["status"], "completed")
            first_count = len(calls)
            claims_before = _claims(cap_db)

            # Replay: identical approval, fresh state path, same capacity ledger.
            with self.assertRaises(SuperviseError) as ctx:
                supervise(
                    spec,
                    run_id="replay-run",
                    state=state_b,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    runner=_ok_runner(calls),
                )
            self.assertNotIn(tmp, str(ctx.exception))
            self.assertEqual(len(calls), first_count)
            self.assertFalse(state_b.exists())
            self.assertFalse(_queue_path(state_b).exists())
            self.assertEqual(_claims(cap_db), claims_before)

            # Restart inside the original ledger context still works and re-sends nothing.
            again = supervise(
                spec,
                run_id="replay-run",
                state=state_a,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                runner=_ok_runner(calls),
            )
            self.assertEqual(again["status"], "completed")
            self.assertEqual(len(calls), first_count)

    def test_replay_with_fresh_state_cannot_release_held_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_a = tmp_path / "a" / "state.json"
            state_b = tmp_path / "b" / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="held-run", timeout=120)["digest"]

            first = supervise(
                spec,
                run_id="held-run",
                state=state_a,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=_failing_runner,
            )
            self.assertEqual(first["status"], "held")
            self.assertEqual(_claims(cap_db).get("held-run:planner"), ("local", "active"))

            calls: list[str] = []
            with self.assertRaises(SuperviseError):
                supervise(
                    spec,
                    run_id="held-run",
                    state=state_b,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    runner=_ok_runner(calls),
                )
            self.assertEqual(calls, [])

            # A fresh state that fabricates its own held queue row still cannot recover.
            forged = Queue(_queue_path(state_b))
            forged.enqueue("held-run:planner", digest)
            forged.claim("held-run:planner")
            with self.assertRaises(SuperviseError):
                recover(
                    state_b,
                    cap_db,
                    run_id="held-run",
                    role="planner",
                    digest=digest,
                    evidence="Replayed approval from a fresh state path",
                    confirm=True,
                )
            self.assertEqual(_claims(cap_db).get("held-run:planner"), ("local", "active"))
            self.assertEqual(forged.status("held-run:planner")["status"], "running")

            # The owning state restarts as held and recovers its own claim.
            restarted = supervise(
                spec,
                run_id="held-run",
                state=state_a,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=_ok_runner(calls),
            )
            self.assertEqual(restarted["roles"]["planner"]["status"], "unknown")
            self.assertTrue(restarted["roles"]["planner"]["claim_held"])
            self.assertNotIn("planner", calls)
            rec = recover(
                state_a,
                cap_db,
                run_id="held-run",
                role="planner",
                digest=digest,
                evidence="Owner verified no side effects",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertEqual(_claims(cap_db).get("held-run:planner"), ("local", "released"))

    def test_other_project_sharing_run_id_cannot_run_or_release_active_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_a = tmp_path / "a" / "state.json"
            state_b = tmp_path / "b" / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec_a = _spec(slots=1)
            spec_b = _spec(request="Unrelated request from another project", slots=1)
            spec_b["project"] = "other-proj"
            spec_b["entries"] = []
            digest_a = preview(spec_a, run_id="shared-run", timeout=120)["digest"]
            digest_b = preview(spec_b, run_id="shared-run", timeout=120)["digest"]
            self.assertNotEqual(digest_a, digest_b)

            first = supervise(
                spec_a,
                run_id="shared-run",
                state=state_a,
                capacity_db=cap_db,
                approval=digest_a,
                timeout=120,
                parallel=1,
                runner=_failing_runner,
            )
            self.assertEqual(first["status"], "held")
            self.assertTrue(first["roles"]["planner"]["claim_held"])
            self.assertEqual(_claims(cap_db).get("shared-run:planner"), ("local", "active"))

            # The other project holds a valid approval for its own plan under the same run_id.
            calls: list[str] = []
            with self.assertRaises(SuperviseError):
                supervise(
                    spec_b,
                    run_id="shared-run",
                    state=state_b,
                    capacity_db=cap_db,
                    approval=digest_b,
                    timeout=120,
                    parallel=1,
                    runner=_ok_runner(calls),
                )
            self.assertEqual(calls, [])
            self.assertFalse(state_b.exists())

            # Its own orphaned queue row must not let recovery release the first project's slot.
            other_q = Queue(_queue_path(state_b))
            other_q.enqueue("shared-run:planner", digest_b)
            other_q.claim("shared-run:planner")
            with self.assertRaises(SuperviseError):
                recover(
                    state_b,
                    cap_db,
                    run_id="shared-run",
                    role="planner",
                    digest=digest_b,
                    evidence="Other project believes its planner is finished",
                    confirm=True,
                )
            self.assertEqual(_claims(cap_db).get("shared-run:planner"), ("local", "active"))
            self.assertEqual(other_q.status("shared-run:planner")["status"], "running")

            rec = recover(
                state_a,
                cap_db,
                run_id="shared-run",
                role="planner",
                digest=digest_a,
                evidence="Owner verified no side effects",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertEqual(_claims(cap_db).get("shared-run:planner"), ("local", "released"))

    def test_unbound_foreign_claim_is_neither_adopted_nor_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec(slots=2)
            digest = preview(spec, run_id="foreign-run", timeout=120)["digest"]

            # A claim recorded outside any supervised run (for example via the capacity CLI).
            capacity.allocate(cap_db, "foreign-run:planner", {"local": 2}, ["local"])

            calls: list[str] = []
            with self.assertRaises(SuperviseError):
                supervise(
                    spec,
                    run_id="foreign-run",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    runner=_ok_runner(calls),
                )
            self.assertEqual(calls, [])
            self.assertFalse(state_path.exists())

            q = Queue(_queue_path(state_path))
            q.enqueue("foreign-run:planner", digest)
            q.claim("foreign-run:planner")
            with self.assertRaises(SuperviseError):
                recover(
                    state_path,
                    cap_db,
                    run_id="foreign-run",
                    role="planner",
                    digest=digest,
                    evidence="No proof this state owns the claim",
                    confirm=True,
                )
            self.assertEqual(_claims(cap_db).get("foreign-run:planner"), ("local", "active"))
            self.assertEqual(q.status("foreign-run:planner")["status"], "running")

    def test_binding_records_no_local_paths_and_preview_stays_portable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "private-dir" / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec()
            before = preview(spec, run_id="portable-run", timeout=120)

            res = supervise(
                spec,
                run_id="portable-run",
                state=state_path,
                capacity_db=cap_db,
                approval=before["digest"],
                timeout=120,
                runner=_ok_runner([]),
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["digest"], before["digest"])
            # Preview needs no ledger paths and is unaffected by an existing binding.
            self.assertEqual(preview(spec, run_id="portable-run", timeout=120), before)

            conn = sqlite3.connect(str(cap_db))
            try:
                rows = conn.execute(
                    "SELECT run_id, digest, context FROM supervise_bindings"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "portable-run")
            self.assertEqual(rows[0][1], before["digest"])
            self.assertRegex(rows[0][2], r"\A[0-9a-f]{64}\Z")
            for needle in (tmp, "private-dir", "state.json"):
                self.assertNotIn(needle, json.dumps(rows))
                self.assertNotIn(needle, json.dumps(res))


@contextmanager
def _short_busy_wait() -> Iterator[None]:
    """Shrink SQLite busy waits so a held lock is reported in milliseconds."""

    def connect(*args, **kwargs):
        kwargs["timeout"] = 0.05
        return _REAL_CONNECT(*args, **kwargs)

    with (
        patch.object(sqlite3, "connect", connect),
        patch.object(capacity, "_BUSY_TIMEOUT_MS", 50),
    ):
        yield


def _lock_exclusively(db_path: Path) -> sqlite3.Connection:
    """Hold a real exclusive SQLite lock, as a concurrent writer would."""
    conn = _REAL_CONNECT(str(db_path), isolation_level=None)
    conn.execute("BEGIN EXCLUSIVE")
    return conn


def _unlock(conn: sqlite3.Connection) -> None:
    conn.execute("ROLLBACK")
    conn.close()


class SupervisorLedgerReadFailureTests(unittest.TestCase):
    """An existing ledger that cannot be read is never treated as "no claim"."""

    def test_inspect_claim_keeps_valid_first_use(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_db = Path(tmp) / "capacity.db"
            job_id = "first-run:planner"

            # No ledger yet.
            self.assertIsNone(supervise_mod._inspect_claim(cap_db, job_id))
            self.assertFalse(cap_db.exists())

            # Ledger bound by the supervisor before capacity created its claims table.
            supervise_mod._bind_ledger(cap_db, "first-run", "d" * 64, "t" * 64)
            self.assertIsNone(supervise_mod._inspect_claim(cap_db, job_id))

            # Claims table present: other jobs read as no claim, own job is reported.
            capacity.allocate(cap_db, job_id, {"local": 1}, ["local"])
            self.assertIsNone(supervise_mod._inspect_claim(cap_db, "first-run:tester"))
            self.assertEqual(
                supervise_mod._inspect_claim(cap_db, job_id), ("local", "active")
            )

    def test_inspect_claim_fails_closed_when_existing_ledger_is_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_db = Path(tmp) / "capacity.db"
            job_id = "locked-run:planner"
            capacity.allocate(cap_db, job_id, {"local": 1}, ["local"])

            locker = _lock_exclusively(cap_db)
            try:
                with _short_busy_wait():
                    with self.assertRaises(SuperviseError) as ctx:
                        supervise_mod._inspect_claim(cap_db, job_id)
            finally:
                _unlock(locker)
            self.assertIs(type(ctx.exception), SuperviseError)
            self.assertNotIn(tmp, str(ctx.exception))

            # The claim is intact and readable once the lock clears.
            self.assertEqual(
                supervise_mod._inspect_claim(cap_db, job_id), ("local", "active")
            )

    def test_inspect_claim_fails_closed_when_existing_ledger_is_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            garbage = tmp_path / "garbage.db"
            garbage.write_bytes(b"this is not a SQLite ledger\n" * 64)
            os.chmod(garbage, 0o600)

            incompatible = tmp_path / "incompatible.db"
            conn = sqlite3.connect(str(incompatible))
            try:
                conn.execute("CREATE TABLE claims (job TEXT PRIMARY KEY)")
                conn.execute("INSERT INTO claims (job) VALUES ('bad-run:planner')")
                conn.commit()
            finally:
                conn.close()
            os.chmod(incompatible, 0o600)

            for ledger in (garbage, incompatible):
                with self.subTest(ledger=ledger.name):
                    with self.assertRaises(SuperviseError) as ctx:
                        supervise_mod._inspect_claim(ledger, "bad-run:planner")
                    self.assertIs(type(ctx.exception), SuperviseError)
                    self.assertNotIn(tmp, str(ctx.exception))

    def test_ledger_locked_during_reconcile_blocks_all_sends_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="lockrec-run", timeout=120)["digest"]

            first = supervise(
                spec,
                run_id="lockrec-run",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=_failing_runner,
            )
            self.assertEqual(first["status"], "held")
            claims_before = _claims(cap_db)
            self.assertEqual(claims_before.get("lockrec-run:planner"), ("local", "active"))
            q = Queue(_queue_path(state_path))
            roles = list(first["roles"])
            queue_before = {r: q.status(f"lockrec-run:{r}")["status"] for r in roles}
            self.assertEqual(queue_before["planner"], "held")

            # Another writer takes the ledger right after the binding check, so the
            # claim inspection is the first read to meet the lock.
            real_bind = supervise_mod._bind_ledger
            lockers: list[sqlite3.Connection] = []

            def bind_then_lock(cap_db_path, run_id, bound_digest, token):
                real_bind(cap_db_path, run_id, bound_digest, token)
                lockers.append(_lock_exclusively(cap_db_path))

            calls: list[str] = []
            try:
                with (
                    _short_busy_wait(),
                    patch.object(supervise_mod, "_bind_ledger", bind_then_lock),
                ):
                    with self.assertRaises(SuperviseError) as ctx:
                        supervise(
                            spec,
                            run_id="lockrec-run",
                            state=state_path,
                            capacity_db=cap_db,
                            approval=digest,
                            timeout=120,
                            parallel=1,
                            runner=_ok_runner(calls),
                        )
            finally:
                for locker in lockers:
                    _unlock(locker)
            self.assertEqual(len(lockers), 1)
            self.assertNotIn(tmp, str(ctx.exception))

            # Blocked path: zero sends, no queue transition, no claim change.
            self.assertEqual(calls, [])
            self.assertEqual(_claims(cap_db), claims_before)
            self.assertEqual(
                {r: q.status(f"lockrec-run:{r}")["status"] for r in roles},
                queue_before,
            )

            # Ledger readable again: the held role and its claim are still there.
            restarted = supervise(
                spec,
                run_id="lockrec-run",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=_ok_runner(calls),
            )
            self.assertEqual(restarted["status"], "held")
            self.assertEqual(restarted["roles"]["planner"]["status"], "unknown")
            self.assertTrue(restarted["roles"]["planner"]["claim_held"])
            self.assertNotIn("planner", calls)

            rec = recover(
                state_path,
                cap_db,
                run_id="lockrec-run",
                role="planner",
                digest=digest,
                evidence="Owner verified no side effects",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertEqual(_claims(cap_db).get("lockrec-run:planner"), ("local", "released"))

    def test_recover_with_locked_ledger_fails_closed_and_keeps_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            cap_db = tmp_path / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="lockfix-run", timeout=120)["digest"]

            first = supervise(
                spec,
                run_id="lockfix-run",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=_failing_runner,
            )
            self.assertEqual(first["status"], "held")
            q = Queue(_queue_path(state_path))

            # The ledger is locked while the claim is inspected and free again by
            # the time the binding is read: recovery must not conclude "no claim".
            real_binding = supervise_mod._ledger_binding
            held = [_lock_exclusively(cap_db)]

            def unlock_then_read(cap_db_path, run_id):
                while held:
                    _unlock(held.pop())
                return real_binding(cap_db_path, run_id)

            try:
                with (
                    _short_busy_wait(),
                    patch.object(supervise_mod, "_ledger_binding", unlock_then_read),
                ):
                    with self.assertRaises(SuperviseError) as ctx:
                        recover(
                            state_path,
                            cap_db,
                            run_id="lockfix-run",
                            role="planner",
                            digest=digest,
                            evidence="Attempted while the ledger was locked",
                            confirm=True,
                        )
            finally:
                while held:
                    _unlock(held.pop())
            self.assertNotIn(tmp, str(ctx.exception))

            # Nothing was recorded or released while the claim was unreadable.
            self.assertEqual(q.status("lockfix-run:planner")["status"], "held")
            self.assertEqual(_claims(cap_db).get("lockfix-run:planner"), ("local", "active"))

            rec = recover(
                state_path,
                cap_db,
                run_id="lockfix-run",
                role="planner",
                digest=digest,
                evidence="Owner verified no side effects",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertFalse(rec["claim_held"])
            self.assertEqual(q.status("lockfix-run:planner")["status"], "failed")
            self.assertEqual(_claims(cap_db).get("lockfix-run:planner"), ("local", "released"))

    def test_cli_reports_queue_failures_without_traceback_or_resend(self) -> None:
        failures = {
            "refused": (QueueError, "queue operation failed"),
            "locked": (sqlite3.OperationalError, "database operation failed"),
        }
        for label, (error_type, category) in failures.items():
            with self.subTest(failure=label), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                secret = "synthetic-secret-marker"
                failure = error_type(f"cannot use {tmp_path / secret}: {secret}")
                spec_path = tmp_path / "spec.json"
                state_path = tmp_path / "state.json"
                cap_db = tmp_path / "capacity.db"
                spec = _spec(slots=2)
                spec_path.write_text(json.dumps(spec), encoding="utf-8")
                run_id = f"cli-queue-{label}"
                digest = preview(spec, run_id=run_id, timeout=180)["digest"]
                argv = [
                    str(spec_path),
                    "--run-id", run_id,
                    "--state", str(state_path),
                    "--capacity-db", str(cap_db),
                    "--approve", digest,
                    "--parallel", "1",
                ]

                with patch(
                    "agency.supervise.providers.run_model", return_value="reply"
                ) as run_model:
                    out = io.StringIO()
                    err = io.StringIO()
                    with (
                        patch.object(Queue, "complete", side_effect=failure),
                        redirect_stdout(out),
                        redirect_stderr(err),
                    ):
                        rc = main(argv)
                    self.assertEqual(rc, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertEqual(json.loads(err.getvalue()), {"error": category})
                    self.assertNotIn(secret, err.getvalue())
                    self.assertNotIn(tmp, err.getvalue())

                    # No loss: the sent role and its slot are held for manual
                    # reconciliation on restart and are never sent again.
                    self.assertEqual(
                        _claims(cap_db).get(f"{run_id}:planner"), ("local", "active")
                    )
                    out2 = io.StringIO()
                    err2 = io.StringIO()
                    with redirect_stdout(out2), redirect_stderr(err2):
                        rc2 = main(argv)
                    self.assertEqual(rc2, 0, err2.getvalue())
                    self.assertNotIn(secret, out2.getvalue() + err2.getvalue())
                    restarted = json.loads(out2.getvalue())
                    self.assertEqual(restarted["status"], "held")
                    self.assertEqual(restarted["roles"]["planner"]["status"], "unknown")
                    self.assertTrue(restarted["roles"]["planner"]["claim_held"])
                    planner_sends = [
                        call
                        for call in run_model.call_args_list
                        if str(call.args[1]).startswith("Role: planner\n")
                    ]
                    self.assertEqual(len(planner_sends), 1)


class SupervisorPolicyAndBindingTests(unittest.TestCase):
    def test_rejects_unbound_callable_policy_and_unknown_keys(self) -> None:
        spec = _spec()
        with self.assertRaises(SuperviseError):
            preview(spec, run_id="pol-1", policy=lambda r, o, w: True)

        with self.assertRaises(SuperviseError):
            preview(spec, run_id="pol-2", policy={"planner": {"unknown_key": 123}})

    def test_pre_send_policy_blocks_before_any_send_or_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(host="local")
            policy = {"planner": {"allowed_hosts": ["worker-only"]}}
            digest = preview(spec, run_id="presend-run", timeout=120, policy=policy)["digest"]

            called: list[str] = []

            def forbidden_runner(*args, **kwargs):
                called.append("called")
                return "should-not-run"

            with self.assertRaises(PolicyViolationError):
                supervise(
                    spec,
                    run_id="presend-run",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    policy=policy,
                    runner=forbidden_runner,
                )
            self.assertEqual(called, [])
            self.assertEqual(_claims(cap_db), {})

    def test_policy_rules_instructions_revisions_required_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec()
            rules = {
                "planner": {
                    "required": ["PLAN_OK"],
                    "forbidden": ["FORBIDDEN_TOKEN"],
                    "instructions": ["Include PLAN_OK marker"],
                    "revisions": ["Rev 1: tighten scope"],
                }
            }
            p_no_rules = preview(spec, run_id="rules-run", timeout=120)
            p_with_rules = preview(spec, run_id="rules-run", timeout=120, rules=rules)
            p_in_policy = preview(spec, run_id="rules-run", timeout=120, policy={"rules": rules})

            # Rules are bound into digest and equivalent whether passed via rules= or policy={"rules": ...}
            self.assertNotEqual(p_no_rules["digest"], p_with_rules["digest"])
            self.assertEqual(p_with_rules["digest"], p_in_policy["digest"])

            seen_prompts: dict[str, str] = {}
            ran: list[str] = []

            def violating_runner(role, provider, host, prompt, timeout):
                seen_prompts[role] = prompt
                ran.append(role)
                return "PLAN_OK but also FORBIDDEN_TOKEN"

            res = supervise(
                spec,
                run_id="rules-run",
                state=state_path,
                capacity_db=cap_db,
                approval=p_with_rules["digest"],
                timeout=120,
                rules=rules,
                runner=violating_runner,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["roles"]["planner"]["status"], "policy_failed")
            self.assertEqual(
                res["roles"]["planner"]["error"],
                "role 'planner' output contained forbidden policy marker",
            )
            self.assertIn("Include PLAN_OK marker", seen_prompts["planner"])
            self.assertIn("Rev 1: tighten scope", seen_prompts["planner"])
            # Planner ran; downstream roles depending on planner did not run and are blocked
            # (tester is independent of planner in the build team roster).
            self.assertIn("planner", ran)
            self.assertNotIn("builder", ran)
            self.assertNotIn("reviewer", ran)
            self.assertEqual(res["roles"]["builder"]["status"], "blocked")
            self.assertEqual(res["roles"]["reviewer"]["status"], "blocked")

    def test_approval_binds_remote_consent(self) -> None:
        local_prev = preview(_spec(host="local"), run_id="rc-1", timeout=120)
        remote_prev = preview(_spec(host="remote-box"), run_id="rc-1", timeout=120)
        self.assertNotEqual(local_prev["digest"], remote_prev["digest"])
        self.assertFalse(local_prev["remote_consent"])
        self.assertTrue(remote_prev["remote_consent"])


if __name__ == "__main__":
    unittest.main()
