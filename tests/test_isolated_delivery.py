"""Reviewed change -> isolated acceptance -> finalize -> local promotion, end to end.

Everything is a temporary fixture: models are stubbed and the only destination is
a bare repository in a temporary directory. ``Real*`` tests start an actual
sandbox and are skipped, with the reason, where the host cannot provide one: a
run with those tests skipped is not evidence that isolated delivery works.

Phase 2 records come from ``agency.change.verify_change``. Tests that alter one
say so; the records are unsigned, so altering them is always possible.
"""
import io
import json
import unittest
from unittest import mock

from agency import acceptance as acc
from agency import bundle, change, landing, promote
from agency import isolation as iso

if __package__:
    from .test_acceptance import commit, git, snapshot
    from .test_isolation import GREEN, UNAVAILABLE, IsolationCase
    from .test_promote import _reviewer
else:
    from test_acceptance import commit, git, snapshot
    from test_isolation import GREEN, UNAVAILABLE, IsolationCase
    from test_promote import _reviewer

TOPIC = "agency/isolated-fix"
RED = {**GREEN, "pkg/math_ops.py": "def add(a, b):\n    return a * b\n"}
# Passes only where Git history is hidden, so a pass shows the run was sandboxed.
SANDBOX_ONLY_TEST = (
    b"import os, unittest\n\n"
    b"class SandboxOnlyTests(unittest.TestCase):\n"
    b"    def test_git_history_is_hidden(self):\n"
    b"        self.assertEqual(os.listdir('.git'), [])\n"
)


def isolation_claim(digest):
    """What an isolated run records, as plain JSON, built from the current isolation API."""
    return json.loads(json.dumps(
        {"digest": digest, "policy": iso.POLICY, "checks": list(iso.CHECKS)}))


class DeliveryCase(IsolationCase):
    extra_files = {}

    def setUp(self):
        super().setUp()
        live = mock.patch.object(bundle.providers, "run_model",
                                 side_effect=AssertionError("no live model in tests"))
        live.start()
        self.addCleanup(live.stop)
        if self.extra_files:
            self.revision = commit(self.repo, self.extra_files)
        self.dest = self.base / "dest.git"
        git(self.base, "init", "--quiet", "--bare", "--template=", str(self.dest))
        git(self.repo, "push", "--quiet", str(self.dest), f"{self.revision}:refs/heads/main")
        self.refs = git(self.dest, "for-each-ref")
        self.patch_path = self.base / "change.patch"
        self.review_path = self.base / "review.json"
        self.receipt_path = self.base / "receipt.json"

    def review(self, replacements=GREEN):
        """Run the real phase 1 with stubbed models; return the values every later phase shares."""
        first = change.preview_change(
            repo=self.repo, revision=self.revision, generation="gen-1",
            file_paths=sorted(self.allowlist), request="Fix both helpers",
            provider="author-a", reviewer="reviewer-b", patch_output=self.patch_path,
            review_output=self.review_path,
            approve_review=True, test_timeout=30, reviewer_model=_reviewer,
            author_model=lambda _prompt: json.dumps(
                {"replacements": replacements, "summary": "fix"}))
        self.assertEqual(first["status"], "reviewed")
        return dict(
            revision=self.revision, generation="gen-1", author="author-a", reviewer="reviewer-b",
            reviewed_patch_sha256=first["reviewed_patch_sha256"],
            expected_applied_files_sha256=first["expected_applied_files_sha256"],
            approval_digest=first["approval_digest"], pre_test_review=first["review"])

    def isolation_digest(self):
        patch_text = self.patch_path.read_text(encoding="utf-8")
        return iso.preview(self.revision, patch_text, self.allowlist, timeout=30).digest

    def ordinary(self, shared, **overrides):
        return change.verify_change(**{
            **shared, "repo": self.repo, "patch_path": self.patch_path,
            "allowlist": self.allowlist, "approve_tests": True, "timeout": 30, **overrides})

    def isolated(self, shared, **overrides):
        """Run the real isolated phase 2 and return the record as saved on disk."""
        self.ordinary(shared, **{"isolated": True, "isolation_digest": self.isolation_digest(),
                                 "receipt_output": self.receipt_path, **overrides})
        return json.loads(self.receipt_path.read_text(encoding="utf-8"))

    def signoff(self, shared, tested, isolation_digest=None):
        """A post-test signoff naming this run's digests, and its isolation when there is one."""
        receipt = tested["receipt"]
        record = {
            "kind": "post_test_signoff", "decision": "accept", "author": "author-a",
            "provider": "reviewer-b", "revision": self.revision, "generation": "gen-1",
            "patch_sha256": shared["reviewed_patch_sha256"],
            "applied_files_sha256": shared["expected_applied_files_sha256"],
            "approval_digest": shared["approval_digest"],
            "tests_sha256": receipt.get("tests_sha256"),
            "results_sha256": receipt.get("results_sha256"),
        }
        if isolation_digest is not None:
            record["isolation_digest"] = isolation_digest
        return record

    def args(self, shared, tested, isolation_digest=None, **evidence_overrides):
        """Arguments for promotion; ``isolation_digest`` is what the caller approved."""
        evidence = dict(shared, test_receipt=tested,
                        review_result=self.signoff(shared, tested, isolation_digest),
                        active_reviewers=["reviewer-b"], tests_completed_at=100,
                        review_dispatched_at=110, review_decided_at=120)
        if isolation_digest is not None:
            evidence["isolation_digest"] = isolation_digest
        evidence.update(evidence_overrides)
        return dict(repo=self.repo, patch_path=self.patch_path, destination=str(self.dest),
                    topic_branch=TOPIC, evidence=evidence)

    def assert_refused(self, args, pattern):
        with self.assertRaisesRegex(promote.PromotionError, pattern):
            promote.preview_promotion(**args)
        self.assert_undelivered()

    def assert_undelivered(self):
        self.assertEqual(git(self.dest, "for-each-ref"), self.refs)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = change.main([str(item) for item in argv])
        return code, out.getvalue(), err.getvalue()

    def shared_cli(self, shared):
        return ["--revision", self.revision, "--generation", "gen-1", "--author", "author-a",
                "--reviewer", "reviewer-b", "--review-record", self.review_path,
                "--reviewed-patch-sha256", shared["reviewed_patch_sha256"],
                "--approval-digest", shared["approval_digest"]]

    def verify_cli(self, shared, *extra):
        allowed = [part for name in self.allowlist for part in ("--allow", name)]
        return self.run_cli("verify", *self.shared_cli(shared), "--repo", self.repo,
                            "--patch", self.patch_path, *allowed, "--approve-tests",
                            "--timeout", "30", "--receipt-output", self.receipt_path, *extra)


class HandoffTests(DeliveryCase):
    """Boundaries between the two paths; these need no sandbox."""

    def test_each_path_refuses_the_other_paths_approval(self):
        shared = self.review()
        digest = self.isolation_digest()
        refused = (
            {"approval_digest": digest},
            {"isolated": True, "isolation_digest": shared["approval_digest"]},
            {"isolated": True, "isolation_digest": digest, "approval_digest": digest},
        )
        with mock.patch.object(acc.ws, "workspace") as opened:
            for overrides in refused:
                with self.subTest(overrides=overrides), \
                        self.assertRaises(change.ChangeApprovalError):
                    self.ordinary(shared, **overrides)
            opened.assert_not_called()

    def test_isolated_mode_and_its_digest_are_only_accepted_together(self):
        shared = self.review()
        digest = self.isolation_digest()
        refused = (
            {"isolated": True},
            {"isolation_digest": digest},
            {"isolated": 1, "isolation_digest": digest},
            {"isolated": True, "isolation_digest": "not-a-digest"},
        )
        with mock.patch.object(acc.ws, "workspace") as opened:
            for overrides in refused:
                with self.subTest(overrides=overrides), \
                        self.assertRaises(change.ChangeApprovalError):
                    self.ordinary(shared, **overrides)
            for extra in (["--isolated"], ["--isolation-digest", digest]):
                with self.subTest(extra=extra):
                    self.assertEqual(self.verify_cli(shared, *extra)[0], 2)
            opened.assert_not_called()
        self.assertFalse(self.receipt_path.exists())

    def test_unavailable_isolation_never_falls_back_to_an_ordinary_run(self):
        shared = self.review()
        with mock.patch.object(iso, "_find_bwrap", side_effect=iso.IsolationUnavailable("none")), \
                mock.patch.object(acc.ws, "workspace") as opened:
            with self.assertRaises(iso.IsolationUnavailable):
                self.isolated(shared)
            code, out, _ = self.verify_cli(
                shared, "--isolated", "--isolation-digest", self.isolation_digest())
            opened.assert_not_called()
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(self.receipt_path.exists())

    def test_ordinary_run_is_promotable_and_reports_no_isolation(self):
        shared = self.review()
        tested = self.ordinary(shared)
        self.assertNotIn("isolation", tested)
        args = self.args(shared, tested)
        self.assertNotIn("isolation", change.finalize_change(**args["evidence"]))
        self.assertNotIn("isolation", promote.preview_promotion(**args))

    def test_false_isolation_claim_on_an_ordinary_run_is_refused(self):
        shared = self.review()
        tested = self.ordinary(shared)
        digest = self.isolation_digest()
        claims = {"isolation": isolation_claim(digest), "isolation_digest": digest,
                  "checks": list(iso.CHECKS)}
        for key, value in claims.items():
            claim = {key: value}
            with self.subTest(where="record", key=key):
                self.assert_refused(self.args(shared, {**tested, **claim}), "isolation")
            with self.subTest(where="receipt", key=key):
                inner = {**tested, "receipt": {**tested["receipt"], **claim}}
                self.assert_refused(self.args(shared, inner), "isolation")
        with self.subTest(where="signoff"):
            signoff = self.signoff(shared, tested, digest)
            self.assert_refused(self.args(shared, tested, review_result=signoff), "isolation")

    def test_ordinary_record_cannot_satisfy_an_isolation_approval(self):
        shared = self.review()
        tested = self.ordinary(shared)
        self.assert_refused(self.args(shared, tested, self.isolation_digest()),
                            "does not record an isolated run")

    def test_isolated_promotion_without_test_consent_is_refused(self):
        shared = self.review()
        digest = self.isolation_digest()
        claimed = {**self.ordinary(shared), "isolation": isolation_claim(digest)}
        args = self.args(shared, claimed, digest)
        approval = promote.preview_promotion(**args)["approval"]
        with mock.patch.object(iso, "verify") as rerun:
            with self.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
                promote.promote_change(approval=approval, **args)
            rerun.assert_not_called()
        self.assert_undelivered()

    def test_limit_a_completely_fabricated_unsigned_record_is_not_detected(self):
        """Records are checked for consistency, not authenticity.

        Someone who can rewrite the receipt and signoff, and supply the approved
        digest, can present an ordinary run as an isolated one. This records the
        documented limit; replace it if records become authenticated.
        """
        shared = self.review()
        digest = self.isolation_digest()
        forged = {**self.ordinary(shared), "isolation": isolation_claim(digest)}
        plan = promote.preview_promotion(**self.args(shared, forged, digest))
        self.assertEqual(plan["isolation"], isolation_claim(digest))


@unittest.skipIf(UNAVAILABLE, f"OS isolation unavailable: {UNAVAILABLE}")
class RealIsolatedDeliveryTests(DeliveryCase):
    extra_files = {"tests/test_sandbox.py": SANDBOX_ONLY_TEST}

    def test_reviewed_change_is_accepted_in_isolation_then_promoted(self):
        source = snapshot(self.repo)
        shared = self.review()
        with self.assertRaises(acc.TestFailureError):  # control: this suite needs the sandbox
            self.ordinary(shared)

        digest = self.isolation_digest()
        tested = self.isolated(shared)
        self.assertEqual(tested["isolation"], isolation_claim(digest))
        self.assertEqual(tested["receipt"]["tests_run"], 2)
        self.assertEqual(tested["receipt"]["digest"], shared["approval_digest"])

        args = self.args(shared, tested, digest)
        self.assertEqual(change.finalize_change(**args["evidence"])["isolation"],
                         tested["isolation"])
        plan = promote.preview_promotion(**args)
        self.assertEqual(plan["results_sha256"], tested["receipt"]["results_sha256"])
        self.assertEqual(plan["isolation"], tested["isolation"])
        bound = {key: value for key, value in plan.items() if key not in ("status", "approval")}
        self.assertEqual(plan["approval"], acc._canonical_json_sha256(bound))
        self.assert_undelivered()

        without = {key: value for key, value in bound.items() if key != "isolation"}
        with self.assertRaisesRegex(promote.PromotionError, "approval does not match"):
            promote.promote_change(
                approval=acc._canonical_json_sha256(without), approve_tests=True, **args)
        self.assert_undelivered()
        with self.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
            promote.promote_change(approval=plan["approval"], **args)
        self.assert_undelivered()

        result = promote.promote_change(approval=plan["approval"], approve_tests=True, **args)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["isolation"], tested["isolation"])
        delivered = result["commit"]
        self.assertTrue(landing.verify_branch(str(self.dest), TOPIC, delivered))
        self.assertTrue(landing.verify_branch(str(self.dest), "main", self.revision))
        self.assertEqual(git(self.dest, "rev-list", "--parents", "-n", "1", delivered),
                         f"{delivered} {self.revision}")
        self.assertEqual(
            git(self.dest, "diff-tree", "-r", "--name-only", self.revision, delivered).splitlines(),
            sorted(GREEN))
        for name, text in GREEN.items():
            self.assertEqual(git(self.dest, "show", f"{delivered}:{name}"), text.strip())
        self.assertEqual(snapshot(self.repo), source)

        with self.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
            promote.promote_change(approval=plan["approval"], **args)  # retries need consent too
        again = promote.promote_change(approval=plan["approval"], approve_tests=True, **args)
        self.assertEqual((again["status"], again["commit"]), ("already_delivered", delivered))

    def test_altered_or_incomplete_isolation_evidence_is_refused(self):
        shared = self.review()
        digest = self.isolation_digest()
        tested = self.isolated(shared)
        promote.preview_promotion(**self.args(shared, tested, digest))  # control: unaltered passes

        real = tested["isolation"]
        altered = {
            "policy": {**real, "policy": {**real["policy"], "network": "changed"}},
            "checks": {**real, "checks": real["checks"][:-1]},
            "digest": {**real, "digest": "0" * 64},
            "extra key": {**real, "note": "x"},
            "missing key": {key: value for key, value in real.items() if key != "checks"},
            "not a mapping": True,
        }
        for name, claim in altered.items():
            with self.subTest(altered=name):
                self.assert_refused(
                    self.args(shared, {**tested, "isolation": claim}, digest), "isolat")

        for name, signed in (("missing", None), ("different", "0" * 64)):
            with self.subTest(signoff=name):
                signoff = self.signoff(shared, tested, signed)
                self.assert_refused(
                    self.args(shared, tested, digest, review_result=signoff),
                    "signoff isolation_digest")

        with self.subTest("isolated record without an isolation approval"):
            self.assert_refused(self.args(shared, tested), "isolation")

        with self.subTest("acceptance receipt replaced by the isolated wrapper"):
            wrapper = {"acceptance": tested["receipt"], **real}
            self.assert_refused(self.args(shared, {**tested, "receipt": wrapper}, digest),
                                "tests_sha256")

        with self.subTest("policy changed since the run"):
            with mock.patch.object(iso, "POLICY", {**iso.POLICY, "network": "changed"}):
                self.assert_refused(self.args(shared, tested, digest), "isolation policy")

    def test_promotion_derives_the_isolation_digest_from_the_patch_again(self):
        shared = self.review()
        tested = self.isolated(shared)
        # Every record agrees on the wrong digest, so only the patch can expose it.
        wrong = "0" * 64
        agreed = {**tested, "isolation": {**tested["isolation"], "digest": wrong}}
        self.assert_refused(self.args(shared, agreed, wrong), "isolation digest")

    def test_reviewed_change_that_fails_in_isolation_leaves_nothing_to_promote(self):
        shared = self.review(RED)
        with self.assertRaises(acc.TestFailureError) as caught:
            self.isolated(shared)
        self.assertEqual(caught.exception.tests_run, 2)  # the suite ran; it was not a refusal
        self.assertFalse(self.receipt_path.exists())
        self.assert_undelivered()

    def test_command_line_verifies_in_isolation_and_finalizes(self):
        shared = self.review()
        digest = self.isolation_digest()
        code, _, err = self.verify_cli(shared, "--isolated", "--isolation-digest", digest)
        self.assertEqual((code, err), (0, ""))
        tested = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(tested["isolation"], isolation_claim(digest))

        signoff_path = self.base / "signoff.json"
        signoff_path.write_text(json.dumps(self.signoff(shared, tested, digest)), encoding="utf-8")
        finalize = ["finalize", *self.shared_cli(shared), "--active-reviewer", "reviewer-b",
                    "--receipt-record", self.receipt_path, "--signoff-record", signoff_path,
                    "--tests-completed-at", "100", "--review-dispatched-at", "110",
                    "--review-decided-at", "120"]
        code, out, err = self.run_cli(*finalize, "--isolation-digest", digest)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["isolation"], tested["isolation"])

        code, out, err = self.run_cli(*finalize)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("isolation", err)


if __name__ == "__main__":
    unittest.main()
