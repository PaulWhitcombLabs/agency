"""Optional Slack Web API notification connector with durable SQLite receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agency.inbox import _SLACK_ERROR_RE
from agency.journal import JournalError, _create_private, _require_private

TRUSTED_HOST = "slack.com"
TRUSTED_API_PREFIX = "/api/"
ALLOWED_METHODS = frozenset(
    {
        "auth.test",
        "chat.postMessage",
        "conversations.history",
        "conversations.replies",
    }
)
TOKEN_ENV_VAR = "SLACK_BOT_TOKEN"
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 600.0
_BUSY_TIMEOUT_MS = 30_000
MAX_TEXT_LENGTH = 40000
MAX_RESPONSE_BYTES = 1024 * 1024

_CHANNEL_RE = re.compile(r"\A[CGD][A-Z0-9]{6,32}\Z")
_JOB_RE = re.compile(r"\A[A-Za-z0-9._:-]{1,128}\Z")
_TS_RE = re.compile(r"\A\d{10}\.\d{6}\Z")
_TOKEN_RE = re.compile(r"\A[\x21-\x7e]+\Z")

Transport = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]


class ChatError(Exception):
    """Base error for chat notification operations."""


class ValidationError(ChatError):
    """Raised when input or URL validation fails."""


class AuthError(ChatError):
    """Raised when bot authentication is missing or invalid."""


class DuplicateSendError(ChatError):
    """Raised when an identical notification was already sent."""


class PendingReceiptError(ChatError):
    """Raised when an identical notification is pending reconciliation."""


class ReceiptNotFoundError(ChatError):
    """Raised when no receipt exists for reconciliation."""


class ReconcileStateError(ChatError):
    """Raised when reconciliation is attempted on a non-pending receipt."""


class ReconcileNotFoundError(ChatError):
    """Raised when readback cannot verify a pending message."""


class TransportError(ChatError):
    """Raised when the Slack Web API transport fails."""


class ResponseValidationError(ChatError):
    """Raised when a Slack Web API response fails strict validation."""


@dataclass(frozen=True)
class Receipt:
    """Durable notification receipt stored in SQLite."""

    payload_hash: str
    channel: str
    job_id: str
    thread_ts: str | None
    outgoing_text: str
    status: str
    message_ts: str | None
    author_user_id: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_channel(channel: str) -> str:
    if not isinstance(channel, str) or _CHANNEL_RE.fullmatch(channel) is None:
        raise ValidationError("Invalid Slack channel ID.")
    return channel


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or _JOB_RE.fullmatch(job_id) is None:
        raise ValidationError("Invalid job ID.")
    return job_id


def validate_thread_ts(thread_ts: str | None) -> str | None:
    if thread_ts is None or thread_ts == "":
        return None
    if not isinstance(thread_ts, str) or _TS_RE.fullmatch(thread_ts) is None:
        raise ValidationError("Invalid Slack thread timestamp.")
    return thread_ts


def validate_text(text: str) -> str:
    if not isinstance(text, str) or "\x00" in text:
        raise ValidationError("Invalid notification text.")
    cleaned = text.strip()
    if not cleaned or len(cleaned) > MAX_TEXT_LENGTH:
        raise ValidationError("Notification text must be non-empty and within length limits.")
    return cleaned


def validate_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
        or timeout > MAX_TIMEOUT
    ):
        raise ValidationError(
            f"Timeout must be a finite positive number up to {MAX_TIMEOUT:g} seconds."
        )
    return float(timeout)


def format_outgoing_text(job_id: str, text: str) -> str:
    valid_job = validate_job_id(job_id)
    valid_text = validate_text(text)
    return f"[job:{valid_job}] {valid_text}"


def compute_payload_hash(
    channel: str,
    thread_ts: str | None,
    outgoing_text: str,
) -> str:
    canonical = json.dumps(
        {
            "channel": channel,
            "thread_ts": thread_ts or "",
            "text": outgoing_text,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_api_url(method: str) -> str:
    if method not in ALLOWED_METHODS:
        raise ValidationError(f"Disallowed Slack API method: {method!r}")
    url = f"https://{TRUSTED_HOST}{TRUSTED_API_PREFIX}{method}"
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != TRUSTED_HOST
        or parsed.path != f"{TRUSTED_API_PREFIX}{method}"
    ):
        raise ValidationError("Untrusted Slack API URL.")
    return url


def validate_bot_token(token: str) -> str:
    if not isinstance(token, str) or not token or not token.strip():
        raise AuthError(f"Missing required environment variable: {TOKEN_ENV_VAR}")
    if _TOKEN_RE.fullmatch(token) is None:
        raise AuthError(f"Invalid {TOKEN_ENV_VAR}: malformed Slack token.")
    return token


def read_bot_token(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    raw = source.get(TOKEN_ENV_VAR)
    if raw is None or not isinstance(raw, str) or not raw.strip():
        raise AuthError(f"Missing required environment variable: {TOKEN_ENV_VAR}")
    return validate_bot_token(raw)


def _sanitize_error(message: str, token: str | None) -> str:
    if not token:
        return message
    sanitized = message
    for variant in (token, repr(token)[1:-1], ascii(token)[1:-1]):
        if variant and variant in sanitized:
            sanitized = sanitized.replace(variant, "[REDACTED]")
    return sanitized


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        if fp is not None:
            fp.close()
        raise TransportError(f"HTTP redirects are disabled (status {code}).")

    def http_error_302(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        if fp is not None:
            fp.close()
        raise TransportError(f"HTTP redirects are disabled (status {code}).")

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def slack_http_transport(
    method: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    """Send a single HTTPS request to slack.com/api with no proxies or redirects."""
    url = build_api_url(method)
    valid_timeout = validate_timeout(timeout)
    request_headers = dict(headers)
    if method in ("chat.postMessage", "auth.test"):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request_headers["Content-Type"] = "application/json; charset=utf-8"
    else:
        body = urllib.parse.urlencode(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    try:
        with opener.open(req, timeout=valid_timeout) as resp:
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
    except TransportError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransportError(f"Slack API request failed: {exc}") from exc

    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        raise ResponseValidationError(
            f"Slack API response exceeds maximum size ({MAX_RESPONSE_BYTES} bytes)."
        )
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ResponseValidationError("Slack API returned invalid UTF-8 response.") from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ResponseValidationError("Slack API returned non-JSON response.") from exc
    if not isinstance(parsed, dict):
        raise ResponseValidationError("Slack API response must be a JSON object.")
    return parsed


def _connect(db_path: Path | str) -> sqlite3.Connection:
    abs_path = os.path.abspath(os.fspath(db_path))
    path = Path(abs_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _create_private(abs_path)
        _require_private(abs_path)
    except (JournalError, OSError) as exc:
        raise ChatError(f"Unsafe SQLite database path: {exc}") from exc
    uri = path.as_uri() + "?mode=rw"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_receipts (
                    payload_hash TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    thread_ts TEXT NOT NULL DEFAULT '',
                    outgoing_text TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'sent')),
                    message_ts TEXT,
                    author_user_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except Exception:
        conn.close()
        raise
    return conn


def _row_to_receipt(row: sqlite3.Row) -> Receipt:
    thread_val = row["thread_ts"]
    return Receipt(
        payload_hash=row["payload_hash"],
        channel=row["channel"],
        job_id=row["job_id"],
        thread_ts=thread_val if thread_val else None,
        outgoing_text=row["outgoing_text"],
        status=row["status"],
        message_ts=row["message_ts"],
        author_user_id=row["author_user_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _claim_pending(
    conn: sqlite3.Connection,
    *,
    payload_hash: str,
    channel: str,
    job_id: str,
    thread_ts: str | None,
    outgoing_text: str,
) -> Receipt:
    now = _utc_now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM chat_receipts WHERE payload_hash = ?",
            (payload_hash,),
        ).fetchone()
        if existing is not None:
            conn.execute("ROLLBACK")
            if existing["status"] == "sent":
                raise DuplicateSendError(
                    f"Notification already sent (ts={existing['message_ts']})."
                )
            raise PendingReceiptError(
                "Notification is already pending; use --reconcile instead of resending."
            )
        conn.execute(
            """
            INSERT INTO chat_receipts (
                payload_hash, channel, job_id, thread_ts, outgoing_text,
                status, message_ts, author_user_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, ?)
            """,
            (
                payload_hash,
                channel,
                job_id,
                thread_ts or "",
                outgoing_text,
                now,
                now,
            ),
        )
        conn.execute("COMMIT")
    except ChatError:
        raise
    except sqlite3.IntegrityError as exc:
        conn.execute("ROLLBACK")
        raise PendingReceiptError(
            "Concurrent claim detected; use --reconcile instead of resending."
        ) from exc
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return Receipt(
        payload_hash=payload_hash,
        channel=channel,
        job_id=job_id,
        thread_ts=thread_ts,
        outgoing_text=outgoing_text,
        status="pending",
        message_ts=None,
        author_user_id=None,
        created_at=now,
        updated_at=now,
    )


def _mark_sent(
    conn: sqlite3.Connection,
    *,
    payload_hash: str,
    message_ts: str,
    author_user_id: str | None,
) -> Receipt:
    now = _utc_now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            """
            UPDATE chat_receipts
            SET status = 'sent', message_ts = ?, author_user_id = ?, updated_at = ?
            WHERE payload_hash = ? AND status = 'pending'
            """,
            (message_ts, author_user_id, now, payload_hash),
        )
        if cursor.rowcount != 1:
            raise ReconcileStateError("Receipt is no longer pending.")
        row = conn.execute(
            "SELECT * FROM chat_receipts WHERE payload_hash = ?",
            (payload_hash,),
        ).fetchone()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return _row_to_receipt(row)


def _call_api(
    transport: Transport,
    *,
    method: str,
    payload: dict[str, Any],
    token: str,
    timeout: float,
) -> dict[str, Any]:
    build_api_url(method)
    valid_token = validate_bot_token(token)
    headers = {"Authorization": f"Bearer {valid_token}"}
    try:
        response = transport(method, payload, headers, timeout)
    except ChatError as exc:
        raise type(exc)(_sanitize_error(str(exc), valid_token)) from None
    except Exception as exc:
        raise TransportError(_sanitize_error(f"Transport failure: {exc}", valid_token)) from None
    if not isinstance(response, dict):
        raise ResponseValidationError("Slack API response must be a JSON object.")
    return response


def _validate_post_response(
    response: dict[str, Any],
    *,
    expected_channel: str,
    expected_thread_ts: str | None,
    expected_text: str,
) -> tuple[str, str | None]:
    if response.get("ok") is not True:
        err = response.get("error")
        if not isinstance(err, str) or _SLACK_ERROR_RE.fullmatch(err) is None:
            err = "unknown_error"
        raise ResponseValidationError(f"Slack chat.postMessage failed: {err}")
    if response.get("channel") != expected_channel:
        raise ResponseValidationError("Slack response channel does not match request.")
    ts = response.get("ts")
    if not isinstance(ts, str) or _TS_RE.fullmatch(ts) is None:
        raise ResponseValidationError("Slack response missing valid message timestamp.")

    message = response.get("message")
    author_user_id: str | None = None
    if isinstance(message, dict):
        msg_text = message.get("text")
        if msg_text is not None and msg_text != expected_text:
            raise ResponseValidationError("Slack response text does not match outgoing text.")
        if expected_thread_ts is not None:
            msg_thread = message.get("thread_ts")
            if msg_thread is not None and msg_thread != expected_thread_ts:
                raise ResponseValidationError("Slack response thread_ts does not match request.")
        user_val = message.get("user")
        if isinstance(user_val, str) and user_val:
            author_user_id = user_val
    return ts, author_user_id


def preview_notification(
    *,
    channel: str,
    job_id: str,
    text: str,
    thread_ts: str | None = None,
) -> dict[str, Any]:
    """Validate and preview an outgoing notification without DB or network side effects."""
    valid_channel = validate_channel(channel)
    valid_job = validate_job_id(job_id)
    valid_thread = validate_thread_ts(thread_ts)
    outgoing_text = format_outgoing_text(valid_job, text)
    payload_hash = compute_payload_hash(valid_channel, valid_thread, outgoing_text)
    return {
        "mode": "preview",
        "channel": valid_channel,
        "job_id": valid_job,
        "thread_ts": valid_thread,
        "outgoing_text": outgoing_text,
        "payload_hash": payload_hash,
    }


def send_notification(
    *,
    db_path: Path | str,
    channel: str,
    job_id: str,
    text: str,
    thread_ts: str | None = None,
    approved: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> Receipt:
    """Atomically claim a pending receipt, POST to Slack, and record the durable receipt."""
    if not approved:
        raise ValidationError("Sending requires explicit approval (--approve).")

    valid_channel = validate_channel(channel)
    valid_job = validate_job_id(job_id)
    valid_thread = validate_thread_ts(thread_ts)
    valid_timeout = validate_timeout(timeout)
    outgoing_text = format_outgoing_text(valid_job, text)
    payload_hash = compute_payload_hash(valid_channel, valid_thread, outgoing_text)
    token = read_bot_token(env)
    active_transport = slack_http_transport if transport is None else transport

    conn = _connect(db_path)
    try:
        _claim_pending(
            conn,
            payload_hash=payload_hash,
            channel=valid_channel,
            job_id=valid_job,
            thread_ts=valid_thread,
            outgoing_text=outgoing_text,
        )
        payload: dict[str, Any] = {
            "channel": valid_channel,
            "text": outgoing_text,
        }
        if valid_thread is not None:
            payload["thread_ts"] = valid_thread

        response = _call_api(
            active_transport,
            method="chat.postMessage",
            payload=payload,
            token=token,
            timeout=valid_timeout,
        )
        message_ts, author_user_id = _validate_post_response(
            response,
            expected_channel=valid_channel,
            expected_thread_ts=valid_thread,
            expected_text=outgoing_text,
        )
        return _mark_sent(
            conn,
            payload_hash=payload_hash,
            message_ts=message_ts,
            author_user_id=author_user_id,
        )
    finally:
        conn.close()


def _matches_readback_message(
    msg: Any,
    *,
    expected_user_id: str,
    expected_text: str,
    expected_thread_ts: str | None,
) -> str | None:
    if not isinstance(msg, dict):
        return None
    if msg.get("user") != expected_user_id:
        return None
    if msg.get("text") != expected_text:
        return None
    ts = msg.get("ts")
    if not isinstance(ts, str) or _TS_RE.fullmatch(ts) is None:
        return None
    msg_thread = msg.get("thread_ts")
    if expected_thread_ts is not None:
        if msg_thread != expected_thread_ts or ts == expected_thread_ts:
            return None
    else:
        if msg_thread is not None and msg_thread != ts:
            return None
    return ts


def reconcile_notification(
    *,
    db_path: Path | str,
    channel: str,
    job_id: str,
    text: str,
    thread_ts: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> Receipt:
    """Verify a pending notification via Slack readback without resending."""
    valid_channel = validate_channel(channel)
    valid_job = validate_job_id(job_id)
    valid_thread = validate_thread_ts(thread_ts)
    valid_timeout = validate_timeout(timeout)
    outgoing_text = format_outgoing_text(valid_job, text)
    payload_hash = compute_payload_hash(valid_channel, valid_thread, outgoing_text)
    token = read_bot_token(env)
    active_transport = slack_http_transport if transport is None else transport

    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM chat_receipts WHERE payload_hash = ?",
            (payload_hash,),
        ).fetchone()
        if row is None:
            raise ReceiptNotFoundError("No receipt found for the specified notification.")
        if row["status"] != "pending":
            raise ReconcileStateError("Reconcile is only allowed for pending receipts.")

        auth_resp = _call_api(
            active_transport,
            method="auth.test",
            payload={},
            token=token,
            timeout=valid_timeout,
        )
        if auth_resp.get("ok") is not True:
            raise ResponseValidationError("Slack auth.test failed.")
        auth_user_id = auth_resp.get("user_id")
        if not isinstance(auth_user_id, str) or not auth_user_id:
            raise ResponseValidationError("Slack auth.test missing user_id.")

        if valid_thread is not None:
            readback_resp = _call_api(
                active_transport,
                method="conversations.replies",
                payload={"channel": valid_channel, "ts": valid_thread},
                token=token,
                timeout=valid_timeout,
            )
        else:
            readback_resp = _call_api(
                active_transport,
                method="conversations.history",
                payload={"channel": valid_channel},
                token=token,
                timeout=valid_timeout,
            )

        if readback_resp.get("ok") is not True:
            raise ResponseValidationError("Slack readback request failed.")
        messages = readback_resp.get("messages")
        if not isinstance(messages, list):
            raise ResponseValidationError("Slack readback response missing messages list.")

        for msg in messages:
            matched_ts = _matches_readback_message(
                msg,
                expected_user_id=auth_user_id,
                expected_text=outgoing_text,
                expected_thread_ts=valid_thread,
            )
            if matched_ts is not None:
                return _mark_sent(
                    conn,
                    payload_hash=payload_hash,
                    message_ts=matched_ts,
                    author_user_id=auth_user_id,
                )

        raise ReconcileNotFoundError(
            "Pending message was not found in Slack readback; not resending."
        )
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.chat",
        description="Outbound Slack notification connector with durable SQLite receipts.",
    )
    parser.add_argument("--db", required=True, help="Path to SQLite receipt database.")
    parser.add_argument("--channel", required=True, help="Slack channel ID.")
    parser.add_argument("--job", required=True, help="Job identifier.")
    parser.add_argument("--text", required=True, help="Notification message text.")
    parser.add_argument("--thread", default=None, help="Optional Slack thread timestamp.")
    parser.add_argument("--send", action="store_true", help="Send notification (requires --approve).")
    parser.add_argument("--approve", action="store_true", help="Explicitly approve sending.")
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Reconcile a pending receipt via readback without resending.",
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
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.send and args.reconcile:
        print("Error: --send and --reconcile cannot be used together.", file=sys.stderr)
        return 1

    try:
        if args.reconcile:
            receipt = reconcile_notification(
                db_path=args.db,
                channel=args.channel,
                job_id=args.job,
                text=args.text,
                thread_ts=args.thread,
                timeout=args.timeout,
                transport=transport,
                env=env,
            )
            print(json.dumps(receipt.to_dict(), sort_keys=True))
            return 0

        if args.send:
            receipt = send_notification(
                db_path=args.db,
                channel=args.channel,
                job_id=args.job,
                text=args.text,
                thread_ts=args.thread,
                approved=args.approve,
                timeout=args.timeout,
                transport=transport,
                env=env,
            )
            print(json.dumps(receipt.to_dict(), sort_keys=True))
            return 0

        preview = preview_notification(
            channel=args.channel,
            job_id=args.job,
            text=args.text,
            thread_ts=args.thread,
        )
        print(json.dumps(preview, sort_keys=True))
        return 0
    except ChatError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
