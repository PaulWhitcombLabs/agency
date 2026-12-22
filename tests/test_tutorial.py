"""End-to-end tests for the offline guided tutorial (agency.tutorial)."""
from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import socket
import subprocess
import unittest
from unittest.mock import patch
import urllib.request

from agency import tutorial


def _forbid(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("tutorial must not use subprocesses, network, or stdin")


class TutorialEndToEndTests(unittest.TestCase):
    def test_run_tutorial_end_to_end_and_deterministic_verification(self) -> None:
        with (
            patch.object(subprocess, "run", side_effect=_forbid),
            patch.object(subprocess, "Popen", side_effect=_forbid),
            patch.object(socket, "create_connection", side_effect=_forbid),
            patch.object(urllib.request, "urlopen", side_effect=_forbid),
            patch.object(builtins, "input", side_effect=_forbid),
        ):
            report = tutorial.run_tutorial()

        self.assertEqual(report["mode"], "offline-tutorial")
        self.assertEqual(report["provider"]["label"], "simulated-offline")
        self.assertTrue(report["provider"]["simulated"])
        self.assertFalse(report["provider"]["network"])
        self.assertFalse(report["provider"]["subprocess"])
        self.assertFalse(report["provider"]["persistent_state"])

        verification = report["verification"]
        self.assertTrue(verification["passed"])
        expected_checks = {
            "project_separation",
            "preview_sent_nothing",
            "initial_run_completed",
            "replay_reused_checkpoints",
            "memory_revised_with_history",
            "changed_result_after_revision",
            "other_project_unaffected",
            "simulated_provider_only",
        }
        self.assertEqual(set(verification["checks"]), expected_checks)
        self.assertTrue(all(verification["checks"].values()))

    def test_steps_cover_memory_separation_preview_replay_and_changed_result(self) -> None:
        report = tutorial.run_tutorial()
        steps = {step["id"]: step for step in report["steps"]}
        self.assertEqual(
            list(steps),
            ["memory", "preview", "initial_run", "replay", "revision_and_rerun"],
        )

        # Step 1: project memory & separation
        mem = steps["memory"]["data"]
        self.assertNotEqual(mem["primary_value"], mem["other_project_value"])
        self.assertIn("top of the form", mem["primary_value"])
        self.assertIn("sidebar", mem["other_project_value"])

        # Step 2: offline team preview
        prev = steps["preview"]["data"]
        self.assertEqual(prev["status"], "preview")
        self.assertFalse(prev["executed"])
        self.assertEqual(prev["provider_calls"], 0)
        self.assertEqual(prev["roles"], ["planner", "tester", "builder", "reviewer"])

        # Step 3: initial run
        v1 = steps["initial_run"]["data"]
        self.assertEqual(v1["status"], "completed")
        self.assertTrue(v1["executed"])
        self.assertEqual(v1["provider_calls"], 4)
        self.assertTrue(all(c == "sent" for c in v1["checkpoints"].values()))
        self.assertIn("top of the form", v1["builder_output"])

        # Step 4: replay from checkpoints
        rep = steps["replay"]["data"]
        self.assertEqual(rep["status"], "completed")
        self.assertEqual(rep["provider_calls"], 0)
        self.assertTrue(all(c == "reused" for c in rep["checkpoints"].values()))
        self.assertEqual(rep["builder_output"], v1["builder_output"])
        self.assertEqual(rep["digests"], v1["digests"])

        # Step 5: memory revision & changed result
        v2 = steps["revision_and_rerun"]["data"]
        self.assertEqual(v2["revision"], 2)
        self.assertEqual(len(v2["history"]), 2)
        self.assertEqual(v2["history"][0]["revision"], 1)
        self.assertEqual(v2["history"][1]["revision"], 2)
        self.assertTrue(v2["history"][1]["reason"])
        self.assertEqual(v2["other_project_value_after"], mem["other_project_value"])
        self.assertEqual(v2["status"], "completed")
        self.assertEqual(v2["provider_calls"], 4)
        self.assertIn("beside the Message field", v2["builder_output"])
        self.assertNotEqual(v2["builder_output"], v1["builder_output"])
        self.assertNotEqual(v2["digests"], v1["digests"])

    def test_no_persistent_state_left_in_working_directory(self) -> None:
        cwd = os.getcwd()
        before = set(os.listdir(cwd))
        tutorial.run_tutorial()
        after = set(os.listdir(cwd))
        self.assertEqual(before, after)

    def test_cli_json_view(self) -> None:
        out = io.StringIO()
        with (
            patch.object(builtins, "input", side_effect=_forbid),
            contextlib.redirect_stdout(out),
        ):
            code = tutorial.main(["--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "offline-tutorial")
        self.assertTrue(payload["verification"]["passed"])
        self.assertEqual(len(payload["steps"]), 5)

    def test_cli_text_view(self) -> None:
        out = io.StringIO()
        with (
            patch.object(builtins, "input", side_effect=_forbid),
            contextlib.redirect_stdout(out),
        ):
            code = tutorial.main([])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Agency Offline Guided Tutorial", text)
        self.assertIn("simulated-offline", text)
        self.assertIn("Project memory", text)
        self.assertIn("Team preview", text)
        self.assertIn("Replay", text)
        self.assertIn("beside the Message field", text)
        self.assertIn("PASS (8/8 checks)", text)


if __name__ == "__main__":
    unittest.main()
