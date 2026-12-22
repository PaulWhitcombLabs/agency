"""Local SQLite-backed durable slot claim ledger for configured host aliases.

This module coordinates resource slot claims locally for configured local or
SSH host aliases. It executes no remote commands, performs no SSH probing,
makes no fleet discovery claims, and never expires active claims on blind
timeouts.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from agency.journal import JournalError, _create_private, _require_private

_BUSY_TIMEOUT_MS = 30_000

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS claims (
        job TEXT PRIMARY KEY,
        host TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('active', 'released')),
        claimed_at TEXT NOT NULL,
        released_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_claims_status_host ON claims (status, host)",
)


class CapacityError(Exception):
    """Base error for capacity ledger operations."""


class InvalidCapacityError(CapacityError, ValueError):
    """Raised when host capacities, eligibility, or identifiers are invalid."""


class NoCapacityError(CapacityError):
    """Raised when no eligible host has an available slot."""


class DuplicateJobError(CapacityError):
    """Raised when a job ID is already active or was previously completed."""


class ReleaseError(CapacityError):
    """Raised when a release lacks verification or does not match an active claim."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidCapacityError(f"{label} must be a non-empty string")
    return value


def _validate_hosts(hosts: Mapping[str, int]) -> dict[str, int]:
    if not hosts:
        raise InvalidCapacityError("hosts must not be empty")
    validated: dict[str, int] = {}
    for host, slots in hosts.items():
        _validate_identifier(host, "host")
        if isinstance(slots, bool) or not isinstance(slots, int) or slots <= 0:
            raise InvalidCapacityError(
                f"invalid capacity weight for host {host!r}: expected positive int"
            )
        validated[host] = slots
    return validated


def _validate_eligible(
    eligible: Sequence[str], hosts: Mapping[str, int]
) -> list[str]:
    if not eligible:
        raise InvalidCapacityError("eligible must not be empty")
    seen: set[str] = set()
    ordered: list[str] = []
    for host in eligible:
        _validate_identifier(host, "eligible host")
        if host not in hosts:
            raise InvalidCapacityError(
                f"eligible host {host!r} is not configured in hosts"
            )
        if host not in seen:
            seen.add(host)
            ordered.append(host)
    return ordered


@contextmanager
def _open_ledger(db: str | Path) -> Iterator[sqlite3.Connection]:
    abs_path = os.path.abspath(os.fspath(db))
    db_path = Path(abs_path)
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        _create_private(abs_path)
        _require_private(abs_path)
    except JournalError as exc:
        # Journal refusals are fixed text without paths.
        raise CapacityError(f"unsafe SQLite ledger path: {exc}") from None
    except OSError as exc:
        # OSError text and tracebacks carry the private path; keep only the category.
        raise CapacityError(f"unsafe SQLite ledger path: {type(exc).__name__}") from None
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
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        yield conn
    finally:
        conn.close()


def _capacity_key(host: str) -> str:
    """Return the name ``host`` is counted under: local aliases share one."""
    # Imported here because agency.routing imports this module.
    from agency.routing import _normalize_host

    normalized, is_local = _normalize_host(host.strip())
    return normalized if is_local else host


def _select_host(
    hosts: Mapping[str, int],
    eligible: Sequence[str],
    active_counts: Mapping[str, int],
) -> str:
    candidates: list[tuple[Fraction, int, str]] = []
    for host in eligible:
        capacity = hosts[host]
        used = active_counts.get(host, 0)
        if used < capacity:
            candidates.append((Fraction(used, capacity), used, host))
    if not candidates:
        raise NoCapacityError("no eligible host has available capacity")
    candidates.sort()
    return candidates[0][2]


def allocate(
    db: str | Path,
    job: str,
    hosts: dict[str, int],
    eligible: list[str],
) -> str:
    """Atomically claim one slot on the least-busy eligible host.

    Raises InvalidCapacityError on invalid weights or unknown eligible hosts,
    DuplicateJobError if the job ID is active or was previously completed, and
    NoCapacityError when all eligible hosts are full.
    """
    _validate_identifier(job, "job")
    validated_hosts = _validate_hosts(hosts)
    validated_eligible = _validate_eligible(eligible, validated_hosts)

    with _open_ledger(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT status FROM claims WHERE job = ?", (job,)
            ).fetchone()
            if existing is not None:
                raise DuplicateJobError(
                    f"job {job!r} already recorded with status {existing[0]!r}"
                )

            rows = conn.execute(
                "SELECT host, COUNT(*) FROM claims WHERE status = 'active' GROUP BY host"
            ).fetchall()
            key_counts: dict[str, int] = {}
            for host, count in rows:
                key = _capacity_key(str(host))
                key_counts[key] = key_counts.get(key, 0) + int(count)
            # Aliases of one machine share its claims and the smallest limit given.
            key_limits: dict[str, int] = {}
            for host, slots in validated_hosts.items():
                key = _capacity_key(host)
                key_limits[key] = min(slots, key_limits.get(key, slots))
            limits = {host: key_limits[_capacity_key(host)] for host in validated_hosts}
            active_counts = {
                host: key_counts.get(_capacity_key(host), 0) for host in validated_hosts
            }
            selected = _select_host(limits, validated_eligible, active_counts)

            conn.execute(
                "INSERT INTO claims (job, host, status, claimed_at, released_at) "
                "VALUES (?, ?, 'active', ?, NULL)",
                (job, selected, _utc_now()),
            )
            conn.execute("COMMIT")
            return selected
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def release(
    db: str | Path,
    job: str,
    host: str,
    *,
    verified: bool,
) -> None:
    """Release an active slot claim after verified completion.

    Rejects unverified releases, unknown jobs, already-released jobs, and host
    mismatches. Completed job IDs remain recorded so they cannot be reused.
    """
    if verified is not True:
        raise ReleaseError("release requires verified=True")
    _validate_identifier(job, "job")
    _validate_identifier(host, "host")

    with _open_ledger(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT host, status FROM claims WHERE job = ?", (job,)
            ).fetchone()
            if row is None:
                raise ReleaseError(f"unknown job {job!r}")
            recorded_host, status = str(row[0]), str(row[1])
            if status != "active":
                raise ReleaseError(f"job {job!r} is already released")
            if recorded_host != host:
                raise ReleaseError(
                    f"host mismatch for job {job!r}: expected {recorded_host!r}, got {host!r}"
                )
            conn.execute(
                "UPDATE claims SET status = 'released', released_at = ? "
                "WHERE job = ? AND status = 'active' AND host = ?",
                (_utc_now(), job, host),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def parse_slots(items: Sequence[str]) -> dict[str, int]:
    """Parse HOST=SLOTS CLI arguments into a validated capacity mapping."""
    if not items:
        raise InvalidCapacityError("--slots must specify at least one HOST=SLOTS entry")
    parsed: dict[str, int] = {}
    for item in items:
        if "=" not in item:
            raise InvalidCapacityError(f"invalid slot spec {item!r}: expected HOST=INT")
        host, raw_weight = item.split("=", 1)
        _validate_identifier(host, "host")
        if host in parsed:
            raise InvalidCapacityError(f"duplicate host in --slots: {host!r}")
        try:
            weight = int(raw_weight)
        except ValueError as exc:
            raise InvalidCapacityError(
                f"invalid capacity weight in {item!r}: expected positive int"
            ) from exc
        if weight <= 0:
            raise InvalidCapacityError(
                f"invalid capacity weight in {item!r}: expected positive int"
            )
        parsed[host] = weight
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.capacity",
        description=(
            "Local SQLite slot claim ledger for configured host aliases "
            "(no remote commands or fleet discovery)."
        ),
    )
    parser.add_argument("--db", required=True, help="Path to SQLite ledger file.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    claim_parser = subparsers.add_parser("claim", help="Claim a slot for a job.")
    claim_parser.add_argument("job", help="Unique job identifier.")
    claim_parser.add_argument(
        "--slots",
        nargs="+",
        required=True,
        metavar="HOST=SLOTS",
        help="Configured host slot capacities.",
    )
    claim_parser.add_argument(
        "--eligible",
        nargs="+",
        required=True,
        metavar="HOST",
        help="Eligible host aliases for this job.",
    )

    release_parser = subparsers.add_parser("release", help="Release an active claim.")
    release_parser.add_argument("job", help="Job identifier to release.")
    release_parser.add_argument("host", help="Host alias holding the claim.")
    release_parser.add_argument(
        "--verified",
        action="store_true",
        help="Confirm completion proof before releasing the slot.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for local capacity ledger claims and releases."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "claim":
            hosts = parse_slots(args.slots)
            chosen = allocate(args.db, args.job, hosts, list(args.eligible))
            print(chosen)
            return 0
        if args.command == "release":
            release(args.db, args.job, args.host, verified=bool(args.verified))
            print(f"released {args.job} {args.host}")
            return 0
    except CapacityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
