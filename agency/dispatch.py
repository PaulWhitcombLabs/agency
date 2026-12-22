"""Approved workflow composing allowlisted Slack read, capacity slots, and remote run.

Offline by default. Requires explicit read consent to fetch one scoped Slack
thread reply for human review, and a separate approval digest binding the exact
user-reviewed text, event scope, target SSH host, and provider before any
capacity claim or remote run occurs.

Replay across retries is blocked via a private (0600) persistent SQLite atomic
event claim even if the target host changes or a prior failure was uncertain.
Slack text is treated strictly as inert data: it is never interpreted as a
command, and model output is never sent back to Slack.

Trust boundary. Every entry point here is driven by one trusted local human
operator. That operator, not this module, selects the state ledger
(``state_db``) and capacity ledger (``capacity_db``) by path and supplies the
consent flags, the approval digest, and any ``expected_team_id``. The module
checks that those inputs are well formed and mutually consistent and that the
selected files are private; it cannot tell whether the operator picked the
right ledger, and replay protection only holds within the one ledger that was
selected. A team ID given to the send step is an operator assertion bound into
the digest and the claim row. It is not re-verified against Slack at send
time and is not proof of which workspace a message came from.

Unresolved events. A claim left ``claimed`` (the process was interrupted) or
``unknown`` (the remote outcome could not be determined) is never sent again
and is never reported as successful. It stays unresolved until the operator
runs the explicit reconcile step with evidence, which records an outcome and
still never sends anything.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence, TextIO
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .capacity import (
    CapacityError,
    InvalidCapacityError,
    allocate,
    parse_slots,
    release,
)
from .chat import _utc_now
from .inbox import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    TOKEN_ENV_VAR,
    InboxError,
    InboxScope,
    Transport,
    _SLACK_ERROR_RE,
    _parse_response_json,
    _select_exact_message,
    default_transport,
    fetch_inbound_message,
    validate_max_bytes,
    validate_scope,
    validate_timeout as validate_inbox_timeout,
    validate_token as validate_inbox_token,
)
from .journal import JournalError, _create_private, _require_private
from .providers import MAX_PROMPT_BYTES
from .remote import (
    ALLOWED_PROVIDERS,
    RemoteError,
    run_remote,
    validate_host,
    validate_provider,
    validate_request,
    validate_timeout,
)

DIGEST_VERSION = 1
SLACK_AUTH_TEST_ENDPOINT = "https://slack.com/api/auth.test"
_BUSY_TIMEOUT_MS = 30_000
_DIGEST_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_TEAM_ID_RE = re.compile(r"\AT[A-Z0-9]{8,20}\Z")
# Token characters are checked by the inbox validator; dispatch also bounds the length.
_MAX_TOKEN_CHARS = 4096
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

MAX_EVIDENCE_CHARS = 1024
RECONCILE_OUTCOMES = ("completed", "failed")
_UNRESOLVED_STATUSES = ("claimed", "unknown")
_KNOWN_STATUSES = ("claimed", "completed", "failed", "unknown")
_OPTIONAL_STATE_COLUMNS = (
    "team_id",
    "reconciled_from",
    "reconciled_at",
    "reconciliation_evidence",
)

_STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS event_claims (
    event_key TEXT PRIMARY KEY,
    host TEXT NOT NULL CHECK (length(trim(host)) > 0),
    provider TEXT NOT NULL CHECK (length(trim(provider)) > 0),
    approval_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claimed', 'completed', 'failed', 'unknown')),
    claimed_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    team_id TEXT,
    reconciled_from TEXT,
    reconciled_at TEXT,
    reconciliation_evidence TEXT
);
"""

RemoteRunner = Callable[..., str]
TeamLookup = Callable[[str, float, int], str]


class DispatchError(RuntimeError):
    """Base error for dispatch workflow validation, consent, replay, or execution."""


class ConsentError(DispatchError):
    """Raised when explicit read or send consent is missing."""


class ApprovalDigestError(DispatchError):
    """Raised when the approval digest does not match exact text, event, host, and provider."""


class ReplayError(DispatchError):
    """Raised when an event has already been claimed (completed, active, or failed)."""


@dataclass(frozen=True)
class ReviewPayload:
    """Human-reviewable payload from an explicit read-only Slack fetch.

    ``team_id`` is the operator-supplied expected team ID after it matched the
    workspace the token authenticates to (and any team fields present in the
    reply). It is ``None`` when no expected team was supplied.
    """

    ok: bool
    review_only: bool
    event: InboxScope
    event_key: str
    text: str
    text_sha256: str
    host: str | None = None
    provider: str | None = None
    approval_digest: str | None = None
    team_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "review_only": self.review_only,
            "event": self.event.to_dict(),
            "event_key": self.event_key,
            "text": self.text,
            "text_sha256": self.text_sha256,
        }
        if self.host is not None:
            data["host"] = self.host
        if self.provider is not None:
            data["provider"] = self.provider
        if self.approval_digest is not None:
            data["approval_digest"] = self.approval_digest
        if self.team_id is not None:
            data["team_id"] = self.team_id
        return data


@dataclass(frozen=True)
class DispatchResult:
    """Result of an approved remote dispatch; reply is returned locally and never sent to Slack.

    ``team_id`` echoes the operator-supplied ``expected_team_id`` that was
    bound into the approval digest and the claim row. It is not verified
    against Slack by the send step. ``notification_eligible`` only says such
    a team-bound digest was supplied. ``capacity_release_pending`` is True
    when the run completed and was recorded but its capacity slot could not
    be released and still needs an explicit verified release.
    """

    ok: bool
    event: InboxScope
    event_key: str
    host: str
    provider: str
    approval_digest: str
    reply: str
    team_id: str | None = None
    notification_eligible: bool = False
    capacity_release_pending: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "event": self.event.to_dict(),
            "event_key": self.event_key,
            "host": self.host,
            "provider": self.provider,
            "approval_digest": self.approval_digest,
            "reply": self.reply,
            "notification_eligible": self.notification_eligible,
        }
        if self.team_id is not None:
            data["team_id"] = self.team_id
        if self.capacity_release_pending:
            data["capacity_release_pending"] = True
        return data


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome recorded by an explicit, evidence-backed reconciliation.

    The evidence text is stored in the private ledger only; this result
    carries its SHA-256 so output does not repeat operator-written text.
    """

    ok: bool
    event_key: str
    previous_status: str
    status: str
    evidence_sha256: str
    reconciled_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "event_key": self.event_key,
            "previous_status": self.previous_status,
            "status": self.status,
            "evidence_sha256": self.evidence_sha256,
            "reconciled_at": self.reconciled_at,
        }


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
        raise DispatchError("HTTP redirects are not allowed")


def validate_team_id(team_id: str) -> str:
    """Validate a strict bounded Slack workspace team ID."""
    if not isinstance(team_id, str) or _TEAM_ID_RE.fullmatch(team_id) is None:
        raise DispatchError("Invalid Slack team ID")
    return team_id


def _validate_token(token: object) -> str:
    """Reject a missing or malformed token before any lookup or transport; never echo it.

    Character rules come from the inbox validator, so a token the scoped fetch
    would refuse (for example one ending in a newline or tab) is refused here
    before auth.test is called. Only plain surrounding spaces are tolerated.
    """
    if not isinstance(token, str) or not token.strip():
        raise DispatchError(f"Missing required {TOKEN_ENV_VAR}")
    try:
        cleaned = validate_inbox_token(token)
    except InboxError:
        raise DispatchError(f"Invalid {TOKEN_ENV_VAR}") from None
    if len(cleaned) > _MAX_TOKEN_CHARS:
        raise DispatchError(f"Invalid {TOKEN_ENV_VAR}")
    return token


def _validate_evidence(evidence: object) -> str:
    """Require one bounded line of operator-written evidence text."""
    if not isinstance(evidence, str):
        raise DispatchError("reconcile evidence must be text")
    clean = evidence.strip()
    if not clean:
        raise DispatchError("reconcile evidence is required; the event stays unresolved")
    if len(clean) > MAX_EVIDENCE_CHARS:
        raise DispatchError(f"reconcile evidence exceeds {MAX_EVIDENCE_CHARS} characters")
    if _CONTROL_CHAR_RE.search(clean) is not None:
        raise DispatchError("reconcile evidence must be a single line without control characters")
    try:
        clean.encode("utf-8")
    except UnicodeEncodeError:
        raise DispatchError("reconcile evidence must be valid text") from None
    return clean


def default_team_lookup(
    token: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    """Return the team ID Slack auth.test reports for this token (proxies and redirects disabled).

    This identifies the workspace the token authenticates to. It says nothing
    about where any particular message came from.
    """
    _validate_token(token)
    try:
        valid_timeout = validate_inbox_timeout(timeout)
        valid_max_bytes = validate_max_bytes(max_bytes)
    except InboxError as exc:
        raise DispatchError(str(exc)) from None

    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/json",
    }
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    request = Request(SLACK_AUTH_TEST_ENDPOINT, headers=headers, method="POST")
    try:
        with opener.open(request, timeout=valid_timeout) as response:
            status = int(getattr(response, "status", 200))
            data = response.read(valid_max_bytes + 1)
    except DispatchError:
        raise
    except HTTPError as exc:
        raise DispatchError(f"Slack auth.test HTTP error: status {exc.code}") from None
    except URLError:
        raise DispatchError("Slack auth.test network request failed") from None
    except OSError:
        raise DispatchError("Slack auth.test transport I/O error") from None

    if len(data) > valid_max_bytes:
        raise DispatchError("Slack auth.test response exceeded maximum byte limit")
    if status != 200:
        raise DispatchError(f"Unexpected Slack auth.test HTTP status: {status}")

    try:
        decoded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DispatchError("Invalid JSON response from Slack auth.test") from None

    if not isinstance(decoded, dict):
        raise DispatchError("Unexpected Slack auth.test response structure")

    if decoded.get("ok") is not True:
        code = decoded.get("error")
        if isinstance(code, str) and _SLACK_ERROR_RE.fullmatch(code) is not None:
            raise DispatchError(f"Slack auth.test returned error: {code}")
        raise DispatchError("Slack auth.test returned an error")

    team_id = decoded.get("team_id")
    return validate_team_id(team_id)


def event_key(scope: InboxScope) -> str:
    """Return the canonical event identifier for a validated Slack thread reply scope."""
    try:
        validate_scope(scope)
    except InboxError as exc:
        raise DispatchError(str(exc)) from None
    return f"{scope.channel}:{scope.parent_ts}:{scope.message_ts}:{scope.sender}"


def compute_approval_digest(
    *,
    scope: InboxScope,
    text: str,
    host: str,
    provider: str,
    expected_team_id: str | None = None,
) -> str:
    """Compute SHA-256 digest binding exact reviewed text, event scope, host, provider, and optional team."""
    try:
        validate_scope(scope)
        clean_text = validate_request(text)
        clean_host = validate_host(host)
        clean_provider = validate_provider(provider)
    except (InboxError, RemoteError) as exc:
        raise DispatchError(str(exc)) from None

    payload: dict[str, Any] = {
        "version": DIGEST_VERSION,
        "event": scope.to_dict(),
        "text": clean_text,
        "host": clean_host,
        "provider": clean_provider,
    }
    if expected_team_id is not None:
        payload["team_id"] = validate_team_id(expected_team_id)

    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _ensure_private_parent_dirs(parent: Path) -> None:
    """Create missing parent directories with 0700 without modifying existing directories."""
    missing: list[Path] = []
    current = parent
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            continue
        if os.name == "posix":
            os.chmod(directory, 0o700)


def _require_private_sidecars(abs_path: str) -> None:
    """Reject any existing SQLite journal/WAL/SHM sidecar that is not a private 0600 regular file."""
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = abs_path + suffix
        if os.path.lexists(sidecar):
            _require_private(sidecar)


@contextmanager
def _open_state_db(db: str | Path) -> Iterator[sqlite3.Connection]:
    abs_path = os.path.abspath(os.fspath(db))
    db_path = Path(abs_path)
    try:
        _ensure_private_parent_dirs(db_path.parent)
        _create_private(abs_path)
        _require_private(abs_path)
        _require_private_sidecars(abs_path)
    except (JournalError, OSError):
        raise DispatchError("state database path is not a private regular file") from None
    uri = db_path.as_uri() + "?mode=rw"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous = FULL")
        yield conn
    finally:
        conn.close()


def _ensure_state_schema(conn: sqlite3.Connection) -> None:
    """Ensure event_claims exists with backwards-compatible nullable optional columns."""
    conn.execute(_STATE_SCHEMA_SQL)
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(event_claims)").fetchall()
    }
    for column in _OPTIONAL_STATE_COLUMNS:
        if column not in columns:
            conn.execute(f"ALTER TABLE event_claims ADD COLUMN {column} TEXT")


@contextmanager
def _state_transaction(state_db: str | Path) -> Iterator[sqlite3.Connection]:
    """Run one immediate transaction on the selected state ledger.

    Commits when the block finishes and rolls back on any error. A SQLite
    failure is raised as a sanitized DispatchError so callers never see a raw
    database traceback or message.
    """
    try:
        with _open_state_db(state_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_state_schema(conn)
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
    except sqlite3.Error:
        raise DispatchError(
            "state database error; the requested change was not recorded"
        ) from None


def _replay_message(key: str, status: object) -> str:
    shown = status if status in _KNOWN_STATUSES else "unrecognized"
    message = f"event {key!r} has already been claimed (status {shown!r}); it will not be sent again"
    if shown in _UNRESOLVED_STATUSES:
        message += "; its outcome is unresolved until reconciled with evidence"
    return message


def _claim_event(
    state_db: str | Path,
    *,
    key: str,
    host: str,
    provider: str,
    approval_digest: str,
    team_id: str | None = None,
) -> None:
    """Atomically claim an event key in private persistent storage; reject any replay.

    Any existing row blocks the claim whatever its status, so an interrupted
    (``claimed``) or ``unknown`` event can never be sent a second time.
    """
    with _state_transaction(state_db) as conn:
        row = conn.execute(
            "SELECT status FROM event_claims WHERE event_key = ?", (key,)
        ).fetchone()
        if row is not None:
            raise ReplayError(_replay_message(key, row[0]))
        try:
            conn.execute(
                "INSERT INTO event_claims "
                "(event_key, host, provider, approval_digest, status, claimed_at, finished_at, error, team_id) "
                "VALUES (?, ?, ?, ?, 'claimed', ?, NULL, NULL, ?)",
                (key, host, provider, approval_digest, _utc_now(), team_id),
            )
        except sqlite3.IntegrityError:
            raise ReplayError(_replay_message(key, "claimed")) from None


def _delete_event_claim(state_db: str | Path, key: str) -> None:
    """Remove a still-claimed, unattempted event claim so the event can be retried."""
    with _state_transaction(state_db) as conn:
        conn.execute(
            "DELETE FROM event_claims WHERE event_key = ? AND status = 'claimed'",
            (key,),
        )


def _finish_event_claim(
    state_db: str | Path,
    key: str,
    *,
    status: str,
    error: str | None,
) -> None:
    """Record the outcome of this run's own claim; never overwrite a resolved row."""
    with _state_transaction(state_db) as conn:
        cursor = conn.execute(
            "UPDATE event_claims SET status = ?, finished_at = ?, error = ? "
            "WHERE event_key = ? AND status = 'claimed'",
            (status, _utc_now(), error, key),
        )
        if cursor.rowcount != 1:
            raise DispatchError(
                "event claim changed before the outcome could be recorded"
            )


def _verify_payload_team(
    body: bytes,
    scope: InboxScope,
    expected_team_id: str,
) -> None:
    """Verify optional payload/message team and team_id fields match expected_team_id.

    Fails closed if any present non-None team/team_id field is malformed or
    does not match expected_team_id.
    """
    # The inbox fetch already accepted this exact body with HTTP status 200.
    try:
        decoded = _parse_response_json(200, body)
    except InboxError as exc:
        raise DispatchError(str(exc)) from None

    for field in ("team", "team_id"):
        if field in decoded and decoded[field] is not None:
            actual = validate_team_id(decoded[field])
            if not hmac.compare_digest(actual, expected_team_id):
                raise DispatchError("Slack workspace team ID mismatch")

    try:
        matched = _select_exact_message(decoded, scope)
    except InboxError as exc:
        raise DispatchError(str(exc)) from None
    for field in ("team", "team_id"):
        if field in matched and matched[field] is not None:
            actual = validate_team_id(matched[field])
            if not hmac.compare_digest(actual, expected_team_id):
                raise DispatchError("Slack workspace team ID mismatch")


def fetch_for_review(
    *,
    scope: InboxScope,
    token: str,
    approve_read: bool = False,
    host: str | None = None,
    provider: str | None = None,
    expected_team_id: str | None = None,
    transport: Transport | None = None,
    team_lookup: TeamLookup | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> ReviewPayload:
    """Fetch one allowlisted Slack reply for human review after explicit read consent.

    Never executes commands, never invokes models, and never posts to Slack.
    The token is validated before any team lookup or transport call, with or
    without expected_team_id. When expected_team_id is supplied, the workspace
    the token authenticates to (auth.test, via a separate lookup) must match
    it before the scoped reply is fetched, and any team fields present in the
    reply must match too. That confirms the token's workspace against the
    operator's expectation; it is not independent proof of where the message
    originated. When host and provider are supplied, includes the exact
    approval digest for the subsequent approved send step.

    Trust boundary: the caller is the trusted local operator, who chooses the
    scope, token, and expected team. The returned payload is for that
    operator's review only.
    """
    if approve_read is not True:
        raise ConsentError("explicit read consent is required before fetching Slack")

    key = event_key(scope)
    clean_host: str | None = None
    clean_provider: str | None = None
    if (host is None) != (provider is None):
        raise DispatchError("host and provider must either both be set or both be omitted")
    if host is not None and provider is not None:
        try:
            clean_host = validate_host(host)
            clean_provider = validate_provider(provider)
        except RemoteError as exc:
            raise DispatchError(str(exc)) from None

    clean_team_id: str | None = None
    if expected_team_id is not None:
        clean_team_id = validate_team_id(expected_team_id)
    _validate_token(token)
    if clean_team_id is not None:
        active_lookup = team_lookup if team_lookup is not None else default_team_lookup
        try:
            actual_team_id = active_lookup(token, timeout, max_bytes)
        except DispatchError:
            raise
        except Exception:
            raise DispatchError("Slack auth.test team verification failed") from None
        clean_actual_team_id = validate_team_id(actual_team_id)
        if not hmac.compare_digest(clean_actual_team_id, clean_team_id):
            raise DispatchError("Slack workspace team ID mismatch")

    active_transport: Transport | None = transport
    captured_bodies: list[bytes] = []
    if clean_team_id is not None:
        base_transport = transport if transport is not None else default_transport

        def _team_verifying_transport(
            url: str,
            headers: dict[str, str],
            req_timeout: float,
            req_max_bytes: int,
        ) -> tuple[int, bytes]:
            status, body = base_transport(url, headers, req_timeout, req_max_bytes)
            captured_bodies.append(body)
            return status, body

        active_transport = _team_verifying_transport

    try:
        inbox_result = fetch_inbound_message(
            scope=scope,
            token=token,
            approve_read=True,
            transport=active_transport,
            timeout=timeout,
            max_bytes=max_bytes,
        )
    except InboxError as exc:
        raise DispatchError(str(exc)) from None

    if clean_team_id is not None:
        if len(captured_bodies) != 1:
            raise DispatchError("Slack team verification failed")
        _verify_payload_team(captured_bodies[0], scope, clean_team_id)

    digest: str | None = None
    if clean_host is not None and clean_provider is not None:
        digest = compute_approval_digest(
            scope=scope,
            text=inbox_result.text,
            host=clean_host,
            provider=clean_provider,
            expected_team_id=clean_team_id,
        )

    return ReviewPayload(
        ok=True,
        review_only=True,
        event=scope,
        event_key=key,
        text=inbox_result.text,
        text_sha256=inbox_result.sha256,
        host=clean_host,
        provider=clean_provider,
        approval_digest=digest,
        team_id=clean_team_id,
    )


def dispatch_approved(
    *,
    scope: InboxScope,
    text: str,
    host: str,
    provider: str,
    approval_digest: str,
    hosts: Mapping[str, int],
    capacity_db: str | Path,
    state_db: str | Path,
    approve_send: bool = False,
    expected_team_id: str | None = None,
    timeout: int = 180,
    ssh_executable: str | None = None,
    remote_runner: RemoteRunner | None = None,
) -> DispatchResult:
    """Execute one approved remote run for a reviewed Slack event.

    Enforces:
    1. Explicit send consent (`approve_send=True`).
    2. Separate approval digest binding exact text, event, host, provider,
       and optional expected Slack workspace team ID. Because the digest is
       an unkeyed SHA-256 and fetch is stateless, this verifies operator
       approval integrity rather than cryptographic Slack origin provenance;
       the trusted local operator workflow is preserved.
    3. Atomic persistent event claim preventing replay across retries even if
       host changes or a prior attempt failed uncertainly.
    4. Local capacity slot allocation; released on verified completion and
       retained on unknown remote failure until explicit verified release.
    5. Slack text is passed strictly as inert prompt data; model output is
       returned locally and never sent to Slack. Unscoped dispatches
       (`expected_team_id=None`) are preserved but marked
       `notification_eligible=False` and cannot issue completion notifications.

    Trust boundary: the caller is the trusted local operator. `state_db` and
    `capacity_db` are whichever ledgers that operator selects; replay
    protection holds only within the selected `state_db`, and this function
    cannot detect a wrong or substituted ledger path. `expected_team_id` is an
    operator assertion that is bound into the digest and stored with the
    claim. It is not checked against Slack here, so `team_id` and
    `notification_eligible` on the result are not verified provenance.

    Unresolved outcomes: an event that is already claimed raises ReplayError
    whatever its status, including `claimed` left by an interrupted process
    and `unknown`. If the remote outcome is unknown, or the run returned but
    completion could not be recorded, DispatchError is raised, the event is
    not reported as successful, and its capacity slot is retained. Such an
    event is resolved only through `reconcile_event` with evidence. Ledger
    failures are raised as DispatchError without database detail.
    """
    if approve_send is not True:
        raise ConsentError("explicit send consent is required before remote dispatch")

    key = event_key(scope)
    clean_team_id = (
        validate_team_id(expected_team_id) if expected_team_id is not None else None
    )
    try:
        clean_text = validate_request(text)
        clean_host = validate_host(host)
        clean_provider = validate_provider(provider)
        clean_timeout = validate_timeout(timeout)
    except RemoteError as exc:
        raise DispatchError(str(exc)) from None

    expected_digest = compute_approval_digest(
        scope=scope,
        text=clean_text,
        host=clean_host,
        provider=clean_provider,
        expected_team_id=clean_team_id,
    )
    if (
        not isinstance(approval_digest, str)
        or _DIGEST_RE.fullmatch(approval_digest) is None
        or not hmac.compare_digest(approval_digest, expected_digest)
    ):
        raise ApprovalDigestError(
            "approval digest does not match exact text, event, host, provider, and team"
        )

    if not hosts or clean_host not in hosts:
        raise DispatchError(f"target host {clean_host!r} is not configured in hosts")

    # Atomically claim the event before touching capacity slots or SSH.
    _claim_event(
        state_db,
        key=key,
        host=clean_host,
        provider=clean_provider,
        approval_digest=expected_digest,
        team_id=clean_team_id,
    )

    job_id = f"dispatch:{key}"
    try:
        allocated_host = allocate(capacity_db, job_id, dict(hosts), [clean_host])
    except (CapacityError, sqlite3.Error):
        # No remote run was attempted, so clearing the claim cannot cause a duplicate send.
        try:
            _delete_event_claim(state_db, key)
        except DispatchError:
            raise DispatchError(
                f"capacity allocation failed for job {job_id!r} on host {clean_host!r} "
                "before any remote run, and the event claim could not be cleared; "
                "the event stays unresolved and will not be sent again until "
                "reconciled with evidence"
            ) from None
        raise DispatchError(
            f"capacity allocation failed for job {job_id!r} on host {clean_host!r}"
        ) from None

    active_runner = remote_runner if remote_runner is not None else run_remote
    try:
        reply = active_runner(
            host=allocated_host,
            provider=clean_provider,
            request=clean_text,
            timeout=clean_timeout,
            approve=True,
            ssh_executable=ssh_executable,
        )
    except Exception:
        try:
            _finish_event_claim(
                state_db,
                key,
                status="unknown",
                error="remote_outcome_unknown",
            )
        except DispatchError:
            # The row stays 'claimed', which is equally unresolved and replay-blocked.
            pass
        raise DispatchError(
            f"remote dispatch outcome unknown; capacity slot retained for job {job_id!r} "
            f"on host {allocated_host!r} until explicit verified release; the event "
            "will not be sent again and stays unresolved until reconciled with evidence"
        ) from None

    try:
        _finish_event_claim(state_db, key, status="completed", error=None)
    except DispatchError:
        raise DispatchError(
            f"remote run returned but completion could not be recorded for job {job_id!r} "
            f"on host {allocated_host!r}; the event is not reported as successful, will "
            "not be sent again, and its capacity slot is retained until the event is "
            "reconciled with evidence"
        ) from None

    capacity_release_pending = False
    try:
        release(capacity_db, job_id, allocated_host, verified=True)
    except (CapacityError, sqlite3.Error):
        # Completion is already recorded; report the retained slot instead of failing.
        capacity_release_pending = True

    return DispatchResult(
        ok=True,
        event=scope,
        event_key=key,
        host=allocated_host,
        provider=clean_provider,
        approval_digest=expected_digest,
        reply=reply,
        team_id=clean_team_id,
        notification_eligible=clean_team_id is not None,
        capacity_release_pending=capacity_release_pending,
    )


def reconcile_event(
    *,
    scope: InboxScope,
    approval_digest: str,
    outcome: str,
    evidence: str,
    state_db: str | Path,
    approve_reconcile: bool = False,
) -> ReconcileResult:
    """Record a human-verified outcome for one unresolved event claim.

    Only a claim whose status is `claimed` (interrupted) or `unknown` can be
    reconciled, and only to `completed` or `failed`. It requires explicit
    consent (`approve_reconcile=True`), the approval digest recorded for that
    event, and one line of evidence describing how the outcome was verified.
    Anything missing or mismatched raises and leaves the event unresolved.

    This function only updates the selected ledger. It never contacts Slack,
    never runs or re-runs the remote job, and never releases a capacity slot;
    a retained slot still needs its own explicit verified release. A
    reconciled event stays claimed, so it can never be sent again.

    Trust boundary: the caller is the trusted local operator, who selects the
    ledger by path and vouches for the evidence. The evidence is stored as
    written for audit and is not checked by this module. Recording
    `completed` makes the event look completed to anything that reads the
    ledger, so it should be used only when the run was actually confirmed. An
    existing ledger is required: a missing path is an error, never a new
    empty ledger.
    """
    if approve_reconcile is not True:
        raise ConsentError(
            "explicit reconcile consent is required before resolving an event claim"
        )

    key = event_key(scope)
    if (
        not isinstance(approval_digest, str)
        or _DIGEST_RE.fullmatch(approval_digest) is None
    ):
        raise ApprovalDigestError("approval digest is malformed")
    if not isinstance(outcome, str) or outcome not in RECONCILE_OUTCOMES:
        raise DispatchError("reconcile outcome must be 'completed' or 'failed'")
    clean_evidence = _validate_evidence(evidence)

    if not os.path.lexists(os.path.abspath(os.fspath(state_db))):
        raise DispatchError("state database was not found; nothing was reconciled")

    reconciled_at = _utc_now()
    with _state_transaction(state_db) as conn:
        row = conn.execute(
            "SELECT status, approval_digest FROM event_claims WHERE event_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            raise DispatchError(
                f"event {key!r} was not found in the selected state ledger; "
                "nothing was reconciled"
            )
        previous_status, recorded_digest = row[0], row[1]
        if not isinstance(recorded_digest, str) or not hmac.compare_digest(
            recorded_digest.encode("utf-8"), approval_digest.encode("utf-8")
        ):
            raise ApprovalDigestError(
                "approval digest does not match the recorded event claim"
            )
        if previous_status not in _UNRESOLVED_STATUSES:
            raise DispatchError(
                f"event {key!r} is not unresolved; only claimed or unknown events "
                "can be reconciled"
            )
        cursor = conn.execute(
            "UPDATE event_claims SET status = ?, finished_at = ?, reconciled_from = ?, "
            "reconciled_at = ?, reconciliation_evidence = ? "
            "WHERE event_key = ? AND status = ?",
            (
                outcome,
                reconciled_at,
                previous_status,
                reconciled_at,
                clean_evidence,
                key,
                previous_status,
            ),
        )
        if cursor.rowcount != 1:
            raise DispatchError(
                "event claim changed during reconciliation; nothing was reconciled"
            )

    return ReconcileResult(
        ok=True,
        event_key=key,
        previous_status=previous_status,
        status=outcome,
        evidence_sha256=hashlib.sha256(clean_evidence.encode("utf-8")).hexdigest(),
        reconciled_at=reconciled_at,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.dispatch",
        description=(
            "Offline-by-default workflow composing allowlisted Slack read, "
            "local capacity slots, and approved remote runs with atomic replay protection."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_parser = subparsers.add_parser(
        "fetch",
        help="Fetch one scoped Slack thread reply for human review (requires --read and --approve-read).",
    )
    fetch_parser.add_argument(
        "--read",
        action="store_true",
        help="Required explicit read-only mode flag.",
    )
    fetch_parser.add_argument(
        "--approve-read",
        action="store_true",
        help="Required explicit human consent to read this single Slack reply.",
    )
    fetch_parser.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    fetch_parser.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    fetch_parser.add_argument("--message-ts", required=True, help="Exact reply message ts.")
    fetch_parser.add_argument("--sender", required=True, help="Exact allowed sender user ID.")
    fetch_parser.add_argument("--host", help="Optional target SSH host alias to bind in approval digest.")
    fetch_parser.add_argument(
        "--provider",
        choices=ALLOWED_PROVIDERS,
        help="Optional remote provider to bind in approval digest.",
    )
    fetch_parser.add_argument(
        "--expected-team-id",
        help="Optional expected Slack workspace team ID to verify via auth.test and bind in approval digest.",
    )
    fetch_parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help="Maximum Slack response size in bytes.",
    )

    send_parser = subparsers.add_parser(
        "send",
        help="Dispatch an already-reviewed Slack event to a remote worker (requires --approve-send and --approval-digest).",
    )
    send_parser.add_argument(
        "--approve-send",
        action="store_true",
        help="Required explicit human consent to invoke remote SSH execution.",
    )
    send_parser.add_argument(
        "--approval-digest",
        required=True,
        help="SHA-256 digest binding exact reviewed text, event, host, and provider.",
    )
    send_parser.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    send_parser.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    send_parser.add_argument("--message-ts", required=True, help="Exact reply message ts.")
    send_parser.add_argument("--sender", required=True, help="Exact allowed sender user ID.")
    send_parser.add_argument(
        "--text-stdin",
        action="store_true",
        required=True,
        help="Read exact user-reviewed plain text from stdin without stripping (never executed as a command).",
    )
    send_parser.add_argument("--host", required=True, help="Target SSH host alias.")
    send_parser.add_argument(
        "--provider",
        required=True,
        choices=ALLOWED_PROVIDERS,
        help="Remote provider name.",
    )
    send_parser.add_argument(
        "--expected-team-id",
        help=(
            "Optional expected Slack workspace team ID bound in approval digest and event claim. "
            "This is asserted by the operator and is not checked against Slack by send."
        ),
    )
    send_parser.add_argument(
        "--slots",
        nargs="+",
        required=True,
        metavar="HOST=SLOTS",
        help="Configured host slot capacities.",
    )
    send_parser.add_argument("--capacity-db", required=True, help="Path to local capacity SQLite ledger.")
    send_parser.add_argument("--state-db", required=True, help="Path to private persistent event-claim SQLite DB.")
    send_parser.add_argument("--timeout", type=int, default=180, help="Remote timeout in seconds (1..600).")

    reconcile_parser = subparsers.add_parser(
        "reconcile",
        help=(
            "Record a human-verified outcome for an interrupted or unknown event "
            "(requires --approve-reconcile and evidence; never sends or re-runs anything)."
        ),
    )
    reconcile_parser.add_argument(
        "--approve-reconcile",
        action="store_true",
        help="Required explicit human consent to resolve this one event claim.",
    )
    reconcile_parser.add_argument(
        "--approval-digest",
        required=True,
        help="Approval digest recorded for the event being reconciled.",
    )
    reconcile_parser.add_argument("--channel", required=True, help="Exact Slack channel ID.")
    reconcile_parser.add_argument("--parent-ts", required=True, help="Exact parent thread ts.")
    reconcile_parser.add_argument("--message-ts", required=True, help="Exact reply message ts.")
    reconcile_parser.add_argument("--sender", required=True, help="Exact allowed sender user ID.")
    reconcile_parser.add_argument(
        "--outcome",
        required=True,
        choices=RECONCILE_OUTCOMES,
        help="Outcome the operator verified for the remote run.",
    )
    reconcile_parser.add_argument(
        "--evidence-stdin",
        action="store_true",
        required=True,
        help="Read one line of evidence describing how the outcome was verified from stdin.",
    )
    reconcile_parser.add_argument(
        "--state-db",
        required=True,
        help="Path to the existing event-claim SQLite DB chosen by the operator.",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    team_lookup: TeamLookup | None = None,
    remote_runner: RemoteRunner | None = None,
    ssh_executable: str | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint for offline-by-default Slack review and approved remote dispatch."""
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    environ = env if env is not None else os.environ

    parser = _build_parser()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.command == "fetch":
        if not args.read or not args.approve_read:
            err.write("error: both --read and --approve-read are required\n")
            return 2
        token = environ.get(TOKEN_ENV_VAR, "")
        if not token.strip():
            err.write(f"error: {TOKEN_ENV_VAR} is not set\n")
            return 2
        scope = InboxScope(
            channel=args.channel,
            parent_ts=args.parent_ts,
            message_ts=args.message_ts,
            sender=args.sender,
        )
        try:
            payload = fetch_for_review(
                scope=scope,
                token=token,
                approve_read=True,
                host=args.host,
                provider=args.provider,
                expected_team_id=args.expected_team_id,
                transport=transport,
                team_lookup=team_lookup,
                max_bytes=args.max_bytes,
            )
        except DispatchError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(json.dumps(payload.to_dict(), sort_keys=True) + "\n")
        return 0

    if args.command == "send":
        if not args.approve_send:
            err.write("error: --approve-send is required for remote dispatch\n")
            return 2
        try:
            hosts = parse_slots(args.slots)
        except InvalidCapacityError as exc:
            err.write(f"error: {exc}\n")
            return 2
        text = inp.read(MAX_PROMPT_BYTES + 1)
        if len(text) > MAX_PROMPT_BYTES or len(text.encode("utf-8", "replace")) > MAX_PROMPT_BYTES:
            err.write(f"error: request exceeds {MAX_PROMPT_BYTES} bytes\n")
            return 1
        scope = InboxScope(
            channel=args.channel,
            parent_ts=args.parent_ts,
            message_ts=args.message_ts,
            sender=args.sender,
        )
        try:
            result = dispatch_approved(
                scope=scope,
                text=text,
                host=args.host,
                provider=args.provider,
                approval_digest=args.approval_digest,
                hosts=hosts,
                capacity_db=args.capacity_db,
                state_db=args.state_db,
                approve_send=True,
                expected_team_id=args.expected_team_id,
                timeout=args.timeout,
                ssh_executable=ssh_executable,
                remote_runner=remote_runner,
            )
        except DispatchError as exc:
            err.write(f"error: {exc}\n")
            return 1
        if result.capacity_release_pending:
            err.write(
                f"warning: run completed but the capacity slot for job "
                f"{'dispatch:' + result.event_key!r} on host {result.host!r} was not "
                "released; release it explicitly after verification\n"
            )
        out.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
        return 0

    if args.command == "reconcile":
        if not args.approve_reconcile:
            err.write("error: --approve-reconcile is required to reconcile an event\n")
            return 2
        evidence = inp.read(MAX_EVIDENCE_CHARS + 3)
        if len(evidence) > MAX_EVIDENCE_CHARS + 2:
            err.write(f"error: reconcile evidence exceeds {MAX_EVIDENCE_CHARS} characters\n")
            return 1
        scope = InboxScope(
            channel=args.channel,
            parent_ts=args.parent_ts,
            message_ts=args.message_ts,
            sender=args.sender,
        )
        try:
            reconciled = reconcile_event(
                scope=scope,
                approval_digest=args.approval_digest,
                outcome=args.outcome,
                evidence=evidence,
                state_db=args.state_db,
                approve_reconcile=True,
            )
        except DispatchError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(json.dumps(reconciled.to_dict(), sort_keys=True) + "\n")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
