"""One operator journey, from a watched Slack reply to a delivered local branch.

Each step consumes what the previous step returned or saved. A first supervised
run proposes a change that fails its real isolated tests. A thread reply becomes
an approved correction, the corrected run proposes a different change, and that
change is reviewed, tested in isolation and promoted to a temporary bare repository.

Synthetic: the Slack transport and workspace lookup, the role runner, the patch
reviewer's reply, the signoff and its timestamps. The runner is deterministic and
changes its proposal only when its prompt carries the approved instruction.
Real: the Agency modules called here, their ledgers, Git, the sandbox and the test
runs. Live model calls are blocked.

The journey is skipped, with the reason, where the host cannot provide the
sandbox; a skipped run is not evidence that the journey works.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import socket
import subprocess
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

from agency import (
    acceptance,
    adapt,
    change,
    dispatch,
    inbox,
    intake,
    landing,
    promote,
    steering,
    watch,
)

if __package__:
    from . import test_isolated_delivery as delivery
    from . import test_watch as slack_fixture
else:
    import test_isolated_delivery as delivery
    import test_watch as slack_fixture

PROJECT = "demo-project"
ROLE = "builder"
REQUEST = "Fix both helpers"
REPLY = "The label still has the wrong prefix. It should read ok, not done."
CORRECTED = delivery.GREEN
UNCORRECTED = {
    **CORRECTED,
    "pkg/format_ops.py": "def label(value):\n    return f'done:{value}'\n",
}
FIX = intake.Correction(
    project=PROJECT,
    role=ROLE,
    trigger="both helpers",
    instruction="Start every label with the ok: prefix.",
    required=("ok:{value}",),
    forbidden=("done:{value}",),
    reason="The label prefix was wrong in the first proposal.",
)
SCOPE = intake.IntakeScope(
    project=PROJECT,
    roles=frozenset({ROLE}),
    authors=frozenset({slack_fixture.SENDER}),
    destinations=frozenset({slack_fixture.CHANNEL}),
)


def _route(provider: str, *roles: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "host": "local",
        "roles": list(roles),
        "slots": 4,
        "used": 0,
        "available": True,
        "cost": 0,
    }


SPEC = {
    "request": REQUEST,
    "project": PROJECT,
    "team": "build",
    "routes": [
        _route("author-a", "planner", "tester", "builder"),
        _route("reviewer-b", "reviewer"),
    ],
    "entries": [],
}


@contextlib.contextmanager
def no_external_access() -> Iterator[None]:
    """Refuse sockets and subprocesses during the steps that need neither."""
    forbidden = AssertionError("external access is forbidden")
    with mock.patch.object(socket, "create_connection", side_effect=forbidden), \
            mock.patch.object(subprocess, "Popen", side_effect=forbidden):
        yield


class TeamRunner:
    """The builder returns a complete change proposal in the format agency.bundle parses."""

    def __init__(self) -> None:
        self.prompts: dict[str, str] = {}

    def __call__(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.prompts[role] = prompt
        if role != ROLE:
            return f"{role} finished"
        files = CORRECTED if FIX.instruction in prompt else UNCORRECTED
        return json.dumps({"replacements": files, "summary": "Fix both helpers"})


@unittest.skipIf(delivery.UNAVAILABLE, f"OS isolation unavailable: {delivery.UNAVAILABLE}")
class OperatorJourneyTests(delivery.DeliveryCase):
    # This extra test passes only inside the sandbox.
    extra_files = {"tests/test_sandbox.py": delivery.SANDBOX_ONLY_TEST}

    def setUp(self) -> None:
        super().setUp()
        self.ledger = self.base / "dispatch.sqlite3"
        self.rules_db = self.base / "steering.sqlite3"

    def _plan_digest(self, rules: dict[str, list[str]], run_id: str) -> str:
        with no_external_access():
            return adapt.preview(
                SPEC, steering_db=self.rules_db, rules=rules, run_id=run_id
            )["digest"]

    def _run_plan(
        self, rules: dict[str, list[str]], run_id: str, approval: str, runner: TeamRunner
    ) -> dict[str, Any]:
        with no_external_access():
            result = adapt.run(
                SPEC,
                steering_db=self.rules_db,
                rules=rules,
                run_id=run_id,
                approval=approval,
                state=self.base / f"{run_id}.json",
                capacity_db=self.base / "capacity.sqlite3",
                runner=runner,
                show_output=True,
            )
        self.assertEqual(result["status"], "completed")
        return result

    def _watch_reply(self) -> tuple[watch.QueuedEvent, inbox.InboxResult]:
        """Queue the reply with the real watcher, then read it again for review."""
        slack = slack_fixture.FakeSlack(slack_fixture._message(1, text=REPLY))
        access: dict[str, Any] = {
            "token": slack_fixture.TOKEN,
            "approve_read": True,
            "transport": slack,
        }

        def lookup(token: str, timeout: float, max_bytes: int) -> str:
            return slack_fixture.TEAM

        with no_external_access():
            (poll,) = watch.watch_thread(
                scope=watch.WatchScope(
                    slack_fixture.TEAM,
                    slack_fixture.CHANNEL,
                    slack_fixture.PARENT,
                    slack_fixture.SENDER,
                ),
                state_db=self.ledger,
                team_lookup=lookup,
                **access,
            )
            (queued,) = poll.queued
            self.assertEqual(watch.pending_events(self.ledger), [queued])
            review = dispatch.fetch_for_review(
                scope=queued.event,
                expected_team_id=slack_fixture.TEAM,
                team_lookup=lookup,
                **access,
            )
            # Intake accepts an InboxResult, not the ReviewPayload returned above.
            source = inbox.fetch_inbound_message(queued.event, **access)
        self.assertEqual(review.text, REPLY)
        self.assertEqual(review.text_sha256, queued.text_sha256)
        self.assertEqual(source.sha256, queued.text_sha256)
        return queued, source

    def _review_proposal(self, planned: dict[str, Any], label: str) -> dict[str, Any]:
        """Review the builder's exact output; return the shared values from the saved record."""
        self.patch_path = self.base / f"{label}.patch"
        self.review_path = self.base / f"{label}-review.json"
        roles = planned["roles"]
        first = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=sorted(self.allowlist),
            request=REQUEST,
            provider=roles[ROLE]["provider"],
            reviewer=roles["reviewer"]["provider"],
            patch_output=self.patch_path,
            review_output=self.review_path,
            approve_review=True,
            test_timeout=30,
            author_model=lambda _prompt: roles[ROLE]["output"],
            reviewer_model=delivery._reviewer,
        )
        self.assertEqual(first["status"], "reviewed")
        record = json.loads(self.review_path.read_text(encoding="utf-8"))
        shared = {
            key: record[key]
            for key in (
                "revision",
                "generation",
                "author",
                "reviewer",
                "reviewed_patch_sha256",
                "expected_applied_files_sha256",
                "approval_digest",
            )
        }
        return {**shared, "pre_test_review": record["review"]}

    def test_reply_corrects_the_plan_and_its_change_is_delivered(self) -> None:
        source_before = delivery.snapshot(self.repo)

        # 1. The first plan's own proposal is reviewed, then fails its real tests.
        before = TeamRunner()
        first = self._run_plan({}, "before", self._plan_digest({}, "before"), before)
        rejected = self._review_proposal(first, "before")
        rejected_isolation = self.isolation_digest()
        with self.assertRaises(acceptance.TestFailureError) as failure:
            self.isolated(rejected)
        self.assertEqual(failure.exception.tests_run, 2)  # the suite ran; it was not a refusal
        self.assertFalse(self.receipt_path.exists())
        self.assert_undelivered()

        # 2. The watched reply becomes a rule only with the digest of its preview.
        queued, source = self._watch_reply()
        shown = intake.preview(self.rules_db, source, FIX, scope=SCOPE)
        with self.assertRaises(intake.IntakeError):
            intake.apply(self.rules_db, source, FIX, scope=SCOPE, approval=queued.text_sha256)
        self.assertFalse(self.rules_db.exists())
        applied = intake.apply(self.rules_db, source, FIX, scope=SCOPE, approval=shown["digest"])
        self.assertEqual(applied["status"], "applied")
        selected = steering.select(self.rules_db, PROJECT, ROLE, REQUEST)
        self.assertEqual([rule["id"] for rule in selected], [applied["revision_id"]])
        self.assertFalse(steering.verify(selected, first["roles"][ROLE]["output"]))
        watch.dismiss_event(self.ledger, queued.event)
        self.assertEqual(watch.pending_events(self.ledger), [])

        # 3. The corrected plan needs its own approval; the uncorrected digest runs nothing.
        rules = {ROLE: [applied["revision_id"]]}
        after = TeamRunner()
        with self.assertRaises(adapt.supervise_mod.SuperviseError):
            self._run_plan(rules, "after", self._plan_digest({}, "after"), after)
        self.assertEqual(after.prompts, {})
        approval = self._plan_digest(rules, "after")
        planned = self._run_plan(rules, "after", approval, after)
        output = planned["roles"][ROLE]["output"]
        self.assertTrue(steering.verify(selected, output))
        self.assertIn(applied["revision_id"], after.prompts[ROLE])
        self.assertIn(output, after.prompts["reviewer"])
        for prompt in after.prompts.values():
            self.assertNotIn(REPLY, prompt)

        # Read the finished plan back from its ledger; no role runs again.
        idle = TeamRunner()
        saved = self._run_plan(rules, "after", approval, idle)
        self.assertEqual(idle.prompts, {})
        self.assertEqual(saved["roles"], planned["roles"])
        self.assertEqual(
            saved["roles"][ROLE]["output_sha256"],
            hashlib.sha256(output.encode("utf-8")).hexdigest(),
        )

        # 4. The saved proposal is reviewed and tested; the rejected change's approval is not reusable.
        shared = self._review_proposal(saved, "after")
        self.assertNotEqual(shared["reviewed_patch_sha256"], rejected["reviewed_patch_sha256"])
        with self.assertRaises(change.ChangeApprovalError):
            self.isolated(shared, isolation_digest=rejected_isolation)
        self.assertFalse(self.receipt_path.exists())
        isolation_digest = self.isolation_digest()
        tested = self.isolated(shared)
        self.assertEqual(tested["receipt"]["tests_run"], 2)
        self.assertEqual(tested["isolation"], delivery.isolation_claim(isolation_digest))

        # 5. Promotion needs the exact preview digest and separate consent to rerun the tests.
        args = {**self.args(shared, tested, isolation_digest), "require_isolation": True}
        preview = promote.preview_promotion(**args)
        with self.assertRaisesRegex(promote.PromotionError, "approval does not match"):
            promote.promote_change(approval=approval, approve_tests=True, **args)
        with self.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
            promote.promote_change(approval=preview["approval"], **args)
        self.assert_undelivered()
        result = promote.promote_change(approval=preview["approval"], approve_tests=True, **args)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["isolation_rerun_result"]["tests_run"], 2)

        # 6. The bare repository holds the builder's exact files on one new branch.
        delivered = result["commit"]
        self.assertTrue(landing.verify_branch(str(self.dest), delivery.TOPIC, delivered))
        self.assertTrue(landing.verify_branch(str(self.dest), "main", self.revision))
        self.assertEqual(
            delivery.git(self.dest, "rev-list", "--parents", "-n", "1", delivered),
            f"{delivered} {self.revision}",
        )
        proposal = json.loads(output)["replacements"]
        changed = delivery.git(
            self.dest, "diff-tree", "-r", "--name-only", self.revision, delivered
        )
        self.assertEqual(changed.splitlines(), sorted(proposal))
        for name, text in proposal.items():
            self.assertEqual(delivery.git(self.dest, "show", f"{delivered}:{name}"), text.strip())
        self.assertEqual(delivery.snapshot(self.repo), source_before)


if __name__ == "__main__":
    unittest.main()
