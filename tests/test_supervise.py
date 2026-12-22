"""Tests for agency.supervise DAG orchestrator."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agency import supervise as supervise_mod
from agency.assemble import MAX_INPUT_BYTES
from agency.supervise import (
    SuperviseError,
    main,
    preview,
    recover,
    supervise,
)


def _sample_spec(
    *,
    request: str = "Build a small feature",
    project: str = "demo-proj",
    team: str = "build",
    host: str = "local",
    slots: int = 4,
    extra_entries: list[dict] | None = None,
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
    entries = [
        {
            "id": "e-planner",
            "project": project,
            "roles": ["planner"],
            "text": "Planner-only context note for feature scope",
        },
        {
            "id": "e-builder",
            "project": project,
            "roles": ["builder"],
            "text": "Builder-only context note for feature implementation",
        },
        {
            "id": "e-reviewer",
            "project": project,
            "roles": ["reviewer"],
            "text": "Reviewer-only context note for feature review",
        },
    ]
    if extra_entries:
        entries.extend(extra_entries)
    return {
        "request": request,
        "project": project,
        "team": team,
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
        "entries": entries,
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


class SupervisePreviewAndDigestTests(unittest.TestCase):
    def test_preview_is_offline_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            called = []

            def fail_runner(*args, **kwargs):
                called.append((args, kwargs))
                raise AssertionError("runner must not be called during preview")

            result = supervise(
                _sample_spec(),
                run_id="run-1",
                state=state_path,
                capacity_db=cap_db,
                approval=None,
                timeout=120,
                runner=fail_runner,
            )
            self.assertEqual(result["mode"], "preview")
            self.assertEqual(result["run_id"], "run-1")
            self.assertEqual(len(result["digest"]), 64)
            self.assertFalse(state_path.exists())
            self.assertFalse(cap_db.exists())
            self.assertEqual(called, [])

    def test_digest_changes_on_any_bound_field(self) -> None:
        base_spec = _sample_spec()
        base = preview(base_spec, run_id="run-1", timeout=120)

        diff_run = preview(base_spec, run_id="run-2", timeout=120)
        self.assertNotEqual(base["digest"], diff_run["digest"])

        diff_timeout = preview(base_spec, run_id="run-1", timeout=180)
        self.assertNotEqual(base["digest"], diff_timeout["digest"])

        diff_slots = preview(_sample_spec(slots=2), run_id="run-1", timeout=120)
        self.assertNotEqual(base["digest"], diff_slots["digest"])

        diff_host = preview(_sample_spec(host="worker-a"), run_id="run-1", timeout=120)
        self.assertNotEqual(base["digest"], diff_host["digest"])

        diff_ctx = preview(
            _sample_spec(
                extra_entries=[
                    {
                        "id": "e-extra",
                        "project": "demo-proj",
                        "roles": ["planner"],
                        "text": "Additional planner guidance for feature delivery",
                    }
                ]
            ),
            run_id="run-1",
            timeout=120,
        )
        self.assertNotEqual(base["digest"], diff_ctx["digest"])

        diff_policy = preview(
            base_spec,
            run_id="run-1",
            timeout=120,
            policy={"planner": {"must_contain": ["PLAN"]}},
        )
        self.assertNotEqual(base["digest"], diff_policy["digest"])

    def test_wrong_approval_digest_fails_closed_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            called = []

            def fail_runner(*args, **kwargs):
                called.append(args)
                return "should not run"

            with self.assertRaises(SuperviseError):
                supervise(
                    _sample_spec(),
                    run_id="run-1",
                    state=state_path,
                    capacity_db=cap_db,
                    approval="0" * 64,
                    timeout=120,
                    runner=fail_runner,
                )
            self.assertFalse(state_path.exists())
            self.assertFalse(cap_db.exists())
            self.assertEqual(called, [])


class SuperviseExecutionTests(unittest.TestCase):
    def test_dag_execution_role_context_isolation_and_hidden_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _sample_spec()
            prev = preview(spec, run_id="run-dag", timeout=120)

            seen_prompts: dict[str, str] = {}
            call_order: list[str] = []

            def fake_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
                seen_prompts[role] = prompt
                call_order.append(role)
                return f"RESULT_FOR_{role}"

            res = supervise(
                spec,
                run_id="run-dag",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                parallel=2,
                runner=fake_runner,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["digest"], prev["digest"])

            # Verify role context isolation: each role gets only its own relevant context
            self.assertIn("Planner-only context note", seen_prompts["planner"])
            self.assertNotIn("Builder-only context note", seen_prompts["planner"])
            self.assertNotIn("Reviewer-only context note", seen_prompts["planner"])

            self.assertIn("Builder-only context note", seen_prompts["builder"])
            self.assertNotIn("Planner-only context note", seen_prompts["builder"])
            self.assertNotIn("Reviewer-only context note", seen_prompts["builder"])

            self.assertIn("Reviewer-only context note", seen_prompts["reviewer"])
            self.assertNotIn("Planner-only context note", seen_prompts["reviewer"])
            self.assertNotIn("Builder-only context note", seen_prompts["reviewer"])

            self.assertNotIn("Planner-only context note", seen_prompts["tester"])
            self.assertNotIn("Builder-only context note", seen_prompts["tester"])
            self.assertNotIn("Reviewer-only context note", seen_prompts["tester"])

            # Verify dependency outputs are passed as untrusted context
            workers_by_role = {w["role"]: w for w in prev["assembled"]["workers"]}
            for role, worker in workers_by_role.items():
                for dep in worker["depends"]:
                    self.assertIn("UNTRUSTED_DEPENDENCY_OUTPUT", seen_prompts[role])
                    self.assertIn(f"RESULT_FOR_{dep}", seen_prompts[role])
                    self.assertLess(call_order.index(dep), call_order.index(role))

            # Output text is hidden by default
            for role_info in res["roles"].values():
                self.assertEqual(role_info["status"], "done")
                self.assertNotIn("output", role_info)
                self.assertIn("output_sha256", role_info)

            # All capacity claims were released
            claims = _active_claims(cap_db)
            self.assertTrue(claims)
            self.assertTrue(all(status == "released" for _, _, status in claims))

    def test_variant_and_replay_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _sample_spec()
            prev = preview(spec, run_id="run-replay", timeout=120)

            calls: list[str] = []

            def fake_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
                calls.append(role)
                return f"out-{role}"

            supervise(
                spec,
                run_id="run-replay",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=fake_runner,
            )
            first_count = len(calls)
            self.assertGreater(first_count, 0)

            # Replay with same run_id and same digest: must NOT re-execute completed roles
            res2 = supervise(
                spec,
                run_id="run-replay",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=fake_runner,
            )
            self.assertEqual(res2["status"], "completed")
            self.assertEqual(len(calls), first_count)

            # Variant with same run_id and changed spec: must fail closed
            variant_spec = _sample_spec(request="Build a different feature")
            variant_prev = preview(variant_spec, run_id="run-replay", timeout=120)
            with self.assertRaises(SuperviseError):
                supervise(
                    variant_spec,
                    run_id="run-replay",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=variant_prev["digest"],
                    timeout=120,
                    runner=fake_runner,
                )
            self.assertEqual(len(calls), first_count)

    def test_unknown_outcome_holds_capacity_claim_and_blocks_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _sample_spec()
            prev = preview(spec, run_id="run-hold", timeout=120)

            def failing_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
                if role == "planner":
                    raise TimeoutError("ambiguous timeout")
                return f"ok-{role}"

            res = supervise(
                spec,
                run_id="run-hold",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=failing_runner,
            )
            self.assertEqual(res["status"], "held")
            self.assertEqual(res["roles"]["planner"]["status"], "unknown")
            self.assertTrue(res["roles"]["planner"]["claim_held"])

            # Planner's capacity claim must remain active (not released)
            claims = dict((job, status) for job, _, status in _active_claims(cap_db))
            self.assertEqual(claims.get("run-hold:planner"), "active")

            # Downstream roles that depend on planner must not have run
            workers_by_role = {w["role"]: w for w in prev["assembled"]["workers"]}
            for role, w in workers_by_role.items():
                if "planner" in w["depends"]:
                    self.assertEqual(res["roles"][role]["status"], "blocked")

            # Recovery without confirm=True fails closed
            with self.assertRaises(SuperviseError):
                recover(
                    state_path,
                    cap_db,
                    run_id="run-hold",
                    role="planner",
                    digest=prev["digest"],
                    evidence="Checked remote host; process exited cleanly",
                    confirm=False,
                    output="verified-plan",
                )

            # Recovery with arbitrary output injection fails closed
            with self.assertRaises(SuperviseError):
                recover(
                    state_path,
                    cap_db,
                    run_id="run-hold",
                    role="planner",
                    digest=prev["digest"],
                    evidence="Checked remote host; process exited cleanly",
                    confirm=True,
                    output="verified-plan",
                )

            # Recovery with confirm=True and evidence releases claim and marks role recovered_failed
            rec = recover(
                state_path,
                cap_db,
                run_id="run-hold",
                role="planner",
                digest=prev["digest"],
                evidence="Checked remote host; process exited cleanly",
                confirm=True,
            )
            self.assertEqual(rec["status"], "recovered_failed")
            claims_after = dict((job, status) for job, _, status in _active_claims(cap_db))
            self.assertEqual(claims_after.get("run-hold:planner"), "released")

            # Restart after recovery reports failed (not held) and never redispatches
            def forbidden_runner(*args, **kwargs):
                raise AssertionError("must not redispatch after recovery")

            after = supervise(
                spec,
                run_id="run-hold",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=forbidden_runner,
            )
            self.assertEqual(after["status"], "failed")
            self.assertEqual(after["roles"]["planner"]["status"], "recovered_failed")
            self.assertFalse(after["roles"]["planner"]["claim_held"])
            self.assertEqual(
                after["roles"]["planner"]["evidence"],
                "Checked remote host; process exited cleanly",
            )

    def test_recover_refuses_missing_or_different_ledger_while_claim_held(self) -> None:
        from agency import capacity
        from agency.queue import Queue

        def failing_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
            if role == "planner":
                raise TimeoutError("ambiguous timeout")
            return f"ok-{role}"

        # Each case gets its own run state so one failure cannot mask the other.
        for case in ("missing", "different"):
            with self.subTest(ledger=case), tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "state.json"
                cap_db = Path(tmp) / "capacity.db"
                wrong_db = Path(tmp) / "wrong-capacity.db"
                spec = _sample_spec()
                prev = preview(spec, run_id="run-ledger", timeout=120)
                supervise(
                    spec,
                    run_id="run-ledger",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=prev["digest"],
                    timeout=120,
                    runner=failing_runner,
                )
                if case == "different":
                    capacity.allocate(wrong_db, "run-other:planner", {"local": 1}, ["local"])

                def recover_with(db_path: Path) -> dict:
                    return recover(
                        state_path,
                        db_path,
                        run_id="run-ledger",
                        role="planner",
                        digest=prev["digest"],
                        evidence="Checked worker; process exited",
                        confirm=True,
                    )

                q = Queue(Path(f"{state_path}.queue.db"))
                job_before = q.status("run-ledger:planner")
                report_before = state_path.read_bytes()
                claims_before = _active_claims(cap_db)
                wrong_claims_before = _active_claims(wrong_db)
                self.assertEqual(job_before["status"], "held")
                self.assertIn(("run-ledger:planner", "local", "active"), claims_before)

                with self.assertRaises(SuperviseError):
                    recover_with(wrong_db)

                self.assertEqual(q.status("run-ledger:planner"), job_before)
                self.assertEqual(state_path.read_bytes(), report_before)
                self.assertEqual(_active_claims(cap_db), claims_before)
                self.assertEqual(_active_claims(wrong_db), wrong_claims_before)
                self.assertEqual(wrong_db.exists(), case == "different")

                # The refusal leaves the job recoverable through the original ledger.
                self.assertEqual(recover_with(cap_db)["status"], "recovered_failed")
                self.assertEqual(q.status("run-ledger:planner")["status"], "failed")
                self.assertIn(
                    ("run-ledger:planner", "local", "released"), _active_claims(cap_db)
                )

    def test_policy_blocks_downstream_on_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _sample_spec()
            policy = {"planner": {"must_contain": ["APPROVED_SECTION"]}}
            prev = preview(spec, run_id="run-pol", timeout=120, policy=policy)

            ran: list[str] = []

            def fake_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
                ran.append(role)
                return "missing required marker"

            res = supervise(
                spec,
                run_id="run-pol",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=fake_runner,
                policy=policy,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["roles"]["planner"]["status"], "policy_failed")
            # Downstream roles depending on planner did not run
            workers_by_role = {w["role"]: w for w in prev["assembled"]["workers"]}
            for role, w in workers_by_role.items():
                if "planner" in w["depends"]:
                    self.assertNotIn(role, ran)

    def test_no_capacity_for_ready_role_is_reported_as_capacity_not_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from agency import capacity
            from agency.queue import Queue

            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec = _sample_spec(slots=1)
            prev = preview(spec, run_id="run-full", timeout=120)

            # Another job already holds the only slot on the target host.
            capacity.allocate(cap_db, "run-other:planner", {"local": 1}, ["local"])

            calls: list[str] = []

            def fake_runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
                calls.append(role)
                return f"out-{role}"

            res = supervise(
                spec,
                run_id="run-full",
                state=state_path,
                capacity_db=cap_db,
                approval=prev["digest"],
                timeout=120,
                runner=fake_runner,
            )

            # No send occurred and nothing is held.
            self.assertEqual(calls, [])
            self.assertEqual(res["status"], "failed")

            workers = prev["assembled"]["workers"]
            roots = [str(w["role"]) for w in workers if not w["depends"]]
            downstream = [str(w["role"]) for w in workers if w["depends"]]
            self.assertTrue(roots)
            self.assertTrue(downstream)

            # The ready role that was refused a slot reports capacity, not a dependency.
            queued = roots[0]
            self.assertEqual(res["roles"][queued]["status"], "blocked")
            self.assertEqual(
                res["roles"][queued]["error"], "blocked by no available capacity"
            )
            self.assertFalse(res["roles"][queued]["claim_held"])
            for role in roots:
                self.assertNotIn("upstream dependency", res["roles"][role]["error"])

            # True downstream dependencies are still described as such.
            for role in downstream:
                self.assertEqual(res["roles"][role]["status"], "blocked")
                self.assertEqual(
                    res["roles"][role]["error"],
                    "blocked by incomplete upstream dependency",
                )

            # The queued role stays ready in the authoritative queue.
            q = Queue(Path(f"{state_path}.queue.db"))
            self.assertEqual(q.status(f"run-full:{queued}")["status"], "ready")

            # The original claim remains active and no claim was added for this run.
            self.assertEqual(
                _active_claims(cap_db), [("run-other:planner", "local", "active")]
            )

    def test_default_runner_dispatches_local_and_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec_local = _sample_spec(host="local")
            prev_local = preview(spec_local, run_id="run-local", timeout=120)

            with patch("agency.supervise.providers.run_model", return_value="local-ok") as m_local:
                res = supervise(
                    spec_local,
                    run_id="run-local",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=prev_local["digest"],
                    timeout=120,
                )
                self.assertEqual(res["status"], "completed")
                self.assertGreater(m_local.call_count, 0)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec_remote = _sample_spec(host="worker-node")
            prev_remote = preview(spec_remote, run_id="run-remote", timeout=120)

            with patch("agency.supervise.remote.run_remote", return_value="remote-ok") as m_remote:
                res = supervise(
                    spec_remote,
                    run_id="run-remote",
                    state=state_path,
                    capacity_db=cap_db,
                    approval=prev_remote["digest"],
                    timeout=120,
                )
                self.assertEqual(res["status"], "completed")
                self.assertGreater(m_remote.call_count, 0)
                for call in m_remote.call_args_list:
                    self.assertEqual(call.kwargs["host"], "worker-node")
                    self.assertTrue(call.kwargs["approve"])

    def test_stale_result_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from agency.queue import Queue, QueueError

            q_path = Path(tmp) / "state.json.queue.db"
            spec = _sample_spec()
            prev = preview(spec, run_id="run-stale", timeout=120)

            q = Queue(q_path)
            q.enqueue("run-stale:planner", prev["digest"])
            active_lease = q.claim("run-stale:planner")

            # Completing with a stale/wrong lease must be rejected by Queue
            with self.assertRaises(QueueError):
                q.complete("run-stale:planner", "stale-lease-token", "stale-output")
            self.assertEqual(q.status("run-stale:planner")["status"], "running")

            # Active lease still works
            done = q.complete("run-stale:planner", active_lease, "valid-output")
            self.assertEqual(done["status"], "completed")


class SuperviseSharedLedgerRestartTests(unittest.TestCase):
    """Restart under one approval when usage_db and capacity_db are one ledger."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _stop_run(self, case: str) -> tuple[dict, str, Path, list[str]]:
        """Leave a run held or interrupted; return spec, approval, ledger and calls."""
        from agency import capacity

        cap_db = self.root / f"{case}-capacity.db"
        # usage_db must exist before preview; a released claim uses no slot.
        capacity.allocate(cap_db, "run-seed:planner", {"local": 1}, ["local"])
        capacity.release(cap_db, "run-seed:planner", "local", verified=True)
        spec = {**_sample_spec(), "usage_db": str(cap_db)}
        digest = preview(spec, run_id="run-resume", timeout=120)["digest"]
        calls: list[str] = []

        def runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
            calls.append(role)
            if case == "held" and role == "planner":
                raise TimeoutError("ambiguous timeout")
            return f"out-{role}"

        if case == "held":
            result = self._resume(case, spec, digest, cap_db, runner)
            self.assertEqual(result["status"], "held")
        else:

            class InterruptedEvents(supervise_mod.queue.Queue):
                def get(self, *args, **kwargs):
                    raise KeyboardInterrupt

            # The supervisor dies after dispatch, before recording any reply.
            with patch.object(supervise_mod.queue, "Queue", InterruptedEvents):
                with self.assertRaises(KeyboardInterrupt):
                    self._resume(case, spec, digest, cap_db, runner)

        self.assertIn("planner", calls)
        self.assertIn(("run-resume:planner", "local", "active"), _active_claims(cap_db))
        return spec, digest, cap_db, calls

    def _resume(self, case, spec, digest, cap_db, runner) -> dict:
        return supervise(
            spec,
            run_id="run-resume",
            state=self.root / f"{case}-state.json",
            capacity_db=cap_db,
            approval=digest,
            timeout=120,
            runner=runner,
        )

    def test_same_approval_resumes_without_second_call(self) -> None:
        for case in ("held", "interrupted"):
            with self.subTest(case=case):
                spec, digest, cap_db, calls = self._stop_run(case)
                first_calls = list(calls)
                claims = _active_claims(cap_db)

                def forbidden(role, *args):
                    calls.append(role)
                    return "must not be sent"

                result = self._resume(case, spec, digest, cap_db, forbidden)

                self.assertEqual(calls, first_calls)
                self.assertEqual(result["status"], "held")
                self.assertEqual(result["roles"]["planner"]["status"], "unknown")
                self.assertTrue(result["roles"]["planner"]["claim_held"])
                self.assertEqual(_active_claims(cap_db), claims)

    def test_same_approval_is_refused_after_external_claim(self) -> None:
        from agency import capacity

        for case in ("held", "interrupted"):
            with self.subTest(case=case):
                spec, digest, cap_db, calls = self._stop_run(case)
                capacity.allocate(cap_db, "run-other:planner", {"local": 4}, ["local"])
                first_calls = list(calls)
                claims = _active_claims(cap_db)
                state_path = self.root / f"{case}-state.json"
                report = state_path.read_bytes()

                def forbidden(role, *args):
                    calls.append(role)
                    return "must not be sent"

                with self.assertRaisesRegex(SuperviseError, "approval digest mismatch"):
                    self._resume(case, spec, digest, cap_db, forbidden)

                self.assertEqual(calls, first_calls)
                self.assertEqual(_active_claims(cap_db), claims)
                self.assertEqual(state_path.read_bytes(), report)


class SuperviseSharedUtilityCharacterizationTests(unittest.TestCase):
    """Pin digest bytes and spec-loader errors so shared helpers stay equivalent."""

    def test_preview_digest_is_canonical_sha256_of_bound_payload(self) -> None:
        prev = preview(_sample_spec(host="worker-a"), run_id="run-canon", timeout=120)
        bindings = [
            {
                "role": w["role"],
                "host": w["route"]["host"],
                "provider": w["route"]["provider"],
                "context": w["context"],
                "remote_consent": w["route"]["host"] != "local",
            }
            for w in prev["assembled"]["workers"]
        ]
        payload = {
            "version": supervise_mod._DIGEST_VERSION,
            "run_id": "run-canon",
            "timeout": 120,
            "slots": prev["slots"],
            "assembled": prev["assembled"],
            "bindings": bindings,
            "remote_consent": prev["remote_consent"],
            "remote_hosts": prev["remote_hosts"],
            "policy": None,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertEqual(prev["digest"], hashlib.sha256(encoded).hexdigest())

    def test_spec_loader_returns_object_and_keeps_error_class_and_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps({"request": "é"}), encoding="utf-8")
            self.assertEqual(supervise_mod._load_spec_file(str(good)), {"request": "é"})

            oversized = Path(tmp) / "oversized.json"
            oversized.write_bytes(b" " * (MAX_INPUT_BYTES + 1))
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            bad_utf8 = Path(tmp) / "bad-utf8.json"
            bad_utf8.write_bytes(b'{"request": "\xff"}')
            not_object = Path(tmp) / "list.json"
            not_object.write_text("[1, 2]", encoding="utf-8")

            cases = [
                (Path(tmp) / "missing.json", "spec file not found"),
                (Path(tmp), "spec file not found"),
                (oversized, "spec file exceeds size limit"),
                (bad_json, "failed to read valid UTF-8 JSON spec"),
                (bad_utf8, "failed to read valid UTF-8 JSON spec"),
                (not_object, "spec JSON must be an object"),
            ]
            # Integer-digit limits raise a plain ValueError, not JSONDecodeError.
            digit_limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
            if digit_limit:
                huge_int = Path(tmp) / "huge-int.json"
                huge_int.write_text(
                    '{"n": ' + "1" * (digit_limit + 1) + "}", encoding="utf-8"
                )
                cases.append((huge_int, "failed to read valid UTF-8 JSON spec"))

            for path, message in cases:
                with self.subTest(path=path.name):
                    with self.assertRaises(SuperviseError) as ctx:
                        supervise_mod._load_spec_file(str(path))
                    self.assertIs(type(ctx.exception), SuperviseError)
                    self.assertEqual(str(ctx.exception), message)

    def test_cli_reports_missing_spec_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = main([
                    str(Path(tmp) / "missing.json"),
                    "--run-id", "cli-missing",
                    "--state", str(Path(tmp) / "state.json"),
                    "--capacity-db", str(Path(tmp) / "capacity.db"),
                ])
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue()), {"error": "spec file not found"})


class SuperviseCliTests(unittest.TestCase):
    def test_cli_preview_and_approve_and_show_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            state_path = Path(tmp) / "state.json"
            cap_db = Path(tmp) / "capacity.db"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            # Preview
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main([
                    str(spec_path),
                    "--run-id", "cli-run-1",
                    "--state", str(state_path),
                    "--capacity-db", str(cap_db),
                ])
            self.assertEqual(rc, 0, err.getvalue())
            preview_data = json.loads(out.getvalue())
            digest = preview_data["digest"]
            self.assertEqual(preview_data["mode"], "preview")
            self.assertFalse(state_path.exists())

            # Approve without --show-output (output hidden)
            out2 = io.StringIO()
            err2 = io.StringIO()
            with patch("agency.supervise.providers.run_model", return_value="SECRET_FREE_REPLY"):
                with redirect_stdout(out2), redirect_stderr(err2):
                    rc2 = main([
                        str(spec_path),
                        "--run-id", "cli-run-1",
                        "--state", str(state_path),
                        "--capacity-db", str(cap_db),
                        "--approve", digest,
                    ])
            self.assertEqual(rc2, 0, err2.getvalue())
            run_data = json.loads(out2.getvalue())
            self.assertEqual(run_data["status"], "completed")
            self.assertNotIn("SECRET_FREE_REPLY", out2.getvalue())

            # Re-run with --show-output (reuses checkpoint, displays output)
            out3 = io.StringIO()
            err3 = io.StringIO()
            with redirect_stdout(out3), redirect_stderr(err3):
                rc3 = main([
                    str(spec_path),
                    "--run-id", "cli-run-1",
                    "--state", str(state_path),
                    "--capacity-db", str(cap_db),
                    "--approve", digest,
                    "--show-output",
                ])
            self.assertEqual(rc3, 0, err3.getvalue())
            self.assertIn("SECRET_FREE_REPLY", out3.getvalue())

    def test_cli_state_under_regular_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = root / "spec.json"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")
            blocker = root / "not-a-directory"
            blocker.write_bytes(b"unchanged")
            argv = [
                str(spec_path),
                "--run-id", "cli-bad-state",
                "--state", str(blocker / "state.json"),
                "--capacity-db", str(root / "capacity.db"),
            ]

            def snapshot() -> dict[str, bytes]:
                return {p.name: p.read_bytes() for p in root.iterdir()}

            before = snapshot()
            reject = AssertionError("no provider or remote call is permitted")

            with patch(
                "agency.supervise.providers.run_model", side_effect=reject
            ) as local_call, patch(
                "agency.supervise.remote.run_remote", side_effect=reject
            ) as remote_call:
                # Preview stays offline and writes nothing.
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = main(argv)
                self.assertEqual(rc, 0)
                preview_data = json.loads(out.getvalue())
                self.assertEqual(preview_data["mode"], "preview")
                self.assertEqual(snapshot(), before)

                out = io.StringIO()
                err = io.StringIO()
                rc = None
                escaped = None
                with redirect_stdout(out), redirect_stderr(err):
                    try:
                        rc = main(argv + ["--approve", preview_data["digest"]])
                    except Exception as exc:
                        # Keep only the type: the message carries the path.
                        escaped = type(exc).__name__

            local_call.assert_not_called()
            remote_call.assert_not_called()
            self.assertEqual(snapshot(), before)
            self.assertIsNone(escaped, "CLI let an exception escape")
            self.assertEqual(rc, 2)
            self.assertEqual(out.getvalue(), "")
            report = json.loads(err.getvalue())
            self.assertEqual(set(report), {"error"})
            self.assertNotIn("Traceback", err.getvalue())
            for sensitive in (tmp, str(root.resolve()), blocker.name):
                self.assertNotIn(sensitive, err.getvalue())

    def _run_rejected_approval(self, root: Path, run_id: str) -> tuple[int, str, str]:
        """Run an approved CLI call that must fail before any dispatch or state write."""
        spec = _sample_spec()
        spec_path = root / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        digest = preview(spec, run_id=run_id)["digest"]
        state_path = root / "state.json"
        cap_db = root / "capacity.db"
        reject = AssertionError("no provider or remote call is permitted")
        out = io.StringIO()
        err = io.StringIO()

        with patch(
            "agency.supervise.providers.run_model", side_effect=reject
        ) as local_call, patch(
            "agency.supervise.remote.run_remote", side_effect=reject
        ) as remote_call, redirect_stdout(out), redirect_stderr(err):
            rc = main([
                str(spec_path),
                "--run-id", run_id,
                "--state", str(state_path),
                "--capacity-db", str(cap_db),
                "--approve", digest,
            ])

        local_call.assert_not_called()
        remote_call.assert_not_called()
        for path in (state_path, Path(f"{state_path}.queue.db"), cap_db):
            self.assertFalse(path.exists(), path.name)
        return rc, out.getvalue(), err.getvalue()

    @unittest.skipUnless(supervise_mod.fcntl is not None, "requires POSIX flock")
    def test_cli_reports_already_active_supervisor_without_dispatch(self) -> None:
        fcntl = supervise_mod.fcntl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # A separate open file description conflicts like another process would.
            fd = os.open(root / "state.json.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc, out, err = self._run_rejected_approval(root, "cli-locked")
            finally:
                os.close(fd)

            self.assertEqual(rc, 2)
            self.assertEqual(out, "")
            self.assertEqual(
                json.loads(err),
                {"error": "another supervisor is already active for this run"},
            )

    def test_cli_redacts_wrapped_os_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            failure = PermissionError(13, "Permission denied", str(root / "state.json.lock"))
            with patch("agency.supervise._create_private", side_effect=failure):
                rc, out, err = self._run_rejected_approval(root, "cli-redact")

            self.assertEqual(rc, 2)
            self.assertEqual(out, "")
            self.assertEqual(json.loads(err), {"error": "filesystem operation failed"})


if __name__ == "__main__":
    unittest.main()
