"""Isolation claims on delivery records must be refused, never carried or ignored.

Written ahead of isolation binding in ``finalize_change`` and promotion: the
refusal tests are expected to fail until it exists. Controls show that the same
record without the claim is accepted, so a refusal can only come from the claim.

Fixtures are those of the existing isolated delivery tests. ``Real*`` tests need
a working sandbox and are skipped, with the reason, where there is none.

No test here expects an isolation claim to be accepted: there is no documented
way to submit one yet.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # also importable as tests.<module>

from agency import change, promote  # noqa: E402
from agency import isolation as iso  # noqa: E402
from test_acceptance import git  # noqa: E402
from test_isolated_delivery import SANDBOX_ONLY_TEST, DeliveryCase  # noqa: E402
from test_isolation import UNAVAILABLE  # noqa: E402

PLACES = ("record", "receipt", "both")


def attach(tested, claim, place):
    """Return a copy of a phase 2 record with ``claim`` added where ``place`` says."""
    changed = dict(tested, receipt=dict(tested["receipt"]))
    if place in ("record", "both"):
        changed.update(claim)
    if place in ("receipt", "both"):
        # The receipt has its own ``digest``. Overwriting it would be refused as an
        # ordinary digest mismatch and hide whether the claim itself was noticed.
        changed["receipt"].update(
            {key: value for key, value in claim.items() if key not in changed["receipt"]
             or key.endswith("_sha256")})
    return changed


def tampered(claim):
    """Altered forms of a complete ``checks``/``digest``/``isolation`` claim."""
    return {
        "missing_check": {**claim, "checks": claim["checks"][1:]},
        "no_checks": {**claim, "checks": []},
        "weaker_policy": {**claim, "isolation": {**claim["isolation"], "network": "host"}},
        "old_policy": {**claim, "isolation": {**claim["isolation"], "version": 0}},
        "wrong_digest": {**claim, "digest": "0" * 64},
        "bare_flag": {"isolation": True},
    }


def tampered_isolation(proof):
    """Altered forms of a ``verify_change`` ``isolation`` record."""
    return {
        "missing_check": {"isolation": {**proof, "checks": proof["checks"][1:]}},
        "no_checks": {"isolation": {**proof, "checks": []}},
        "weaker_policy": {"isolation": {**proof, "policy": {**proof["policy"], "network": "host"}}},
        "old_policy": {"isolation": {**proof, "policy": {**proof["policy"], "version": 0}}},
        "wrong_digest": {"isolation": {**proof, "digest": "0" * 64}},
        "bare_flag": {"isolation": True},
    }


class ClaimCase(DeliveryCase):
    def assert_refused_at_finalize(self, shared, tested, claims, isolation_digest=None):
        change.finalize_change(**self.args(shared, tested, isolation_digest)["evidence"])  # control
        for name, claim in claims.items():
            for place in PLACES:
                evidence = self.args(
                    shared, attach(tested, claim, place), isolation_digest)["evidence"]
                with self.subTest(claim=name, place=place), self.assertRaises(change.ChangeError):
                    change.finalize_change(**evidence)

    def assert_refused_at_promotion(self, shared, tested, claims, isolation_digest=None):
        # Isolated runs need test consent, so a refusal must not come from omitting it.
        consent = {} if isolation_digest is None else {"approve_tests": True}
        for name, claim in claims.items():
            branch = "agency/claim-" + name.replace("_", "-")
            honest = dict(self.args(shared, tested, isolation_digest), topic_branch=branch)
            approval = promote.preview_promotion(**honest)["approval"]  # control
            claimed = dict(
                self.args(shared, attach(tested, claim, "both"), isolation_digest),
                topic_branch=branch)
            with self.subTest(claim=name, step="preview"), self.assertRaises(promote.PromotionError):
                promote.preview_promotion(**claimed)
            # An approval given for the honest record must not deliver the claiming one.
            with self.subTest(claim=name, step="promote"):
                with self.assertRaises(promote.PromotionError):
                    promote.promote_change(approval=approval, **consent, **claimed)
                self.assertEqual(git(self.dest, "for-each-ref", f"refs/heads/{branch}"), "")


class OrdinaryRunClaimTests(ClaimCase):
    """An ordinary run dressed up as an isolated one; needs no sandbox."""

    def claims(self, shared):
        plan = iso.preview(self.revision, self.patch_path.read_text(encoding="utf-8"),
                           self.allowlist, timeout=30)
        # Everything here is public or computable offline, so it proves no sandbox run.
        forged = {"checks": list(iso.CHECKS), "digest": plan.digest, "isolation": iso.POLICY}
        return {"complete_forgery": forged, **tampered(forged)}

    def test_finalize_refuses_an_ordinary_record_claiming_isolation(self):
        shared = self.review()
        tested = self.ordinary(shared)
        self.assert_refused_at_finalize(shared, tested, self.claims(shared))

    def test_promotion_refuses_an_ordinary_record_claiming_isolation(self):
        shared = self.review()
        tested = self.ordinary(shared)
        self.assert_refused_at_promotion(shared, tested, self.claims(shared))
        self.assert_undelivered()


@unittest.skipIf(UNAVAILABLE, f"OS isolation unavailable: {UNAVAILABLE}")
class RealIsolationProofTests(ClaimCase):
    extra_files = {"tests/test_sandbox.py": SANDBOX_ONLY_TEST}

    def genuine(self):
        """A real sandboxed run: the shared approvals, its phase 2 record and its digest."""
        shared = self.review()
        tested = self.isolated(shared)
        self.assertEqual(tested["isolation"]["checks"], list(iso.CHECKS))
        return shared, tested, tested["isolation"]["digest"]

    def test_receipt_from_a_genuine_isolated_run_is_accepted(self):
        shared, tested, digest = self.genuine()
        args = self.args(shared, tested, digest)
        finalized = change.finalize_change(**args["evidence"])
        self.assertEqual(finalized["status"], "passed")
        self.assertEqual(finalized["isolation"], tested["isolation"])
        plan = promote.preview_promotion(**args)
        self.assertEqual(plan["isolation"], tested["isolation"])
        self.assert_undelivered()
        with self.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
            promote.promote_change(approval=plan["approval"], **args)
        self.assert_undelivered()
        delivered = promote.promote_change(approval=plan["approval"], approve_tests=True, **args)
        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(delivered["isolation"], tested["isolation"])

    def test_receipt_digests_altered_after_signoff_are_refused(self):
        shared, tested, digest = self.genuine()
        args = self.args(shared, tested, digest)
        approval = promote.preview_promotion(**args)["approval"]
        for key in ("tests_sha256", "results_sha256"):
            altered = attach(tested, {key: "0" * 64}, "receipt")
            evidence = dict(args["evidence"], test_receipt=altered)  # signoff stays genuine
            with self.subTest(key=key):
                with self.assertRaises(change.ChangeError):
                    change.finalize_change(**evidence)
                with self.assertRaises(promote.PromotionError):
                    promote.promote_change(
                        approval=approval, approve_tests=True, **dict(args, evidence=evidence))
        self.assert_undelivered()

    def test_tampered_proof_from_a_genuine_run_is_refused_at_finalize(self):
        shared, tested, digest = self.genuine()
        self.assert_refused_at_finalize(
            shared, tested, tampered_isolation(tested["isolation"]), digest)

    def test_tampered_proof_from_a_genuine_run_is_refused_at_promotion(self):
        shared, tested, digest = self.genuine()
        self.assert_refused_at_promotion(
            shared, tested, tampered_isolation(tested["isolation"]), digest)
        self.assert_undelivered()


if __name__ == "__main__":
    unittest.main()
