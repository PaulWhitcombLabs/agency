"""Durable local SQLite job state machine.

One SQLite file at an explicit path, private to its owner (mode 0600). Every
operation runs in a single exclusive transaction on its own connection so
separate threads and processes may share the file safely. No automatic lease
expiry or retries; stale results are fenced by unique per-claim leases.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Iterator

from .journal import (
    JournalError,
    WAIT_SECONDS,
    _create_private,
    _now,
    _require_private,
    _text,
)


MAX_OUTPUT_BYTES = 65_536
FAILURE_KINDS = ("policy_failed", "recovered_failed")

_JOBS_TABLE_COLUMNS = """(
        job_id TEXT PRIMARY KEY,
        digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ready', 'running', 'held', 'completed', 'failed')),
        lease TEXT,
        output TEXT,
        failure_kind TEXT CHECK (failure_kind IS NULL OR failure_kind IN ('policy_failed', 'recovered_failed')),
        failure_evidence TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (
            (status != 'failed' AND failure_kind IS NULL AND failure_evidence IS NULL)
            OR (status = 'failed' AND failure_kind IS NOT NULL AND failure_evidence IS NOT NULL)
        ))"""


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS jobs {_JOBS_TABLE_COLUMNS}")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)").fetchall()}
    if "failure_kind" in columns and "failure_evidence" in columns:
        return
    db.execute(f"CREATE TABLE jobs_migrated {_JOBS_TABLE_COLUMNS}")
    db.execute(
        "INSERT INTO jobs_migrated"
        " (job_id, digest, status, lease, output, failure_kind, failure_evidence, created_at, updated_at)"
        " SELECT job_id, digest, status, lease, output, NULL, NULL, created_at, updated_at FROM jobs"
    )
    db.execute("DROP TABLE jobs")
    db.execute("ALTER TABLE jobs_migrated RENAME TO jobs")


class QueueError(JournalError):
    """The queue refused an operation; stored state is unchanged."""


def _validate_text(name: str, value: object, *, blank: bool = False) -> str:
    try:
        return _text(name, value, blank=blank)
    except JournalError as exc:
        raise QueueError(str(exc)) from None


def _validate_output(value: object, max_bytes: int) -> str:
    text = _validate_text("output", value, blank=True)
    if len(text.encode("utf-8")) > max_bytes:
        raise QueueError(f"output exceeds maximum size of {max_bytes} bytes")
    return text


def _validate_evidence(value: object, max_bytes: int) -> str:
    text = _validate_text("evidence", value, blank=False)
    if len(text.encode("utf-8")) > max_bytes:
        raise QueueError(f"evidence exceeds maximum size of {max_bytes} bytes")
    return text


def _row_to_status(row: sqlite3.Row) -> dict[str, str | None]:
    result: dict[str, str | None] = {
        "job_id": row["job_id"],
        "digest": row["digest"],
        "status": row["status"],
        "output": row["output"],
    }
    if row["status"] == "failed":
        result["kind"] = row["failure_kind"]
        result["evidence"] = row["failure_evidence"]
    return result


class Queue:
    """Durable SQLite job state machine with lease-based stale-result fencing."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
    ) -> None:
        if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes < 1:
            raise QueueError("max_output_bytes must be a positive integer")
        self._max_output_bytes = max_output_bytes
        self._path = os.path.abspath(os.fspath(path))
        self._uri = Path(self._path).as_uri() + "?mode=rw"
        _create_private(self._path)
        with self._transaction() as db:
            _ensure_schema(db)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One exclusive, all-or-nothing transaction on a fresh connection."""
        try:
            _require_private(self._path)
        except JournalError as exc:
            raise QueueError(str(exc)) from None
        db = sqlite3.connect(self._uri, uri=True, timeout=WAIT_SECONDS, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def _fetch(self, db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT job_id, digest, status, lease, output, failure_kind, failure_evidence"
            " FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise QueueError(f"unknown job {job_id!r}")
        return row

    def enqueue(self, job_id: str, digest: str) -> dict[str, str | None]:
        """Insert a ready job; idempotent for the same digest, conflict on a different digest."""
        job_id = _validate_text("job_id", job_id)
        digest = _validate_text("digest", digest)
        with self._transaction() as db:
            row = db.execute(
                "SELECT job_id, digest, status, output, failure_kind, failure_evidence"
                " FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is not None:
                if row["digest"] != digest:
                    raise QueueError(f"job {job_id!r} already exists with a different digest")
                return _row_to_status(row)
            now = _now()
            db.execute(
                "INSERT INTO jobs"
                " (job_id, digest, status, lease, output, failure_kind, failure_evidence, created_at, updated_at)"
                " VALUES (?, ?, 'ready', NULL, NULL, NULL, NULL, ?, ?)",
                (job_id, digest, now, now),
            )
            return {"job_id": job_id, "digest": digest, "status": "ready", "output": None}

    def claim(self, job_id: str) -> str:
        """Atomically transition a ready job to running and return a unique lease string."""
        job_id = _validate_text("job_id", job_id)
        lease = secrets.token_hex(16)
        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if row["status"] != "ready":
                raise QueueError(f"job {job_id!r} is {row['status']!r}, not 'ready'")
            cur = db.execute(
                "UPDATE jobs SET status = 'running', lease = ?, updated_at = ?"
                " WHERE job_id = ? AND status = 'ready'",
                (lease, _now(), job_id),
            )
            if cur.rowcount != 1:
                raise QueueError(f"job {job_id!r} could not be claimed")
        return lease

    def complete(self, job_id: str, lease: str, output: str) -> dict[str, str | None]:
        """Complete a running job using its active lease; rejects stale leases."""
        job_id = _validate_text("job_id", job_id)
        lease = _validate_text("lease", lease)
        output = _validate_output(output, self._max_output_bytes)
        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if row["status"] != "running" or row["lease"] != lease:
                raise QueueError(f"job {job_id!r} cannot be completed with the provided lease")
            db.execute(
                "UPDATE jobs SET status = 'completed', lease = NULL, output = ?, updated_at = ?"
                " WHERE job_id = ? AND status = 'running' AND lease = ?",
                (output, _now(), job_id, lease),
            )
            return _row_to_status(self._fetch(db, job_id))

    def hold(self, job_id: str, lease: str) -> dict[str, str | None]:
        """Transition a running job to held using its active lease and clear the lease."""
        job_id = _validate_text("job_id", job_id)
        lease = _validate_text("lease", lease)
        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if row["status"] != "running" or row["lease"] != lease:
                raise QueueError(f"job {job_id!r} cannot be held with the provided lease")
            db.execute(
                "UPDATE jobs SET status = 'held', lease = NULL, updated_at = ?"
                " WHERE job_id = ? AND status = 'running' AND lease = ?",
                (_now(), job_id, lease),
            )
            return _row_to_status(self._fetch(db, job_id))

    def hold_orphan(self, job_id: str) -> dict[str, str | None]:
        """Durably reconcile an orphaned running job to held and fence its stale lease."""
        job_id = _validate_text("job_id", job_id)
        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if row["status"] != "running":
                raise QueueError(
                    f"job {job_id!r} is {row['status']!r}; only 'running' may be reconciled to 'held'"
                )
            cur = db.execute(
                "UPDATE jobs SET status = 'held', lease = NULL, updated_at = ?"
                " WHERE job_id = ? AND status = 'running'",
                (_now(), job_id),
            )
            if cur.rowcount != 1:
                raise QueueError(f"job {job_id!r} could not be reconciled to 'held'")
            return _row_to_status(self._fetch(db, job_id))

    def resolve(
        self,
        job_id: str,
        *,
        confirmed_unsent: bool = False,
        output: str | None = None,
    ) -> dict[str, str | None]:
        """Manually reconcile a running or held job to ready (confirmed_unsent) or completed."""
        job_id = _validate_text("job_id", job_id)
        if not isinstance(confirmed_unsent, bool):
            raise QueueError("confirmed_unsent must be a boolean")
        has_output = output is not None
        if confirmed_unsent == has_output:
            raise QueueError("specify exactly one of confirmed_unsent=True or output=...")
        validated_output = (
            _validate_output(output, self._max_output_bytes) if has_output else None
        )
        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if row["status"] not in ("running", "held"):
                raise QueueError(
                    f"job {job_id!r} is {row['status']!r}; only 'running' or 'held' may be resolved"
                )
            if confirmed_unsent:
                db.execute(
                    "UPDATE jobs SET status = 'ready', lease = NULL, output = NULL, updated_at = ?"
                    " WHERE job_id = ? AND status IN ('running', 'held')",
                    (_now(), job_id),
                )
            else:
                db.execute(
                    "UPDATE jobs SET status = 'completed', lease = NULL, output = ?, updated_at = ?"
                    " WHERE job_id = ? AND status IN ('running', 'held')",
                    (validated_output, _now(), job_id),
                )
            return _row_to_status(self._fetch(db, job_id))

    def fail(
        self,
        job_id: str,
        *,
        kind: str,
        evidence: str,
        lease: str | None = None,
    ) -> dict[str, str | None]:
        """Atomically record an immutable terminal failure outcome for a job."""
        job_id = _validate_text("job_id", job_id)
        kind = _validate_text("kind", kind)
        if kind not in FAILURE_KINDS:
            raise QueueError(f"invalid failure kind {kind!r}")
        evidence = _validate_evidence(evidence, self._max_output_bytes)
        if kind == "policy_failed":
            if lease is None:
                raise QueueError("lease is required for 'policy_failed'")
            validated_lease = _validate_text("lease", lease)
        else:
            if lease is not None:
                raise QueueError("lease must not be provided for 'recovered_failed'")
            validated_lease = None

        with self._transaction() as db:
            row = self._fetch(db, job_id)
            if kind == "policy_failed":
                if row["status"] != "running" or row["lease"] != validated_lease:
                    raise QueueError(
                        f"job {job_id!r} cannot be marked 'policy_failed' with the provided lease"
                    )
                cur = db.execute(
                    "UPDATE jobs SET status = 'failed', lease = NULL, output = NULL,"
                    " failure_kind = 'policy_failed', failure_evidence = ?, updated_at = ?"
                    " WHERE job_id = ? AND status = 'running' AND lease = ?",
                    (evidence, _now(), job_id, validated_lease),
                )
            else:
                if row["status"] != "held":
                    raise QueueError(
                        f"job {job_id!r} is {row['status']!r}; only 'held' may be marked 'recovered_failed'"
                    )
                cur = db.execute(
                    "UPDATE jobs SET status = 'failed', lease = NULL, output = NULL,"
                    " failure_kind = 'recovered_failed', failure_evidence = ?, updated_at = ?"
                    " WHERE job_id = ? AND status = 'held'",
                    (evidence, _now(), job_id),
                )
            if cur.rowcount != 1:
                raise QueueError(f"job {job_id!r} could not be marked failed")
            return _row_to_status(self._fetch(db, job_id))

    def status(self, job_id: str) -> dict[str, str | None]:
        """Return job status fields (including kind and evidence when failed)."""
        job_id = _validate_text("job_id", job_id)
        with self._transaction() as db:
            return _row_to_status(self._fetch(db, job_id))
