"""Offline check of the learn-from-steering guidance for a local reply correction.

``test_conversation_flow`` covers the watched Slack journey. This covers the
local reply event path and what the guidance asks for around it: the old output
fails the new check, a later call behaves differently, and an unrelated task
behaves exactly as before.
"""

from __future__ import annotations

import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agency import adapt, intake, steering
from agency.messages import Message

PROJECT = "demo-project"
ROLE = "planner"
MATCHING = "Write a migration plan for the orders table"
UNRELATED = "Write a changelog entry"
OLD_PLAN = "Add the column, then backfill."
NEW_PLAN = "Add the column, then backfill. Rollback: drop the column."

REPLY = Message(
    "reply",
    "event-2",
    "planning",
    "lead",
    "This plan is missing rollback steps again. Always include them.",
    "task-2",
)
SCOPE = intake.IntakeScope(
    project=PROJECT,
    roles=frozenset({ROLE}),
    authors=frozenset({"lead"}),
    destinations=frozenset({"planning"}),
)
FIX = intake.Correction(
    project=PROJECT,
    role=ROLE,
    trigger="migration plan",
    instruction="End each migration plan with a 'Rollback:' section listing the steps.",
    required=("Rollback:",),
    forbidden=(),
    reason="Rollback steps were missing on two separate tasks.",
)


def _spec(request: str) -> dict[str, Any]:
    return {
        "request": request,
        "project": PROJECT,
        "team": "build",
        "routes": [
            {
                "provider": "local-sim",
                "host": "local",
                "roles": ["planner", "builder", "tester", "reviewer"],
                "slots": 4,
                "used": 0,
                "available": True,
                "cost": 0,
            }
        ],
        "entries": [],
    }


class LocalRunner:
    """Planner adds rollback steps only when its prompt carries the instruction."""

    def __init__(self) -> None:
        self.prompts: dict[str, str] = {}

    def __call__(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.prompts[role] = prompt
        if role != ROLE:
            return f"{role} finished"
        return NEW_PLAN if FIX.instruction in prompt else OLD_PLAN


class CorrectionJourneyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-correction-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "steering.sqlite3"

        forbidden = AssertionError("external access is forbidden")
        for target, name in ((socket, "create_connection"), (subprocess, "Popen")):
            guard = patch.object(target, name, side_effect=forbidden)
            guard.start()
            self.addCleanup(guard.stop)

    def _digest(self, request: str, rules: dict[str, list[str]], run_id: str) -> str:
        return adapt.preview(
            _spec(request), steering_db=self.db, rules=rules, run_id=run_id
        )["digest"]

    def _run(
        self,
        request: str,
        rules: dict[str, list[str]],
        run_id: str,
        approval: str,
        *,
        state: str,
    ) -> tuple[dict[str, Any], LocalRunner]:
        runner = LocalRunner()
        result = adapt.run(
            _spec(request),
            steering_db=self.db,
            rules=rules,
            run_id=run_id,
            approval=approval,
            state=self.root / f"{state}.json",
            capacity_db=self.root / f"{state}-capacity.sqlite3",
            runner=runner,
            show_output=True,
        )
        self.assertEqual(result["status"], "completed")
        return result, runner

    def _plan(
        self, request: str, rules: dict[str, list[str]], run_id: str, *, state: str
    ) -> tuple[str, LocalRunner]:
        approval = self._digest(request, rules, run_id)
        result, runner = self._run(request, rules, run_id, approval, state=state)
        return result["roles"][ROLE]["output"], runner

    def _apply(self, approval: str) -> dict[str, Any]:
        return intake.apply(self.db, REPLY, FIX, scope=SCOPE, approval=approval)

    def test_rejected_consent_leaves_the_next_call_unchanged(self) -> None:
        shown = intake.preview(self.db, REPLY, FIX, scope=SCOPE)
        for approval in ("", "0" * 64, shown["content_digest"]):
            with self.subTest(approval=approval), self.assertRaises(intake.IntakeError):
                self._apply(approval)

        self.assertEqual(steering.history(self.db, PROJECT, ROLE), [])
        self.assertFalse(self.db.exists())
        output, runner = self._plan(MATCHING, {}, "later", state="later")
        self.assertEqual(output, OLD_PLAN)
        self.assertNotIn(FIX.instruction, runner.prompts[ROLE])

    def test_approved_correction_changes_only_matching_work(self) -> None:
        old_output, _ = self._plan(MATCHING, {}, "before", state="before")
        self.assertEqual(old_output, OLD_PLAN)
        other_output, other = self._plan(UNRELATED, {}, "other", state="other-before")

        shown = intake.preview(self.db, REPLY, FIX, scope=SCOPE)
        revision = self._apply(shown["digest"])["revision_id"]

        # verify() passes an empty rule list, so confirm selection first.
        selected = steering.select(self.db, PROJECT, ROLE, MATCHING)
        self.assertEqual([rule["id"] for rule in selected], [revision])
        self.assertFalse(steering.verify(selected, old_output))

        rules = {ROLE: [revision]}
        approval = self._digest(MATCHING, rules, "after")
        result, after = self._run(MATCHING, rules, "after", approval, state="after")
        new_output = result["roles"][ROLE]["output"]
        self.assertEqual(new_output, NEW_PLAN)
        self.assertTrue(steering.verify(selected, new_output))
        self.assertIn(FIX.instruction, after.prompts[ROLE])
        self.assertNotIn(REPLY.payload, after.prompts[ROLE])

        self.assertEqual(steering.select(self.db, PROJECT, ROLE, UNRELATED), [])
        with self.assertRaises(adapt.AdaptError):
            self._digest(UNRELATED, rules, "other")
        again_output, again = self._plan(UNRELATED, {}, "other", state="other-after")
        self.assertEqual(again_output, other_output)
        self.assertEqual(again.prompts, other.prompts)

        replay = self._apply(shown["digest"])
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(replay["revision_id"], revision)
        self.assertEqual(len(steering.history(self.db, PROJECT, ROLE)), 1)
        self.assertEqual(self._digest(MATCHING, rules, "after"), approval)
        replayed, idle = self._run(MATCHING, rules, "after", approval, state="after")
        self.assertEqual(idle.prompts, {})
        self.assertEqual(replayed["roles"][ROLE]["output"], NEW_PLAN)


if __name__ == "__main__":
    unittest.main()
