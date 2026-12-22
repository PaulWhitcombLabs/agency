"""Targeted tests for terminal queue failures, oversized outputs, and max_calls policy."""

from __future__ import annotations

import secrets
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agency.queue import MAX_OUTPUT_BYTES, Queue, QueueError
from agency.supervise import (
    PolicyViolationError,
    SuperviseError,
    _bind_ledger,
    _store_state_token,
    preview,
    recover,
    supervise,
)


def _spec(
    *,
    request: str = "Terminal state test request",
    team: str = "build",
    slots: int = 4,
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
        "project": "terminal-proj",
        "team": team,
        "routes": [
            {
                "provider": "neon",
                "host": "local",
                "roles": roles,
                "slots": slots,
                "used": 0,
                "available": True,
                "cost": 0,
            }
        ],
        "entries": [],
    }


def _claims(db_path: Path) -> dict[str, str]:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            str(job): str(status)
            for job, status in conn.execute("SELECT job, status FROM claims").fetchall()
        }
    finally:
        conn.close()


class SupervisorTerminalStateTests(unittest.TestCase):
    def test_recovered_failed_is_terminal_without_derived_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="term-rec", timeout=120)["digest"]

            def failing_runner(role, provider, host, prompt, timeout):
                raise RuntimeError("ambiguous failure")

            first = supervise(
                spec,
                run_id="term-rec",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=failing_runner,
            )
            self.assertEqual(first["status"], "held")
            self.assertEqual(first["roles"]["planner"]["status"], "unknown")

            rec = recover(
                state_path,
                cap_db,
                run_id="term-rec",
                role="planner",
                digest=digest,
                evidence="Verified no side effects after operator check",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertEqual(_claims(cap_db).get("term-rec:planner"), "released")

            # Delete derived JSON report: Queue alone must remain authoritative and terminal.
            state_path.unlink()
            self.assertFalse(state_path.exists())

            def forbidden_runner(*args, **kwargs):
                raise AssertionError("must not redispatch recovered_failed role")

            restarted = supervise(
                spec,
                run_id="term-rec",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=forbidden_runner,
            )
            self.assertEqual(restarted["status"], "failed")
            self.assertEqual(restarted["roles"]["planner"]["status"], "recovered_failed")
            self.assertFalse(restarted["roles"]["planner"]["claim_held"])
            self.assertEqual(
                restarted["roles"]["planner"]["evidence"],
                "Verified no side effects after operator check",
            )

            # Second recovery must be refused even without prior JSON.
            state_path.unlink()
            with self.assertRaises(SuperviseError):
                recover(
                    state_path,
                    cap_db,
                    run_id="term-rec",
                    role="planner",
                    digest=digest,
                    evidence="Duplicate recovery attempt",
                    confirm=True,
                )

    def test_policy_failed_is_terminal_without_derived_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            policy = {"planner": {"required": ["MUST_HAVE_TOKEN"]}}
            digest = preview(spec, run_id="term-pol", timeout=120, policy=policy)["digest"]

            def bad_output_runner(role, provider, host, prompt, timeout):
                return "output missing required token"

            first = supervise(
                spec,
                run_id="term-pol",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                policy=policy,
                runner=bad_output_runner,
            )
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["roles"]["planner"]["status"], "policy_failed")
            self.assertEqual(_claims(cap_db).get("term-pol:planner"), "released")

            # Delete derived JSON report and restart: must still report failed/policy_failed.
            state_path.unlink()
            self.assertFalse(state_path.exists())

            def forbidden_runner(*args, **kwargs):
                raise AssertionError("must not redispatch policy_failed role")

            restarted = supervise(
                spec,
                run_id="term-pol",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                policy=policy,
                runner=forbidden_runner,
            )
            self.assertEqual(restarted["status"], "failed")
            self.assertEqual(restarted["roles"]["planner"]["status"], "policy_failed")
            self.assertFalse(restarted["roles"]["planner"]["claim_held"])
            self.assertTrue(restarted["roles"]["planner"].get("error"))

    def test_orphan_running_reconciled_to_held_fences_stale_lease_and_allows_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="term-orphan", timeout=120)["digest"]

            q = Queue(Path(f"{state_path}.queue.db"))
            q.enqueue("term-orphan:planner", digest)
            stale_lease = q.claim("term-orphan:planner")
            self.assertEqual(q.status("term-orphan:planner")["status"], "running")

            def forbidden_runner(*args, **kwargs):
                raise AssertionError("must not redispatch orphaned running role")

            restarted = supervise(
                spec,
                run_id="term-orphan",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                runner=forbidden_runner,
            )
            self.assertEqual(restarted["status"], "held")
            self.assertEqual(restarted["roles"]["planner"]["status"], "unknown")
            self.assertEqual(q.status("term-orphan:planner")["status"], "held")

            # Stale lease must be fenced after reconciliation.
            with self.assertRaises(QueueError):
                q.complete("term-orphan:planner", stale_lease, "late-output")

            rec = recover(
                state_path,
                cap_db,
                run_id="term-orphan",
                role="planner",
                digest=digest,
                evidence="Confirmed prior process exited without side effects",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            self.assertEqual(q.status("term-orphan:planner")["status"], "failed")
            self.assertEqual(q.status("term-orphan:planner")["kind"], "recovered_failed")

    def test_direct_recover_on_orphan_running_reconciles_and_fences_stale_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            digest = preview(spec, run_id="term-orphan-direct", timeout=120)["digest"]

            queue_path = Path(f"{state_path}.queue.db")
            q = Queue(queue_path)
            q.enqueue("term-orphan-direct:planner", digest)

            # Bind state and ledger before claiming, in the same order as supervise().
            token = secrets.token_hex(32)
            _store_state_token(queue_path, "term-orphan-direct", token)

            # Without a ledger binding, recovery is refused and nothing changes.
            q.claim("term-orphan-direct:planner")
            with self.assertRaisesRegex(SuperviseError, "no binding for this run_id"):
                recover(
                    state_path,
                    cap_db,
                    run_id="term-orphan-direct",
                    role="planner",
                    digest=digest,
                    evidence="Direct operator recovery after abrupt supervisor exit",
                    confirm=True,
                )
            self.assertEqual(q.status("term-orphan-direct:planner")["status"], "running")
            self.assertFalse(state_path.exists())
            # Return the unsent claim so the real claim below follows the binding.
            q.resolve("term-orphan-direct:planner", confirmed_unsent=True)

            _bind_ledger(cap_db, "term-orphan-direct", digest, token)
            stale_lease = q.claim("term-orphan-direct:planner")
            self.assertEqual(q.status("term-orphan-direct:planner")["status"], "running")

            rec = recover(
                state_path,
                cap_db,
                run_id="term-orphan-direct",
                role="planner",
                digest=digest,
                evidence="Direct operator recovery after abrupt supervisor exit",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            with self.assertRaises(QueueError):
                q.complete("term-orphan-direct:planner", stale_lease, "late-output")

    def test_terminal_recovery_blocks_still_pending_siblings_without_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            base_workers = preview(spec, run_id="term-sib", timeout=120)["assembled"]["workers"]
            route = base_workers[0]["route"]
            two_roots = {
                "request": spec["request"],
                "project": spec["project"],
                "team": spec["team"],
                "workers": [
                    {"role": "alpha", "depends": [], "route": route, "skills": [], "context": []},
                    {"role": "beta", "depends": [], "route": route, "skills": [], "context": []},
                ],
            }

            with patch("agency.supervise.assemble", return_value=two_roots):
                digest = preview(spec, run_id="term-sib", timeout=120)["digest"]

                def failing_alpha(role, provider, host, prompt, timeout):
                    if role == "alpha":
                        raise RuntimeError("ambiguous failure")
                    raise AssertionError("beta should not run while alpha holds the only slot")

                first = supervise(
                    spec,
                    run_id="term-sib",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    runner=failing_alpha,
                )
                self.assertEqual(first["status"], "held")
                self.assertEqual(first["roles"]["alpha"]["status"], "unknown")

                rec = recover(
                    state_path,
                    cap_db,
                    run_id="term-sib",
                    role="alpha",
                    digest=digest,
                    evidence="Verified alpha had no side effects",
                    confirm=True,
                )
                self.assertEqual(rec["status"], "recovered_failed")

                state_path.unlink()

                def forbidden_runner(*args, **kwargs):
                    raise AssertionError("must not schedule pending sibling after terminal recovery")

                restarted = supervise(
                    spec,
                    run_id="term-sib",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    runner=forbidden_runner,
                )
                self.assertEqual(restarted["status"], "failed")
                self.assertEqual(restarted["roles"]["alpha"]["status"], "recovered_failed")
                self.assertEqual(restarted["roles"]["beta"]["status"], "blocked")
                self.assertFalse(restarted["roles"]["beta"]["claim_held"])


class SupervisorOversizedOutputTests(unittest.TestCase):
    def test_oversized_utf8_output_fails_policy_without_losing_sibling_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=4)
            prev = preview(spec, run_id="term-big", timeout=120)
            workers = prev["assembled"]["workers"]

            # Make two independent root roles by using the first two roles without dependency,
            # or patch assemble so builder and tester both run in parallel after planner.
            sibling_started = threading.Event()
            sibling_release = threading.Event()
            completed_roles: list[str] = []

            # 3-byte UTF-8 char repeated so char length < 65536 but UTF-8 byte length > 65536
            oversized_utf8 = "\u2603" * ((MAX_OUTPUT_BYTES // 3) + 10)
            self.assertGreater(len(oversized_utf8.encode("utf-8")), MAX_OUTPUT_BYTES)

            # Find roles that share the same dependency layer (e.g., after planner or roots)
            by_role = {w["role"]: w for w in workers}
            # In build team: planner -> builder -> tester/reviewer (or similar).
            # Patch assemble to have two parallel root roles: alpha and beta.
            parallel_assembled = {
                "request": spec["request"],
                "project": spec["project"],
                "team": spec["team"],
                "workers": [
                    {
                        "role": "alpha",
                        "depends": [],
                        "route": by_role["planner"]["route"],
                        "skills": [],
                        "context": [],
                    },
                    {
                        "role": "beta",
                        "depends": [],
                        "route": by_role["planner"]["route"],
                        "skills": [],
                        "context": [],
                    },
                ],
            }

            with patch("agency.supervise.assemble", return_value=parallel_assembled):
                digest = preview(spec, run_id="term-big", timeout=120)["digest"]

                def parallel_runner(role, provider, host, prompt, timeout):
                    if role == "alpha":
                        sibling_started.wait(timeout=5.0)
                        return oversized_utf8
                    if role == "beta":
                        sibling_started.set()
                        sibling_release.wait(timeout=0.2)
                        completed_roles.append("beta")
                        return "beta-ok"
                    return f"ok-{role}"

                res = supervise(
                    spec,
                    run_id="term-big",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=2,
                    runner=parallel_runner,
                )

            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["roles"]["alpha"]["status"], "policy_failed")
            self.assertFalse(res["roles"]["alpha"]["claim_held"])
            self.assertEqual(res["roles"]["beta"]["status"], "done")
            self.assertFalse(res["roles"]["beta"]["claim_held"])
            self.assertIn("beta", completed_roles)
            self.assertEqual(_claims(cap_db).get("term-big:alpha"), "released")
            self.assertEqual(_claims(cap_db).get("term-big:beta"), "released")

            # Verify Queue recorded alpha as terminal failed (not running/held) and beta as completed
            q = Queue(Path(f"{state_path}.queue.db"))
            alpha_q = q.status("term-big:alpha")
            self.assertEqual(alpha_q["status"], "failed")
            self.assertEqual(alpha_q["kind"], "policy_failed")
            self.assertEqual(q.status("term-big:beta")["status"], "completed")


class SupervisorMaxCallsPolicyTests(unittest.TestCase):
    def test_max_calls_validation_and_digest_binding(self) -> None:
        spec = _spec()
        for bad in (0, -1, True, False, "4", 2.5, None):
            with self.subTest(bad=bad), self.assertRaises(SuperviseError):
                preview(spec, run_id="mc-bad", timeout=120, policy={"max_calls": bad})

        base = preview(spec, run_id="mc-1", timeout=120)
        p4 = preview(spec, run_id="mc-1", timeout=120, policy={"max_calls": 4})
        p5 = preview(spec, run_id="mc-1", timeout=120, policy={"max_calls": 5})
        self.assertNotEqual(base["digest"], p4["digest"])
        self.assertNotEqual(p4["digest"], p5["digest"])

    def test_max_calls_preflight_refuses_when_fewer_than_required_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec()
            prev = preview(spec, run_id="mc-refuse", timeout=120, policy={"max_calls": 1})
            required_roles = len(prev["assembled"]["workers"])
            self.assertGreater(required_roles, 1)

            called: list[str] = []

            def forbidden_runner(*args, **kwargs):
                called.append("called")
                return "should-not-run"

            with self.assertRaises(PolicyViolationError):
                supervise(
                    spec,
                    run_id="mc-refuse",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=prev["digest"],
                    timeout=120,
                    policy={"max_calls": 1},
                    runner=forbidden_runner,
                )

            self.assertEqual(called, [])
            self.assertFalse(state_path.exists())
            self.assertEqual(_claims(cap_db), {})

    def test_max_calls_succeeds_when_sufficient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec()
            base_prev = preview(spec, run_id="mc-ok", timeout=120)
            n_roles = len(base_prev["assembled"]["workers"])
            policy = {"max_calls": n_roles}
            prev = preview(spec, run_id="mc-ok", timeout=120, policy=policy)

            res = supervise(
                spec,
                run_id="mc-ok",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                policy=policy,
                runner=lambda role, provider, host, prompt, timeout: f"ok-{role}",
            )
            self.assertEqual(res["status"], "completed")


class SupervisorOutputPolicyCasefoldTests(unittest.TestCase):
    def test_required_matches_uppercase_lowercase_and_unicode_casefold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _spec(slots=1)
            policy = {"planner": {"required": ["Ready", "straße"]}}
            digest = preview(spec, run_id="pol-req-cf", timeout=120, policy=policy)["digest"]

            res = supervise(
                spec,
                run_id="pol-req-cf",
                state=state_path,
                capacity_db=cap_db,
                approval=digest,
                timeout=120,
                parallel=1,
                policy=policy,
                runner=lambda role, provider, host, prompt, timeout: (
                    "READY on STRASSE" if role == "planner" else f"ok-{role}"
                ),
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["roles"]["planner"]["status"], "done")

    def test_forbidden_rejects_uppercase_lowercase_and_unicode_casefold(self) -> None:
        cases = [
            ("pol-forb-ascii", {"planner": {"forbidden": ["SECRET"]}}, "contains secret token"),
            ("pol-forb-unicode", {"planner": {"forbidden": ["straße"]}}, "contains STRASSE token"),
        ]
        for run_id, policy, reply in cases:
            with self.subTest(run_id=run_id), tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "state.json"
                cap_db = Path(tmp) / "capacity.db"
                spec = _spec(slots=1)
                digest = preview(spec, run_id=run_id, timeout=120, policy=policy)["digest"]

                res = supervise(
                    spec,
                    run_id=run_id,
                    state=state_path,
                    capacity_db=cap_db,
                    approval=digest,
                    timeout=120,
                    parallel=1,
                    policy=policy,
                    runner=lambda role, provider, host, prompt, timeout, r=reply: r,
                )
                self.assertEqual(res["status"], "failed")
                self.assertEqual(res["roles"]["planner"]["status"], "policy_failed")

    def test_must_contain_and_must_not_contain_remain_case_sensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state-mc.json"
            cap_db = Path(tmp) / "capacity-mc.db"
            spec = _spec(slots=1)
            policy_mc = {"planner": {"must_contain": ["Ready"]}}
            digest_mc = preview(spec, run_id="pol-mc-cs", timeout=120, policy=policy_mc)["digest"]

            res_mc = supervise(
                spec,
                run_id="pol-mc-cs",
                state=state_path,
                capacity_db=cap_db,
                approval=digest_mc,
                timeout=120,
                parallel=1,
                policy=policy_mc,
                runner=lambda role, provider, host, prompt, timeout: "ready",
            )
            self.assertEqual(res_mc["status"], "failed")
            self.assertEqual(res_mc["roles"]["planner"]["status"], "policy_failed")

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state-mnc.json"
            cap_db = Path(tmp) / "capacity-mnc.db"
            spec = _spec(slots=1)
            policy_mnc = {"planner": {"must_not_contain": ["SECRET"]}}
            digest_mnc = preview(spec, run_id="pol-mnc-cs", timeout=120, policy=policy_mnc)["digest"]

            res_mnc = supervise(
                spec,
                run_id="pol-mnc-cs",
                state=state_path,
                capacity_db=cap_db,
                approval=digest_mnc,
                timeout=120,
                parallel=1,
                policy=policy_mnc,
                runner=lambda role, provider, host, prompt, timeout: (
                    "secret" if role == "planner" else f"ok-{role}"
                ),
            )
            self.assertEqual(res_mnc["status"], "completed")
            self.assertEqual(res_mnc["roles"]["planner"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
