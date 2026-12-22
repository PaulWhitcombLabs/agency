"""Approved completion-only Slack thread reply notifier.

Dry-run by default. Sends a fixed completion-only reply to the original Slack
thread only after:
1. Explicit separate notify consent (`approve_notify=True` / `--approve-notify`).
2. Matching approved event digest against a completed event in the state ledger.
3. Authenticated `auth.test` read confirming the expected Slack workspace.
4. Exact `conversations.replies` verification of channel, parent thread,
   original reply timestamp, and sender.
5. Atomic replay protection and pending/unknown holds in private SQLite state.

Interrupted or failed sends are never resent automatically:
- A pending claim whose receipt is already sent is finalized by reconcile
  without posting.
- An unknown outcome stays on hold; only a matching Slack readback clears it.
- A send that is definitively known not to have happened (no delivery attempt
  recorded, or an explicit pre-delivery Slack rejection) can be resent only
  through the explicit resend path with fresh notify and resend consent.

Never echoes prompts or model output, never executes commands, and never sends
implicitly.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

from .chat import (
    DEFAULT_TIMEOUT,
    TOKEN_ENV_VAR,
    ChatError,
    DuplicateSendError,
    PendingReceiptError,
    ReconcileNotFoundError,
    Transport,
    _call_api,
    preview_notification,
    read_bot_token,
    reconcile_notification,
    send_notification,
    slack_http_transport,
    validate_timeout,
)
from .dispatch import (
    _DIGEST_RE,
    DispatchError,
    _open_state_db,
    _utc_now,
    compute_approval_digest,
    event_key,
    validate_team_id,
)
from .inbox import InboxError, InboxScope, _select_exact_message, _validate_message

COMPLETION_TEXT = "Approved job completed."

_NOTIFY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notification_claims (
    event_key TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    approval_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'unknown')),
    message_ts TEXT,
    claimed_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    receipt_binding TEXT
);
"""

# Claim markers (stored in `error` on a still-pending claim) recording that the
# send is definitively known not to have happened.
_MARK_REJECTED = "slack_rejected"
_MARK_NOT_ATTEMPTED = "post_not_attempted"
_NOT_SENT_MARKERS = frozenset({_MARK_REJECTED, _MARK_NOT_ATTEMPTED})

# chat.postMessage errors that Slack returns before accepting a message. Any
# other failure (including server-side errors) is treated as an unknown outcome.
_DEFINITIVE_REJECTIONS = frozenset(
    {
        "account_inactive",
        "channel_not_found",
        "invalid_auth",
        "is_archived",
        "missing_scope",
        "msg_too_long",
        "no_text",
        "not_authed",
        "not_in_channel",
        "token_expired",
        "token_revoked",
    }
)

_LEDGER_ERROR = "State ledger error; operation refused and nothing was sent."
_LEDGER_OUTCOME_ERROR = (
    "State ledger error while recording the notification outcome; hold retained. "
    "Reconcile before any retry."
)
_NOT_SENT_MESSAGE = (
    "Completion notification is known not to have been sent; hold retained. "
    "Resending requires the explicit resend path with fresh consent."
)
_UNKNOWN_HOLD_MESSAGE = (
    "Completion notification outcome is not known to be unsent; hold retained. "
    "Reconcile via readback instead of resending."
)


class NotifyError(RuntimeError):
    """Base error for completion notification validation, consent, or delivery."""


class NotifyConsentError(NotifyError):
    """Raised when explicit separate notify consent is missing."""


class NotifyDigestError(NotifyError):
    """Raised when the approval digest is invalid or does not match the event."""


class EventStateError(NotifyError):
    """Raised when the referenced dispatch event is missing or not completed."""


class UnknownHoldError(EventStateError):
    """Raised when the referenced dispatch event is held in an unknown state."""


class WorkspaceMismatchError(NotifyError):
    """Raised when authenticated auth.test does not match expected team_id."""


class OriginalReplyMismatchError(NotifyError):
    """Raised when the original Slack thread reply does not match exact scope."""


class DuplicateNotifyError(NotifyError):
    """Raised when a completion notification was already sent for this event."""


class PendingNotifyError(NotifyError):
    """Raised when a completion notification is already pending or on hold."""


class NotSentNotifyError(PendingNotifyError):
    """Raised when a held notification is definitively known not to have been sent."""


class NotifyTransportError(NotifyError):
    """Raised when Slack transport fails or times out."""


class NotifyLedgerError(NotifyError):
    """Raised with a fixed message when the private SQLite ledger fails."""


@dataclass(frozen=True)
class NotifyResult:
    """Result of an approved completion-only Slack thread reply."""

    ok: bool
    event_key: str
    team_id: str
    channel: str
    thread_ts: str
    message_ts: str | None
    outgoing_text: str
    payload_hash: str
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "event_key": self.event_key,
            "team_id": self.team_id,
            "channel": self.channel,
            "thread_ts": self.thread_ts,
            "message_ts": self.message_ts,
            "outgoing_text": self.outgoing_text,
            "payload_hash": self.payload_hash,
            "status": self.status,
        }


def _validate_team_id(team_id: str) -> str:
    try:
        return validate_team_id(team_id)
    except DispatchError:
        raise NotifyError("Invalid Slack workspace team_id.") from None


def _validate_digest(approval_digest: str) -> str:
    if not isinstance(approval_digest, str) or _DIGEST_RE.fullmatch(approval_digest) is None:
        raise NotifyDigestError("Invalid approval digest format.")
    return approval_digest


def _job_id_for_event(key: str) -> str:
    """Derive a stable opaque correlation ID for posted notifications."""
    return "notify:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _receipt_binding(receipt_db: str | Path) -> str:
    """Opaque identity of the receipt database a claim's delivery is recorded in."""
    resolved = os.path.realpath(os.path.abspath(os.fspath(receipt_db)))
    return hashlib.sha256(resolved.encode("utf-8", "surrogateescape")).hexdigest()


def _unmarked_claim_proves_unsent(
    *,
    claim_error: str | None,
    claim_binding: str | None,
    receipt_state: tuple[str, str | None] | None,
    binding: str,
) -> bool:
    """Whether an unmarked pending claim proves that nothing was posted.

    Only a claim with no delivery receipt in the very receipt database it was
    bound to proves that. A missing receipt in any other database proves nothing.
    """
    return (
        claim_error is None
        and receipt_state is None
        and isinstance(claim_binding, str)
        and hmac.compare_digest(claim_binding, binding)
    )


def _ensure_notify_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_NOTIFY_SCHEMA_SQL)
    columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(notification_claims)").fetchall()
    }
    if "receipt_binding" not in columns:
        conn.execute("ALTER TABLE notification_claims ADD COLUMN receipt_binding TEXT")


class _PostObserver:
    """Transport wrapper recording whether a post was attempted or rejected."""

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        self.attempted = False
        self.rejected = False

    def __call__(
        self,
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        if method != "chat.postMessage":
            return self._inner(method, payload, headers, timeout)
        self.attempted = True
        response = self._inner(method, payload, headers, timeout)
        if isinstance(response, dict) and response.get("ok") is False:
            error = response.get("error")
            if isinstance(error, str) and error in _DEFINITIVE_REJECTIONS:
                self.rejected = True
        return response


def preview_completion_notification(
    *,
    scope: InboxScope,
    expected_team_id: str,
    approval_digest: str,
) -> dict[str, Any]:
    """Validate and preview a completion-only reply without DB or network calls."""
    try:
        key = event_key(scope)
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    valid_team_id = _validate_team_id(expected_team_id)
    valid_digest = _validate_digest(approval_digest)
    try:
        preview = preview_notification(
            channel=scope.channel,
            job_id=_job_id_for_event(key),
            text=COMPLETION_TEXT,
            thread_ts=scope.parent_ts,
        )
    except ChatError as exc:
        raise NotifyError(str(exc)) from None

    return {
        "mode": "preview",
        "event_key": key,
        "team_id": valid_team_id,
        "approval_digest": valid_digest,
        "channel": preview["channel"],
        "thread_ts": preview["thread_ts"],
        "job_id": preview["job_id"],
        "outgoing_text": preview["outgoing_text"],
        "payload_hash": preview["payload_hash"],
    }


def _check_ledger_preflight(
    state_db: str | Path,
    *,
    key: str,
    expected_team_id: str,
    approval_digest: str,
    allow_pending_notify: bool = False,
) -> tuple[str, str, tuple[str, str | None, str | None] | None]:
    """Return (host, provider, claim) where claim is (status, error, receipt_binding)."""
    # Every caller requires an existing completed dispatch event, so the ledger
    # must already exist. Opening a missing path would create it (and its
    # parent directories and claims table), so refuse first.
    if not os.path.lexists(os.path.abspath(os.fspath(state_db))):
        raise EventStateError(
            "State ledger was not found; nothing was created or sent."
        )
    try:
        with _open_state_db(state_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_notify_schema(conn)
                table_row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'event_claims'"
                ).fetchone()
                if table_row is None:
                    conn.execute("COMMIT")
                    raise EventStateError(
                        f"Event {key!r} was not found in the state ledger."
                    )
                columns = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(event_claims)").fetchall()
                }
                if "team_id" not in columns:
                    conn.execute("COMMIT")
                    raise WorkspaceMismatchError(
                        "State ledger event_claims is missing required team_id column."
                    )
                if "host" not in columns or "provider" not in columns:
                    conn.execute("COMMIT")
                    raise EventStateError(
                        "State ledger event_claims is missing required host/provider columns."
                    )
                event_row = conn.execute(
                    "SELECT status, approval_digest, team_id, host, provider FROM event_claims WHERE event_key = ?",
                    (key,),
                ).fetchone()
                notify_row = conn.execute(
                    "SELECT status, message_ts, approval_digest, error, receipt_binding "
                    "FROM notification_claims WHERE event_key = ?",
                    (key,),
                ).fetchone()
                conn.execute("COMMIT")
            except NotifyError:
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_ERROR) from None

    if event_row is None:
        raise EventStateError(f"Event {key!r} was not found in the state ledger.")

    event_status, recorded_digest, recorded_team_id, recorded_host, recorded_provider = (
        event_row[0],
        event_row[1],
        event_row[2],
        event_row[3],
        event_row[4],
    )
    if not isinstance(recorded_team_id, str) or not hmac.compare_digest(
        recorded_team_id, expected_team_id
    ):
        raise WorkspaceMismatchError(
            "Recorded event team_id is missing or does not match expected team_id."
        )

    if not isinstance(recorded_digest, str) or not hmac.compare_digest(
        recorded_digest, approval_digest
    ):
        raise NotifyDigestError(
            "Approval digest does not match the recorded event digest."
        )

    if event_status == "unknown":
        raise UnknownHoldError(
            f"Event {key!r} is on unknown outcome hold; refusing completion reply."
        )
    if event_status != "completed":
        raise EventStateError(
            f"Event {key!r} is not completed (status={event_status!r})."
        )

    if (
        not isinstance(recorded_host, str)
        or not recorded_host.strip()
        or not isinstance(recorded_provider, str)
        or not recorded_provider.strip()
    ):
        raise EventStateError(
            f"Event {key!r} is missing required nonempty host/provider metadata."
        )

    if allow_pending_notify:
        if notify_row is None:
            raise EventStateError(
                f"No notification claim found to reconcile for event {key!r}."
            )
        notify_status, _notify_ts, notify_digest = (
            notify_row[0],
            notify_row[1],
            notify_row[2],
        )
        if not isinstance(notify_digest, str) or not hmac.compare_digest(
            notify_digest, approval_digest
        ):
            raise NotifyDigestError(
                "Approval digest does not match the recorded notification claim digest."
            )
        if notify_status == "sent":
            raise DuplicateNotifyError(
                f"Completion notification for event {key!r} was already sent."
            )
        if notify_status not in ("pending", "unknown"):
            raise PendingNotifyError(
                f"Completion notification for event {key!r} is in unexpected state {notify_status!r}."
            )
        return (
            recorded_host,
            recorded_provider,
            (notify_status, notify_row[3], notify_row[4]),
        )

    if notify_row is not None:
        notify_status = notify_row[0]
        if notify_status == "sent":
            raise DuplicateNotifyError(
                f"Completion notification for event {key!r} was already sent."
            )
        raise PendingNotifyError(
            f"Completion notification for event {key!r} is already {notify_status!r}."
        )
    return recorded_host, recorded_provider, None


def _read_receipt_state(
    receipt_db: str | Path,
    *,
    payload_hash: str,
) -> tuple[str, str | None] | None:
    """Return (status, message_ts) of the delivery receipt, or None if absent."""
    try:
        with _open_state_db(receipt_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                table_row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_receipts'"
                ).fetchone()
                if table_row is None:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute(
                    "SELECT status, message_ts FROM chat_receipts WHERE payload_hash = ?",
                    (payload_hash,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_ERROR) from None

    if row is None:
        return None
    return row[0], row[1]


def _check_receipt_preflight(
    receipt_db: str | Path,
    *,
    payload_hash: str,
) -> None:
    row = _read_receipt_state(receipt_db, payload_hash=payload_hash)
    if row is not None:
        if row[0] == "sent":
            raise DuplicateNotifyError(
                "Completion notification receipt is already marked sent."
            )
        raise PendingNotifyError(
            "Completion notification receipt is already pending; reconcile instead of resending."
        )


def _claim_notification(
    state_db: str | Path,
    *,
    key: str,
    team_id: str,
    approval_digest: str,
    receipt_binding: str,
) -> None:
    try:
        with _open_state_db(state_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_notify_schema(conn)
                existing = conn.execute(
                    "SELECT status FROM notification_claims WHERE event_key = ?",
                    (key,),
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    if existing[0] == "sent":
                        raise DuplicateNotifyError(
                            f"Completion notification for event {key!r} was already sent."
                        )
                    raise PendingNotifyError(
                        f"Completion notification for event {key!r} is already {existing[0]!r}."
                    )
                conn.execute(
                    "INSERT INTO notification_claims "
                    "(event_key, team_id, approval_digest, status, message_ts, claimed_at, "
                    "finished_at, error, receipt_binding) "
                    "VALUES (?, ?, ?, 'pending', NULL, ?, NULL, NULL, ?)",
                    (key, team_id, approval_digest, _utc_now(), receipt_binding),
                )
                conn.execute("COMMIT")
            except NotifyError:
                raise
            except sqlite3.IntegrityError:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise PendingNotifyError(
                    f"Concurrent notification claim detected for event {key!r}."
                ) from None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_ERROR) from None


def _begin_resend(
    state_db: str | Path,
    *,
    key: str,
    expected_error: str | None,
    expected_binding: str | None,
    receipt_binding: str,
) -> None:
    """Atomically take over a known-not-sent pending claim for one resend."""
    try:
        with _open_state_db(state_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_notify_schema(conn)
                cursor = conn.execute(
                    "UPDATE notification_claims "
                    "SET error = NULL, claimed_at = ?, finished_at = NULL, receipt_binding = ? "
                    "WHERE event_key = ? AND status = 'pending' "
                    "AND error IS ? AND receipt_binding IS ?",
                    (_utc_now(), receipt_binding, key, expected_error, expected_binding),
                )
                taken = cursor.rowcount == 1
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_ERROR) from None

    if not taken:
        raise PendingNotifyError(_UNKNOWN_HOLD_MESSAGE)


def _release_unsent_receipt(
    receipt_db: str | Path,
    *,
    payload_hash: str,
) -> None:
    """Drop the pending receipt of a send that is known not to have happened."""
    try:
        with _open_state_db(receipt_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                table_row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_receipts'"
                ).fetchone()
                if table_row is not None:
                    conn.execute(
                        "DELETE FROM chat_receipts WHERE payload_hash = ? AND status = 'pending'",
                        (payload_hash,),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_OUTCOME_ERROR) from None


def _finish_notification(
    state_db: str | Path,
    *,
    key: str,
    status: str,
    message_ts: str | None,
    error: str | None,
) -> None:
    try:
        with _open_state_db(state_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_notify_schema(conn)
                # A sent claim is final. An unknown hold is never downgraded
                # back to pending: a not-sent marker from one actor cannot
                # vouch for a post another actor may have delivered.
                conn.execute(
                    "UPDATE notification_claims "
                    "SET status = ?, message_ts = ?, finished_at = ?, error = ? "
                    "WHERE event_key = ? AND status != 'sent' "
                    "AND (status = 'pending' OR ? != 'pending')",
                    (status, message_ts, _utc_now(), error, key, status),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_OUTCOME_ERROR) from None


def _confirm_workspace(
    transport: Transport,
    *,
    expected_team_id: str,
    token: str,
    timeout: float,
) -> None:
    try:
        auth_resp = _call_api(
            transport,
            method="auth.test",
            payload={},
            token=token,
            timeout=timeout,
        )
    except ChatError as exc:
        raise NotifyTransportError(str(exc)) from None

    if auth_resp.get("ok") is not True:
        raise WorkspaceMismatchError("Slack auth.test failed.")
    actual_team_id = auth_resp.get("team_id")
    if not isinstance(actual_team_id, str) or not hmac.compare_digest(
        actual_team_id, expected_team_id
    ):
        raise WorkspaceMismatchError(
            "Authenticated Slack workspace does not match expected team_id."
        )


def _confirm_original_reply(
    transport: Transport,
    *,
    scope: InboxScope,
    expected_team_id: str,
    token: str,
    timeout: float,
) -> str:
    try:
        resp = _call_api(
            transport,
            method="conversations.replies",
            payload={
                "channel": scope.channel,
                "ts": scope.parent_ts,
                "oldest": scope.message_ts,
                "latest": scope.message_ts,
                "inclusive": "true",
                "limit": "2",
            },
            token=token,
            timeout=timeout,
        )
    except ChatError as exc:
        raise NotifyTransportError(str(exc)) from None

    if resp.get("ok") is not True:
        raise OriginalReplyMismatchError("Slack conversations.replies check failed.")

    for team_field in ("team", "team_id"):
        resp_team = resp.get(team_field)
        if resp_team is not None and (
            not isinstance(resp_team, str)
            or not hmac.compare_digest(resp_team, expected_team_id)
        ):
            raise WorkspaceMismatchError(
                "Slack conversations.replies team does not match expected team_id."
            )

    try:
        msg = _select_exact_message(resp, scope)
    except InboxError as exc:
        raise OriginalReplyMismatchError(str(exc)) from None

    for team_field in ("team", "team_id"):
        msg_team = msg.get(team_field)
        if msg_team is not None and (
            not isinstance(msg_team, str)
            or not hmac.compare_digest(msg_team, expected_team_id)
        ):
            raise WorkspaceMismatchError(
                "Original reply team does not match expected team_id."
            )

    try:
        return _validate_message(msg, scope)
    except InboxError as exc:
        raise OriginalReplyMismatchError(str(exc)) from None


def _verify_original_reply_digest(
    *,
    scope: InboxScope,
    original_text: str,
    recorded_host: str,
    recorded_provider: str,
    expected_team_id: str,
    approval_digest: str,
) -> None:
    try:
        recomputed_digest = compute_approval_digest(
            scope=scope,
            text=original_text,
            host=recorded_host,
            provider=recorded_provider,
            expected_team_id=expected_team_id,
        )
    except DispatchError as exc:
        raise NotifyDigestError(str(exc)) from None
    if not hmac.compare_digest(recomputed_digest, approval_digest):
        raise NotifyDigestError(
            "Original reply text does not match the approved event digest."
        )


def notify_completion(
    *,
    state_db: str | Path,
    scope: InboxScope,
    expected_team_id: str,
    approval_digest: str,
    approve_notify: bool = False,
    receipt_db: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> NotifyResult:
    """Send an approved completion-only reply to the original Slack thread."""
    if approve_notify is not True:
        raise NotifyConsentError(
            "Explicit separate notify consent is required before sending."
        )

    try:
        key = event_key(scope)
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None

    valid_team_id = _validate_team_id(expected_team_id)
    valid_digest = _validate_digest(approval_digest)
    try:
        valid_timeout = validate_timeout(timeout)
        token = read_bot_token(env)
    except ChatError as exc:
        raise NotifyError(str(exc)) from None

    target_receipt_db = state_db if receipt_db is None else receipt_db
    preview = preview_completion_notification(
        scope=scope,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )

    recorded_host, recorded_provider, _claim = _check_ledger_preflight(
        state_db,
        key=key,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )
    _check_receipt_preflight(
        target_receipt_db,
        payload_hash=preview["payload_hash"],
    )

    active_transport = slack_http_transport if transport is None else transport
    _confirm_workspace(
        active_transport,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    original_text = _confirm_original_reply(
        active_transport,
        scope=scope,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    _verify_original_reply_digest(
        scope=scope,
        original_text=original_text,
        recorded_host=recorded_host,
        recorded_provider=recorded_provider,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )

    _claim_notification(
        state_db,
        key=key,
        team_id=valid_team_id,
        approval_digest=valid_digest,
        receipt_binding=_receipt_binding(target_receipt_db),
    )

    return _send_claimed_notification(
        state_db=state_db,
        receipt_db=target_receipt_db,
        key=key,
        scope=scope,
        team_id=valid_team_id,
        timeout=valid_timeout,
        transport=active_transport,
        token=token,
    )


def _record_outcome(
    state_db: str | Path,
    *,
    key: str,
    status: str,
    message_ts: str | None,
    error: str | None,
) -> None:
    try:
        _finish_notification(
            state_db,
            key=key,
            status=status,
            message_ts=message_ts,
            error=error,
        )
    except NotifyLedgerError:
        raise NotifyLedgerError(_LEDGER_OUTCOME_ERROR) from None


def _send_claimed_notification(
    *,
    state_db: str | Path,
    receipt_db: str | Path,
    key: str,
    scope: InboxScope,
    team_id: str,
    timeout: float,
    transport: Transport,
    token: str,
) -> NotifyResult:
    """Post once for an already-claimed notification and record the outcome."""
    observer = _PostObserver(transport)
    try:
        receipt = send_notification(
            db_path=receipt_db,
            channel=scope.channel,
            job_id=_job_id_for_event(key),
            text=COMPLETION_TEXT,
            thread_ts=scope.parent_ts,
            approved=True,
            timeout=timeout,
            transport=observer,
            env={TOKEN_ENV_VAR: token},
        )
    except DuplicateSendError as exc:
        _record_outcome(
            state_db,
            key=key,
            status="sent",
            message_ts=None,
            error=None,
        )
        raise DuplicateNotifyError(str(exc)) from None
    except PendingReceiptError as exc:
        _record_outcome(
            state_db,
            key=key,
            status="unknown",
            message_ts=None,
            error="receipt_pending",
        )
        raise PendingNotifyError(str(exc)) from None
    except Exception:
        if not observer.attempted or observer.rejected:
            # Definitively not sent: keep the claim pending with a marker so
            # only the explicit resend path can release it.
            _record_outcome(
                state_db,
                key=key,
                status="pending",
                message_ts=None,
                error=_MARK_REJECTED if observer.rejected else _MARK_NOT_ATTEMPTED,
            )
            raise NotSentNotifyError(_NOT_SENT_MESSAGE) from None
        _record_outcome(
            state_db,
            key=key,
            status="unknown",
            message_ts=None,
            error="notify_outcome_unknown",
        )
        raise NotifyTransportError(
            "Completion notification outcome unknown; pending hold recorded."
        ) from None

    _record_outcome(
        state_db,
        key=key,
        status="sent",
        message_ts=receipt.message_ts,
        error=None,
    )

    return NotifyResult(
        ok=True,
        event_key=key,
        team_id=team_id,
        channel=receipt.channel,
        thread_ts=scope.parent_ts,
        message_ts=receipt.message_ts,
        outgoing_text=receipt.outgoing_text,
        payload_hash=receipt.payload_hash,
        status=receipt.status,
    )


def resend_unsent_completion_notification(
    *,
    state_db: str | Path,
    scope: InboxScope,
    expected_team_id: str,
    approval_digest: str,
    approve_notify: bool = False,
    approve_resend: bool = False,
    receipt_db: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> NotifyResult:
    """Resend a held notification only when it is definitively known not sent.

    Requires fresh notify and resend consent on every call. Refuses unknown
    outcomes and any pending claim whose delivery may have been attempted.
    """
    if approve_notify is not True or approve_resend is not True:
        raise NotifyConsentError(
            "Explicit notify consent and explicit resend consent are both required."
        )

    try:
        key = event_key(scope)
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None

    valid_team_id = _validate_team_id(expected_team_id)
    valid_digest = _validate_digest(approval_digest)
    try:
        valid_timeout = validate_timeout(timeout)
        token = read_bot_token(env)
    except ChatError as exc:
        raise NotifyError(str(exc)) from None

    target_receipt_db = state_db if receipt_db is None else receipt_db
    preview = preview_completion_notification(
        scope=scope,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )

    recorded_host, recorded_provider, claim = _check_ledger_preflight(
        state_db,
        key=key,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
        allow_pending_notify=True,
    )
    if claim is None or claim[0] != "pending":
        raise PendingNotifyError(_UNKNOWN_HOLD_MESSAGE)
    _claim_status, claim_error, claim_binding = claim

    receipt_state = _read_receipt_state(
        target_receipt_db,
        payload_hash=preview["payload_hash"],
    )
    if receipt_state is not None and receipt_state[0] == "sent":
        raise DuplicateNotifyError(
            "Completion notification receipt is already marked sent; reconcile instead of resending."
        )

    binding = _receipt_binding(target_receipt_db)
    marked_not_sent = claim_error in _NOT_SENT_MARKERS
    if not marked_not_sent and not _unmarked_claim_proves_unsent(
        claim_error=claim_error,
        claim_binding=claim_binding,
        receipt_state=receipt_state,
        binding=binding,
    ):
        raise PendingNotifyError(_UNKNOWN_HOLD_MESSAGE)

    active_transport = slack_http_transport if transport is None else transport
    _confirm_workspace(
        active_transport,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    original_text = _confirm_original_reply(
        active_transport,
        scope=scope,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    _verify_original_reply_digest(
        scope=scope,
        original_text=original_text,
        recorded_host=recorded_host,
        recorded_provider=recorded_provider,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )

    _begin_resend(
        state_db,
        key=key,
        expected_error=claim_error,
        expected_binding=claim_binding,
        receipt_binding=binding,
    )
    if marked_not_sent:
        _release_unsent_receipt(
            target_receipt_db,
            payload_hash=preview["payload_hash"],
        )

    return _send_claimed_notification(
        state_db=state_db,
        receipt_db=target_receipt_db,
        key=key,
        scope=scope,
        team_id=valid_team_id,
        timeout=valid_timeout,
        transport=active_transport,
        token=token,
    )


def reconcile_completion_notification(
    *,
    state_db: str | Path,
    scope: InboxScope,
    expected_team_id: str,
    approval_digest: str,
    approve_read: bool = False,
    receipt_db: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> NotifyResult:
    """Reconcile an ambiguous pending/unknown completion notification via readback without resending."""
    if approve_read is not True:
        raise NotifyConsentError(
            "Explicit read consent is required before reconciling."
        )

    try:
        key = event_key(scope)
    except DispatchError as exc:
        raise NotifyError(str(exc)) from None

    valid_team_id = _validate_team_id(expected_team_id)
    valid_digest = _validate_digest(approval_digest)
    try:
        valid_timeout = validate_timeout(timeout)
        token = read_bot_token(env)
    except ChatError as exc:
        raise NotifyError(str(exc)) from None

    preview = preview_completion_notification(
        scope=scope,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )
    recorded_host, recorded_provider, claim = _check_ledger_preflight(
        state_db,
        key=key,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
        allow_pending_notify=True,
    )
    if claim is None:
        raise PendingNotifyError(_UNKNOWN_HOLD_MESSAGE)
    claim_status, claim_error, claim_binding = claim

    active_transport = slack_http_transport if transport is None else transport
    _confirm_workspace(
        active_transport,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    original_text = _confirm_original_reply(
        active_transport,
        scope=scope,
        expected_team_id=valid_team_id,
        token=token,
        timeout=valid_timeout,
    )
    _verify_original_reply_digest(
        scope=scope,
        original_text=original_text,
        recorded_host=recorded_host,
        recorded_provider=recorded_provider,
        expected_team_id=valid_team_id,
        approval_digest=valid_digest,
    )

    target_receipt_db = state_db if receipt_db is None else receipt_db
    receipt_state = _read_receipt_state(
        target_receipt_db,
        payload_hash=preview["payload_hash"],
    )
    if receipt_state is not None and receipt_state[0] == "sent":
        # The post already succeeded and its receipt is durable; only the claim
        # update was interrupted. Finalize from the receipt without posting.
        _record_outcome(
            state_db,
            key=key,
            status="sent",
            message_ts=receipt_state[1],
            error=None,
        )
        return NotifyResult(
            ok=True,
            event_key=key,
            team_id=valid_team_id,
            channel=preview["channel"],
            thread_ts=scope.parent_ts,
            message_ts=receipt_state[1],
            outgoing_text=preview["outgoing_text"],
            payload_hash=preview["payload_hash"],
            status="sent",
        )
    if claim_status == "pending" and (
        claim_error in _NOT_SENT_MARKERS
        or _unmarked_claim_proves_unsent(
            claim_error=claim_error,
            claim_binding=claim_binding,
            receipt_state=receipt_state,
            binding=_receipt_binding(target_receipt_db),
        )
    ):
        raise NotSentNotifyError(_NOT_SENT_MESSAGE)
    if receipt_state is None:
        raise PendingNotifyError(_UNKNOWN_HOLD_MESSAGE)

    try:
        receipt = reconcile_notification(
            db_path=target_receipt_db,
            channel=scope.channel,
            job_id=_job_id_for_event(key),
            text=COMPLETION_TEXT,
            thread_ts=scope.parent_ts,
            timeout=valid_timeout,
            transport=active_transport,
            env={TOKEN_ENV_VAR: token},
        )
    except ReconcileNotFoundError:
        _record_outcome(
            state_db,
            key=key,
            status="unknown",
            message_ts=None,
            error="reconcile_not_found",
        )
        raise PendingNotifyError(
            "Ambiguous completion notification was not found in Slack readback; hold retained without resending."
        ) from None
    except ChatError as exc:
        raise NotifyTransportError(str(exc)) from None
    except sqlite3.Error:
        raise NotifyLedgerError(_LEDGER_OUTCOME_ERROR) from None

    _record_outcome(
        state_db,
        key=key,
        status="sent",
        message_ts=receipt.message_ts,
        error=None,
    )

    return NotifyResult(
        ok=True,
        event_key=key,
        team_id=valid_team_id,
        channel=receipt.channel,
        thread_ts=scope.parent_ts,
        message_ts=receipt.message_ts,
        outgoing_text=receipt.outgoing_text,
        payload_hash=receipt.payload_hash,
        status=receipt.status,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.notify",
        description=(
            "Dry-by-default approved completion-only Slack thread reply notifier."
        ),
    )
    parser.add_argument(
        "--state-db",
        required=True,
        help="Path to private SQLite state ledger.",
    )
    parser.add_argument(
        "--receipt-db",
        default=None,
        help="Optional separate SQLite receipt database (defaults to --state-db).",
    )
    parser.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    parser.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    parser.add_argument("--message-ts", required=True, help="Exact original reply ts.")
    parser.add_argument("--sender", required=True, help="Exact original sender user ID.")
    parser.add_argument("--team-id", required=True, help="Expected Slack workspace team_id.")
    parser.add_argument(
        "--approval-digest",
        required=True,
        help="SHA-256 digest matching the approved completed event.",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Send the completion-only reply (requires --approve-notify).",
    )
    parser.add_argument(
        "--approve-notify",
        action="store_true",
        help="Explicit separate consent to send the completion-only reply.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Reconcile an ambiguous pending/unknown notification via readback without resending (requires --approve-read).",
    )
    parser.add_argument(
        "--approve-read",
        action="store_true",
        help="Explicit read consent to reconcile an ambiguous notification via Slack readback.",
    )
    parser.add_argument(
        "--resend-unsent",
        action="store_true",
        help=(
            "Resend a held notification that is definitively known not sent "
            "(requires --approve-notify and --approve-resend)."
        ),
    )
    parser.add_argument(
        "--approve-resend",
        action="store_true",
        help="Explicit fresh consent to resend a known-not-sent notification.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="HTTP request timeout in seconds.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint; dry-run preview by default, explicit consent required to send."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = _build_parser()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    scope = InboxScope(
        channel=args.channel,
        parent_ts=args.parent_ts,
        message_ts=args.message_ts,
        sender=args.sender,
    )

    if args.send and args.reconcile:
        err.write("error: --send and --reconcile cannot be used together\n")
        return 2

    if args.resend_unsent:
        if args.send or args.reconcile:
            err.write(
                "error: --resend-unsent cannot be used with --send or --reconcile\n"
            )
            return 2
        if not args.approve_notify or not args.approve_resend:
            err.write(
                "error: --approve-notify and --approve-resend are required with --resend-unsent\n"
            )
            return 2
        try:
            result = resend_unsent_completion_notification(
                state_db=args.state_db,
                scope=scope,
                expected_team_id=args.team_id,
                approval_digest=args.approval_digest,
                approve_notify=True,
                approve_resend=True,
                receipt_db=args.receipt_db,
                timeout=args.timeout,
                transport=transport,
                env=env,
            )
        except NotifyError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
        return 0

    if args.reconcile:
        if not args.approve_read:
            err.write("error: --approve-read is required with --reconcile\n")
            return 2
        try:
            result = reconcile_completion_notification(
                state_db=args.state_db,
                scope=scope,
                expected_team_id=args.team_id,
                approval_digest=args.approval_digest,
                approve_read=True,
                receipt_db=args.receipt_db,
                timeout=args.timeout,
                transport=transport,
                env=env,
            )
        except NotifyError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
        return 0

    if args.send:
        if not args.approve_notify:
            err.write("error: --approve-notify is required with --send\n")
            return 2
        try:
            result = notify_completion(
                state_db=args.state_db,
                scope=scope,
                expected_team_id=args.team_id,
                approval_digest=args.approval_digest,
                approve_notify=True,
                receipt_db=args.receipt_db,
                timeout=args.timeout,
                transport=transport,
                env=env,
            )
        except NotifyError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
        return 0

    try:
        preview = preview_completion_notification(
            scope=scope,
            expected_team_id=args.team_id,
            approval_digest=args.approval_digest,
        )
    except NotifyError as exc:
        err.write(f"error: {exc}\n")
        return 1
    out.write(json.dumps(preview, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
