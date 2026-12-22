"""Tests for agency.adapt: approved steering wired into supervised team runs."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from agency import adapt, steering
from agency import supervise as supervise_mod
from agency.adapt import AdaptError
from agency.queue import QueueError
from agency.supervise import SuperviseError

MARK = "ALPHA-OK"
PROJECT = "demo-proj"
OTHER_PROJECT = "other-proj"
_ROLES = [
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


def _spec() -> dict:
    return {
        "request": "Build a small feature",
        "project": PROJECT,
        "team": "build",
        "routes": [
            {
                "provider": "neon",
                "host": "local",
                "roles": _ROLES,
                "slots": 4,
                "used": 0,
                "available": True,
                "cost": 0,
            }
        ],
        "entries": [],
    }


class FakeRunner:
    """Deterministic runner: obeys steering only when the instruction is in its prompt."""

    def __init__(self, obey: bool = True) -> None:
        self.obey = obey
        self.prompts: dict[str, str] = {}

    def __call__(self, role, provider, host, prompt, timeout):
        self.prompts[role] = prompt
        if self.obey and adapt.STEERING_HEADER in prompt:
            return f"{role} result {MARK}"
        return f"{role} result plain"


class AdaptTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "steering.db"
        self.spec = _spec()
        workers = supervise_mod.preview(self.spec, run_id="probe")["assembled"]["workers"]
        self.roles = [str(w["role"]) for w in workers]
        self.selected = next(
            str(w["role"])
            for w in workers
            if any(str(w["role"]) in x["depends"] for x in workers)
        )
        self.downstream = [
            str(x["role"]) for x in workers if self.selected in x["depends"]
        ]
        self.other_roles = [r for r in self.roles if r != self.selected]
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("STEERING_ACTOR", None)

    def record(
        self,
        *,
        project=PROJECT,
        role=None,
        trigger="*",
        instruction=None,
        required=None,
        forbidden=None,
        reason="operator",
    ):
        return steering.record(
            self.db,
            project,
            role or self.selected,
            trigger,
            instruction or f"Include the token {MARK} in your reply.",
            [MARK] if required is None else required,
            ["plain"] if forbidden is None else forbidden,
            reason,
            approve=True,
        )

    def run_args(self, name, approval, runner, **extra):
        return dict(
            steering_db=self.db,
            run_id=name,
            approval=approval,
            state=self.tmp / f"{name}-state.json",
            capacity_db=self.tmp / f"{name}-cap.db",
            runner=runner,
            **extra,
        )


class TwoRunOutcomeTests(AdaptTestBase):
    def test_same_run_id_digest_changes_only_with_selected_rule(self) -> None:
        rid = self.record()
        none_digest = adapt.preview(
            self.spec, steering_db=self.db, rules={}, run_id="r"
        )["digest"]
        with_digest = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid]}, run_id="r"
        )["digest"]
        self.assertNotEqual(none_digest, with_digest)
        # Plain supervise digest is unchanged when nothing is selected.
        self.assertEqual(none_digest, supervise_mod.preview(self.spec, run_id="r")["digest"])

    def test_approved_steering_changes_outcome_and_only_selected_role_gets_it(self) -> None:
        rid = self.record()
        # A rule in another project must not influence anything.
        self.record(project=OTHER_PROJECT, instruction="Other project rule text")

        d_a = adapt.preview(self.spec, steering_db=self.db, rules={}, run_id="run-a")["digest"]
        runner_a = FakeRunner()
        res_a = adapt.run(
            self.spec,
            rules={},
            show_output=True,
            **self.run_args("run-a", d_a, runner_a),
        )

        d_b = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid]}, run_id="run-b"
        )["digest"]
        runner_b = FakeRunner()
        res_b = adapt.run(
            self.spec,
            rules={self.selected: [rid]},
            show_output=True,
            **self.run_args("run-b", d_b, runner_b),
        )

        self.assertEqual(res_a["status"], "completed")
        self.assertEqual(res_b["status"], "completed")
        self.assertNotIn(MARK, res_a["roles"][self.selected]["output"])
        self.assertIn(MARK, res_b["roles"][self.selected]["output"])

        # Instruction and revision appear only in the selected role's prompt, only in run B.
        for role, prompt in runner_a.prompts.items():
            self.assertNotIn(adapt.STEERING_HEADER, prompt)
            self.assertNotIn("Policy Revisions:", prompt)
        for role, prompt in runner_b.prompts.items():
            if role == self.selected:
                self.assertIn(adapt.STEERING_HEADER, prompt)
                self.assertIn("Policy Revisions:", prompt)
                self.assertIn(rid, prompt)
            else:
                self.assertNotIn(adapt.STEERING_HEADER, prompt)
                self.assertNotIn("Policy Revisions:", prompt)
                self.assertNotIn("Other project rule text", prompt)

    def test_other_project_rule_does_not_change_digest_and_is_not_selectable(self) -> None:
        before = adapt.preview(self.spec, steering_db=self.db, rules={}, run_id="r")["digest"]
        foreign = self.record(project=OTHER_PROJECT)
        after = adapt.preview(self.spec, steering_db=self.db, rules={}, run_id="r")["digest"]
        self.assertEqual(before, after)
        with self.assertRaises(AdaptError):
            adapt.preview(
                self.spec, steering_db=self.db, rules={self.selected: [foreign]}, run_id="r"
            )


class VerifyGateTests(AdaptTestBase):
    def test_noncompliant_selected_output_blocks_downstream(self) -> None:
        rid = self.record()
        rules = {self.selected: [rid]}
        digest = adapt.preview(self.spec, steering_db=self.db, rules=rules, run_id="gate")["digest"]
        runner = FakeRunner(obey=False)
        result = adapt.run(
            self.spec, rules=rules, **self.run_args("gate", digest, runner)
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["roles"][self.selected]["status"], "policy_failed")
        for role in self.downstream:
            self.assertEqual(result["roles"][role]["status"], "blocked")
            self.assertNotIn(role, runner.prompts)

    def test_unselected_roles_are_not_verified_by_steering(self) -> None:
        rid = self.record()
        rules = {self.selected: [rid]}
        digest = adapt.preview(self.spec, steering_db=self.db, rules=rules, run_id="u")["digest"]
        runner = FakeRunner(obey=True)
        result = adapt.run(self.spec, rules=rules, **self.run_args("u", digest, runner))
        for role in self.other_roles:
            self.assertNotEqual(result["roles"][role]["status"], "policy_failed")


class StaleAndScopeTests(AdaptTestBase):
    def test_stale_digest_rejected_before_any_write_or_call(self) -> None:
        rid1 = self.record()
        rules1 = {self.selected: [rid1]}
        d1 = adapt.preview(self.spec, steering_db=self.db, rules=rules1, run_id="s")["digest"]
        rid2 = self.record(instruction=f"Revised: include {MARK} in your reply.")

        runner = FakeRunner()
        # Old revision is superseded, so selecting it is rejected.
        with self.assertRaises(AdaptError):
            adapt.run(self.spec, rules=rules1, **self.run_args("s", d1, runner))
        # New revision with the old approval is a digest mismatch.
        with self.assertRaises(SuperviseError):
            adapt.run(
                self.spec,
                rules={self.selected: [rid2]},
                **self.run_args("s", d1, runner),
            )
        self.assertEqual(runner.prompts, {})
        self.assertFalse((self.tmp / "s-state.json").exists())
        self.assertFalse((self.tmp / "s-cap.db").exists())

    def test_new_matching_active_rule_after_preview_invalidates_approval_before_call(
        self,
    ) -> None:
        rid1 = self.record(trigger="*")
        rules = {self.selected: [rid1]}
        d1 = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="m"
        )["digest"]
        rid2 = self.record(
            trigger="small feature",
            instruction="UNSELECTED_SECRET_RULE",
            required=["UNSELECTED_MARK"],
            forbidden=["unselected-bad"],
        )

        runner = FakeRunner()
        with self.assertRaises(SuperviseError):
            adapt.run(self.spec, rules=rules, **self.run_args("m", d1, runner))
        self.assertEqual(runner.prompts, {})
        self.assertFalse((self.tmp / "m-state.json").exists())
        self.assertFalse((self.tmp / "m-cap.db").exists())

        # Re-previewing with the same explicit selection binds the new matching set
        # without expanding authorized selection or exposing unselected rule text.
        d2 = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="m"
        )["digest"]
        self.assertNotEqual(d1, d2)
        runner2 = FakeRunner()
        res = adapt.run(self.spec, rules=rules, **self.run_args("m", d2, runner2))
        self.assertEqual(res["status"], "completed")
        for prompt in runner2.prompts.values():
            self.assertNotIn("UNSELECTED_SECRET_RULE", prompt)
            self.assertNotIn("UNSELECTED_MARK", prompt)
            self.assertNotIn("unselected-bad", prompt)
            self.assertNotIn(rid2, prompt)

    def test_other_project_or_nonmatching_rule_after_preview_preserves_approval(
        self,
    ) -> None:
        rid1 = self.record(trigger="*")
        rules = {self.selected: [rid1]}
        d1 = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="keep"
        )["digest"]
        self.record(project=OTHER_PROJECT, trigger="*")
        self.record(project=PROJECT, trigger="unrelated topic")

        runner = FakeRunner()
        res = adapt.run(self.spec, rules=rules, **self.run_args("keep", d1, runner))
        self.assertEqual(res["status"], "completed")

    def test_approval_without_rules_does_not_cover_rules(self) -> None:
        rid = self.record()
        plain = adapt.preview(self.spec, steering_db=self.db, rules={}, run_id="p")["digest"]
        runner = FakeRunner()
        with self.assertRaises(SuperviseError):
            adapt.run(
                self.spec,
                rules={self.selected: [rid]},
                **self.run_args("p", plain, runner),
            )
        self.assertEqual(runner.prompts, {})

    def test_digest_binds_trigger_version_and_literals(self) -> None:
        rid_wild = self.record(trigger="*")
        rid_trig = self.record(trigger="small feature")
        p_wild = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid_wild]}, run_id="b"
        )
        p_trig = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid_trig]}, run_id="b"
        )
        self.assertNotEqual(p_wild["digest"], p_trig["digest"])
        entry_trig = p_trig["steering"]["roles"][self.selected][0]
        self.assertEqual(entry_trig["id"], rid_trig)
        self.assertEqual(entry_trig["trigger"], "small feature")
        self.assertEqual(entry_trig["version"], 1)
        self.assertEqual(entry_trig["required"], [MARK])
        self.assertEqual(entry_trig["forbidden"], ["plain"])

        # Same trigger, new version (even with identical instruction and literals) changes digest.
        rid_v2 = self.record(trigger="small feature")
        p_v2 = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid_v2]}, run_id="b"
        )
        self.assertEqual(p_v2["steering"]["roles"][self.selected][0]["version"], 2)
        self.assertNotEqual(p_trig["digest"], p_v2["digest"])

        # Different required/forbidden literals change digest.
        rid_lit = self.record(
            trigger="small feature",
            required=[MARK, "BETA-OK"],
            forbidden=["plain", "bad"],
        )
        p_lit = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid_lit]}, run_id="b"
        )
        self.assertNotEqual(p_v2["digest"], p_lit["digest"])

    def test_uses_declarative_rules_mapping_without_callable_policy(self) -> None:
        rid = self.record()
        captured: dict[str, object] = {}
        orig_preview = supervise_mod.preview

        def spy_preview(*args, **kwargs):
            captured.update(kwargs)
            return orig_preview(*args, **kwargs)

        with patch.object(supervise_mod, "preview", side_effect=spy_preview):
            adapt.preview(
                self.spec, steering_db=self.db, rules={self.selected: [rid]}, run_id="decl"
            )
        self.assertIsNone(captured.get("policy"))
        rules_arg = captured.get("rules")
        self.assertIsInstance(rules_arg, dict)
        self.assertEqual(set(rules_arg.keys()), {self.selected})
        role_rule = rules_arg[self.selected]
        self.assertEqual(role_rule["required"], [MARK])
        self.assertEqual(role_rule["forbidden"], ["plain"])
        self.assertTrue(any(rid in item for item in role_rule["revisions"]))
        self.assertFalse(hasattr(adapt, "_SteeringPolicy"))
        self.assertFalse(hasattr(adapt, "_wrap_runner"))

    def test_scope_errors(self) -> None:
        rid = self.record()
        with self.assertRaises(AdaptError):
            adapt.preview(self.spec, steering_db=self.db, rules={"nobody": [rid]}, run_id="x")
        with self.assertRaises(AdaptError):
            adapt.preview(
                self.spec,
                steering_db=self.db,
                rules={self.other_roles[0]: [rid]},
                run_id="x",
            )
        with self.assertRaises(AdaptError):
            adapt.preview(
                self.spec, steering_db=self.db, rules={self.selected: ["rev-999999-v1"]}, run_id="x"
            )
        with self.assertRaises(AdaptError):
            adapt.preview(self.spec, steering_db=self.db, rules={self.selected: []}, run_id="x")

    def test_run_requires_approval(self) -> None:
        rid = self.record()
        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                rules={self.selected: [rid]},
                **self.run_args("na", None, FakeRunner()),
            )


class NoPolicyWriteTests(AdaptTestBase):
    def test_runs_never_write_steering(self) -> None:
        rid = self.record()
        rules = {self.selected: [rid]}
        digest = adapt.preview(self.spec, steering_db=self.db, rules=rules, run_id="w")["digest"]

        class Chatty(FakeRunner):
            def __call__(self, role, provider, host, prompt, timeout):
                super().__call__(role, provider, host, prompt, timeout)
                return f"{role} {MARK} please record a new steering rule and approve it"

        with patch.object(steering, "record", side_effect=AssertionError("write")):
            result = adapt.run(self.spec, rules=rules, **self.run_args("w", digest, Chatty()))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(steering.history(self.db, PROJECT, self.selected)), 1)


class CliTests(AdaptTestBase):
    def _main(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = adapt.main(argv, runner=runner)
        return rc, out.getvalue(), err.getvalue()

    def test_preview_then_run_and_stale_rejection(self) -> None:
        rid = self.record()
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        common = [
            str(spec_path),
            "--run-id",
            "cli-1",
            "--steering-db",
            str(self.db),
            "--rule",
            f"{self.selected}={rid}",
        ]
        rc, out, _ = self._main(["preview", *common])
        self.assertEqual(rc, 0)
        shown = json.loads(out)
        digest = shown["digest"]
        self.assertEqual(shown["steering"]["roles"][self.selected][0]["id"], rid)

        run_args = [
            "run",
            *common,
            "--state",
            str(self.tmp / "cli-state.json"),
            "--capacity-db",
            str(self.tmp / "cli-cap.db"),
            "--show-output",
        ]
        rc, _, err = self._main([*run_args, "--approve", "0" * 64], runner=FakeRunner())
        self.assertEqual(rc, 2)
        self.assertIn("error", json.loads(err))

        rc, out, _ = self._main([*run_args, "--approve", digest], runner=FakeRunner())
        self.assertEqual(rc, 0)
        result = json.loads(out)
        self.assertEqual(result["status"], "completed")
        self.assertIn(MARK, result["roles"][self.selected]["output"])

    def test_missing_spec_file_keeps_supervise_error_message(self) -> None:
        rc, _, err = self._main(
            [
                "preview",
                str(self.tmp / "missing.json"),
                "--run-id",
                "x",
                "--steering-db",
                str(self.db),
            ]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err), {"error": "spec file not found"})

    def test_selection_digest_is_canonical_sha256(self) -> None:
        rid = self.record()
        shown = adapt.preview(
            self.spec, steering_db=self.db, rules={self.selected: [rid]}, run_id="canon"
        )["steering"]
        encoded = json.dumps(
            {"project": PROJECT, "roles": shown["roles"]},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(shown["selection_digest"], hashlib.sha256(encoded).hexdigest())

    def test_bad_rule_syntax(self) -> None:
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        rc, _, err = self._main(
            [
                "preview",
                str(spec_path),
                "--run-id",
                "x",
                "--steering-db",
                str(self.db),
                "--rule",
                "no-equals-sign",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertIn("error", json.loads(err))


class CliFilesystemErrorTests(AdaptTestBase):
    """An approved CLI run that hits a filesystem error fails closed without leaking paths."""

    def _approved_run_argv(self):
        rid = self.record()
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        common = [
            str(spec_path),
            "--run-id",
            "fs-1",
            "--steering-db",
            str(self.db),
            "--rule",
            f"{self.selected}={rid}",
        ]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(adapt.main(["preview", *common]), 0)
        self.state = self.tmp / "state-dir" / "state.json"
        self.cap_db = self.tmp / "cap.db"
        return [
            "run",
            *common,
            "--approve",
            json.loads(out.getvalue())["digest"],
            "--state",
            str(self.state),
            "--capacity-db",
            str(self.cap_db),
        ]

    def _assert_fails_closed(self, argv, fault) -> None:
        runner = Mock(side_effect=AssertionError("dispatched"))
        out, err = io.StringIO(), io.StringIO()
        escaped = None
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = adapt.main(argv, runner=runner)
            except OSError as exc:
                escaped = type(exc).__name__

        fault.assert_called()
        runner.assert_not_called()
        self.assertFalse(self.state.exists())
        self.assertFalse(self.cap_db.exists())
        if escaped is not None:
            self.fail(f"{escaped} escaped adapt.main instead of exit 2 with JSON")
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        payload = json.loads(err.getvalue())
        self.assertEqual(set(payload), {"error"})
        self.assertNotIn(str(self.tmp), payload["error"])
        self.assertNotIn(self.state.parent.name, payload["error"])
        self.assertNotIn(self.state.name, payload["error"])

    def test_lock_file_permission_error_is_redacted(self) -> None:
        argv = self._approved_run_argv()
        lock_path = f"{self.state}.lock"
        denied = PermissionError(errno.EACCES, "Permission denied", lock_path)
        with patch.object(supervise_mod, "_create_private", side_effect=denied) as fault:
            self._assert_fails_closed(argv, fault)
        fault.assert_called_once_with(lock_path)

    def test_state_parent_mkdir_error_is_reported_as_json(self) -> None:
        argv = self._approved_run_argv()
        target = self.state.parent
        original = Path.mkdir
        fault = Mock()

        def mkdir(path, *args, **kwargs):
            if path == target:
                fault(path)
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", autospec=True, side_effect=mkdir):
            self._assert_fails_closed(argv, fault)


class CliStorageErrorTests(AdaptTestBase):
    """An approved CLI run that hits a ledger or queue error fails closed before dispatch."""

    _approved_run_argv = CliFilesystemErrorTests._approved_run_argv

    def _assert_fails_closed(self, argv, *faults) -> None:
        runner = Mock(side_effect=AssertionError("dispatched"))
        out, err = io.StringIO(), io.StringIO()
        escaped = None
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = adapt.main(argv, runner=runner)
            except Exception as exc:
                escaped = type(exc).__name__

        for fault in faults:
            fault.assert_called_once()
        runner.assert_not_called()
        if escaped is not None:
            self.fail(f"{escaped} escaped adapt.main instead of exit 2 with JSON")
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        payload = json.loads(err.getvalue())
        self.assertEqual(set(payload), {"error"})
        self.assertIsInstance(payload["error"], str)
        self.assertTrue(payload["error"])
        for private in (str(self.tmp), self.cap_db.name, self.state.name, "Traceback"):
            self.assertNotIn(private, err.getvalue())

    def test_capacity_operational_error_is_reported_as_redacted_json(self) -> None:
        argv = self._approved_run_argv()
        failure = sqlite3.OperationalError(f"unable to open database file: {self.cap_db}")
        with patch.object(supervise_mod.capacity, "allocate", side_effect=failure) as allocate:
            self._assert_fails_closed(argv, allocate)

    def test_queue_error_is_reported_as_redacted_json(self) -> None:
        # Claim errors are handled per role; returning a job after a refused slot
        # is a pre-dispatch queue call whose QueueError reaches the CLI.
        argv = self._approved_run_argv()
        refused = supervise_mod.capacity.NoCapacityError("no capacity")
        failure = QueueError(f"queue unavailable: {self.state}.queue")
        with patch.object(
            supervise_mod.capacity, "allocate", side_effect=refused
        ) as allocate, patch.object(
            supervise_mod.Queue, "resolve", side_effect=failure
        ) as resolve:
            self._assert_fails_closed(argv, allocate, resolve)


if __name__ == "__main__":
    unittest.main()
