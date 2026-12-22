import unittest

from agency import evidence as evidence_mod
from agency.acceptance import AcceptanceReceipt
from agency.evidence import acceptance_gate, gate

_REV = "a" * 40
_DIGEST = "1" * 64
_PATCH_SHA = "2" * 64
_TESTS_SHA = "3" * 64
_RESULTS_SHA = "4" * 64
_APPLIED_FILES_SHA = "5" * 64


def make_evidence(**overrides):
    evidence = {
        "generation": "gen-1",
        "revision": "rev-1",
        "author": "alice",
        "active_reviewers": ["bob", "carol"],
        "required_checks": ["unit", "lint"],
        "checks": [
            {
                "name": "unit",
                "status": "passed",
                "generation": "gen-1",
                "revision": "rev-1",
                "completed_at": 10,
            },
            {
                "name": "lint",
                "status": "passed",
                "generation": "gen-1",
                "revision": "rev-1",
                "completed_at": 12,
            },
        ],
        "review": {
            "reviewer": "bob",
            "generation": "gen-1",
            "revision": "rev-1",
            "dispatched_at": 15,
            "decided_at": 20,
            "verdict": "passed",
        },
    }
    evidence.update(overrides)
    return evidence


def make_receipt(**overrides):
    fields = {
        "status": "passed",
        "digest": _DIGEST,
        "revision": _REV,
        "patch_sha256": _PATCH_SHA,
        "actual_diff_sha256": _PATCH_SHA,
        "applied_files_sha256": _APPLIED_FILES_SHA,
        "tests_sha256": _TESTS_SHA,
        "results_sha256": _RESULTS_SHA,
        "allowlist": ("agency/evidence.py",),
        "changed_files": ("agency/evidence.py",),
        "command": ("python3", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"),
        "timeout": 60,
        "tests_run": 12,
        "returncode": 0,
        "output_truncated": False,
    }
    fields.update(overrides)
    return AcceptanceReceipt(**fields)


def make_review_result(**overrides):
    result = {
        "decision": "accept",
        "patch_sha256": _PATCH_SHA,
        "applied_files_sha256": _APPLIED_FILES_SHA,
        "tests_sha256": _TESTS_SHA,
        "results_sha256": _RESULTS_SHA,
        "approval_digest": _DIGEST,
        "provider": "bob",
        "reviewer": "bob",
        "revision": _REV,
        "generation": "gen-1",
    }
    result.update(overrides)
    return result


def call_acceptance_gate(**overrides):
    kwargs = {
        "generation": "gen-1",
        "revision": _REV,
        "author": "alice",
        "reviewer": "bob",
        "active_reviewers": ["bob", "carol"],
        "receipt": make_receipt(),
        "review_result": make_review_result(),
        "tests_completed_at": 10,
        "review_dispatched_at": 20,
        "review_decided_at": 30,
        "expected_applied_files_sha256": _APPLIED_FILES_SHA,
        "expected_approval_digest": _DIGEST,
    }
    kwargs.update(overrides)
    return acceptance_gate(**kwargs)


class TestAcceptanceGate(unittest.TestCase):
    def test_fabricated_final_gate_removed(self):
        self.assertFalse(hasattr(evidence_mod, "final_gate"))

    def test_positive_pass_with_receipt_dataclass(self):
        errors = acceptance_gate(
            generation="gen-1",
            revision=_REV,
            author="alice",
            reviewer="bob",
            active_reviewers=["bob", "carol"],
            receipt=make_receipt(),
            review_result=make_review_result(),
            tests_completed_at=100,
            review_dispatched_at=110,
            review_decided_at=120,
            expected_patch_sha256=_PATCH_SHA,
            expected_applied_files_sha256=_APPLIED_FILES_SHA,
            expected_approval_digest=_DIGEST,
        )
        self.assertEqual(errors, [])

    def test_positive_pass_with_receipt_dict(self):
        review = make_review_result()
        del review["reviewer"]
        errors = acceptance_gate(
            generation="gen-1",
            revision=_REV,
            author="alice",
            reviewer="bob",
            active_reviewers=["bob", "carol"],
            receipt=make_receipt().as_dict(),
            review_result=review,
            tests_completed_at=100.5,
            review_dispatched_at=101.0,
            review_decided_at=102.5,
            expected_applied_files_sha256=_APPLIED_FILES_SHA,
            expected_approval_digest=_DIGEST,
        )
        self.assertEqual(errors, [])

    def test_negative_actual_diff_digest_mismatch(self):
        receipt = make_receipt(actual_diff_sha256="9" * 64)
        errors = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=receipt,
        )
        self.assertTrue(any("actual_diff_sha256" in e for e in errors))

    def test_negative_review_patch_digest_mismatch(self):
        errors = call_acceptance_gate(
            active_reviewers=["bob"],
            review_result=make_review_result(patch_sha256="8" * 64),
        )
        self.assertTrue(any("review patch_sha256" in e for e in errors))

    def test_negative_expected_patch_digest_mismatch(self):
        errors = call_acceptance_gate(
            active_reviewers=["bob"],
            expected_patch_sha256="7" * 64,
        )
        self.assertTrue(any("expected_patch_sha256" in e for e in errors))

    def test_negative_missing_or_malformed_digests(self):
        receipt = make_receipt(digest="not-a-sha256")
        errors = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=receipt,
            review_result=make_review_result(patch_sha256=""),
        )
        self.assertTrue(any("digest" in e for e in errors))
        self.assertTrue(any("patch_sha256" in e for e in errors))

    def test_negative_missing_malformed_or_mismatched_applied_files_sha256(self):
        missing = make_receipt().as_dict()
        del missing["applied_files_sha256"]
        errors_missing = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=missing,
        )
        self.assertTrue(any("applied_files_sha256" in e for e in errors_missing))

        malformed = make_receipt(applied_files_sha256="not-a-sha256")
        errors_malformed = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=malformed,
        )
        self.assertTrue(any("applied_files_sha256" in e for e in errors_malformed))

        errors_expected = call_acceptance_gate(
            active_reviewers=["bob"],
            expected_applied_files_sha256="6" * 64,
        )
        self.assertTrue(any("expected_applied_files_sha256" in e for e in errors_expected))

        errors_review = call_acceptance_gate(
            active_reviewers=["bob"],
            review_result=make_review_result(applied_files_sha256="6" * 64),
        )
        self.assertTrue(any("review applied_files_sha256" in e for e in errors_review))

    def test_negative_missing_malformed_or_mismatched_results_and_tests_sha256(self):
        for field in ("tests_sha256", "results_sha256"):
            missing_review = make_review_result()
            del missing_review[field]
            errors_missing = call_acceptance_gate(
                active_reviewers=["bob"],
                review_result=missing_review,
            )
            self.assertTrue(
                any(f"review {field} is missing or malformed" in e for e in errors_missing),
                f"expected missing review {field} error, got {errors_missing}",
            )

            errors_malformed = call_acceptance_gate(
                active_reviewers=["bob"],
                review_result=make_review_result(**{field: "not-a-sha256"}),
            )
            self.assertTrue(
                any(f"review {field} is missing or malformed" in e for e in errors_malformed),
                f"expected malformed review {field} error, got {errors_malformed}",
            )

            errors_mismatch = call_acceptance_gate(
                active_reviewers=["bob"],
                review_result=make_review_result(**{field: "9" * 64}),
            )
            self.assertTrue(
                any(f"review {field} does not match receipt {field}" in e for e in errors_mismatch),
                f"expected mismatched review {field} error, got {errors_mismatch}",
            )

            missing_receipt = make_receipt().as_dict()
            del missing_receipt[field]
            errors_receipt_missing = call_acceptance_gate(
                active_reviewers=["bob"],
                receipt=missing_receipt,
            )
            self.assertTrue(
                any(f"acceptance receipt {field} is missing or malformed" in e for e in errors_receipt_missing),
                f"expected missing receipt {field} error, got {errors_receipt_missing}",
            )

            errors_receipt_malformed = call_acceptance_gate(
                active_reviewers=["bob"],
                receipt=make_receipt(**{field: "bad-sha"}),
            )
            self.assertTrue(
                any(f"acceptance receipt {field} is missing or malformed" in e for e in errors_receipt_malformed),
                f"expected malformed receipt {field} error, got {errors_receipt_malformed}",
            )

    def test_negative_tamper_required_review_fields_and_approval_digest(self):
        errors_expected_digest = call_acceptance_gate(
            expected_approval_digest="9" * 64,
        )
        self.assertTrue(any("expected_approval_digest" in e for e in errors_expected_digest))

        errors_malformed_expected = call_acceptance_gate(
            expected_approval_digest="bad-digest",
        )
        self.assertTrue(any("expected_approval_digest" in e for e in errors_malformed_expected))

        errors_review_approval = call_acceptance_gate(
            review_result=make_review_result(approval_digest="9" * 64),
        )
        self.assertTrue(any("review approval_digest" in e for e in errors_review_approval))

        for required_field in (
            "approval_digest",
            "applied_files_sha256",
            "patch_sha256",
            "tests_sha256",
            "results_sha256",
            "revision",
            "generation",
        ):
            tampered = make_review_result()
            del tampered[required_field]
            errors = call_acceptance_gate(review_result=tampered)
            self.assertTrue(
                any(required_field in e for e in errors),
                f"expected error mentioning {required_field}, got {errors}",
            )

        missing_actor = make_review_result()
        del missing_actor["provider"]
        del missing_actor["reviewer"]
        errors_actor = call_acceptance_gate(review_result=missing_actor)
        self.assertTrue(any("provider/reviewer" in e for e in errors_actor))

        tampered_provider = make_review_result(provider="carol")
        errors_provider = call_acceptance_gate(review_result=tampered_provider)
        self.assertTrue(any("review_result provider" in e for e in errors_provider))

        with self.assertRaises(TypeError):
            acceptance_gate(
                generation="gen-1",
                revision=_REV,
                author="alice",
                reviewer="bob",
                active_reviewers=["bob"],
                receipt=make_receipt(),
                review_result=make_review_result(),
                tests_completed_at=10,
                review_dispatched_at=20,
                review_decided_at=30,
                expected_applied_files_sha256=_APPLIED_FILES_SHA,
            )

        with self.assertRaises(TypeError):
            acceptance_gate(
                generation="gen-1",
                revision=_REV,
                author="alice",
                reviewer="bob",
                active_reviewers=["bob"],
                receipt=make_receipt(),
                review_result=make_review_result(),
                tests_completed_at=10,
                review_dispatched_at=20,
                review_decided_at=30,
                expected_approval_digest=_DIGEST,
            )

    def test_negative_stale_receipt_or_review_revision(self):
        stale_receipt = make_receipt(revision="b" * 40)
        errors_receipt = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=stale_receipt,
        )
        self.assertTrue(any("stale" in e for e in errors_receipt))

        errors_review = call_acceptance_gate(
            active_reviewers=["bob"],
            review_result=make_review_result(revision="c" * 40),
        )
        self.assertIn("stale review dispatch", errors_review)

    def test_negative_stale_review_generation(self):
        errors = call_acceptance_gate(
            generation="gen-2",
            active_reviewers=["bob"],
            review_result=make_review_result(generation="gen-1"),
        )
        self.assertIn("stale review dispatch", errors)

    def test_negative_zero_tests_or_failed_receipt(self):
        zero_tests = make_receipt(tests_run=0)
        errors_zero = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=zero_tests,
        )
        self.assertTrue(any("tests_run" in e for e in errors_zero))

        bool_tests = make_receipt().as_dict()
        bool_tests["tests_run"] = True
        errors_bool = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=bool_tests,
        )
        self.assertTrue(any("tests_run" in e for e in errors_bool))

        nonzero_rc = make_receipt(returncode=1)
        errors_rc = call_acceptance_gate(
            active_reviewers=["bob"],
            receipt=nonzero_rc,
        )
        self.assertTrue(any("returncode" in e for e in errors_rc))

    def test_negative_missing_same_or_mismatched_reviewer(self):
        with self.assertRaises(ValueError):
            call_acceptance_gate(
                reviewer="",
                active_reviewers=["bob"],
            )

        same_reviewer = call_acceptance_gate(
            author="alice",
            reviewer="alice",
            active_reviewers=["alice", "bob"],
            review_result=make_review_result(provider="alice", reviewer="alice"),
        )
        self.assertIn("reviewer is not independent and active", same_reviewer)

        case_same = call_acceptance_gate(
            author="Alice",
            reviewer=" alice ",
            active_reviewers=[" alice ", "bob"],
            review_result=make_review_result(provider=" alice ", reviewer=" alice "),
        )
        self.assertIn("reviewer is not independent and active", case_same)

        mismatched = call_acceptance_gate(
            reviewer="bob",
            active_reviewers=["bob", "carol"],
            review_result=make_review_result(reviewer="carol"),
        )
        self.assertTrue(any("review_result reviewer" in e for e in mismatched))

    def test_negative_review_rejected_and_timestamp_order(self):
        rejected = call_acceptance_gate(
            active_reviewers=["bob"],
            review_result=make_review_result(decision="reject"),
        )
        self.assertIn("review verdict is missing or not passed", rejected)

        early_dispatch = call_acceptance_gate(
            active_reviewers=["bob"],
            tests_completed_at=20,
            review_dispatched_at=20,
            review_decided_at=30,
        )
        self.assertIn("review dispatched before all checks passed", early_dispatch)

        early_decision = call_acceptance_gate(
            active_reviewers=["bob"],
            tests_completed_at=10,
            review_dispatched_at=20,
            review_decided_at=20,
        )
        self.assertIn("review decision must follow dispatch", early_decision)

        with self.assertRaises(ValueError):
            call_acceptance_gate(
                active_reviewers=["bob"],
                tests_completed_at=-1,
                review_dispatched_at=20,
                review_decided_at=30,
            )


class TestGateEvidence(unittest.TestCase):
    def test_gate_positive(self):
        self.assertEqual(gate(make_evidence()), [])

    def test_gate_failed_check(self):
        evidence = make_evidence()
        evidence["checks"][0]["status"] = "failed"
        errors = gate(evidence)
        self.assertTrue(any("failed, skipped or stale check" in e for e in errors))

    def test_gate_stale_check_revision(self):
        evidence = make_evidence()
        evidence["checks"][0]["revision"] = "rev-old"
        errors = gate(evidence)
        self.assertTrue(any("failed, skipped or stale check" in e for e in errors))

    def test_gate_stale_check_generation(self):
        evidence = make_evidence()
        evidence["checks"][1]["generation"] = "gen-old"
        errors = gate(evidence)
        self.assertTrue(any("failed, skipped or stale check" in e for e in errors))

    def test_gate_stale_review_dispatch(self):
        evidence = make_evidence()
        evidence["review"]["revision"] = "rev-old"
        errors = gate(evidence)
        self.assertIn("stale review dispatch", errors)

    def test_gate_non_independent_or_inactive_reviewer(self):
        same_author = make_evidence()
        same_author["active_reviewers"] = ["alice", "bob"]
        same_author["review"]["reviewer"] = "alice"
        self.assertIn("reviewer is not independent and active", gate(same_author))

        same_author_case_trim = make_evidence()
        same_author_case_trim["author"] = "Alice"
        same_author_case_trim["active_reviewers"] = [" alice ", "bob"]
        same_author_case_trim["review"]["reviewer"] = " alice "
        self.assertIn("reviewer is not independent and active", gate(same_author_case_trim))

        active_case_trim = make_evidence()
        active_case_trim["active_reviewers"] = ["Bob", "Carol"]
        active_case_trim["review"]["reviewer"] = " bob "
        self.assertEqual(gate(active_case_trim), [])

        inactive = make_evidence()
        inactive["review"]["reviewer"] = "dave"
        self.assertIn("reviewer is not independent and active", gate(inactive))

    def test_gate_review_order_and_verdict(self):
        early_dispatch = make_evidence()
        early_dispatch["review"]["dispatched_at"] = 12
        self.assertIn("review dispatched before all checks passed", gate(early_dispatch))

        rejected = make_evidence()
        rejected["review"]["verdict"] = "failed"
        self.assertIn("review verdict is missing or not passed", gate(rejected))

        early_decision = make_evidence()
        early_decision["review"]["decided_at"] = 15
        self.assertIn("review decision must follow dispatch", gate(early_decision))


if __name__ == "__main__":
    unittest.main()
