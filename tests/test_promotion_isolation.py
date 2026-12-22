"""Synthetic local-only tests for isolated promotion and fresh sandboxed re-verification.

Policy and refusal tests run everywhere. ``RealBwrap*`` tests start an actual
bubblewrap sandbox and are skipped, with the reason, where the host cannot
provide one.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from agency import acceptance, bundle, change, isolation, landing, promote

try:
    isolation.check()
    UNAVAILABLE = None
except isolation.IsolationUnavailable as error:
    UNAVAILABLE = str(error)

_FIXED = "def add(a, b):\n    return a + b\n"
_BROKEN = "def add(a, b):\n    return a - b - 1\n"
_TOPIC = "agency/fix-add"


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _make_author(math_body: str):
    def _author(_prompt: str) -> str:
        return json.dumps({
            "replacements": {
                "pkg/math_ops.py": math_body,
                "pkg/other.py": "VALUE = 2\n",
            },
            "summary": "fix",
        })
    return _author


def _reviewer(prompt: str) -> str:
    sha = prompt.split("patch_sha256:", 1)[1].split()[0]
    return json.dumps({"decision": "accept", "sha256": sha, "reason": "matches"})


def _forged_isolation_evidence(
    *,
    repo: Path,
    revision: str,
    patch_path: Path,
    files: list[str],
    math_body: str = _FIXED,
    tests_sha256: str | None = None,
) -> dict:
    """Create consistent unsigned records claiming isolation without running isolation.verify."""
    first = change.preview_change(
        repo=repo,
        revision=revision,
        generation="gen-1",
        file_paths=files,
        request="Fix add",
        provider="author-a",
        reviewer="reviewer-b",
        patch_output=patch_path,
        approve_review=True,
        author_model=_make_author(math_body),
        reviewer_model=_reviewer,
    )
    patch_text = patch_path.read_text(encoding="utf-8")
    iso_plan = isolation.preview(revision, patch_text, files)
    if tests_sha256 is None:
        tests_sha256 = acceptance._hash_tests_tree(repo)
    fake_results_sha = hashlib.sha256(b"forged-passing-results").hexdigest()
    receipt = {
        "actual_diff_sha256": first["reviewed_patch_sha256"],
        "allowlist": list(files),
        "applied_files_sha256": first["expected_applied_files_sha256"],
        "changed_files": list(files),
        "command": list(acceptance.CANONICAL_COMMAND),
        "digest": first["approval_digest"],
        "output_truncated": False,
        "patch_sha256": first["reviewed_patch_sha256"],
        "results_sha256": fake_results_sha,
        "returncode": 0,
        "revision": revision,
        "status": "passed",
        "tests_run": 1,
        "tests_sha256": tests_sha256,
        "timeout": acceptance.DEFAULT_TIMEOUT_SECONDS,
    }
    test_receipt = {
        "kind": "test_receipt",
        "status": "tests_passed",
        "generation": "gen-1",
        "revision": revision,
        "author": "author-a",
        "reviewer": "reviewer-b",
        "reviewed_patch_sha256": first["reviewed_patch_sha256"],
        "expected_applied_files_sha256": first["expected_applied_files_sha256"],
        "approval_digest": first["approval_digest"],
        "receipt": receipt,
        "isolation": {
            "digest": iso_plan.digest,
            "policy": json.loads(json.dumps(isolation.POLICY)),
            "checks": list(isolation.CHECKS),
        },
    }
    signoff = {
        "kind": "post_test_signoff",
        "decision": "accept",
        "author": "author-a",
        "provider": "reviewer-b",
        "revision": revision,
        "generation": "gen-1",
        "patch_sha256": first["reviewed_patch_sha256"],
        "applied_files_sha256": first["expected_applied_files_sha256"],
        "approval_digest": first["approval_digest"],
        "tests_sha256": tests_sha256,
        "results_sha256": fake_results_sha,
        "isolation_digest": iso_plan.digest,
    }
    return dict(
        revision=revision,
        generation="gen-1",
        author="author-a",
        reviewer="reviewer-b",
        reviewed_patch_sha256=first["reviewed_patch_sha256"],
        expected_applied_files_sha256=first["expected_applied_files_sha256"],
        approval_digest=first["approval_digest"],
        pre_test_review=first["review"],
        test_receipt=test_receipt,
        review_result=signoff,
        active_reviewers=["reviewer-b"],
        tests_completed_at=100,
        review_dispatched_at=110,
        review_decided_at=120,
        isolation_digest=iso_plan.digest,
    )


class _FixtureBase(unittest.TestCase):
    def setUp(self) -> None:
        live = mock.patch.object(
            bundle.providers, "run_model", side_effect=AssertionError("no live model in tests")
        )
        live.start()
        self.addCleanup(live.stop)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "--quiet", "--template=")
        _git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        files = {
            "pkg/__init__.py": "",
            "pkg/math_ops.py": "def add(a, b):\n    return a - b\n",
            "pkg/other.py": "VALUE = 1\n",
            "tests/__init__.py": "",
            "tests/test_pkg.py": (
                "import unittest\nfrom pkg.math_ops import add\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
            ),
        }
        for name, text in files.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "--quiet", "-m", "initial fixture")
        self.revision = _git(self.repo, "rev-parse", "HEAD")

        self.dest = self.base / "dest.git"
        _git(self.base, "init", "--quiet", "--bare", "--template=", str(self.dest))
        _git(self.repo, "push", "--quiet", str(self.dest), f"{self.revision}:refs/heads/main")
        self.files = ["pkg/math_ops.py", "pkg/other.py"]

    def _refs(self) -> str:
        return _git(self.dest, "for-each-ref")

    def _ordinary_evidence(self, patch_path: Path) -> dict:
        first = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=self.files,
            request="Fix add",
            provider="author-a",
            reviewer="reviewer-b",
            patch_output=patch_path,
            approve_review=True,
            author_model=_make_author(_FIXED),
            reviewer_model=_reviewer,
        )
        shared = dict(
            revision=self.revision,
            generation="gen-1",
            author="author-a",
            reviewer="reviewer-b",
            reviewed_patch_sha256=first["reviewed_patch_sha256"],
            expected_applied_files_sha256=first["expected_applied_files_sha256"],
            approval_digest=first["approval_digest"],
            pre_test_review=first["review"],
        )
        tested = change.verify_change(
            repo=self.repo,
            patch_path=patch_path,
            allowlist=self.files,
            approve_tests=True,
            **shared,
        )
        signoff = {
            "kind": "post_test_signoff",
            "decision": "accept",
            "author": "author-a",
            "provider": "reviewer-b",
            "revision": self.revision,
            "generation": "gen-1",
            "patch_sha256": first["reviewed_patch_sha256"],
            "applied_files_sha256": first["expected_applied_files_sha256"],
            "approval_digest": first["approval_digest"],
            "tests_sha256": tested["receipt"]["tests_sha256"],
            "results_sha256": tested["receipt"]["results_sha256"],
        }
        return dict(
            shared,
            test_receipt=tested,
            review_result=signoff,
            active_reviewers=["reviewer-b"],
            tests_completed_at=100,
            review_dispatched_at=110,
            review_decided_at=120,
        )


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class PromotionIsolationPolicyTests(_FixtureBase):
    def test_preview_never_runs_tests(self) -> None:
        patch_path = self.base / "iso.patch"
        evidence = _forged_isolation_evidence(
            repo=self.repo, revision=self.revision, patch_path=patch_path, files=self.files
        )
        before = self._refs()
        with mock.patch.object(isolation, "verify", side_effect=AssertionError("must not run")):
            plan = promote.preview_promotion(
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                require_isolation=True,
            )
        self.assertEqual(plan["status"], "preview")
        self.assertTrue(plan["isolation_rerun"])
        self.assertEqual(plan["isolation"]["digest"], evidence["isolation_digest"])
        self.assertEqual(self._refs(), before)

    def test_require_isolation_fails_closed_for_ordinary_records(self) -> None:
        patch_path = self.base / "ordinary.patch"
        evidence = self._ordinary_evidence(patch_path)
        ordinary_plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
        )
        before = self._refs()
        with self.assertRaises(promote.PromotionError):
            promote.preview_promotion(
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                require_isolation=True,
            )
        with self.assertRaises(promote.PromotionError):
            promote.promote_change(
                approval=ordinary_plan["approval"],
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                require_isolation=True,
            )
        self.assertEqual(self._refs(), before)

    def test_ordinary_promotion_unchanged_and_refuses_approve_tests(self) -> None:
        patch_path = self.base / "ordinary.patch"
        evidence = self._ordinary_evidence(patch_path)
        plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
        )
        self.assertNotIn("isolation", plan)
        self.assertNotIn("isolation_rerun", plan)
        with self.assertRaises(promote.PromotionError):
            promote.promote_change(
                approval=plan["approval"],
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                approve_tests=True,
            )
        with mock.patch.object(isolation, "verify", side_effect=AssertionError("must not run")):
            result = promote.promote_change(
                approval=plan["approval"],
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
            )
        self.assertEqual(result["status"], "delivered")
        self.assertNotIn("isolation", result)
        self.assertNotIn("isolation_rerun_result", result)

    def test_isolated_promotion_requires_explicit_approve_tests_bool(self) -> None:
        patch_path = self.base / "iso.patch"
        evidence = _forged_isolation_evidence(
            repo=self.repo, revision=self.revision, patch_path=patch_path, files=self.files
        )
        plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
        )
        before = self._refs()
        with mock.patch.object(isolation, "verify", side_effect=AssertionError("must not run")):
            for bad_consent in (False, 1, "yes", None):
                with self.subTest(approve_tests=bad_consent), \
                        self.assertRaises(promote.PromotionError):
                    promote.promote_change(
                        approval=plan["approval"],
                        repo=self.repo,
                        patch_path=patch_path,
                        destination=str(self.dest),
                        topic_branch=_TOPIC,
                        evidence=evidence,
                        approve_tests=bad_consent,
                    )
        self.assertEqual(self._refs(), before)

    def test_ordinary_approval_cannot_be_replayed_for_isolated_promotion(self) -> None:
        ord_patch = self.base / "ord.patch"
        ord_evidence = self._ordinary_evidence(ord_patch)
        ord_plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=ord_patch,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=ord_evidence,
        )
        iso_patch = self.base / "iso.patch"
        iso_evidence = _forged_isolation_evidence(
            repo=self.repo, revision=self.revision, patch_path=iso_patch, files=self.files
        )
        before = self._refs()
        with mock.patch.object(isolation, "verify", side_effect=AssertionError("must not run")):
            with self.assertRaises(promote.PromotionError):
                promote.promote_change(
                    approval=ord_plan["approval"],
                    repo=self.repo,
                    patch_path=iso_patch,
                    destination=str(self.dest),
                    topic_branch=_TOPIC,
                    evidence=iso_evidence,
                    approve_tests=True,
                )
        self.assertEqual(self._refs(), before)

    def test_rerun_unavailable_or_failed_never_pushes(self) -> None:
        patch_path = self.base / "iso.patch"
        evidence = _forged_isolation_evidence(
            repo=self.repo, revision=self.revision, patch_path=patch_path, files=self.files
        )
        plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
        )
        before = self._refs()
        for exc in (
            isolation.IsolationUnavailable("sandbox unavailable"),
            acceptance.TestFailureError("tests failed", returncode=1, tests_run=1, results_sha256="0" * 64),
        ):
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch.object(isolation, "verify", side_effect=exc), \
                    self.assertRaises(promote.PromotionError):
                promote.promote_change(
                    approval=plan["approval"],
                    repo=self.repo,
                    patch_path=patch_path,
                    destination=str(self.dest),
                    topic_branch=_TOPIC,
                    evidence=evidence,
                    approve_tests=True,
                )
        self.assertEqual(self._refs(), before)


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class PromotionRerunBindingTests(_FixtureBase):
    """What happens between a fresh verification and the write; the sandbox run is stubbed."""

    def setUp(self) -> None:
        super().setUp()
        patch_path = self.base / "iso.patch"
        evidence = _forged_isolation_evidence(
            repo=self.repo, revision=self.revision, patch_path=patch_path, files=self.files
        )
        self.args = dict(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
            require_isolation=True,
        )
        self.approval = promote.preview_promotion(**self.args)["approval"]
        recorded = evidence["test_receipt"]["receipt"]
        # Output hashes include timings, so a genuine rerun has a different results digest.
        self.fresh = isolation.IsolatedReceipt(
            digest=evidence["isolation_digest"],
            acceptance=acceptance.AcceptanceReceipt(**{
                **recorded,
                "allowlist": tuple(recorded["allowlist"]),
                "changed_files": tuple(recorded["changed_files"]),
                "command": tuple(recorded["command"]),
                "results_sha256": hashlib.sha256(b"fresh-results").hexdigest(),
            }),
            checks=isolation.CHECKS,
        )

    def _promote(self) -> dict:
        return promote.promote_change(approval=self.approval, approve_tests=True, **self.args)

    def _refused_without_push(self, pattern: str) -> None:
        with mock.patch.object(promote, "_push", wraps=promote._push) as push, \
                self.assertRaisesRegex(promote.PromotionError, pattern):
            self._promote()
        push.assert_not_called()
        self.assertNotIn(_TOPIC, self._refs())

    def _refused_when_changed_during_rerun(self, change_destination, pattern: str) -> None:
        def rerun(*_args, **_kwargs):
            change_destination()
            return self.fresh

        with mock.patch.object(isolation, "verify", side_effect=rerun) as verify, \
                mock.patch.object(promote, "_commit", wraps=promote._commit) as commit:
            self._refused_without_push(pattern)
        verify.assert_called_once()
        commit.assert_not_called()  # refused directly after the rerun

    def _move_base(self) -> None:
        moved = _git(self.repo, "commit-tree", f"{self.revision}^{{tree}}",
                     "-p", self.revision, "-m", "moved")
        _git(self.repo, "push", "--quiet", str(self.dest), f"{moved}:refs/heads/main")

    def _add_hook(self) -> None:
        # Inert: not executable, and only its presence matters.
        (self.dest / "hooks").mkdir()
        (self.dest / "hooks" / "pre-receive").write_text("", encoding="utf-8")

    def _change_config(self) -> None:
        _git(self.dest, "config", "--file", str(self.dest / "config"),
             "core.hooksPath", str(self.base / "absent"))

    def test_matching_rerun_delivers_and_reports_the_fresh_results(self) -> None:
        with mock.patch.object(isolation, "verify", return_value=self.fresh) as verify:
            result = self._promote()
        verify.assert_called_once()
        self.assertEqual(result["status"], "delivered")
        self.assertTrue(landing.verify_branch(str(self.dest), _TOPIC, result["commit"]))
        reported = result["isolation_rerun_result"]["results_sha256"]
        self.assertEqual(reported, self.fresh.acceptance.results_sha256)
        self.assertNotEqual(reported, result["results_sha256"])

    def test_mismatched_rerun_never_pushes(self) -> None:
        mismatched = [
            ("isolation digest", dataclasses.replace(self.fresh, digest="0" * 64),
             "digest does not match the approved isolation digest"),
            ("checks", dataclasses.replace(self.fresh, checks=isolation.CHECKS[:-1]),
             "checks do not match"),
        ]
        for field, value, pattern in (
            ("status", "failed", "did not pass"),
            ("returncode", 1, "did not pass"),
            ("tests_run", 0, "did not pass"),
            ("digest", "0" * 64, "result does not match"),
            ("revision", "0" * 40, "result does not match"),
            ("patch_sha256", "0" * 64, "result does not match"),
            ("actual_diff_sha256", "0" * 64, "result does not match"),
            ("applied_files_sha256", "0" * 64, "result does not match"),
            ("tests_sha256", "0" * 64, "result does not match"),
            ("allowlist", ("pkg/math_ops.py",), "result does not match"),
            ("changed_files", ("pkg/math_ops.py",), "result does not match"),
            ("timeout", self.fresh.acceptance.timeout + 1, "result does not match"),
        ):
            altered = dataclasses.replace(self.fresh.acceptance, **{field: value})
            mismatched.append(
                (f"acceptance {field}", dataclasses.replace(self.fresh, acceptance=altered), pattern))
        before = self._refs()
        for name, receipt, pattern in mismatched:
            with self.subTest(mismatched=name), \
                    mock.patch.object(isolation, "verify", return_value=receipt):
                self._refused_without_push(pattern)
        self.assertEqual(self._refs(), before)

    def test_base_moved_during_rerun_is_refused(self) -> None:
        self._refused_when_changed_during_rerun(self._move_base, "stale receipt")

    def test_hook_added_during_rerun_is_refused(self) -> None:
        self._refused_when_changed_during_rerun(self._add_hook, "destination has hooks")

    def test_config_changed_during_rerun_is_refused(self) -> None:
        self._refused_when_changed_during_rerun(
            self._change_config, "config key is not supported: core.hookspath")

    def test_base_moved_while_the_commit_is_built_is_refused(self) -> None:
        build = promote._commit

        def build_then_move(*args):
            commit = build(*args)
            self._move_base()
            return commit

        with mock.patch.object(isolation, "verify", return_value=self.fresh), \
                mock.patch.object(promote, "_commit", side_effect=build_then_move) as commit:
            self._refused_without_push("stale receipt")
        commit.assert_called_once()


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
@unittest.skipIf(UNAVAILABLE is not None, UNAVAILABLE or "")
class RealBwrapPromotionIsolationTests(_FixtureBase):
    def test_real_bwrap_isolated_promotion_reruns_and_delivers(self) -> None:
        patch_path = self.base / "iso.patch"
        first = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=self.files,
            request="Fix add",
            provider="author-a",
            reviewer="reviewer-b",
            patch_output=patch_path,
            approve_review=True,
            author_model=_make_author(_FIXED),
            reviewer_model=_reviewer,
        )
        iso_plan = isolation.preview(
            self.revision, patch_path.read_text(encoding="utf-8"), self.files
        )
        shared = dict(
            revision=self.revision,
            generation="gen-1",
            author="author-a",
            reviewer="reviewer-b",
            reviewed_patch_sha256=first["reviewed_patch_sha256"],
            expected_applied_files_sha256=first["expected_applied_files_sha256"],
            approval_digest=first["approval_digest"],
            pre_test_review=first["review"],
        )
        tested = change.verify_change(
            repo=self.repo,
            patch_path=patch_path,
            allowlist=self.files,
            approve_tests=True,
            isolated=True,
            isolation_digest=iso_plan.digest,
            **shared,
        )
        signoff = {
            "kind": "post_test_signoff",
            "decision": "accept",
            "author": "author-a",
            "provider": "reviewer-b",
            "revision": self.revision,
            "generation": "gen-1",
            "patch_sha256": first["reviewed_patch_sha256"],
            "applied_files_sha256": first["expected_applied_files_sha256"],
            "approval_digest": first["approval_digest"],
            "tests_sha256": tested["receipt"]["tests_sha256"],
            "results_sha256": tested["receipt"]["results_sha256"],
            "isolation_digest": iso_plan.digest,
        }
        evidence = dict(
            shared,
            test_receipt=tested,
            review_result=signoff,
            active_reviewers=["reviewer-b"],
            tests_completed_at=100,
            review_dispatched_at=110,
            review_decided_at=120,
            isolation_digest=iso_plan.digest,
        )
        plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
            require_isolation=True,
        )
        with mock.patch.object(isolation, "verify", wraps=isolation.verify) as spy:
            result = promote.promote_change(
                approval=plan["approval"],
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                approve_tests=True,
                require_isolation=True,
            )
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(result["status"], "delivered")
        self.assertTrue(landing.verify_branch(str(self.dest), _TOPIC, result["commit"]))
        rerun = result["isolation_rerun_result"]
        self.assertEqual(rerun["digest"], iso_plan.digest)
        self.assertEqual(rerun["checks"], list(isolation.CHECKS))
        self.assertEqual(rerun["tests_sha256"], tested["receipt"]["tests_sha256"])
        self.assertGreater(rerun["tests_run"], 0)

    def test_real_bwrap_forged_matching_records_with_failing_patch_never_push(self) -> None:
        patch_path = self.base / "forged.patch"
        evidence = _forged_isolation_evidence(
            repo=self.repo,
            revision=self.revision,
            patch_path=patch_path,
            files=self.files,
            math_body=_BROKEN,
        )
        # Preview checks consistency without running tests.
        plan = promote.preview_promotion(
            repo=self.repo,
            patch_path=patch_path,
            destination=str(self.dest),
            topic_branch=_TOPIC,
            evidence=evidence,
            require_isolation=True,
        )
        before = self._refs()
        with mock.patch.object(isolation, "verify", wraps=isolation.verify) as verify, \
                mock.patch.object(promote, "_push", wraps=promote._push) as push, \
                self.assertRaisesRegex(promote.PromotionError, "unittest failed with status 1") as caught:
            promote.promote_change(
                approval=plan["approval"],
                repo=self.repo,
                patch_path=patch_path,
                destination=str(self.dest),
                topic_branch=_TOPIC,
                evidence=evidence,
                approve_tests=True,
                require_isolation=True,
            )
        # The suite really ran and failed; this was not a refusal or an unavailable sandbox.
        failure = caught.exception.__cause__
        self.assertIsInstance(failure, acceptance.TestFailureError)
        self.assertEqual((failure.returncode, failure.tests_run, failure.timed_out), (1, 1, False))
        verify.assert_called_once()
        push.assert_not_called()
        self.assertEqual(self._refs(), before)


if __name__ == "__main__":
    unittest.main()
