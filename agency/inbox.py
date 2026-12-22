"""Read-only Slack inbound reader for a single explicitly scoped thread reply.

Never executes commands, never invokes models, and never posts to Slack.
Returns validated plain text with its SHA-256 hash and scope in JSON for human review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, TextIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SLACK_REPLIES_ENDPOINT = "https://slack.com/api/conversations.replies"
TOKEN_ENV_VAR = "SLACK_BOT_TOKEN"
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_BYTES = 65536
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_INTEGER_DIGITS = 4300

_CHANNEL_RE = re.compile(r"\A[CGD][A-Z0-9]{8,20}\Z")
_SENDER_RE = re.compile(r"\A[UW][A-Z0-9]{8,20}\Z")
_TS_RE = re.compile(r"\A\d{10}\.\d{6}\Z")
_SLACK_ERROR_RE = re.compile(r"\A[a-z0-9_]{1,64}\Z")
_TOKEN_RE = re.compile(r"\A[\x21-\x7E]+\Z")


class InboxError(ValueError):
    """Sanitized error raised when inbound validation or transport fails."""


@dataclass(frozen=True)
class InboxScope:
    """Exact scope for a single Slack thread reply lookup."""

    channel: str
    parent_ts: str
    message_ts: str
    sender: str

    def to_dict(self) -> dict[str, str]:
        return {
            "channel": self.channel,
            "parent_ts": self.parent_ts,
            "message_ts": self.message_ts,
            "sender": self.sender,
        }


@dataclass(frozen=True)
class InboxResult:
    """Validated read-only inbound message payload for human review."""

    ok: bool
    review_only: bool
    scope: InboxScope
    text: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "review_only": self.review_only,
            "scope": self.scope.to_dict(),
            "text": self.text,
            "sha256": self.sha256,
        }


class Transport(Protocol):
    """Callable transport interface for injectable offline testing."""

    def __call__(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, bytes]: ...


class _NoRedirectHandler(HTTPRedirectHandler):
    """Reject all HTTP redirects."""

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        if fp is not None:
            fp.close()
        raise InboxError("HTTP redirects are not allowed")


def validate_scope(scope: InboxScope) -> None:
    """Validate channel, sender, parent timestamp, and message timestamp formats."""
    if not isinstance(scope.channel, str) or _CHANNEL_RE.fullmatch(scope.channel) is None:
        raise InboxError("Invalid Slack channel ID")
    if not isinstance(scope.parent_ts, str) or _TS_RE.fullmatch(scope.parent_ts) is None:
        raise InboxError("Invalid parent timestamp")
    if not isinstance(scope.message_ts, str) or _TS_RE.fullmatch(scope.message_ts) is None:
        raise InboxError("Invalid message timestamp")
    if scope.message_ts == scope.parent_ts:
        raise InboxError("Message timestamp cannot match parent timestamp")
    if scope.message_ts < scope.parent_ts:
        raise InboxError("Message timestamp must be newer than parent timestamp")
    if not isinstance(scope.sender, str) or _SENDER_RE.fullmatch(scope.sender) is None:
        raise InboxError("Invalid allowed sender ID")


def validate_timeout(timeout: float) -> float:
    """Validate that timeout is a finite positive non-boolean bounded number."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
        or timeout > MAX_TIMEOUT_SECONDS
    ):
        raise InboxError(
            f"Timeout must be a finite positive number up to {MAX_TIMEOUT_SECONDS:g} seconds"
        )
    return float(timeout)


def validate_max_bytes(max_bytes: int) -> int:
    """Validate that max_bytes is a positive non-boolean integer within 1 MiB."""
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes <= 0
        or max_bytes > MAX_RESPONSE_BYTES
    ):
        raise InboxError(
            f"Response byte bound must be an integer between 1 and {MAX_RESPONSE_BYTES}"
        )
    return max_bytes


def validate_token(token: str) -> str:
    """Validate that a Slack token contains only safe printable ASCII header characters."""
    if not isinstance(token, str) or not token.strip():
        raise InboxError(f"Missing required {TOKEN_ENV_VAR}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise InboxError(f"Invalid {TOKEN_ENV_VAR} format")
    cleaned = token.strip(" ")
    if _TOKEN_RE.fullmatch(cleaned) is None:
        raise InboxError(f"Invalid {TOKEN_ENV_VAR} format")
    return cleaned


def build_replies_url(scope: InboxScope) -> str:
    """Build the exact Slack Web API conversations.replies URL for one reply."""
    validate_scope(scope)
    query = urlencode(
        {
            "channel": scope.channel,
            "ts": scope.parent_ts,
            "oldest": scope.message_ts,
            "latest": scope.message_ts,
            "inclusive": "true",
            "limit": "2",
        }
    )
    return f"{SLACK_REPLIES_ENDPOINT}?{query}"


def default_transport(
    url: str,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
) -> tuple[int, bytes]:
    """Perform a bounded HTTPS GET with proxies and redirects disabled."""
    if not url.startswith(f"{SLACK_REPLIES_ENDPOINT}?"):
        raise InboxError("Disallowed request URL")
    valid_timeout = validate_timeout(timeout)
    valid_max_bytes = validate_max_bytes(max_bytes)

    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    request = Request(url, headers=headers, method="GET")
    try:
        with opener.open(request, timeout=valid_timeout) as response:
            status = int(getattr(response, "status", 200))
            data = response.read(valid_max_bytes + 1)
    except InboxError:
        raise
    except HTTPError as exc:
        # The error owns the open response and stays referenced as __context__.
        if exc.fp is not None:
            exc.close()
        raise InboxError(f"Slack HTTP error: status {exc.code}") from None
    except URLError:
        raise InboxError("Slack network request failed") from None
    except OSError:
        raise InboxError("Slack transport I/O error") from None

    if len(data) > valid_max_bytes:
        raise InboxError("Response exceeded maximum byte limit")
    return status, data


def _parse_bounded_int(literal: str) -> int:
    """Bound integer size on every supported Python, including those without a limit."""
    if len(literal.lstrip("-")) > MAX_INTEGER_DIGITS:
        raise ValueError("JSON integer too large")
    return int(literal)


def _parse_response_json(status: int, body: bytes) -> dict[str, Any]:
    """Decode and validate the top-level Slack API JSON envelope."""
    if status != 200:
        raise InboxError(f"Unexpected HTTP status: {status}")
    try:
        decoded = json.loads(body.decode("utf-8"), parse_int=_parse_bounded_int)
    except (ValueError, RecursionError):
        # ValueError also covers UnicodeDecodeError and JSONDecodeError.
        raise InboxError("Invalid JSON response from Slack API") from None

    if not isinstance(decoded, dict):
        raise InboxError("Unexpected Slack API response structure")

    ok = decoded.get("ok")
    if ok is not True:
        code = decoded.get("error")
        if isinstance(code, str) and _SLACK_ERROR_RE.fullmatch(code) is not None:
            raise InboxError(f"Slack API returned error: {code}")
        raise InboxError("Slack API returned an error")
    return decoded


def _validate_message(message: dict[str, Any], scope: InboxScope) -> str:
    """Validate a single Slack message against all safety and scope rules."""
    if message.get("type") not in (None, "message"):
        raise InboxError("Rejected non-message item")

    if (
        message.get("bot_id")
        or message.get("bot_profile")
        or message.get("app_id")
        or message.get("subtype")
    ):
        raise InboxError("Rejected bot or subtype message")

    if message.get("edited"):
        raise InboxError("Rejected edited message")

    if (
        message.get("forwarded")
        or message.get("is_share")
        or message.get("attachments")
        or message.get("files")
    ):
        raise InboxError("Rejected forwarded or attachment message")

    channel = message.get("channel")
    if channel is not None and channel != scope.channel:
        raise InboxError("Rejected message with wrong channel")

    if message.get("thread_ts") != scope.parent_ts:
        raise InboxError("Rejected message with wrong thread")

    if message.get("ts") != scope.message_ts:
        raise InboxError("Rejected message with wrong timestamp")

    user = message.get("user")
    if not isinstance(user, str) or user != scope.sender:
        raise InboxError("Rejected message with wrong author")

    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        raise InboxError("Rejected empty message")

    return text


def _select_exact_message(
    payload: dict[str, Any],
    scope: InboxScope,
) -> dict[str, Any]:
    """Select the single message matching scope.message_ts."""
    if payload.get("has_more"):
        raise InboxError("Rejected truncated or ambiguous Slack response")

    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise InboxError("Missing messages list in Slack response")
    if not messages or len(messages) > 2:
        raise InboxError("Rejected ambiguous Slack response")

    matches: list[dict[str, Any]] = []
    parent_count = 0
    for item in messages:
        if not isinstance(item, dict):
            raise InboxError("Rejected malformed item in Slack response")
        ts = item.get("ts")
        if ts == scope.message_ts:
            matches.append(item)
        elif ts == scope.parent_ts:
            parent_count += 1
        else:
            raise InboxError("Rejected unexpected message in Slack response")

    if len(matches) != 1 or parent_count > 1:
        raise InboxError("Expected exactly one matching message timestamp")
    return matches[0]


def fetch_inbound_message(
    scope: InboxScope,
    token: str,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    approve_read: bool = False,
) -> InboxResult:
    """Fetch and validate one scoped Slack thread reply for human review."""
    if approve_read is not True:
        raise InboxError("Explicit approve_read=True consent is required before reading")
    validate_scope(scope)
    valid_timeout = validate_timeout(timeout)
    valid_max_bytes = validate_max_bytes(max_bytes)
    valid_token = validate_token(token)

    url = build_replies_url(scope)
    headers = {
        "Authorization": f"Bearer {valid_token}",
        "Accept": "application/json",
    }
    active_transport = transport or default_transport
    status, body = active_transport(url, headers, valid_timeout, valid_max_bytes)
    if len(body) > valid_max_bytes:
        raise InboxError("Response exceeded maximum byte limit")

    payload = _parse_response_json(status, body)
    message = _select_exact_message(payload, scope)
    text = _validate_message(message, scope)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    return InboxResult(
        ok=True,
        review_only=True,
        scope=scope,
        text=text,
        sha256=digest,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.inbox",
        description="Read-only Slack inbound fetch for one explicitly scoped thread reply.",
    )
    parser.add_argument(
        "--read",
        action="store_true",
        help="Required explicit read-only mode flag.",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="Required explicit human-approval flag for this single read.",
    )
    parser.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    parser.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    parser.add_argument("--message-ts", required=True, help="Exact reply message ts.")
    parser.add_argument("--sender", required=True, help="Exact allowed sender user ID.")
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help="Maximum response size in bytes.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint returning JSON for human review; never executes or posts."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    environ = env if env is not None else os.environ

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    if not args.read or not args.approve:
        err.write("Error: both --read and --approve are required\n")
        return 2

    token = environ.get(TOKEN_ENV_VAR, "")
    if not token.strip():
        err.write(f"Error: {TOKEN_ENV_VAR} is not set\n")
        return 2

    scope = InboxScope(
        channel=args.channel,
        parent_ts=args.parent_ts,
        message_ts=args.message_ts,
        sender=args.sender,
    )
    try:
        result = fetch_inbound_message(
            scope=scope,
            token=token,
            transport=transport,
            max_bytes=args.max_bytes,
            approve_read=bool(args.read and args.approve),
        )
    except InboxError as exc:
        err.write(f"Error: {exc}\n")
        return 1

    out.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
