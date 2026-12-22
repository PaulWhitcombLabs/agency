"""Turn a reviewed reply into an operator-approved steering revision.

The reply is evidence only. Every rule field is written by the operator, never
parsed from chat text, and nothing is stored until ``apply`` receives the digest
that ``preview`` returned for that exact reply and correction.

Reuses ``agency.inbox`` results, ``agency.messages`` events and the
``agency.steering`` store; it sends nothing and reads no network or credentials.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import inbox, messages, steering
from .assemble import _compute_digest
from .context import check_safe_text
from .journal import JournalError, _create_private, _require_private

_MARKER = "intake:"
_MARKER_LEN = len(_MARKER) + 64 + len(" ")
_LOCK_SUFFIX = ".intake-lock"
_TERMINAL_UNSAFE_RE = re.compile(r"[\r\x1b\u0080-\u009f\u202a-\u202e\u2066-\u2069]")


def _check_terminal_safe(text: str, label: str) -> None:
    """Reject terminal display controls and bidi overrides/isolates without echoing."""
    if _TERMINAL_UNSAFE_RE.search(text):
        raise IntakeError(f"{label} contains unsafe display control characters")


class IntakeError(ValueError):
    """Sanitized error raised when intake fails closed."""


@dataclass(frozen=True)
class Correction:
    """Rule fields written by the operator."""

    project: str
    role: str
    trigger: str
    instruction: str
    required: tuple[str, ...]
    forbidden: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class IntakeScope:
    """Which authors and destinations may inform which project and roles."""

    project: str
    roles: frozenset[str]
    authors: frozenset[str]
    destinations: frozenset[str]


def _source_record(source: object) -> dict[str, str]:
    """Validate a reviewed reply and return its identity, author and text."""
    if isinstance(source, inbox.InboxResult):
        if source.ok is not True or source.review_only is not True:
            raise IntakeError("Slack reply is not a reviewed inbox result")
        inbox.validate_scope(source.scope)
        record = {
            "kind": "slack",
            "destination": source.scope.channel,
            "thread": source.scope.parent_ts,
            "id": source.scope.message_ts,
            "author": source.scope.sender,
            "text": source.text,
        }
    elif isinstance(source, messages.Message):
        if not messages.valid(source) or source.kind != "reply":
            raise IntakeError("local event must be a well-formed reply")
        record = {
            "kind": "local",
            "destination": source.destination,
            "thread": source.ref,
            "id": source.id,
            "author": source.author,
            "text": source.payload,
        }
    else:
        raise IntakeError("source must be an inbox result or a local reply event")

    for name in ("destination", "thread", "id", "author"):
        # isprintable also refuses C1 controls, bidi overrides and line breaks.
        if not record[name].isprintable():
            raise IntakeError(f"source {name} contains unsafe characters")
        check_safe_text(record[name], f"source {name}")
    if not isinstance(record["text"], str) or not record["text"].strip():
        raise IntakeError("source text is empty")
    check_safe_text(record["text"], "source text")
    _check_terminal_safe(record["text"], "source text")
    record["text_sha256"] = hashlib.sha256(record["text"].encode("utf-8")).hexdigest()
    if isinstance(source, inbox.InboxResult) and source.sha256 != record["text_sha256"]:
        raise IntakeError("Slack reply text does not match its reviewed hash")
    return record


def _normalize(fix: Correction) -> dict[str, Any]:
    """Apply the store's own field rules so approval covers what will be saved."""
    if not isinstance(fix, Correction):
        raise IntakeError("correction must be a Correction")
    required = steering._validate_fragments(fix.required, label="required")
    forbidden = steering._validate_fragments(fix.forbidden, label="forbidden")
    steering._validate_no_conflicts(required, forbidden)
    normalized = {
        "project": steering._validate_scope(fix.project),
        "role": steering._validate_scope(fix.role),
        "trigger": steering._validate_text(
            fix.trigger, max_len=steering.MAX_FRAGMENT_LEN, label="trigger"
        ),
        "instruction": steering._validate_text(fix.instruction, label="instruction"),
        "required": required,
        "forbidden": forbidden,
        "reason": steering._validate_text(
            fix.reason, max_len=steering.MAX_TEXT_LEN - _MARKER_LEN, label="reason"
        ),
    }
    for name in ("trigger", "instruction", "reason"):
        _check_terminal_safe(normalized[name], f"correction {name}")
    for name in ("required", "forbidden"):
        for item in normalized[name]:
            _check_terminal_safe(item, f"correction {name}")
    return normalized


def _check_scope(
    record: dict[str, str], fix: dict[str, Any], scope: IntakeScope
) -> None:
    if not isinstance(scope, IntakeScope):
        raise IntakeError("an explicit IntakeScope is required")
    for allowed in (scope.roles, scope.authors, scope.destinations):
        # A bare string would turn membership into substring matching.
        if not isinstance(allowed, (frozenset, set, tuple, list)):
            raise IntakeError("scope allowlists must be collections of strings")
    if fix["project"] != scope.project or fix["role"] not in scope.roles:
        raise IntakeError("correction is outside the allowed project or roles")
    if record["author"] not in scope.authors:
        raise IntakeError("source author is not allowed")
    if record["destination"] not in scope.destinations:
        raise IntakeError("source destination is not allowed")


def preview(
    db: str | os.PathLike[str],
    source: object,
    correction: Correction,
    *,
    scope: IntakeScope,
) -> dict[str, Any]:
    """Show exactly what would be stored, with its approval digest. Records nothing."""
    try:
        record = _source_record(source)
        fix = _normalize(correction)
        _check_scope(record, fix, scope)
        content = _compute_digest({"source": record, "correction": fix})
    except IntakeError:
        raise
    except Exception as exc:
        # Shared validators raise these exact types with fixed text; subclasses
        # such as UnicodeEncodeError can quote the rejected input.
        fixed = type(exc) in (ValueError, inbox.InboxError)
        raise IntakeError(
            str(exc) if fixed else "source, correction or scope is malformed"
        ) from None

    marker = f"{_MARKER}{content} "
    try:
        rows = steering.history(
            db,
            fix["project"],
            fix["role"],
            fix["trigger"],
            limit=steering.MAX_HISTORY_LIMIT,
        )
        applied = next((r for r in rows if r["reason"].startswith(marker)), None)
        intact = applied is None or (
            isinstance(applied["supersedes"], (str, type(None)))
            and steering._revision_matches(
                db, applied["id"], **{**fix, "reason": f"{marker}{fix['reason']}"}
            )
        )
    except Exception:
        raise IntakeError("steering store could not be read safely") from None
    if len(rows) >= steering.MAX_HISTORY_LIMIT:
        # A truncated history could hide an earlier apply or the active revision.
        raise IntakeError("too many revisions for this trigger to check replay safely")
    if not intact:
        raise IntakeError("stored revision no longer matches the approved correction")

    if applied is not None:
        status, base = "already_applied", applied["supersedes"]
    else:
        status = "new"
        base = next((r["id"] for r in rows if r["active"]), None)

    return {
        "status": status,
        "digest": _compute_digest({"content": content, "supersedes": base}),
        "content_digest": content,
        "supersedes": base,
        "revision_id": applied["id"] if applied else None,
        "active": applied["active"] if applied else False,
        "source": record,
        "correction": fix,
    }


@contextmanager
def _intake_lock(db: str | os.PathLike[str]) -> Iterator[None]:
    """Serialize concurrent ``apply`` calls between the replay check and the write."""
    try:
        path = steering._resolve_db_path(db) + _LOCK_SUFFIX
        parent = Path(path).parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.path.islink(parent):
            raise IntakeError("storage directory must not be a symlink")
        _create_private(path)
        _require_private(path)
        conn = sqlite3.connect(
            Path(path).as_uri() + "?mode=rw", uri=True, timeout=5.0, isolation_level=None
        )
    except IntakeError:
        raise
    except (JournalError, OSError, ValueError, sqlite3.Error):
        raise IntakeError("intake lock could not be opened safely") from None
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            raise IntakeError("another intake is in progress") from None
        yield
    finally:
        conn.close()


def apply(
    db: str | os.PathLike[str],
    source: object,
    correction: Correction,
    *,
    scope: IntakeScope,
    approval: str,
) -> dict[str, Any]:
    """Store the previewed correction once; replays return the earlier revision."""

    def checked() -> dict[str, Any]:
        current = preview(db, source, correction, scope=scope)
        if approval != current["digest"]:
            raise IntakeError("approval does not match the current preview")
        return current

    checked()  # refuse a bad approval before creating any file
    with _intake_lock(db):
        current = checked()
        if current["status"] == "already_applied":
            return current
        fix = current["correction"]
        try:
            revision_id = steering.record(
                db,
                fix["project"],
                fix["role"],
                fix["trigger"],
                fix["instruction"],
                fix["required"],
                fix["forbidden"],
                f"{_MARKER}{current['content_digest']} {fix['reason']}",
                approve=True,
            )
        except Exception:
            raise IntakeError(
                "steering store refused the correction: conflicting rule,"
                " revision limit or storage failure"
            ) from None
    return {**current, "status": "applied", "revision_id": revision_id, "active": True}
