from __future__ import annotations

import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest.mock import patch

from agency import team as team_mod
from agency.roster import ROLES, SKILLS, TEAMS


def _build_plan() -> list[dict[str, Any]]:
    return [
        {
            "role": "planner",
            "skill": "plan",
            "guide": "Outline steps.",
            "job": "Create plan.",
            "needs": [],
        },
        {
            "role": "tester",
            "skill": "test",
            "guide": "Design checks.",
            "job": "Write test plan.",
            "needs": [],
        },
        {
            "role": "builder",
            "skill": "build",
            "guide": "Implement plan.",
            "job": "Build solution.",
            "needs": ["planner"],
        },
        {
            "role": "reviewer",
            "skill": "review",
            "guide": "Verify output.",
            "job": "Review build and tests.",
            "needs": ["builder", "tester"],
        },
    ]


class TestTeamCoordinate(unittest.TestCase):
    def test_offline_preview_default_uses_real_selection_without_execution(self) -> None:
        called = False

        def fake_model(prompt: str) -> str:
            nonlocal called
            called = True
            return "should not run"

        result = team_mod.coordinate("Build widget", model=fake_model)

        self.assertFalse(called)
        self.assertEqual(result["status"], "preview")
        self.assertFalse(result["executed"])
        self.assertFalse(result["live"])
        self.assertFalse(result["approved"])
        self.assertEqual(result["team"], "build")
        self.assertEqual(result["provider"], "neon")
        self.assertIn("disclosure", result)
        disclosure = result["disclosure"]
        self.assertNotIn("excludes", disclosure)
        self.assertTrue(disclosure["model_callback"])
        self.assertIn("limits", disclosure)
        summary_lower = disclosure["summary"].lower()
        self.assertIn("callback", summary_lower)
        self.assertIn("metadata", summary_lower)
        self.assertIn("local login", summary_lower)
        self.assertIn("visible", summary_lower)
        self.assertIn("no sandbox", summary_lower)
        self.assertIn("nonsecret", summary_lower)

        roles = [task["role"] for task in result["tasks"]]
        self.assertEqual(roles, ["planner", "tester", "builder", "reviewer"])
        needs_by_role = {task["role"]: task["needs"] for task in result["tasks"]}
        self.assertEqual(needs_by_role["planner"], [])
        self.assertEqual(needs_by_role["tester"], [])
        self.assertEqual(needs_by_role["builder"], ["planner"])
        self.assertEqual(sorted(needs_by_role["reviewer"]), ["builder", "tester"])
        for task in result["tasks"]:
            self.assertEqual(task["status"], "planned")
            self.assertEqual(task["output"], "")

    def test_live_without_approval_refuses_execution(self) -> None:
        called = False

        def fake_model(prompt: str) -> str:
            nonlocal called
            called = True
            return "should not run"

        result = team_mod.coordinate(
            "Build widget",
            live=True,
            approved=False,
            model=fake_model,
        )

        self.assertFalse(called)
        self.assertEqual(result["status"], "refused")
        self.assertFalse(result["executed"])
        self.assertTrue(result["live"])
        self.assertFalse(result["approved"])
        self.assertIn("disclosure", result)
        self.assertTrue(all(task["status"] == "refused" for task in result["tasks"]))
        self.assertTrue(all(task["output"] == "" for task in result["tasks"]))

    def test_parallel_dag_proves_concurrency_and_dependency_passing(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)
        prompts_by_role: dict[str, str] = {}
        lock = threading.Lock()

        def fake_model(prompt: str) -> str:
            role = ""
            for line in prompt.splitlines():
                if line.startswith("Role: "):
                    role = line.removeprefix("Role: ").strip()
                    break
            with lock:
                prompts_by_role[role] = prompt
            if role in ("planner", "tester"):
                # Both independent roles must reach the barrier concurrently.
                barrier.wait()
            return f"result-from-{role}"

        with patch.object(team_mod, "select", return_value=_build_plan()):
            result = team_mod.coordinate(
                "Implement parser",
                team="build",
                provider="neon",
                live=True,
                approved=True,
                workers=3,
                model=fake_model,
            )

        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["executed"])
        tasks = {task["role"]: task for task in result["tasks"]}
        self.assertEqual(tasks["planner"]["output"], "result-from-planner")
        self.assertEqual(tasks["tester"]["output"], "result-from-tester")
        self.assertEqual(tasks["builder"]["output"], "result-from-builder")
        self.assertEqual(tasks["reviewer"]["output"], "result-from-reviewer")

        self.assertIn("result-from-planner", prompts_by_role["builder"])
        self.assertNotIn("result-from-tester", prompts_by_role["builder"])
        self.assertIn("result-from-builder", prompts_by_role["reviewer"])
        self.assertIn("result-from-tester", prompts_by_role["reviewer"])
        self.assertIn("untrusted data", prompts_by_role["reviewer"].lower())

    def test_bounded_workers_limit(self) -> None:
        lock = threading.Lock()
        active = 0
        max_active = 0

        def fake_model(prompt: str) -> str:
            nonlocal active, max_active
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
            threading.Event().wait(0.02)
            with lock:
                active -= 1
            return "ok"

        with patch.object(team_mod, "select", return_value=_build_plan()):
            result = team_mod.coordinate(
                "Bounded run",
                live=True,
                approved=True,
                workers=1,
                model=fake_model,
            )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(max_active, 1)

    def test_failure_propagation_pauses_dependents_without_leaking_exceptions(self) -> None:
        def fake_model(prompt: str) -> str:
            if "Role: planner" in prompt:
                raise RuntimeError("SECRET_TOKEN_SHOULD_NOT_LEAK")
            if "Role: tester" in prompt:
                return "tester-ok"
            return "unexpected"

        with patch.object(team_mod, "select", return_value=_build_plan()):
            result = team_mod.coordinate(
                "Test failure propagation",
                live=True,
                approved=True,
                workers=2,
                model=fake_model,
            )

        self.assertEqual(result["status"], "partial")
        tasks = {task["role"]: task for task in result["tasks"]}
        self.assertEqual(tasks["planner"]["status"], "failed")
        self.assertNotIn("SECRET_TOKEN_SHOULD_NOT_LEAK", tasks["planner"]["output"])
        self.assertEqual(tasks["tester"]["status"], "completed")
        self.assertEqual(tasks["tester"]["output"], "tester-ok")
        self.assertEqual(tasks["builder"]["status"], "paused")
        self.assertEqual(tasks["builder"]["output"], "")
        self.assertEqual(tasks["reviewer"]["status"], "paused")
        self.assertEqual(tasks["reviewer"]["output"], "")

        serialized = json.dumps(result)
        self.assertNotIn("SECRET_TOKEN_SHOULD_NOT_LEAK", serialized)

    def test_disclosure_without_model_callback(self) -> None:
        result = team_mod.coordinate("Build widget", provider="neon")
        disclosure = result["disclosure"]
        self.assertEqual(disclosure["provider"], "neon")
        self.assertEqual(disclosure["team"], "build")
        self.assertFalse(disclosure["model_callback"])
        self.assertNotIn("excludes", disclosure)
        self.assertIn("sends", disclosure)
        self.assertIn("limits", disclosure)
        summary_lower = disclosure["summary"].lower()
        self.assertIn("provider 'neon'", summary_lower)
        self.assertNotIn("callback", summary_lower)
        self.assertIn("metadata", summary_lower)
        self.assertIn("local login", summary_lower)
        self.assertIn("visible", summary_lower)
        self.assertIn("no sandbox", summary_lower)
        self.assertIn("nonsecret", summary_lower)

    def test_unknown_provider_rejected_unless_callback_supplied(self) -> None:
        with self.assertRaises(ValueError):
            team_mod.coordinate("Build widget", provider="unknown-provider")

        result = team_mod.coordinate(
            "Build widget",
            provider="custom-provider",
            model=lambda prompt: "ok",
        )
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["provider"], "custom-provider")
        self.assertTrue(result["disclosure"]["model_callback"])

    def test_timeout_and_workers_bounds(self) -> None:
        for bad_timeout in (0, -1, 601, True):
            with self.assertRaises(ValueError):
                team_mod.coordinate("Build widget", timeout=bad_timeout)

        for bad_workers in (0, -1, 33, True):
            with self.assertRaises(ValueError):
                team_mod.coordinate("Build widget", workers=bad_workers)

        min_res = team_mod.coordinate("Build widget", timeout=1, workers=1)
        self.assertEqual(min_res["status"], "preview")
        max_res = team_mod.coordinate("Build widget", timeout=600, workers=32)
        self.assertEqual(max_res["status"], "preview")

    def test_bool_flags_must_be_literal_bools(self) -> None:
        for bad_live in (1, 0, "true", None):
            with self.assertRaises(ValueError):
                team_mod.coordinate("Build widget", live=bad_live)  # type: ignore[arg-type]

        for bad_approved in (1, 0, "yes", None):
            with self.assertRaises(ValueError):
                team_mod.coordinate("Build widget", approved=bad_approved)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            team_mod.coordinate(
                "Build widget",
                live=True,
                approved="yes",  # type: ignore[arg-type]
            )

    def test_callback_blank_and_non_string_output_rejected(self) -> None:
        def blank_model(prompt: str) -> str:
            if "Role: planner" in prompt:
                return "   \n\t "
            return "ok"

        with patch.object(team_mod, "select", return_value=_build_plan()):
            blank_result = team_mod.coordinate(
                "Blank output test",
                live=True,
                approved=True,
                workers=2,
                model=blank_model,
            )

        self.assertEqual(blank_result["status"], "partial")
        blank_tasks = {task["role"]: task for task in blank_result["tasks"]}
        self.assertEqual(blank_tasks["planner"]["status"], "failed")
        self.assertEqual(blank_tasks["tester"]["status"], "completed")
        self.assertEqual(blank_tasks["builder"]["status"], "paused")
        self.assertEqual(blank_tasks["reviewer"]["status"], "paused")

        def non_string_model(prompt: str) -> Any:
            if "Role: planner" in prompt:
                return 12345
            return "ok"

        with patch.object(team_mod, "select", return_value=_build_plan()):
            non_str_result = team_mod.coordinate(
                "Non-string output test",
                live=True,
                approved=True,
                workers=2,
                model=non_string_model,
            )

        self.assertEqual(non_str_result["status"], "partial")
        non_str_tasks = {task["role"]: task for task in non_str_result["tasks"]}
        self.assertEqual(non_str_tasks["planner"]["status"], "failed")
        self.assertEqual(non_str_tasks["tester"]["status"], "completed")
        self.assertEqual(non_str_tasks["builder"]["status"], "paused")
        self.assertEqual(non_str_tasks["reviewer"]["status"], "paused")


class TestTeamCLI(unittest.TestCase):
    def test_cli_list_catalog(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = team_mod.main(["--list"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(
            payload["teams"],
            {name: list(roles) for name, roles in TEAMS.items()},
        )
        self.assertEqual(payload["roles"], ROLES)
        self.assertEqual(payload["skills"], SKILLS)

    def test_cli_preview_and_refusal_exit_codes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = team_mod.main(["Ship feature", "--team", "build", "--provider", "neon"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "preview")

        buf_refused = io.StringIO()
        with redirect_stdout(buf_refused):
            code_refused = team_mod.main(["Ship feature", "--live"])
        self.assertEqual(code_refused, 2)
        payload_refused = json.loads(buf_refused.getvalue())
        self.assertEqual(payload_refused["status"], "refused")

    def test_cli_live_without_approve_refuses_without_calling_model(self) -> None:
        buf = io.StringIO()
        with (
            patch.object(team_mod, "run_model") as mock_run_model,
            redirect_stdout(buf),
        ):
            code = team_mod.main(["Ship feature", "--live"])
        self.assertNotEqual(code, 0)
        mock_run_model.assert_not_called()
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "refused")

    def test_cli_partial_failure_returns_nonzero(self) -> None:
        def fake_run_model(provider: str, prompt: str, *, timeout: int) -> str:
            if "Role: planner" in prompt:
                raise RuntimeError("boom")
            return "ok"

        buf = io.StringIO()
        with (
            patch.object(team_mod, "select", return_value=_build_plan()),
            patch.object(team_mod, "run_model", side_effect=fake_run_model),
            redirect_stdout(buf),
        ):
            code = team_mod.main(
                [
                    "Ship feature",
                    "--team",
                    "build",
                    "--provider",
                    "neon",
                    "--live",
                    "--approve",
                    "--workers",
                    "2",
                    "--timeout",
                    "30",
                ]
            )
        self.assertEqual(code, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "partial")

    def test_cli_rejects_unknown_provider_and_out_of_range_limits(self) -> None:
        cases = [
            ["Ship feature", "--provider", "unknown-provider"],
            ["Ship feature", "--timeout", "0"],
            ["Ship feature", "--timeout", "601"],
            ["Ship feature", "--workers", "0"],
            ["Ship feature", "--workers", "33"],
        ]
        for argv in cases:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = team_mod.main(argv)
            self.assertEqual(code, 2, msg=f"expected exit 2 for {argv}")
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "error")


if __name__ == "__main__":
    unittest.main()
