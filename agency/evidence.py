"""Evidence gate and digest-bound acceptance verification helpers.

Public callables:
- ``gate(evidence)``: Validates a structured evidence dictionary (checks,
  independent active reviewer, revision/generation currency, and monotonic
  timestamps) and returns a list of error strings (empty list means pass).
- ``acceptance_gate(...)``: Connects an ``agency.acceptance.AcceptanceReceipt``
  (or its ``as_dict()`` mapping) and an independent review result (such as the
  ``review`` payload from ``agency.bundle.develop_many``) to ``gate()``,
  verifying SHA-256 digest binding, revision/generation currency, non-zero
  passing tests, trusted actor IDs, and caller-supplied external timestamps.

Authority and integrity limits:
- Pure validation only: never executes git, shell commands, or tests, and
  never invents or defaults timestamps.
- Relies on trusted caller-supplied actor IDs (``author``, ``reviewer``,
  ``active_reviewers``) and external monotonic timestamps from one clock;
  caller-supplied labels do not cryptographically authenticate identity.
- Fails closed on missing/malformed digests, digest mismatches, stale
  revisions or generations, zero tests, non-zero return codes, missing or
  non-independent reviewers, or out-of-order timestamps.
"""
from __future__ import annotations

from collections.abc import Mapping
import hmac
import math
import re
from typing import Any

from .acceptance import AcceptanceReceipt

__all__ = [
    "acceptance_gate",
    "current",
    "gate",
    "label",
    "names",
    "require",
    "timestamp",
]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def label(value):
    require(isinstance(value, str) and bool(value.strip()), 'expected nonempty string')
    return value


def names(value):
    require(isinstance(value, list) and bool(value), 'expected nonempty list')
    for item in value:
        label(item)
    require(len(set(value)) == len(value), 'duplicate names')
    return value


def current(record, evidence):
    return label(record['generation']) == evidence['generation'] and label(record['revision']) == evidence['revision']


def timestamp(value):
    require(type(value) in (int, float) and math.isfinite(value) and (value >= 0), 'timestamps must be finite nonnegative numbers from one clock')
    return value


def _is_sha256(value: object) -> bool:
    return type(value) is str and bool(_SHA256.fullmatch(value))


def gate(evidence):
    label(evidence['generation'])
    label(evidence['revision'])
    required = names(evidence['required_checks'])
    checks = evidence['checks']
    require(isinstance(checks, list) and bool(checks), 'checks required')
    errors = []
    check_names = [label(c['name']) for c in checks]
    if len(set(check_names)) != len(check_names) or not set(required).issubset(check_names):
        errors.append('missing or duplicate checks')
    for check in checks:
        if check['status'] != 'passed' or not current(check, evidence):
            errors.append('failed, skipped or stale check: ' + check['name'])
    review = evidence['review']
    if not current(review, evidence):
        errors.append('stale review dispatch')
    reviewer = label(review['reviewer'])
    author = label(evidence['author'])
    active_reviewers = names(evidence['active_reviewers'])
    reviewer_id = reviewer.strip().casefold()
    author_id = author.strip().casefold()
    active_ids = {name.strip().casefold() for name in active_reviewers}
    if reviewer_id == author_id or reviewer_id not in active_ids:
        errors.append('reviewer is not independent and active')
    if timestamp(review['dispatched_at']) <= max((timestamp(c['completed_at']) for c in checks)):
        errors.append('review dispatched before all checks passed')
    if review.get('verdict') != 'passed':
        errors.append('review verdict is missing or not passed')
    if timestamp(review['decided_at']) <= timestamp(review['dispatched_at']):
        errors.append('review decision must follow dispatch')
    return errors


def acceptance_gate(
    *,
    generation: str,
    revision: str,
    author: str,
    reviewer: str,
    active_reviewers: list[str],
    receipt: AcceptanceReceipt | Mapping[str, Any],
    review_result: Mapping[str, Any],
    tests_completed_at: int | float,
    review_dispatched_at: int | float,
    review_decided_at: int | float,
    expected_applied_files_sha256: str,
    expected_approval_digest: str,
    expected_patch_sha256: str | None = None,
) -> list[str]:
    """Verify an acceptance receipt and independent review through ``gate()``.

    Returns an empty list only when all digest bindings, receipt checks,
    revision/generation currency, reviewer independence, and external
    timestamp ordering constraints pass. Raises ``ValueError`` for invalid
    caller-supplied structural inputs (empty labels, invalid reviewer list,
    non-mapping payloads, or invalid timestamps).
    """
    label(generation)
    label(revision)
    label(author)
    label(reviewer)
    names(active_reviewers)
    timestamp(tests_completed_at)
    timestamp(review_dispatched_at)
    timestamp(review_decided_at)

    if isinstance(receipt, AcceptanceReceipt):
        receipt_map: Mapping[str, Any] = receipt.as_dict()
    else:
        require(isinstance(receipt, Mapping), 'receipt must be an AcceptanceReceipt or mapping')
        receipt_map = receipt
    require(isinstance(review_result, Mapping), 'review_result must be a mapping')

    errors: list[str] = []

    receipt_digest = receipt_map.get('digest')
    receipt_patch_sha = receipt_map.get('patch_sha256')
    receipt_actual_diff_sha = receipt_map.get('actual_diff_sha256')
    receipt_applied_files_sha = receipt_map.get('applied_files_sha256')
    receipt_tests_sha = receipt_map.get('tests_sha256')
    receipt_results_sha = receipt_map.get('results_sha256')

    for field_name, field_value in (
        ('digest', receipt_digest),
        ('patch_sha256', receipt_patch_sha),
        ('actual_diff_sha256', receipt_actual_diff_sha),
        ('applied_files_sha256', receipt_applied_files_sha),
        ('tests_sha256', receipt_tests_sha),
        ('results_sha256', receipt_results_sha),
    ):
        if not _is_sha256(field_value):
            errors.append(f'acceptance receipt {field_name} is missing or malformed')

    if _is_sha256(receipt_patch_sha) and _is_sha256(receipt_actual_diff_sha):
        if not hmac.compare_digest(receipt_patch_sha, receipt_actual_diff_sha):
            errors.append('acceptance receipt patch_sha256 does not match actual_diff_sha256')

    if expected_patch_sha256 is not None:
        if not _is_sha256(expected_patch_sha256):
            errors.append('expected_patch_sha256 is malformed')
        elif (
            not _is_sha256(receipt_actual_diff_sha)
            or not _is_sha256(receipt_patch_sha)
            or not hmac.compare_digest(expected_patch_sha256, receipt_actual_diff_sha)
            or not hmac.compare_digest(expected_patch_sha256, receipt_patch_sha)
        ):
            errors.append('expected_patch_sha256 does not match acceptance receipt digests')

    if not _is_sha256(expected_applied_files_sha256):
        errors.append('expected_applied_files_sha256 is missing or malformed')
    elif (
        not _is_sha256(receipt_applied_files_sha)
        or not hmac.compare_digest(expected_applied_files_sha256, receipt_applied_files_sha)
    ):
        errors.append('expected_applied_files_sha256 does not match receipt applied_files_sha256')

    if not _is_sha256(expected_approval_digest):
        errors.append('expected_approval_digest is missing or malformed')
    elif (
        not _is_sha256(receipt_digest)
        or not hmac.compare_digest(expected_approval_digest, receipt_digest)
    ):
        errors.append('expected_approval_digest does not match receipt digest')

    receipt_status = receipt_map.get('status')
    if receipt_status != 'passed':
        errors.append('acceptance receipt status is not passed')

    returncode = receipt_map.get('returncode')
    if type(returncode) is not int or returncode != 0:
        errors.append('acceptance receipt returncode must be 0')

    tests_run = receipt_map.get('tests_run')
    if type(tests_run) is not int or tests_run <= 0:
        errors.append('acceptance receipt tests_run must be a positive integer')

    raw_receipt_rev = receipt_map.get('revision')
    if isinstance(raw_receipt_rev, str) and raw_receipt_rev.strip():
        receipt_revision = raw_receipt_rev
    else:
        errors.append('acceptance receipt revision is missing')
        receipt_revision = '<missing>'

    raw_receipt_gen = receipt_map.get('generation', generation)
    if isinstance(raw_receipt_gen, str) and raw_receipt_gen.strip():
        receipt_generation = raw_receipt_gen
    else:
        errors.append('acceptance receipt generation is invalid')
        receipt_generation = '<invalid>'

    review_patch_sha = review_result.get('patch_sha256')
    if not _is_sha256(review_patch_sha):
        errors.append('review patch_sha256 is missing or malformed')
    elif _is_sha256(receipt_actual_diff_sha) and not hmac.compare_digest(
        review_patch_sha, receipt_actual_diff_sha
    ):
        errors.append('review patch_sha256 does not match receipt actual_diff_sha256')

    review_approval_digest = review_result.get('approval_digest')
    if not _is_sha256(review_approval_digest):
        errors.append('review approval_digest is missing or malformed')
    else:
        if _is_sha256(expected_approval_digest) and not hmac.compare_digest(
            review_approval_digest, expected_approval_digest
        ):
            errors.append('review approval_digest does not match expected_approval_digest')
        if _is_sha256(receipt_digest) and not hmac.compare_digest(
            review_approval_digest, receipt_digest
        ):
            errors.append('review approval_digest does not match receipt digest')

    if 'digest' in review_result:
        val = review_result['digest']
        if not _is_sha256(val) or not _is_sha256(receipt_digest) or not hmac.compare_digest(val, receipt_digest):
            errors.append('review digest does not match receipt digest')

    review_applied_files_sha = review_result.get('applied_files_sha256')
    if not _is_sha256(review_applied_files_sha):
        errors.append('review applied_files_sha256 is missing or malformed')
    else:
        if _is_sha256(receipt_applied_files_sha) and not hmac.compare_digest(
            review_applied_files_sha, receipt_applied_files_sha
        ):
            errors.append('review applied_files_sha256 does not match receipt applied_files_sha256')
        if _is_sha256(expected_applied_files_sha256) and not hmac.compare_digest(
            review_applied_files_sha, expected_applied_files_sha256
        ):
            errors.append('review applied_files_sha256 does not match expected_applied_files_sha256')

    review_tests_sha = review_result.get('tests_sha256')
    if not _is_sha256(review_tests_sha):
        errors.append('review tests_sha256 is missing or malformed')
    elif _is_sha256(receipt_tests_sha) and not hmac.compare_digest(
        review_tests_sha, receipt_tests_sha
    ):
        errors.append('review tests_sha256 does not match receipt tests_sha256')

    review_results_sha = review_result.get('results_sha256')
    if not _is_sha256(review_results_sha):
        errors.append('review results_sha256 is missing or malformed')
    elif _is_sha256(receipt_results_sha) and not hmac.compare_digest(
        review_results_sha, receipt_results_sha
    ):
        errors.append('review results_sha256 does not match receipt results_sha256')

    actor_keys_present = [k for k in ('provider', 'reviewer') if k in review_result]
    if not actor_keys_present:
        errors.append('review_result provider/reviewer is missing')
    for actor_key in actor_keys_present:
        actor_val = review_result[actor_key]
        if (
            not isinstance(actor_val, str)
            or not actor_val.strip()
            or actor_val.strip().casefold() != reviewer.strip().casefold()
        ):
            errors.append(f'review_result {actor_key} does not match trusted reviewer')

    if 'revision' not in review_result:
        errors.append('review_result revision is missing')
        review_revision = '<missing>'
    else:
        raw_review_rev = review_result['revision']
        if isinstance(raw_review_rev, str) and raw_review_rev.strip():
            review_revision = raw_review_rev
        else:
            errors.append('review_result revision is invalid')
            review_revision = '<invalid>'

    if 'generation' not in review_result:
        errors.append('review_result generation is missing')
        review_generation = '<missing>'
    else:
        raw_review_gen = review_result['generation']
        if isinstance(raw_review_gen, str) and raw_review_gen.strip():
            review_generation = raw_review_gen
        else:
            errors.append('review_result generation is invalid')
            review_generation = '<invalid>'

    check_passed = (
        receipt_status == 'passed'
        and type(returncode) is int
        and returncode == 0
        and type(tests_run) is int
        and tests_run > 0
    )
    review_verdict = 'passed' if review_result.get('decision') == 'accept' else 'failed'

    evidence = {
        'generation': generation,
        'revision': revision,
        'author': author,
        'active_reviewers': active_reviewers,
        'required_checks': ['acceptance_tests'],
        'checks': [
            {
                'name': 'acceptance_tests',
                'status': 'passed' if check_passed else 'failed',
                'generation': receipt_generation,
                'revision': receipt_revision,
                'completed_at': tests_completed_at,
            }
        ],
        'review': {
            'reviewer': reviewer,
            'generation': review_generation,
            'revision': review_revision,
            'dispatched_at': review_dispatched_at,
            'decided_at': review_decided_at,
            'verdict': review_verdict,
        },
    }

    gate_errors = gate(evidence)

    combined: list[str] = []
    for err in (*gate_errors, *errors):
        if err not in combined:
            combined.append(err)
    return combined
