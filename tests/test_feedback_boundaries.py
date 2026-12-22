"""Independent negative integration tests for agency.steering and agency.adapt boundaries."""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agency import adapt, steering
from agency import supervise as supervise_mod
from agency.adapt import AdaptError
from agency.supervise import SuperviseError

PROJECT = "boundary-proj"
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


def _make_spec(request: str = "Build a small feature", project: str = PROJECT) -> dict:
    return {
        "request": request,
        "project": project,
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


class RecordingRunner:
    """Synthetic callback recording every dispatched role and returning scripted text."""

    def __init__(self, responses: dict[str, str] | None = None, default: str = "ok") -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.calls: list[str] = []
        self.prompts: dict[str, str] = {}

    def __call__(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.calls.append(role)
        self.prompts[role] = prompt
        return self.responses.get(role, f"{role} {self.default}")


class BoundaryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "steering.db"
        self.spec = _make_spec()

        workers = supervise_mod.preview(self.spec, run_id="probe")["assembled"]["workers"]
        self.workers = workers
        self.roles = [str(w["role"]) for w in workers]
        self.selected = next(
            str(w["role"])
            for w in workers
            if any(str(w["role"]) in x["depends"] for x in workers)
        )
        self.other_role = next(r for r in self.roles if r != self.selected)
        self.transitive_downstream = self._find_downstream(self.selected)

        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("STEERING_ACTOR", None)

    def _find_downstream(self, root_role: str) -> list[str]:
        blocked: set[str] = set()
        changed = True
        while changed:
            changed = False
            for w in self.workers:
                role = str(w["role"])
                if role in blocked or role == root_role:
                    continue
                deps = {str(d) for d in w["depends"]}
                if root_role in deps or (deps & blocked):
                    blocked.add(role)
                    changed = True
        return sorted(blocked)

    def record(
        self,
        *,
        db: Path | None = None,
        project: str = PROJECT,
        role: str | None = None,
        trigger: str = "*",
        instruction: str = "Include TOKEN-ALPHA in your output.",
        required: list[str] | None = None,
        forbidden: list[str] | None = None,
        reason: str = "boundary-test",
        approve: bool = True,
    ) -> str:
        return steering.record(
            db or self.db,
            project,
            role or self.selected,
            trigger,
            instruction,
            ["TOKEN-ALPHA"] if required is None else required,
            ["FORBID-X"] if forbidden is None else forbidden,
            reason,
            approve=approve,
        )

    def run_paths(self, name: str) -> tuple[Path, Path]:
        return self.tmp / f"{name}-state.json", self.tmp / f"{name}-cap.db"


class PathModeAndSymlinkBoundaryTests(BoundaryTestBase):
    def test_adapt_rejects_symlink_db_without_modifying_target_or_dispatching(self) -> None:
        rid = self.record()
        before_bytes = self.db.read_bytes()
        before_mode = stat.S_IMODE(os.lstat(self.db).st_mode) if os.name == "posix" else None

        link_db = self.tmp / "steering-link.db"
        os.symlink(self.db, link_db)
        state, cap = self.run_paths("sym")
        runner = RecordingRunner()

        with self.assertRaises(AdaptError):
            adapt.preview(
                self.spec,
                steering_db=link_db,
                rules={self.selected: [rid]},
                run_id="sym",
            )
        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=link_db,
                rules={self.selected: [rid]},
                run_id="sym",
                approval="a" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        self.assertTrue(os.path.islink(link_db))
        self.assertEqual(os.readlink(link_db), str(self.db))
        self.assertEqual(self.db.read_bytes(), before_bytes)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.lstat(self.db).st_mode), before_mode)
        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())

    def test_permissive_mode_rejected_and_mode_and_bytes_unchanged(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX file permissions required")
        rid = self.record()
        digest = adapt.preview(
            self.spec,
            steering_db=self.db,
            rules={self.selected: [rid]},
            run_id="perm",
        )["digest"]
        before_bytes = self.db.read_bytes()

        os.chmod(self.db, 0o640)
        try:
            state, cap = self.run_paths("perm")
            runner = RecordingRunner()
            with self.assertRaises(AdaptError):
                adapt.run(
                    self.spec,
                    steering_db=self.db,
                    rules={self.selected: [rid]},
                    run_id="perm",
                    approval=digest,
                    state=state,
                    capacity_db=cap,
                    runner=runner,
                )
            with self.assertRaises(ValueError):
                steering.record(
                    self.db,
                    PROJECT,
                    self.selected,
                    "extra",
                    "Extra instruction.",
                    ["TOKEN-EXTRA"],
                    [],
                    "should fail",
                    approve=True,
                )

            self.assertEqual(stat.S_IMODE(os.lstat(self.db).st_mode), 0o640)
            self.assertEqual(self.db.read_bytes(), before_bytes)
            self.assertEqual(runner.calls, [])
            self.assertFalse(state.exists())
            self.assertFalse(cap.exists())
        finally:
            os.chmod(self.db, 0o600)

    def test_symlink_parent_dir_rejected_without_creating_db(self) -> None:
        real_dir = self.tmp / "real-dir"
        real_dir.mkdir(mode=0o700)
        link_dir = self.tmp / "link-dir"
        os.symlink(real_dir, link_dir)
        target_via_link = link_dir / "nested.db"

        with self.assertRaises(ValueError):
            self.record(db=target_via_link)

        self.assertTrue(os.path.islink(link_dir))
        self.assertFalse((real_dir / "nested.db").exists())


class RoleScopeBoundaryTests(BoundaryTestBase):
    def test_run_rejects_cross_role_and_nonmatching_trigger_before_dispatch(self) -> None:
        rid_selected = self.record(role=self.selected, trigger="*")
        rid_other = self.record(role=self.other_role, trigger="*")
        rid_mismatch = self.record(
            role=self.selected,
            trigger="unrelated-topic",
            instruction="Include TOKEN-UNRELATED.",
            required=["TOKEN-UNRELATED"],
            forbidden=[],
        )

        runner = RecordingRunner()
        state, cap = self.run_paths("scope")

        # Mixed selection: one valid role and one cross-role revision must fail all dispatch.
        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules={self.selected: [rid_selected], self.other_role: [rid_selected]},
                run_id="scope",
                approval="b" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        # Cross-role rule on the selected role fails before dispatch.
        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules={self.selected: [rid_other]},
                run_id="scope",
                approval="b" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        # Non-matching trigger on the right role fails before dispatch.
        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules={self.selected: [rid_mismatch]},
                run_id="scope",
                approval="b" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())

    def test_invalid_scope_names_do_not_mutate_existing_store(self) -> None:
        rid = self.record()
        for bad_scope in ("../escape", "bad\\role", " ", "role\x00name"):
            with self.assertRaises(ValueError):
                self.record(role=bad_scope)
            with self.assertRaises(ValueError):
                self.record(project=bad_scope)
        hist = steering.history(self.db, PROJECT, self.selected)
        self.assertEqual([h["id"] for h in hist], [rid])


class CurrentInstructionApprovalTests(BoundaryTestBase):
    def test_unapproved_record_leaves_existing_active_rule_intact(self) -> None:
        rid = self.record()
        for bad_approve in (False, "true", [True]):
            with self.assertRaises(PermissionError):
                steering.record(
                    self.db,
                    PROJECT,
                    self.selected,
                    "*",
                    "Replacement instruction.",
                    ["TOKEN-NEW"],
                    [],
                    "unauthorized",
                    approve=bad_approve,  # type: ignore[arg-type]
                )
        active = steering.select(self.db, PROJECT, self.selected, self.spec["request"])
        self.assertEqual([r["id"] for r in active], [rid])

    def test_blank_or_cross_run_id_approval_rejected_before_dispatch(self) -> None:
        rid = self.record()
        rules = {self.selected: [rid]}
        other_digest = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="run-one"
        )["digest"]

        runner = RecordingRunner()
        state, cap = self.run_paths("appr")
        for bad_approval in ("", "   ", other_digest):
            with self.assertRaises(SuperviseError):
                adapt.run(
                    self.spec,
                    steering_db=self.db,
                    rules=rules,
                    run_id="run-two",
                    approval=bad_approval,
                    state=state,
                    capacity_db=cap,
                    runner=runner,
                )
        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())


class ChangedRevisionInvalidationTests(BoundaryTestBase):
    def test_request_change_or_selection_order_change_invalidates_approval(self) -> None:
        rid_wild = self.record(trigger="*", required=["TOKEN-ALPHA"], forbidden=["FORBID-X"])
        rid_feat = self.record(
            trigger="small feature",
            instruction="Include TOKEN-BETA in your output.",
            required=["TOKEN-BETA"],
            forbidden=[],
        )

        rules_ab = {self.selected: [rid_wild, rid_feat]}
        rules_ba = {self.selected: [rid_feat, rid_wild]}
        digest_ab = adapt.preview(
            self.spec, steering_db=self.db, rules=rules_ab, run_id="inv"
        )["digest"]

        runner = RecordingRunner()
        state, cap = self.run_paths("inv")

        # Reordering selected revisions invalidates the approval digest.
        with self.assertRaises(SuperviseError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules=rules_ba,
                run_id="inv",
                approval=digest_ab,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        # Changing the request invalidates the approval digest even when rules still match.
        changed_spec = _make_spec(request="Build a small feature with extra logging")
        with self.assertRaises(SuperviseError):
            adapt.run(
                changed_spec,
                steering_db=self.db,
                rules=rules_ab,
                run_id="inv",
                approval=digest_ab,
                state=state,
                capacity_db=cap,
                runner=runner,
            )

        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())

    def test_in_place_db_instruction_mutation_invalidates_approval_before_dispatch(self) -> None:
        rid = self.record()
        rules = {self.selected: [rid]}
        digest = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="tamper"
        )["digest"]

        # Simulate out-of-band instruction edit without changing rev_id.
        conn = sqlite3.connect(str(self.db))
        try:
            with conn:
                conn.execute(
                    "UPDATE steering_revisions SET instruction = ? WHERE rev_id = ?",
                    ("Altered instruction with TOKEN-ALPHA.", rid),
                )
        finally:
            conn.close()

        runner = RecordingRunner()
        state, cap = self.run_paths("tamper")
        with self.assertRaises(SuperviseError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules=rules,
                run_id="tamper",
                approval=digest,
                state=state,
                capacity_db=cap,
                runner=runner,
            )
        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())


class StaleAndMissingRuleBoundaryTests(BoundaryTestBase):
    def test_missing_db_and_missing_revision_fail_before_dispatch_without_creating_files(
        self,
    ) -> None:
        missing_db = self.tmp / "does-not-exist.db"
        state, cap = self.run_paths("missing")
        runner = RecordingRunner()

        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=missing_db,
                rules={self.selected: ["rev-000001-v1"]},
                run_id="missing",
                approval="c" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )
        self.assertFalse(missing_db.exists())
        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())

    def test_stale_revision_mixed_with_active_revision_fails_before_dispatch(self) -> None:
        rid_old = self.record(trigger="small feature", instruction="Old v1.")
        rid_new = self.record(trigger="small feature", instruction="New v2.")
        state, cap = self.run_paths("mixed-stale")
        runner = RecordingRunner()

        with self.assertRaises(AdaptError):
            adapt.run(
                self.spec,
                steering_db=self.db,
                rules={self.selected: [rid_new, rid_old]},
                run_id="mixed-stale",
                approval="d" * 64,
                state=state,
                capacity_db=cap,
                runner=runner,
            )
        self.assertEqual(runner.calls, [])
        self.assertFalse(state.exists())
        self.assertFalse(cap.exists())


class ConflictingRulesBoundaryTests(BoundaryTestBase):
    def test_reverse_and_substring_conflicts_rejected_without_corrupting_active_rules(
        self,
    ) -> None:
        rid_base = self.record(
            trigger="*",
            instruction="Never output FORBID-X.",
            required=[],
            forbidden=["FORBID-X"],
        )

        # Reverse cross-trigger conflict: existing forbids FORBID-X, new requires a superstring.
        with self.assertRaises(ValueError):
            self.record(
                trigger="small feature",
                instruction="Require superstring.",
                required=["prefix-forbid-x-suffix"],
                forbidden=[],
            )

        # Single-rule substring conflict.
        with self.assertRaises(ValueError):
            self.record(
                trigger="small feature",
                instruction="Contradictory fragments.",
                required=["TOKEN-ALPHA"],
                forbidden=["alpha"],
            )

        # Empty required and forbidden fragments must fail.
        with self.assertRaises(ValueError):
            self.record(
                trigger="small feature",
                instruction="No enforceable fragments.",
                required=[],
                forbidden=[],
            )

        # Prior active rule remains intact and usable in adapt.preview.
        prev = adapt.preview(
            self.spec,
            steering_db=self.db,
            rules={self.selected: [rid_base]},
            run_id="after-conflict",
        )
        self.assertEqual(
            [r["id"] for r in prev["steering"]["roles"][self.selected]],
            [rid_base],
        )


class OutputFailureBlocksDependentsTests(BoundaryTestBase):
    def test_forbidden_fragment_despite_required_blocks_all_downstream_jobs(self) -> None:
        rid = self.record(
            required=["TOKEN-ALPHA"],
            forbidden=["FORBID-X"],
        )
        rules = {self.selected: [rid]}
        digest = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="forbid-gate"
        )["digest"]

        # Output includes required token AND forbidden token (different case).
        runner = RecordingRunner(
            responses={self.selected: "TOKEN-ALPHA present but also forbid-x leaked"}
        )
        state, cap = self.run_paths("forbid-gate")
        result = adapt.run(
            self.spec,
            steering_db=self.db,
            rules=rules,
            run_id="forbid-gate",
            approval=digest,
            state=state,
            capacity_db=cap,
            runner=runner,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["roles"][self.selected]["status"], "policy_failed")
        self.assertTrue(self.transitive_downstream)
        for dep in self.transitive_downstream:
            self.assertEqual(result["roles"][dep]["status"], "blocked")
            self.assertNotIn(dep, runner.calls)

    def test_partial_compliance_across_two_rules_blocks_downstream_jobs(self) -> None:
        rid_a = self.record(
            trigger="*",
            instruction="Include TOKEN-ALPHA.",
            required=["TOKEN-ALPHA"],
            forbidden=[],
        )
        rid_b = self.record(
            trigger="small feature",
            instruction="Include TOKEN-BETA.",
            required=["TOKEN-BETA"],
            forbidden=[],
        )
        rules = {self.selected: [rid_a, rid_b]}
        digest = adapt.preview(
            self.spec, steering_db=self.db, rules=rules, run_id="multi-rule-gate"
        )["digest"]

        # Satisfies rid_a but misses rid_b.
        runner = RecordingRunner(responses={self.selected: "Only TOKEN-ALPHA here"})
        state, cap = self.run_paths("multi-rule-gate")
        result = adapt.run(
            self.spec,
            steering_db=self.db,
            rules=rules,
            run_id="multi-rule-gate",
            approval=digest,
            state=state,
            capacity_db=cap,
            runner=runner,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["roles"][self.selected]["status"], "policy_failed")
        for dep in self.transitive_downstream:
            self.assertEqual(result["roles"][dep]["status"], "blocked")
            self.assertNotIn(dep, runner.calls)


if __name__ == "__main__":
    unittest.main()
