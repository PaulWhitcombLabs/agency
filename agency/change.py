"""Paired review-and-acceptance workflow CLI reusing bundle, acceptance, and evidence.

Phase 1 (``preview``):
    Runs ``agency.bundle.develop_many`` (preview by default; with
    ``--approve-review`` executes the author/reviewer pass and saves the
    whole-patch file), then runs ``agency.acceptance.preview`` offline to bind
    the original revision, allowlist, timeout, and reviewed whole-patch SHA-256
    into an exact ``approval_digest`` alongside the independently computed
    ``expected_applied_files_sha256``. Never executes tests. With
    ``--replacement FILE=PATH`` for every file, local candidates replace the
    author call and ``--provider`` is only the operator's author label.

Phase 2 (``verify``):
    Requires the explicit ``reviewed_patch_sha256``, independent
    ``expected_applied_files_sha256``, exact ``approval_digest``, explicit
    ``approve_tests=True``, independent ``author`` != ``reviewer``, and the
    pre-test patch review record. Verifies all digest bindings, executes
    ``agency.acceptance.verify`` exactly once in a disposable workspace
    clone, and returns (optionally saves) a ``test_receipt`` record holding
    the real ``AcceptanceReceipt``. A post-test signoff supplied to this
    phase is refused before anything runs: a signoff that exists before the
    test run is not evidence of a later review.

Phase 3 (``finalize``):
    Never executes tests. Requires the ``test_receipt`` record from phase 2,
    the same approvals and pre-test review record, a separate post-test
    signoff ``review_result`` whose ``tests_sha256`` and ``results_sha256``
    equal the values in the actual receipt, and caller-supplied external
    timestamps, then passes the receipt and signoff to
    ``agency.evidence.acceptance_gate``. A signoff without those digests, or
    with digests from a different run, is refused.

Optional isolation:
    ``verify`` can run the tests through ``agency.isolation.verify`` instead.
    That needs ``isolated=True`` and the exact ``isolation_digest`` from
    ``agency.isolation.preview``, in addition to ``approval_digest``. The test
    receipt then records the digest, policy and passed checks, and ``finalize``
    needs the same ``isolation_digest`` from its caller and in the signoff.
    Without it, any record that claims isolation is refused. There is no
    fallback to an ordinary run.

Authority limits:
- No extra subprocesses beyond the reused modules and no new Git writes.
- No self-comparisons of receipt fields, no synthetic booleans, and no
  fabricated timestamps.
- User-entered actor names (``author``, ``reviewer``, ``active_reviewers``)
  are caller-supplied labels and do not cryptographically authenticate signers.
- The ``test_receipt`` and signoff records are unsigned trusted local inputs.
  Binding the signoff to the receipt digests checks consistency between the
  records; it does not authenticate who wrote either of them. The same holds
  for isolation: a mismatched or unapproved claim is refused, but someone who
  can rewrite every record consistently can still misstate how tests ran.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
import hmac
import json
from pathlib import Path
import sys
from typing import Any, Callable, Optional

from . import acceptance, bundle, develop, evidence, providers, workspace

__all__ = [
    "ChangeApprovalError",
    "ChangeError",
    "ChangeGateError",
    "finalize_change",
    "main",
    "preview_change",
    "verify_change",
]

ModelFn = Callable[[str], str]
_is_sha256 = evidence._is_sha256


class ChangeError(Exception):
    """Base error for paired change workflow failures."""


class ChangeApprovalError(ChangeError):
    """Execution refused because exact approval, digest binding, or actor separation failed."""


class ChangeGateError(ChangeError):
    """The evidence acceptance gate rejected the verified receipt and review."""

    def __init__(self, message: str, *, errors: list[str]) -> None:
        super().__init__(message)
        self.errors = list(errors)


def _require_nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChangeApprovalError(f"{name} must be a non-empty string")
    return value.strip()


def _write_new_json(path: Path, payload: Mapping[str, Any], label: str = "review_output") -> None:
    if path.exists() or path.is_symlink():
        raise ChangeError(f"{label} path already exists; refusing to overwrite")
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    try:
        develop._write_new_patch(path, text)
    except develop.DevelopError as error:
        raise ChangeError(f"could not create {label} file: {path}") from error
    except OSError as error:
        raise ChangeError(f"could not write {label} file: {path}") from error


def _read_patch_text(path: Path) -> str:
    if not isinstance(path, Path):
        raise ChangeApprovalError("patch_path must be a pathlib.Path")
    try:
        return acceptance._read_patch_file(path)
    except acceptance.PatchValidationError as error:
        raise ChangeApprovalError(str(error)) from error


def preview_change(
    *,
    repo: Path,
    revision: str,
    generation: str,
    file_paths: Sequence[str],
    request: str,
    provider: Optional[str],
    reviewer: str,
    patch_output: Path,
    review_output: Optional[Path] = None,
    approve_review: bool = False,
    replacements: Optional[Mapping[str, Path]] = None,
    model_timeout: int = bundle.DEFAULT_TIMEOUT,
    test_timeout: int = acceptance.DEFAULT_TIMEOUT_SECONDS,
    author_model: Optional[ModelFn] = None,
    reviewer_model: Optional[ModelFn] = None,
) -> dict[str, Any]:
    """Phase 1: preview or run independent patch review, then compute offline acceptance preview."""
    if not isinstance(generation, str) or not generation.strip():
        raise ChangeError("generation must be a non-empty string")
    clean_generation = generation.strip()
    if type(approve_review) is not bool:
        raise ChangeError("approve_review must be a boolean")
    if review_output is not None:
        if not isinstance(review_output, Path):
            raise ChangeError("review_output must be a pathlib.Path")
        if review_output.exists() or review_output.is_symlink():
            raise ChangeError("review_output path already exists; refusing to overwrite")

    # Fail on inputs the later acceptance preview would refuse, before bundle
    # reads files, calls a provider, or saves a patch. Bundle keeps validating
    # its own inputs, and acceptance.preview still re-validates everything below.
    acceptance._validate_timeout(test_timeout)
    if isinstance(file_paths, Sequence) and not isinstance(file_paths, (str, bytes)):
        acceptance._validate_allowlist(file_paths)

    bundle_result = bundle.develop_many(
        repo=repo,
        revision=revision,
        file_paths=file_paths,
        request=request,
        provider=provider,
        reviewer=reviewer,
        output=patch_output,
        approve=approve_review,
        replacements=replacements,
        timeout=model_timeout,
        author_model=author_model,
        reviewer_model=reviewer_model,
    )

    bundle_author = bundle_result.get("author", bundle_result.get("provider"))

    if not approve_review:
        return {
            "status": "preview",
            "approved": False,
            "generation": clean_generation,
            "revision": revision,
            "files": bundle_result["files"],
            "author": bundle_author,
            "provider": bundle_result["provider"],
            "reviewer": bundle_result["reviewer"],
            "patch_output": str(patch_output),
            "review_output": str(review_output) if review_output is not None else None,
            "reviewed_patch_sha256": None,
            "expected_applied_files_sha256": None,
            "applied_files_sha256": None,
            "approval_digest": None,
            "acceptance_preview": None,
            "review": None,
            "bundle": bundle_result,
        }

    if bundle_result.get("status") != "accepted" or not bundle_result.get("saved"):
        return {
            "status": "rejected",
            "approved": True,
            "generation": clean_generation,
            "revision": revision,
            "files": bundle_result["files"],
            "author": bundle_author,
            "provider": bundle_result["provider"],
            "reviewer": bundle_result["reviewer"],
            "patch_output": str(patch_output),
            "review_output": None,
            "reviewed_patch_sha256": None,
            "expected_applied_files_sha256": None,
            "applied_files_sha256": None,
            "approval_digest": None,
            "acceptance_preview": None,
            "review": bundle_result.get("review"),
            "bundle": bundle_result,
        }

    if not isinstance(bundle_author, str) or not bundle_author.strip():
        raise ChangeError("bundle result is missing author")
    bundle_reviewer = bundle_result.get("reviewer")
    if not isinstance(bundle_reviewer, str) or bundle_reviewer != reviewer.strip():
        raise ChangeError("bundle result reviewer does not match requested reviewer")
    if bundle_author.strip().casefold() == bundle_reviewer.strip().casefold():
        raise ChangeError("reviewer must be independent from author")
    if bundle_result.get("revision") != revision:
        raise ChangeError("bundle result revision does not match requested revision")

    applied_files_sha = bundle_result.get("applied_files_sha256")
    if not _is_sha256(applied_files_sha):
        raise ChangeError("bundle result is missing valid applied_files_sha256")

    patch_text = _read_patch_text(patch_output)
    disk_sha = develop._sha256_hex(patch_text)
    bundle_sha = bundle_result.get("diff_sha256", "")
    review_result = bundle_result.get("review")
    if not isinstance(review_result, Mapping):
        raise ChangeError("bundle result is missing review payload")
    review_sha = review_result.get("patch_sha256", "")
    if not (
        _is_sha256(disk_sha)
        and _is_sha256(bundle_sha)
        and _is_sha256(review_sha)
        and hmac.compare_digest(disk_sha, bundle_sha)
        and hmac.compare_digest(disk_sha, review_sha)
    ):
        raise ChangeError("saved patch digest does not match reviewed patch digest")

    acc_preview = acceptance.preview(
        revision,
        patch_text,
        bundle_result["files"],
        timeout=test_timeout,
    )
    if not hmac.compare_digest(acc_preview.patch_sha256, disk_sha):
        raise ChangeError("acceptance preview patch digest does not match reviewed patch digest")

    record = {
        "kind": "pre_test_review",
        "generation": clean_generation,
        "revision": acc_preview.revision,
        "files": list(bundle_result["files"]),
        "author": bundle_author,
        "reviewer": bundle_reviewer,
        "reviewed_patch_sha256": disk_sha,
        "expected_applied_files_sha256": applied_files_sha,
        "approval_digest": acc_preview.digest,
        "review": dict(review_result),
    }
    if review_output is not None:
        _write_new_json(review_output, record)

    return {
        "status": "reviewed",
        "approved": True,
        "generation": clean_generation,
        "revision": acc_preview.revision,
        "files": bundle_result["files"],
        "author": bundle_author,
        "provider": bundle_result["provider"],
        "reviewer": bundle_reviewer,
        "patch_output": str(patch_output),
        "review_output": str(review_output) if review_output is not None else None,
        "reviewed_patch_sha256": disk_sha,
        "expected_applied_files_sha256": applied_files_sha,
        "applied_files_sha256": applied_files_sha,
        "approval_digest": acc_preview.digest,
        "acceptance_preview": acc_preview.as_dict(),
        "review": dict(review_result),
        "bundle": bundle_result,
    }


def _validate_pre_test_review(
    pre_test_review: Mapping[str, Any],
    *,
    reviewer: str,
    reviewed_patch_sha256: str,
) -> None:
    if not isinstance(pre_test_review, Mapping):
        raise ChangeApprovalError("pre_test_review must be a mapping")
    if pre_test_review.get("decision") != "accept":
        raise ChangeApprovalError("pre_test_review decision must be 'accept'")
    pre_sha = pre_test_review.get("patch_sha256")
    if not _is_sha256(pre_sha) or not hmac.compare_digest(pre_sha, reviewed_patch_sha256):
        raise ChangeApprovalError("pre_test_review patch_sha256 does not match reviewed_patch_sha256")
    for actor_key in ("provider", "reviewer"):
        if actor_key in pre_test_review:
            if not isinstance(pre_test_review[actor_key], str) or pre_test_review[actor_key] != reviewer:
                raise ChangeApprovalError(f"pre_test_review {actor_key} does not match reviewer")


def _validate_post_test_signoff(
    review_result: Mapping[str, Any],
    *,
    pre_test_review: Mapping[str, Any],
    generation: str,
    revision: str,
    reviewer: str,
    reviewed_patch_sha256: str,
    expected_applied_files_sha256: str,
    approval_digest: str,
) -> None:
    if not isinstance(review_result, Mapping):
        raise ChangeApprovalError("post-test signoff review_result must be a mapping")
    if review_result is pre_test_review or review_result.get("kind") == "pre_test_review":
        raise ChangeApprovalError(
            "post-test signoff must be a separate post-test record, not the pre-test patch review"
        )
    if review_result.get("decision") != "accept":
        raise ChangeApprovalError("post-test signoff decision must be 'accept'")

    signoff_provider = review_result.get("provider")
    if not isinstance(signoff_provider, str) or signoff_provider != reviewer:
        raise ChangeApprovalError("post-test signoff provider must match reviewer")
    if "reviewer" in review_result:
        if not isinstance(review_result["reviewer"], str) or review_result["reviewer"] != reviewer:
            raise ChangeApprovalError("post-test signoff reviewer must match reviewer")

    if review_result.get("revision") != revision:
        raise ChangeApprovalError("post-test signoff revision does not match revision")
    if review_result.get("generation") != generation:
        raise ChangeApprovalError("post-test signoff generation does not match generation")

    signoff_patch_sha = review_result.get("patch_sha256")
    if not _is_sha256(signoff_patch_sha) or not hmac.compare_digest(signoff_patch_sha, reviewed_patch_sha256):
        raise ChangeApprovalError("post-test signoff patch_sha256 does not match reviewed_patch_sha256")

    signoff_applied_sha = review_result.get("applied_files_sha256")
    if not _is_sha256(signoff_applied_sha) or not hmac.compare_digest(
        signoff_applied_sha, expected_applied_files_sha256
    ):
        raise ChangeApprovalError(
            "post-test signoff applied_files_sha256 does not match expected_applied_files_sha256"
        )

    signoff_digest = review_result.get("approval_digest")
    if not _is_sha256(signoff_digest) or not hmac.compare_digest(signoff_digest, approval_digest):
        raise ChangeApprovalError("post-test signoff approval_digest does not match approval_digest")


_RECEIPT_BOUND_KEYS = ("tests_sha256", "results_sha256")


def _validate_test_receipt(
    test_receipt: Mapping[str, Any],
    *,
    generation: str,
    revision: str,
    author: str,
    reviewer: str,
    reviewed_patch_sha256: str,
    expected_applied_files_sha256: str,
    approval_digest: str,
) -> Mapping[str, Any]:
    """Check the phase 2 record against the supplied approvals and return its receipt."""
    if not isinstance(test_receipt, Mapping):
        raise ChangeApprovalError("test_receipt must be a mapping")
    if test_receipt.get("kind") != "test_receipt":
        raise ChangeApprovalError("test receipt kind must be 'test_receipt'")
    for key, expected in (
        ("generation", generation),
        ("revision", revision),
        ("author", author),
        ("reviewer", reviewer),
    ):
        if test_receipt.get(key) != expected:
            raise ChangeApprovalError(f"test receipt {key} does not match {key}")
    for key, expected in (
        ("reviewed_patch_sha256", reviewed_patch_sha256),
        ("expected_applied_files_sha256", expected_applied_files_sha256),
        ("approval_digest", approval_digest),
    ):
        value = test_receipt.get(key)
        if not _is_sha256(value) or not hmac.compare_digest(value, expected):
            raise ChangeApprovalError(f"test receipt {key} does not match {key}")
    receipt = test_receipt.get("receipt")
    if not isinstance(receipt, Mapping):
        raise ChangeApprovalError("test receipt is missing the acceptance receipt")
    for key in _RECEIPT_BOUND_KEYS:
        if not _is_sha256(receipt.get(key)):
            raise ChangeApprovalError(f"test receipt {key} is missing or malformed")
    return receipt


def _validate_signoff_receipt_binding(
    review_result: Mapping[str, Any],
    receipt: Mapping[str, Any],
) -> None:
    """Require the signoff to name the test-suite and result digests of the actual receipt."""
    for key in _RECEIPT_BOUND_KEYS:
        value = review_result.get(key)
        if not _is_sha256(value):
            raise ChangeApprovalError(
                f"post-test signoff {key} is missing or malformed; "
                "a signoff prepared before the test receipt cannot be finalized"
            )
        if not hmac.compare_digest(value, receipt[key]):
            raise ChangeApprovalError(
                f"post-test signoff {key} does not match the test receipt (stale or changed results)"
            )


_ISOLATION_KEYS = ("isolation", "isolation_digest", "checks")


def _isolation_record(digest: str, checks: Iterable[str]) -> dict[str, Any]:
    """Describe an isolated run under the current policy, in the plain JSON form it is saved in."""
    from . import isolation  # imported on use: it needs POSIX-only modules

    return json.loads(json.dumps(
        {"digest": digest, "policy": isolation.POLICY, "checks": list(checks)}
    ))


def _validate_isolation(
    test_receipt: Mapping[str, Any],
    receipt: Mapping[str, Any],
    review_result: Mapping[str, Any],
    isolation_digest: Optional[str],
) -> Optional[dict[str, Any]]:
    """Return the isolation evidence the caller approved, or None for an ordinary run.

    Refuses claims that were not approved and approvals the records do not support.
    """
    if any(key in receipt for key in _ISOLATION_KEYS):
        raise ChangeApprovalError("acceptance receipt must not carry isolation claims")
    claims = [key for key in _ISOLATION_KEYS if key in test_receipt]
    if isolation_digest is None:
        if claims or "isolation" in review_result or "isolation_digest" in review_result:
            raise ChangeApprovalError("records claim isolation, but no isolation_digest was approved")
        return None

    if not _is_sha256(isolation_digest):
        raise ChangeApprovalError("isolation_digest must be a 64-character lowercase hex SHA-256")
    claim = test_receipt.get("isolation")
    if claims != ["isolation"] or not isinstance(claim, Mapping):
        raise ChangeApprovalError("test receipt does not record an isolated run")

    from . import isolation  # imported on use: it needs POSIX-only modules

    expected = _isolation_record(isolation_digest, isolation.CHECKS)
    if set(claim) != set(expected):
        raise ChangeApprovalError("test receipt isolation fields are incomplete or unexpected")
    for key, value in expected.items():
        if claim[key] != value:
            raise ChangeApprovalError(
                f"test receipt isolation {key} does not match the approved isolation {key}"
            )
    signed = review_result.get("isolation_digest")
    if not _is_sha256(signed) or not hmac.compare_digest(signed, isolation_digest):
        raise ChangeApprovalError("post-test signoff isolation_digest does not match isolation_digest")
    return expected


def _require_approval_digests(
    reviewed_patch_sha256: object,
    expected_applied_files_sha256: object,
    approval_digest: object,
) -> None:
    if not _is_sha256(reviewed_patch_sha256):
        raise ChangeApprovalError("reviewed_patch_sha256 must be a 64-character lowercase hex SHA-256")
    if not _is_sha256(expected_applied_files_sha256):
        raise ChangeApprovalError("expected_applied_files_sha256 must be a 64-character lowercase hex SHA-256")
    if not _is_sha256(approval_digest):
        raise ChangeApprovalError("approval_digest must be a 64-character lowercase hex SHA-256")


def verify_change(
    *,
    repo: Path,
    revision: str,
    patch_path: Path,
    allowlist: Iterable[str],
    reviewed_patch_sha256: str,
    expected_applied_files_sha256: str,
    approval_digest: str,
    approve_tests: bool = False,
    generation: str,
    author: str,
    reviewer: str,
    pre_test_review: Mapping[str, Any],
    receipt_output: Optional[Path] = None,
    review_result: None = None,
    timeout: int = acceptance.DEFAULT_TIMEOUT_SECONDS,
    isolated: bool = False,
    isolation_digest: Optional[str] = None,
) -> dict[str, Any]:
    """Phase 2: verify exact digest approval, run acceptance tests once, return a test receipt.

    ``review_result`` exists only to refuse it: a post-test signoff cannot be
    supplied before the tests have run. Pass the returned record and a signoff
    written afterwards to ``finalize_change``.

    With ``isolated=True`` the tests run through ``agency.isolation.verify`` or
    not at all. ``isolation_digest`` must be the digest from
    ``agency.isolation.preview`` for the same inputs; the record then gains an
    ``isolation`` entry with that digest, the policy and the checks that passed.
    """
    if review_result is not None:
        raise ChangeApprovalError(
            "a post-test signoff cannot be supplied before tests run; "
            "run verify first, then pass the test receipt and signoff to finalize"
        )
    if approve_tests is not True:
        raise ChangeApprovalError("explicit approve_tests=True is required before executing tests")
    _require_approval_digests(reviewed_patch_sha256, expected_applied_files_sha256, approval_digest)
    if type(isolated) is not bool:
        raise ChangeApprovalError("isolated must be a boolean")
    if isolated and not _is_sha256(isolation_digest):
        raise ChangeApprovalError(
            "an isolated run requires isolation_digest, the 64-character digest from agency.isolation preview"
        )
    if not isolated and isolation_digest is not None:
        raise ChangeApprovalError("isolation_digest is only accepted for an isolated run")

    clean_generation = _require_nonempty_str(generation, "generation")
    clean_author = _require_nonempty_str(author, "author")
    clean_reviewer = _require_nonempty_str(reviewer, "reviewer")
    if clean_author.casefold() == clean_reviewer.casefold():
        raise ChangeApprovalError("reviewer must be independent from author")

    if receipt_output is not None:
        if not isinstance(receipt_output, Path):
            raise ChangeError("receipt_output must be a pathlib.Path")
        if receipt_output.exists() or receipt_output.is_symlink():
            raise ChangeError("receipt_output path already exists; refusing to overwrite")

    _validate_pre_test_review(
        pre_test_review,
        reviewer=clean_reviewer,
        reviewed_patch_sha256=reviewed_patch_sha256,
    )

    patch_text = _read_patch_text(patch_path)
    actual_patch_sha = develop._sha256_hex(patch_text)
    if not hmac.compare_digest(actual_patch_sha, reviewed_patch_sha256):
        raise ChangeApprovalError("patch file on disk does not match reviewed_patch_sha256")

    plan = acceptance.preview(revision, patch_text, allowlist, timeout=timeout)
    if not hmac.compare_digest(plan.patch_sha256, reviewed_patch_sha256):
        raise ChangeApprovalError("acceptance preview patch_sha256 does not match reviewed_patch_sha256")
    if not hmac.compare_digest(plan.digest, approval_digest):
        raise ChangeApprovalError("approval_digest does not match offline acceptance preview")

    isolation_evidence: dict[str, Any] = {}
    if isolated:
        from . import isolation  # imported on use: it needs POSIX-only modules

        bound = isolation.preview(revision, patch_text, plan.allowlist, timeout=timeout)
        if not hmac.compare_digest(bound.digest, isolation_digest):
            raise ChangeApprovalError("isolation_digest does not match the isolated preview")
        run = isolation.verify(
            repo,
            revision,
            patch_text,
            plan.allowlist,
            approval_digest=isolation_digest,
            approve_tests=True,
            timeout=timeout,
        )
        receipt = run.acceptance
        isolation_evidence["isolation"] = _isolation_record(run.digest, run.checks)
    else:
        receipt = acceptance.verify(
            repo,
            revision,
            patch_text,
            allowlist,
            approval_digest=approval_digest,
            approve_tests=True,
            timeout=timeout,
        )

    record = {
        "kind": "test_receipt",
        "status": "tests_passed",
        "generation": clean_generation,
        "revision": receipt.revision,
        "author": clean_author,
        "reviewer": clean_reviewer,
        "reviewed_patch_sha256": reviewed_patch_sha256,
        "expected_applied_files_sha256": expected_applied_files_sha256,
        "approval_digest": approval_digest,
        "receipt": receipt.as_dict(),
        **isolation_evidence,
    }
    if receipt_output is not None:
        _write_new_json(receipt_output, record, "receipt_output")

    return {
        **record,
        "receipt_output": str(receipt_output) if receipt_output is not None else None,
        "pre_test_review": dict(pre_test_review),
    }


def finalize_change(
    *,
    test_receipt: Mapping[str, Any],
    revision: str,
    reviewed_patch_sha256: str,
    expected_applied_files_sha256: str,
    approval_digest: str,
    generation: str,
    author: str,
    reviewer: str,
    active_reviewers: Sequence[str],
    pre_test_review: Mapping[str, Any],
    review_result: Mapping[str, Any],
    tests_completed_at: int | float,
    review_dispatched_at: int | float,
    review_decided_at: int | float,
    isolation_digest: Optional[str] = None,
) -> dict[str, Any]:
    """Phase 3: bind a post-test signoff to the actual test receipt and run acceptance_gate.

    Never executes tests. ``test_receipt`` is the record returned (or saved)
    by ``verify_change``; it is an unsigned trusted local input.

    ``isolation_digest`` is required for the record of an isolated run and
    refused for any other. The recorded policy and checks must equal the current
    ones. The digest is compared, not derived again, because this phase has no
    patch; ``agency.promote`` derives it from the patch.
    """
    _require_approval_digests(reviewed_patch_sha256, expected_applied_files_sha256, approval_digest)

    clean_generation = _require_nonempty_str(generation, "generation")
    clean_author = _require_nonempty_str(author, "author")
    clean_reviewer = _require_nonempty_str(reviewer, "reviewer")
    if clean_author.casefold() == clean_reviewer.casefold():
        raise ChangeApprovalError("reviewer must be independent from author")

    _validate_pre_test_review(
        pre_test_review,
        reviewer=clean_reviewer,
        reviewed_patch_sha256=reviewed_patch_sha256,
    )
    receipt = _validate_test_receipt(
        test_receipt,
        generation=clean_generation,
        revision=revision,
        author=clean_author,
        reviewer=clean_reviewer,
        reviewed_patch_sha256=reviewed_patch_sha256,
        expected_applied_files_sha256=expected_applied_files_sha256,
        approval_digest=approval_digest,
    )
    _validate_post_test_signoff(
        review_result,
        pre_test_review=pre_test_review,
        generation=clean_generation,
        revision=revision,
        reviewer=clean_reviewer,
        reviewed_patch_sha256=reviewed_patch_sha256,
        expected_applied_files_sha256=expected_applied_files_sha256,
        approval_digest=approval_digest,
    )
    _validate_signoff_receipt_binding(review_result, receipt)
    isolation_evidence = _validate_isolation(test_receipt, receipt, review_result, isolation_digest)

    gate_errors = evidence.acceptance_gate(
        generation=clean_generation,
        revision=revision,
        author=clean_author,
        reviewer=clean_reviewer,
        active_reviewers=list(active_reviewers),
        receipt=receipt,
        review_result=review_result,
        tests_completed_at=tests_completed_at,
        review_dispatched_at=review_dispatched_at,
        review_decided_at=review_decided_at,
        expected_patch_sha256=reviewed_patch_sha256,
        expected_applied_files_sha256=expected_applied_files_sha256,
        expected_approval_digest=approval_digest,
    )
    if gate_errors:
        raise ChangeGateError(
            "acceptance gate failed: " + "; ".join(gate_errors),
            errors=gate_errors,
        )

    return {
        "status": "passed",
        "generation": clean_generation,
        "revision": revision,
        "author": clean_author,
        "reviewer": clean_reviewer,
        "reviewed_patch_sha256": reviewed_patch_sha256,
        "expected_applied_files_sha256": expected_applied_files_sha256,
        "approval_digest": approval_digest,
        "receipt": dict(receipt),
        "pre_test_review": dict(pre_test_review),
        "review": dict(review_result),
        "gate_errors": [],
        **({"isolation": isolation_evidence} if isolation_evidence is not None else {}),
    }


def _load_json_mapping(path: Path, label: str) -> Mapping[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ChangeApprovalError(f"could not load {label}: {path}") from error
    if not isinstance(parsed, Mapping):
        raise ChangeApprovalError(f"{label} must be a JSON object")
    return parsed


def _load_review_record(
    path: Path,
    *,
    generation: str,
    revision: str,
    author: str,
    reviewer: str,
    reviewed_patch_sha256: str,
    approval_digest: str,
) -> tuple[Mapping[str, Any], str]:
    parsed = _load_json_mapping(path, "review record")

    if parsed.get("kind") != "pre_test_review":
        raise ChangeApprovalError("review record kind must be 'pre_test_review'")
    if parsed.get("generation") != generation:
        raise ChangeApprovalError("review record generation does not match --generation")
    if parsed.get("revision") != revision:
        raise ChangeApprovalError("review record revision does not match --revision")
    if parsed.get("author") != author:
        raise ChangeApprovalError("review record author does not match --author")
    if parsed.get("reviewer") != reviewer:
        raise ChangeApprovalError("review record reviewer does not match --reviewer")

    record_sha = parsed.get("reviewed_patch_sha256")
    if not _is_sha256(record_sha) or not hmac.compare_digest(record_sha, reviewed_patch_sha256):
        raise ChangeApprovalError("review record reviewed_patch_sha256 does not match --reviewed-patch-sha256")
    record_digest = parsed.get("approval_digest")
    if not _is_sha256(record_digest) or not hmac.compare_digest(record_digest, approval_digest):
        raise ChangeApprovalError("review record approval_digest does not match --approval-digest")

    expected_applied_sha = parsed.get("expected_applied_files_sha256")
    if not _is_sha256(expected_applied_sha):
        raise ChangeApprovalError("review record is missing valid expected_applied_files_sha256")

    review_obj = parsed.get("review")
    if not isinstance(review_obj, Mapping):
        raise ChangeApprovalError("review record is missing review payload")
    return review_obj, expected_applied_sha


def _load_signoff_record(
    path: Path,
    *,
    generation: str,
    revision: str,
    author: str,
    reviewer: str,
    reviewed_patch_sha256: str,
    expected_applied_files_sha256: str,
    approval_digest: str,
) -> Mapping[str, Any]:
    parsed = _load_json_mapping(path, "signoff record")

    if parsed.get("kind") != "post_test_signoff":
        raise ChangeApprovalError("signoff record kind must be 'post_test_signoff'")
    if parsed.get("generation") != generation:
        raise ChangeApprovalError("signoff record generation does not match --generation")
    if parsed.get("revision") != revision:
        raise ChangeApprovalError("signoff record revision does not match --revision")
    if parsed.get("author") != author:
        raise ChangeApprovalError("signoff record author does not match --author")
    if parsed.get("provider") != reviewer:
        raise ChangeApprovalError("signoff record provider does not match --reviewer")
    if "reviewer" in parsed and parsed.get("reviewer") != reviewer:
        raise ChangeApprovalError("signoff record reviewer does not match --reviewer")

    signoff_patch_sha = parsed.get("patch_sha256")
    if not _is_sha256(signoff_patch_sha) or not hmac.compare_digest(signoff_patch_sha, reviewed_patch_sha256):
        raise ChangeApprovalError("signoff record patch_sha256 does not match --reviewed-patch-sha256")
    signoff_applied_sha = parsed.get("applied_files_sha256")
    if not _is_sha256(signoff_applied_sha) or not hmac.compare_digest(
        signoff_applied_sha, expected_applied_files_sha256
    ):
        raise ChangeApprovalError("signoff record applied_files_sha256 does not match review record expectation")
    signoff_digest = parsed.get("approval_digest")
    if not _is_sha256(signoff_digest) or not hmac.compare_digest(signoff_digest, approval_digest):
        raise ChangeApprovalError("signoff record approval_digest does not match --approval-digest")
    if parsed.get("decision") != "accept":
        raise ChangeApprovalError("signoff record decision must be 'accept'")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m agency.change",
        description="Paired review-and-acceptance workflow reusing bundle, acceptance, and evidence.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prev = sub.add_parser("preview", help="preview or run independent review and compute approval digest")
    p_prev.add_argument("--repo", required=True, type=Path, help="Local git repository path.")
    p_prev.add_argument("--revision", required=True, help="40-character lowercase hex commit id.")
    p_prev.add_argument("--generation", required=True, help="Current generation label.")
    p_prev.add_argument("--file", dest="file_paths", action="append", required=True, help="Tracked file path.")
    p_prev.add_argument("--request", required=True, help="Change request text.")
    p_prev.add_argument("--provider", default=None, help="Author provider name.")
    p_prev.add_argument("--reviewer", required=True, help="Independent reviewer provider name.")
    p_prev.add_argument(
        "--replacement",
        dest="replacement_specs",
        action="append",
        default=None,
        metavar="FILE=PATH",
        help=(
            "Local full-file candidate for a --file (repeatable; one for every --file). The author "
            "provider is not called; --provider is then the operator's unverified author label."
        ),
    )
    p_prev.add_argument("--patch-output", required=True, type=Path, help="New output patch file path.")
    p_prev.add_argument("--review-output", default=None, type=Path, help="Optional new review record JSON path.")
    p_prev.add_argument("--approve-review", action="store_true", help="Approve reading files and running review.")
    p_prev.add_argument("--model-timeout", type=int, default=bundle.DEFAULT_TIMEOUT, help="Model timeout in seconds.")
    p_prev.add_argument("--test-timeout", type=int, default=acceptance.DEFAULT_TIMEOUT_SECONDS, help="Test timeout.")

    p_ver = sub.add_parser("verify", help="run approved patch through unittest once and save a test receipt")
    p_ver.add_argument("--repo", required=True, type=Path, help="Local git repository path.")
    p_ver.add_argument("--revision", required=True, help="40-character lowercase hex commit id.")
    p_ver.add_argument("--patch", required=True, type=Path, help="Reviewed unified Git patch file.")
    p_ver.add_argument("--allow", action="append", required=True, help="Allowed tracked UTF-8 file path.")
    p_ver.add_argument("--reviewed-patch-sha256", required=True, help="Exact 64-hex reviewed whole-patch SHA-256.")
    p_ver.add_argument("--approval-digest", required=True, help="Exact 64-hex digest from acceptance preview.")
    p_ver.add_argument("--approve-tests", action="store_true", help="Explicitly authorize unittest execution.")
    p_ver.add_argument("--generation", required=True, help="Current generation label.")
    p_ver.add_argument("--author", required=True, help="Caller-supplied author label (not cryptographic auth).")
    p_ver.add_argument("--reviewer", required=True, help="Caller-supplied reviewer label (not cryptographic auth).")
    p_ver.add_argument("--review-record", required=True, type=Path, help="Saved pre-test review record JSON.")
    p_ver.add_argument("--receipt-output", required=True, type=Path, help="New test receipt record JSON path.")
    p_ver.add_argument(
        "--signoff-record",
        default=None,
        type=Path,
        help="Refused here: a post-test signoff is only accepted by finalize, after tests ran.",
    )
    p_ver.add_argument("--timeout", type=int, default=acceptance.DEFAULT_TIMEOUT_SECONDS, help="Test timeout.")
    p_ver.add_argument("--isolated", action="store_true", help="Run tests in the agency.isolation sandbox or not at all.")
    p_ver.add_argument(
        "--isolation-digest",
        default=None,
        help="Exact 64-hex top-level digest from agency.isolation preview; required with --isolated.",
    )

    p_fin = sub.add_parser("finalize", help="bind post-test signoff to a saved test receipt; never runs tests")
    p_fin.add_argument("--revision", required=True, help="40-character lowercase hex commit id.")
    p_fin.add_argument("--reviewed-patch-sha256", required=True, help="Exact 64-hex reviewed whole-patch SHA-256.")
    p_fin.add_argument("--approval-digest", required=True, help="Exact 64-hex digest from acceptance preview.")
    p_fin.add_argument("--generation", required=True, help="Current generation label.")
    p_fin.add_argument("--author", required=True, help="Caller-supplied author label (not cryptographic auth).")
    p_fin.add_argument("--reviewer", required=True, help="Caller-supplied reviewer label (not cryptographic auth).")
    p_fin.add_argument("--active-reviewer", dest="active_reviewers", action="append", required=True)
    p_fin.add_argument("--review-record", required=True, type=Path, help="Saved pre-test review record JSON.")
    p_fin.add_argument("--receipt-record", required=True, type=Path, help="Test receipt record JSON from verify.")
    p_fin.add_argument("--signoff-record", required=True, type=Path, help="Separate post-test signoff JSON.")
    p_fin.add_argument("--tests-completed-at", required=True, type=float, help="External monotonic timestamp.")
    p_fin.add_argument("--review-dispatched-at", required=True, type=float, help="External monotonic timestamp.")
    p_fin.add_argument("--review-decided-at", required=True, type=float, help="External monotonic timestamp.")
    p_fin.add_argument(
        "--isolation-digest",
        default=None,
        help="Approved isolation digest; required for the receipt of an isolated run, refused otherwise.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for python3 -m agency.change."""
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "preview":
            result = preview_change(
                repo=args.repo,
                revision=args.revision,
                generation=args.generation,
                file_paths=args.file_paths,
                request=args.request,
                provider=args.provider,
                reviewer=args.reviewer,
                patch_output=args.patch_output,
                review_output=args.review_output,
                approve_review=args.approve_review,
                replacements=bundle._parse_replacement_specs(args.replacement_specs),
                model_timeout=args.model_timeout,
                test_timeout=args.test_timeout,
            )
            print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
            return 0 if result["status"] in ("preview", "reviewed") else 1

        if args.command == "verify":
            if args.signoff_record is not None:
                raise ChangeApprovalError(
                    "verify does not accept --signoff-record; a post-test signoff cannot be "
                    "supplied before tests run. Run verify first, then finalize."
                )
            pre_test_review, expected_applied_files_sha256 = _load_review_record(
                args.review_record,
                generation=args.generation,
                revision=args.revision,
                author=args.author,
                reviewer=args.reviewer,
                reviewed_patch_sha256=args.reviewed_patch_sha256,
                approval_digest=args.approval_digest,
            )
            result = verify_change(
                repo=args.repo,
                revision=args.revision,
                patch_path=args.patch,
                allowlist=args.allow,
                reviewed_patch_sha256=args.reviewed_patch_sha256,
                expected_applied_files_sha256=expected_applied_files_sha256,
                approval_digest=args.approval_digest,
                approve_tests=args.approve_tests,
                generation=args.generation,
                author=args.author,
                reviewer=args.reviewer,
                pre_test_review=pre_test_review,
                receipt_output=args.receipt_output,
                timeout=args.timeout,
                isolated=args.isolated,
                isolation_digest=args.isolation_digest,
            )
            print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
            return 0

        record_paths = {
            args.review_record.resolve(),
            args.receipt_record.resolve(),
            args.signoff_record.resolve(),
        }
        if len(record_paths) != 3:
            raise ChangeApprovalError("review, receipt, and signoff records must be three separate files")

        pre_test_review, expected_applied_files_sha256 = _load_review_record(
            args.review_record,
            generation=args.generation,
            revision=args.revision,
            author=args.author,
            reviewer=args.reviewer,
            reviewed_patch_sha256=args.reviewed_patch_sha256,
            approval_digest=args.approval_digest,
        )
        test_receipt = _load_json_mapping(args.receipt_record, "receipt record")
        signoff_review = _load_signoff_record(
            args.signoff_record,
            generation=args.generation,
            revision=args.revision,
            author=args.author,
            reviewer=args.reviewer,
            reviewed_patch_sha256=args.reviewed_patch_sha256,
            expected_applied_files_sha256=expected_applied_files_sha256,
            approval_digest=args.approval_digest,
        )
        result = finalize_change(
            test_receipt=test_receipt,
            revision=args.revision,
            reviewed_patch_sha256=args.reviewed_patch_sha256,
            expected_applied_files_sha256=expected_applied_files_sha256,
            approval_digest=args.approval_digest,
            generation=args.generation,
            author=args.author,
            reviewer=args.reviewer,
            active_reviewers=args.active_reviewers,
            pre_test_review=pre_test_review,
            review_result=signoff_review,
            tests_completed_at=args.tests_completed_at,
            review_dispatched_at=args.review_dispatched_at,
            review_decided_at=args.review_decided_at,
            isolation_digest=args.isolation_digest,
        )
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
        return 0
    except acceptance.TestFailureError as error:
        print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True), file=sys.stderr)
        return 1
    except ChangeGateError as error:
        print(
            json.dumps({"status": "rejected", "error": str(error), "gate_errors": error.errors}, sort_keys=True),
            file=sys.stderr,
        )
        return 1
    except (
        ChangeError,
        bundle.BundleError,
        acceptance.AcceptanceError,
        workspace.WorkspaceError,
        providers.ProviderError,
        ValueError,
    ) as error:
        print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
