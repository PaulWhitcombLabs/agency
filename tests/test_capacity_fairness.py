"""Capacity fairness regression tests for agency.supervise.

All workers and hosts are synthetic; no network or external provider is called.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from agency import capacity, supervise
from agency.queue import Queue


def _route(
    provider: str,
    host: str,
    *,
    roles: list[str],
    slots: int = 1,
    used: int = 0,
) -> dict[str, object]:
    return {
        "provider": provider,
        "host": host,
        "roles": list(roles),
        "slots": slots,
        "used": used,
        "available": True,
        "cost": 0,
    }


def _spec(
    *routes: dict[str, object],
    team: str = "build",
    request: str = "Build a small feature",
    project: str = "demo-proj",
) -> dict[str, object]:
    return {
        "request": request,
        "project": project,
        "team": team,
        "routes": list(routes),
        "entries": [],
    }


def _active_claims(db_path: Path) -> list[tuple[str, str, str]]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT job, host, status FROM claims ORDER BY job"
        ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
    finally:
        conn.close()


@contextmanager
def _no_network() -> Iterator[None]:
    def forbid(*args: object, **kwargs: object) -> str:
        raise AssertionError("network or external provider call is forbidden")

    with (
        patch.object(supervise.providers, "run_model", new=forbid),
        patch.object(supervise.remote, "run_remote", new=forbid),
    ):
        yield


@contextmanager
def _guarded_allocate(max_attempts: int) -> Iterator[list[tuple[str, list[str]]]]:
    real_allocate = capacity.allocate
    attempts: list[tuple[str, list[str]]] = []
    lock = threading.Lock()

    def spy(
        db: str | Path,
        job: str,
        hosts: dict[str, int],
        eligible: list[str],
    ) -> str:
        with lock:
            attempts.append((job, list(eligible)))
            if len(attempts) > max_attempts:
                raise AssertionError(
                    f"capacity.allocate exceeded {max_attempts} attempts; possible infinite retry"
                )
        return real_allocate(db, job, hosts, eligible)

    with patch.object(capacity, "allocate", new=spy):
        yield attempts


class CapacityFairnessTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-capacity-fairness-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _two_host_build_spec(self) -> dict[str, object]:
        return _spec(
            _route("neon", "host-a", roles=["planner", "builder", "reviewer"], slots=1),
            _route("claude", "host-b", roles=["tester"], slots=1),
            team="build",
        )

    def test_full_host_a_does_not_block_independent_ready_role_on_free_host_b(self) -> None:
        spec = self._two_host_build_spec()

        for parallel in (1, 2):
            with self.subTest(parallel=parallel):
                sub_root = self.root / f"p{parallel}"
                sub_root.mkdir()
                state_path = sub_root / "state.json"
                cap_db = sub_root / "capacity.db"
                run_id = f"run-fair-p{parallel}"

                prev = supervise.preview(spec, run_id=run_id, timeout=120)
                workers = prev["assembled"]["workers"]
                # Deterministic plan order: full host-a root precedes free host-b root.
                self.assertEqual(
                    [w["role"] for w in workers],
                    ["planner", "tester", "builder", "reviewer"],
                )
                self.assertEqual(workers[0]["depends"], [])
                self.assertEqual(workers[1]["depends"], [])
                self.assertEqual(workers[0]["route"]["host"], "host-a")
                self.assertEqual(workers[1]["route"]["host"], "host-b")
                self.assertEqual(prev["slots"], {"host-a": 1, "host-b": 1})

                # Fill host-a with an unrelated active claim; host-b remains free.
                capacity.allocate(cap_db, "other-run:planner", {"host-a": 1}, ["host-a"])

                calls: list[tuple[str, str, str]] = []
                lock = threading.Lock()

                def synthetic_worker(
                    role: str, provider: str, host: str, prompt: str, timeout: int
                ) -> str:
                    with lock:
                        calls.append((role, provider, host))
                    return f"synthetic-{role}-output"

                with _no_network(), _guarded_allocate(max_attempts=6) as attempts:
                    res = supervise.supervise(
                        spec,
                        run_id=run_id,
                        state=state_path,
                        capacity_db=cap_db,
                        approval=prev["digest"],
                        timeout=120,
                        parallel=parallel,
                        runner=synthetic_worker,
                    )

                # Independent ready role runs once on free host-b; no resend of any role.
                self.assertEqual(calls, [("tester", "claude", "host-b")])
                self.assertEqual(res["status"], "failed")

                tester_info = res["roles"]["tester"]
                self.assertEqual(tester_info["status"], "done")
                self.assertEqual(tester_info["host"], "host-b")
                self.assertEqual(tester_info["provider"], "claude")
                self.assertFalse(tester_info["claim_held"])
                self.assertIsNotNone(tester_info["output_sha256"])
                self.assertNotIn("output", tester_info)

                # First role on full host-a remains blocked by capacity, never sent or held.
                planner_info = res["roles"]["planner"]
                self.assertEqual(planner_info["status"], "blocked")
                self.assertEqual(planner_info["host"], "host-a")
                self.assertEqual(planner_info["error"], "blocked by no available capacity")
                self.assertFalse(planner_info["claim_held"])

                # Downstream roles stay blocked on their incomplete upstream dependency.
                for role in ("builder", "reviewer"):
                    self.assertEqual(res["roles"][role]["status"], "blocked")
                    self.assertEqual(
                        res["roles"][role]["error"],
                        "blocked by incomplete upstream dependency",
                    )
                    self.assertFalse(res["roles"][role]["claim_held"])

                # Authoritative queue and capacity ledger reflect exact execution state.
                q = Queue(Path(f"{state_path}.queue.db"))
                self.assertEqual(q.status(f"{run_id}:tester")["status"], "completed")
                for role in ("planner", "builder", "reviewer"):
                    self.assertEqual(q.status(f"{run_id}:{role}")["status"], "ready")
                self.assertEqual(
                    _active_claims(cap_db),
                    [
                        ("other-run:planner", "host-a", "active"),
                        (f"{run_id}:tester", "host-b", "released"),
                    ],
                )

                # Allocation attempts on full host-a stay bounded (no infinite retry).
                planner_attempts = [a for a in attempts if a[0] == f"{run_id}:planner"]
                tester_attempts = [a for a in attempts if a[0] == f"{run_id}:tester"]
                self.assertGreaterEqual(len(planner_attempts), 1)
                self.assertLessEqual(len(planner_attempts), 2)
                self.assertTrue(all(hosts == ["host-a"] for _, hosts in planner_attempts))
                self.assertEqual(tester_attempts, [(f"{run_id}:tester", ["host-b"])])
                self.assertEqual(
                    {job for job, _ in attempts},
                    {f"{run_id}:planner", f"{run_id}:tester"},
                )

    def test_resume_never_resends_completed_role_on_free_host(self) -> None:
        state_path = self.root / "resume-state.json"
        cap_db = self.root / "resume-capacity.db"
        spec = self._two_host_build_spec()
        run_id = "run-resume-fair"
        prev = supervise.preview(spec, run_id=run_id, timeout=120)

        capacity.allocate(cap_db, "other-run:planner", {"host-a": 1}, ["host-a"])

        first_calls: list[tuple[str, str]] = []
        lock = threading.Lock()

        def first_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            with lock:
                first_calls.append((role, host))
            return f"synthetic-{role}-output"

        with _no_network(), _guarded_allocate(max_attempts=6):
            res1 = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=first_worker,
            )

        self.assertEqual(first_calls, [("tester", "host-b")])
        self.assertEqual(res1["roles"]["tester"]["status"], "done")
        self.assertEqual(res1["roles"]["planner"]["status"], "blocked")

        # Resuming while host-a is still full must not resend tester or spin.
        resend_calls: list[tuple[str, str]] = []

        def forbidden_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            with lock:
                resend_calls.append((role, host))
            raise AssertionError(f"unexpected resend of {role} on {host}")

        with _no_network(), _guarded_allocate(max_attempts=4) as still_full_attempts:
            res2 = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=forbidden_worker,
            )

        self.assertEqual(resend_calls, [])
        self.assertEqual(res2["status"], "failed")
        self.assertEqual(res2["roles"]["tester"]["status"], "done")
        self.assertEqual(res2["roles"]["planner"]["status"], "blocked")
        self.assertEqual(
            res2["roles"]["planner"]["error"], "blocked by no available capacity"
        )
        self.assertEqual(still_full_attempts, [(f"{run_id}:planner", ["host-a"])])

        # Once host-a frees up, only remaining roles execute; tester is never resent.
        capacity.release(cap_db, "other-run:planner", "host-a", verified=True)

        finish_calls: list[tuple[str, str]] = []
        prompts: dict[str, str] = {}

        def finish_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            with lock:
                finish_calls.append((role, host))
                prompts[role] = prompt
            return f"synthetic-{role}-output"

        with _no_network(), _guarded_allocate(max_attempts=6) as finish_attempts:
            res3 = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=finish_worker,
            )

        self.assertEqual(res3["status"], "completed")
        self.assertEqual(
            finish_calls,
            [("planner", "host-a"), ("builder", "host-a"), ("reviewer", "host-a")],
        )
        self.assertIn("synthetic-tester-output", prompts["reviewer"])
        for role_info in res3["roles"].values():
            self.assertEqual(role_info["status"], "done")
            self.assertFalse(role_info["claim_held"])
        self.assertEqual(
            finish_attempts,
            [
                (f"{run_id}:planner", ["host-a"]),
                (f"{run_id}:builder", ["host-a"]),
                (f"{run_id}:reviewer", ["host-a"]),
            ],
        )
        self.assertEqual(
            _active_claims(cap_db),
            [
                ("other-run:planner", "host-a", "released"),
                (f"{run_id}:builder", "host-a", "released"),
                (f"{run_id}:planner", "host-a", "released"),
                (f"{run_id}:reviewer", "host-a", "released"),
                (f"{run_id}:tester", "host-b", "released"),
            ],
        )

    def test_mid_dag_full_host_a_still_runs_independent_sibling_on_free_host_b(self) -> None:
        state_path = self.root / "mid-state.json"
        cap_db = self.root / "mid-capacity.db"
        spec = _spec(
            _route("neon", "host-a", roles=["planner", "builder", "reviewer"], slots=1),
            _route("claude", "host-b", roles=["architect", "tester"], slots=1),
            team="feature",
        )
        run_id = "run-mid-fair"
        prev = supervise.preview(spec, run_id=run_id, timeout=120)
        workers = prev["assembled"]["workers"]
        self.assertEqual(
            [w["role"] for w in workers],
            ["architect", "planner", "tester", "builder", "reviewer"],
        )
        self.assertEqual(workers[1]["depends"], ["architect"])
        self.assertEqual(workers[2]["depends"], ["architect"])
        self.assertEqual(workers[1]["route"]["host"], "host-a")
        self.assertEqual(workers[2]["route"]["host"], "host-b")

        capacity.allocate(cap_db, "other-run:a", {"host-a": 1}, ["host-a"])

        calls: list[tuple[str, str]] = []
        prompts: dict[str, str] = {}
        lock = threading.Lock()

        def synthetic_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            with lock:
                calls.append((role, host))
                prompts[role] = prompt
            return f"synthetic-{role}-output"

        with _no_network(), _guarded_allocate(max_attempts=6) as attempts:
            res = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=synthetic_worker,
            )

        # architect completes on host-b, planner is blocked on full host-a, tester still runs.
        self.assertEqual(calls, [("architect", "host-b"), ("tester", "host-b")])
        self.assertIn("synthetic-architect-output", prompts["tester"])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["roles"]["architect"]["status"], "done")
        self.assertEqual(res["roles"]["tester"]["status"], "done")
        self.assertEqual(res["roles"]["planner"]["status"], "blocked")
        self.assertEqual(
            res["roles"]["planner"]["error"], "blocked by no available capacity"
        )
        self.assertFalse(res["roles"]["planner"]["claim_held"])
        for role in ("builder", "reviewer"):
            self.assertEqual(res["roles"][role]["status"], "blocked")
            self.assertEqual(
                res["roles"][role]["error"],
                "blocked by incomplete upstream dependency",
            )
            self.assertFalse(res["roles"][role]["claim_held"])

        q = Queue(Path(f"{state_path}.queue.db"))
        self.assertEqual(q.status(f"{run_id}:architect")["status"], "completed")
        self.assertEqual(q.status(f"{run_id}:tester")["status"], "completed")
        for role in ("planner", "builder", "reviewer"):
            self.assertEqual(q.status(f"{run_id}:{role}")["status"], "ready")

        self.assertEqual(
            _active_claims(cap_db),
            [
                ("other-run:a", "host-a", "active"),
                (f"{run_id}:architect", "host-b", "released"),
                (f"{run_id}:tester", "host-b", "released"),
            ],
        )

        planner_attempts = [a for a in attempts if a[0] == f"{run_id}:planner"]
        self.assertGreaterEqual(len(planner_attempts), 1)
        self.assertLessEqual(len(planner_attempts), 2)
        self.assertEqual(
            [a for a in attempts if a[0] != f"{run_id}:planner"],
            [
                (f"{run_id}:architect", ["host-b"]),
                (f"{run_id}:tester", ["host-b"]),
            ],
        )

    def test_single_full_host_no_capacity_case_remains_unaffected(self) -> None:
        state_path = self.root / "single-full-state.json"
        cap_db = self.root / "single-full-capacity.db"
        spec = _spec(
            _route(
                "neon",
                "local",
                roles=["planner", "tester", "builder", "reviewer"],
                slots=1,
            ),
            team="build",
        )
        run_id = "run-single-full"
        prev = supervise.preview(spec, run_id=run_id, timeout=120)

        capacity.allocate(cap_db, "other-run:local", {"local": 1}, ["local"])

        calls: list[tuple[str, str]] = []

        def synthetic_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            calls.append((role, host))
            return f"synthetic-{role}-output"

        with _no_network(), _guarded_allocate(max_attempts=4) as attempts:
            res = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=synthetic_worker,
            )

        self.assertEqual(calls, [])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["roles"]["planner"]["status"], "blocked")
        self.assertEqual(
            res["roles"]["planner"]["error"], "blocked by no available capacity"
        )
        self.assertFalse(res["roles"]["planner"]["claim_held"])

        self.assertEqual(res["roles"]["tester"]["status"], "blocked")
        self.assertFalse(res["roles"]["tester"]["claim_held"])
        self.assertIn("capacity", res["roles"]["tester"]["error"])
        self.assertNotIn("upstream dependency", res["roles"]["tester"]["error"])

        for role in ("builder", "reviewer"):
            self.assertEqual(res["roles"][role]["status"], "blocked")
            self.assertEqual(
                res["roles"][role]["error"],
                "blocked by incomplete upstream dependency",
            )
            self.assertFalse(res["roles"][role]["claim_held"])

        q = Queue(Path(f"{state_path}.queue.db"))
        for role in ("planner", "tester", "builder", "reviewer"):
            self.assertEqual(q.status(f"{run_id}:{role}")["status"], "ready")
        self.assertEqual(
            _active_claims(cap_db), [("other-run:local", "local", "active")]
        )
        planner_attempts = [a for a in attempts if a[0] == f"{run_id}:planner"]
        self.assertEqual(planner_attempts, [(f"{run_id}:planner", ["local"])])
        self.assertLessEqual(len(attempts), 2)

    def test_all_hosts_full_reports_capacity_without_send_or_retry(self) -> None:
        state_path = self.root / "both-full-state.json"
        cap_db = self.root / "both-full-capacity.db"
        spec = self._two_host_build_spec()
        run_id = "run-both-full"
        prev = supervise.preview(spec, run_id=run_id, timeout=120)

        capacity.allocate(cap_db, "other-run:a", {"host-a": 1}, ["host-a"])
        capacity.allocate(cap_db, "other-run:b", {"host-b": 1}, ["host-b"])

        calls: list[tuple[str, str]] = []

        def synthetic_worker(
            role: str, provider: str, host: str, prompt: str, timeout: int
        ) -> str:
            calls.append((role, host))
            return f"synthetic-{role}-output"

        with _no_network(), _guarded_allocate(max_attempts=4) as attempts:
            res = supervise.supervise(
                spec,
                run_id=run_id,
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=synthetic_worker,
            )

        self.assertEqual(calls, [])
        self.assertEqual(res["status"], "failed")
        for role in ("planner", "tester"):
            self.assertEqual(res["roles"][role]["status"], "blocked")
            self.assertEqual(
                res["roles"][role]["error"], "blocked by no available capacity"
            )
            self.assertFalse(res["roles"][role]["claim_held"])
        for role in ("builder", "reviewer"):
            self.assertEqual(res["roles"][role]["status"], "blocked")
            self.assertEqual(
                res["roles"][role]["error"],
                "blocked by incomplete upstream dependency",
            )
            self.assertFalse(res["roles"][role]["claim_held"])

        q = Queue(Path(f"{state_path}.queue.db"))
        for role in ("planner", "tester", "builder", "reviewer"):
            self.assertEqual(q.status(f"{run_id}:{role}")["status"], "ready")
        self.assertEqual(
            _active_claims(cap_db),
            [
                ("other-run:a", "host-a", "active"),
                ("other-run:b", "host-b", "active"),
            ],
        )
        self.assertEqual(
            attempts,
            [
                (f"{run_id}:planner", ["host-a"]),
                (f"{run_id}:tester", ["host-b"]),
            ],
        )


if __name__ == "__main__":
    unittest.main()
