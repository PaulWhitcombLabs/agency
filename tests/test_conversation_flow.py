"""Offline journey: a watched Slack reply becomes an approved rule that changes a later plan.

Uses the real watch, dispatch, inbox, intake, steering and adapt APIs. Slack is
replaced only at its transport and workspace-lookup seams, and the team run uses
a deterministic local runner instead of a model provider.
"""

from __future__ import annotations

import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agency import adapt, dispatch, inbox, intake, steering, watch

try:
    from . import test_watch as slack_fixture
except ImportError:  # discovery started inside tests/
    import test_watch as slack_fixture

PROJECT = "demo-project"
ROLE = "planner"
DEPENDENT = "builder"
REPLY = "Please put the hint beside the field, not at the top."
OLD_PLAN = "Plan: hint at top of the page"
NEW_PLAN = "Plan: hint beside the field"

SPEC = {
    "request": "Update the blank field hint",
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
FIX = intake.Correction(
    project=PROJECT,
    role=ROLE,
    trigger="field hint",
    instruction="Place the hint beside the field.",
    required=("beside the field",),
    forbidden=("top of the page",),
    reason="Keep feedback next to the field.",
)
SCOPE = intake.IntakeScope(
    project=PROJECT,
    roles=frozenset({ROLE}),
    authors=frozenset({slack_fixture.SENDER}),
    destinations=frozenset({slack_fixture.CHANNEL}),
)


class LocalRunner:
    """Planner follows the approved instruction only when its prompt contains it."""

    def __init__(self) -> None:
        self.prompts: dict[str, str] = {}

    def __call__(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.prompts[role] = prompt
        if role != ROLE:
            return f"{role} finished"
        return NEW_PLAN if FIX.instruction in prompt else OLD_PLAN


class ConversationFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-conversation-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / "dispatch.sqlite3"
        self.rules_db = self.root / "steering.sqlite3"
        self.slack = slack_fixture.FakeSlack(slack_fixture._message(1, text=REPLY))

        forbidden = AssertionError("external access is forbidden")
        for target, name in ((socket, "create_connection"), (subprocess, "Popen")):
            guard = patch.object(target, name, side_effect=forbidden)
            guard.start()
            self.addCleanup(guard.stop)

    def _lookup(self, token: str, timeout: float, max_bytes: int) -> str:
        return slack_fixture.TEAM

    def _poll(self) -> tuple[watch.QueuedEvent, ...]:
        (result,) = watch.watch_thread(
            scope=watch.WatchScope(
                slack_fixture.TEAM,
                slack_fixture.CHANNEL,
                slack_fixture.PARENT,
                slack_fixture.SENDER,
            ),
            token=slack_fixture.TOKEN,
            state_db=self.ledger,
            approve_read=True,
            transport=self.slack,
            team_lookup=self._lookup,
        )
        return result.queued

    def _read(self, event: inbox.InboxScope) -> inbox.InboxResult:
        """Workspace-checked review, then the InboxResult that intake accepts."""
        review = dispatch.fetch_for_review(
            scope=event,
            token=slack_fixture.TOKEN,
            approve_read=True,
            expected_team_id=slack_fixture.TEAM,
            transport=self.slack,
            team_lookup=self._lookup,
        )
        source = inbox.fetch_inbound_message(
            event, slack_fixture.TOKEN, transport=self.slack, approve_read=True
        )
        self.assertEqual(source.sha256, review.text_sha256)
        return source

    def _preview(self, source: object, fix: intake.Correction = FIX) -> dict[str, Any]:
        return intake.preview(self.rules_db, source, fix, scope=SCOPE)

    def _apply(
        self, source: object, approval: str, fix: intake.Correction = FIX
    ) -> dict[str, Any]:
        return intake.apply(self.rules_db, source, fix, scope=SCOPE, approval=approval)

    def _plan_digest(self, rules: dict[str, list[str]], run_id: str) -> str:
        return adapt.preview(
            SPEC, steering_db=self.rules_db, rules=rules, run_id=run_id
        )["digest"]

    def _run(
        self, rules: dict[str, list[str]], run_id: str, approval: str, runner: LocalRunner
    ) -> dict[str, Any]:
        return adapt.run(
            SPEC,
            steering_db=self.rules_db,
            rules=rules,
            run_id=run_id,
            approval=approval,
            state=self.root / f"{run_id}.json",
            capacity_db=self.root / "capacity.sqlite3",
            runner=runner,
            show_output=True,
        )

    def _assert_no_rule(self) -> None:
        self.assertEqual(steering.history(self.rules_db, PROJECT, ROLE), [])
        self.assertFalse(self.rules_db.exists())

    def test_approved_reply_changes_a_later_plan(self) -> None:
        before = LocalRunner()
        baseline = self._run({}, "before", self._plan_digest({}, "before"), before)
        self.assertEqual(baseline["roles"][ROLE]["output"], OLD_PLAN)
        unsteered = self._plan_digest({}, "after")

        (queued,) = self._poll()
        self.assertEqual(watch.pending_events(self.ledger), [queued])
        source = self._read(queued.event)
        self.assertEqual(source.sha256, queued.text_sha256)
        shown = self._preview(source)
        self._assert_no_rule()
        applied = self._apply(source, shown["digest"])
        self.assertEqual(applied["status"], "applied")

        # Intake leaves the queue alone, so the operator closes the event.
        self.assertEqual(watch.pending_events(self.ledger), [queued])
        watch.dismiss_event(self.ledger, queued.event)
        self.assertEqual(watch.pending_events(self.ledger), [])

        # Recording alone changes nothing; the operator must select the revision.
        self.assertEqual(self._plan_digest({}, "after"), unsteered)
        rules = {ROLE: [applied["revision_id"]]}
        steered = self._plan_digest(rules, "after")
        self.assertNotEqual(steered, unsteered)

        after = LocalRunner()
        with self.assertRaises(adapt.supervise_mod.SuperviseError):
            self._run(rules, "after", unsteered, after)
        self.assertEqual(after.prompts, {})

        result = self._run(rules, "after", steered, after)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["roles"][ROLE]["output"], NEW_PLAN)
        self.assertIn(OLD_PLAN, before.prompts[DEPENDENT])
        self.assertIn(NEW_PLAN, after.prompts[DEPENDENT])
        self.assertNotIn(FIX.instruction, after.prompts[DEPENDENT])
        for prompt in after.prompts.values():
            self.assertNotIn(REPLY, prompt)

    def test_replaying_every_step_adds_nothing(self) -> None:
        (queued,) = self._poll()
        source = self._read(queued.event)
        approval = self._preview(source)["digest"]
        applied = self._apply(source, approval)
        watch.dismiss_event(self.ledger, queued.event)
        rules = {ROLE: [applied["revision_id"]]}
        plan = self._plan_digest(rules, "after")
        first = self._run(rules, "after", plan, LocalRunner())

        self.assertEqual(self._poll(), ())
        self.assertEqual(watch.pending_events(self.ledger), [])
        again = self._apply(self._read(queued.event), approval)
        self.assertEqual(again["status"], "already_applied")
        self.assertEqual(again["revision_id"], applied["revision_id"])
        self.assertEqual(len(steering.history(self.rules_db, PROJECT, ROLE)), 1)

        idle = LocalRunner()
        self.assertEqual(self._plan_digest(rules, "after"), plan)
        replayed = self._run(rules, "after", plan, idle)
        self.assertEqual(idle.prompts, {})
        self.assertEqual(replayed["status"], "completed")
        self.assertEqual(replayed["roles"][ROLE]["output"], first["roles"][ROLE]["output"])

    def test_unapproved_reply_cannot_change_a_plan(self) -> None:
        (queued,) = self._poll()
        source = self._read(queued.event)
        self._preview(source)
        for approval in ("", "0" * 64, queued.text_sha256):
            with self.subTest(approval=approval), self.assertRaises(intake.IntakeError):
                self._apply(source, approval)
        self._assert_no_rule()
        with self.assertRaises(adapt.AdaptError):
            self._plan_digest({ROLE: ["rev-000001-v1"]}, "after")
        self.assertEqual(watch.pending_events(self.ledger), [queued])

    def test_reply_changed_after_queueing_cannot_use_the_old_approval(self) -> None:
        (queued,) = self._poll()
        approval = self._preview(self._read(queued.event))["digest"]

        self.slack.messages[0]["text"] = "Please remove the hint."
        changed = self._read(queued.event)
        self.assertNotEqual(changed.sha256, queued.text_sha256)
        with self.assertRaises(intake.IntakeError):
            self._apply(changed, approval)

        self.slack.messages[0]["edited"] = {
            "user": slack_fixture.SENDER,
            "ts": slack_fixture._ts(2),
        }
        with self.assertRaises(dispatch.DispatchError):
            self._read(queued.event)
        self._assert_no_rule()

    def test_other_author_is_neither_queued_nor_accepted_by_intake(self) -> None:
        other = slack_fixture.OTHER_SENDER
        self.slack.messages = [slack_fixture._message(1, text=REPLY, user=other)]
        self.assertEqual(self._poll(), ())
        self.assertEqual(watch.pending_events(self.ledger), [])

        source = self._read(
            inbox.InboxScope(
                slack_fixture.CHANNEL, slack_fixture.PARENT, slack_fixture._ts(1), other
            )
        )
        with self.assertRaises(intake.IntakeError):
            self._preview(source)
        self._assert_no_rule()

    def test_second_reply_supersedes_the_rule_and_stales_the_earlier_plan(self) -> None:
        (queued,) = self._poll()
        source = self._read(queued.event)
        approval = self._preview(source)["digest"]
        first = self._apply(source, approval)
        old_rules = {ROLE: [first["revision_id"]]}
        old_plan = self._plan_digest(old_rules, "after")

        self.slack.messages.append(
            slack_fixture._message(2, text="Under the field is better.")
        )
        (later,) = self._poll()
        newer = intake.Correction(
            project=PROJECT,
            role=ROLE,
            trigger=FIX.trigger,
            instruction="Place the hint under the field.",
            required=("under the field",),
            forbidden=FIX.forbidden,
            reason="Follow the later reply.",
        )
        reply = self._read(later.event)
        second = self._apply(reply, self._preview(reply, newer)["digest"], newer)
        self.assertEqual(second["supersedes"], first["revision_id"])

        # Replaying the first approval must not bring the older rule back.
        self.assertFalse(self._apply(source, approval)["active"])
        runner = LocalRunner()
        with self.assertRaises(adapt.AdaptError):
            self._run(old_rules, "after", old_plan, runner)
        self.assertEqual(runner.prompts, {})
        new_plan = self._plan_digest({ROLE: [second["revision_id"]]}, "after")
        self.assertNotEqual(new_plan, old_plan)


if __name__ == "__main__":
    unittest.main()
