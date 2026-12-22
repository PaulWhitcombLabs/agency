"""Durable local journal: project memory with corrections, and run checkpoints.

One SQLite file at an explicit path, private to its owner (mode 0600). Every
operation is a single exclusive transaction on its own connection, so separate
processes and threads may share the file. Nothing here performs a send: the
journal only records what was attempted and what came back.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Iterator


WAIT_SECONDS = 30.0

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS memory (
        project TEXT NOT NULL, key TEXT NOT NULL, revision INTEGER NOT NULL,
        value TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (project, key, revision))""",
    """CREATE TABLE IF NOT EXISTS runs (
        project TEXT NOT NULL, run_id TEXT NOT NULL, role TEXT NOT NULL,
        digest TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending', 'done')),
        output TEXT, closed_by TEXT, claimed_at TEXT NOT NULL, closed_at TEXT,
        PRIMARY KEY (project, run_id, role))""",
)

# Best-effort shapes of credentials; a match is refused, never stored or echoed.
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{20,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{16,}"
    r"|\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*\S{8,}",
    re.IGNORECASE,
)


class JournalError(Exception):
    """The journal refused an operation; stored state is unchanged."""


def _text(name: str, value: object, *, blank: bool = False) -> str:
    """Return value as storable text, refusing non-text, blanks and credential shapes."""
    if not isinstance(value, str):
        raise JournalError(f"{name} must be text")
    if not blank and not value.strip():
        raise JournalError(f"{name} must not be blank")
    if _CREDENTIAL.search(value):
        raise JournalError(f"{name} looks like a credential and was not stored")
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _create_private(path: str) -> None:
    """Create the file with mode 0600 unless it already exists; never follow a link."""
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = os.open(path, flags, 0o600)
    except FileExistsError:
        return
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(handle, 0o600)  # exact mode even under an unusual umask
    finally:
        os.close(handle)


def _require_private(path: str) -> None:
    """Refuse a journal that is missing, not a plain file, not ours, or not mode 0600."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise JournalError("journal file is missing") from None
    if not stat.S_ISREG(info.st_mode):
        raise JournalError("journal path must be a regular file")
    if os.name != "posix":
        return
    if info.st_uid != os.geteuid():
        raise JournalError("journal file belongs to another user")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise JournalError("journal file permissions must be 0600")


class Journal:
    """Project-scoped memory and run checkpoints in one private SQLite file."""

    def __init__(self, path: str | os.PathLike[str], project: str) -> None:
        self._project = _text("project", project)
        self._path = os.path.abspath(os.fspath(path))
        self._uri = Path(self._path).as_uri() + "?mode=rw"  # never creates a file
        self._started: set[tuple[str, str]] = set()  # checkpoints this instance may finish
        _create_private(self._path)
        with self._transaction() as db:
            for statement in _SCHEMA:
                db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One exclusive, all-or-nothing transaction on a fresh connection."""
        _require_private(self._path)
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

    # --- memory -----------------------------------------------------------

    def _latest(self, db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT revision, value FROM memory WHERE project = ? AND key = ?"
            " ORDER BY revision DESC LIMIT 1", (self._project, key)).fetchone()

    def _append(self, db: sqlite3.Connection, key: str, revision: int,
                value: str, reason: str) -> None:
        db.execute("INSERT INTO memory VALUES (?, ?, ?, ?, ?, ?)",
                   (self._project, key, revision, value, reason, _now()))

    def remember(self, key: str, value: str) -> None:
        """Record a new key. An identical repeat is a no-op; a different value needs correct()."""
        key, value = _text("key", key), _text("value", value, blank=True)
        with self._transaction() as db:
            latest = self._latest(db, key)
            if latest is None:
                self._append(db, key, 1, value, "remembered")
            elif latest["value"] != value:
                raise JournalError(f"{key!r} is already remembered; use correct() with a reason")

    def recall(self, key: str) -> str | None:
        """Return the current value of key, or None when it was never remembered."""
        key = _text("key", key)
        with self._transaction() as db:
            latest = self._latest(db, key)
        return None if latest is None else latest["value"]

    def correct(self, key: str, value: str, reason: str) -> int:
        """Replace the current value of an existing key; return the new revision number."""
        key, value = _text("key", key), _text("value", value, blank=True)
        reason = _text("reason", reason)
        with self._transaction() as db:
            latest = self._latest(db, key)
            if latest is None:
                raise JournalError(f"{key!r} was never remembered")
            revision = latest["revision"] + 1
            self._append(db, key, revision, value, reason)
        return revision

    def context(self, keys: list[str]) -> dict[str, str]:
        """Return current values for all keys from one consistent read; fail if any is missing."""
        if isinstance(keys, str) or not isinstance(keys, (list, tuple)):
            raise JournalError("keys must be a list of text")
        wanted = [_text("key", key) for key in keys]
        with self._transaction() as db:
            found = {key: self._latest(db, key) for key in wanted}
        missing = sorted(key for key, row in found.items() if row is None)
        if missing:
            raise JournalError(f"never remembered: {', '.join(map(repr, missing))}")
        return {key: row["value"] for key, row in found.items()}

    def history(self, key: str) -> list[dict]:
        """Return every revision of key, oldest first: revision, value, reason, at."""
        key = _text("key", key)
        with self._transaction() as db:
            rows = db.execute(
                "SELECT revision, value, reason, at FROM memory"
                " WHERE project = ? AND key = ? ORDER BY revision",
                (self._project, key)).fetchall()
        return [dict(row) for row in rows]

    # --- run checkpoints --------------------------------------------------

    def _checkpoint(self, db: sqlite3.Connection, run_id: str, role: str,
                    digest: str) -> sqlite3.Row | None:
        """Fetch the checkpoint for (run_id, role); a different digest is refused."""
        row = db.execute(
            "SELECT digest, status, output FROM runs"
            " WHERE project = ? AND run_id = ? AND role = ?",
            (self._project, run_id, role)).fetchone()
        if row is not None and row["digest"] != digest:
            raise JournalError(f"run {run_id!r} role {role!r} was claimed with a different digest")
        return row

    def claim(self, run_id: str, role: str, digest: str) -> str:
        """Return 'start' (new: send once), 'pending' (attempted, outcome unknown: do not
        send; verify then resolve()) or 'done' (completed: read result())."""
        run_id, role, digest = _text("run_id", run_id), _text("role", role), _text("digest", digest)
        with self._transaction() as db:
            row = self._checkpoint(db, run_id, role, digest)
            if row is not None:
                return row["status"]
            db.execute(
                "INSERT INTO runs (project, run_id, role, digest, status, claimed_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?)",
                (self._project, run_id, role, digest, _now()))
        self._started.add((run_id, role))
        return "start"

    def _complete(self, run_id: str, role: str, digest: str, output: str, closed_by: str) -> None:
        """Move a pending checkpoint to done exactly once; completed output never changes."""
        run_id, role, digest = _text("run_id", run_id), _text("role", role), _text("digest", digest)
        output = _text("output", output, blank=True)
        with self._transaction() as db:
            row = self._checkpoint(db, run_id, role, digest)
            if row is None:
                raise JournalError(f"run {run_id!r} role {role!r} was never claimed")
            if row["status"] == "done":
                if row["output"] != output:
                    raise JournalError("completed output cannot be overwritten")
                return
            if closed_by == "finish" and (run_id, role) not in self._started:
                raise JournalError("only the claimant may finish; verify the outcome and resolve()")
            db.execute(
                "UPDATE runs SET status = 'done', output = ?, closed_by = ?, closed_at = ?"
                " WHERE project = ? AND run_id = ? AND role = ? AND status = 'pending'",
                (output, closed_by, _now(), self._project, run_id, role))

    def finish(self, run_id: str, role: str, digest: str, output: str) -> None:
        """Record the output of the attempt this instance started with claim() == 'start'."""
        self._complete(run_id, role, digest, output, "finish")

    def resolve(self, run_id: str, role: str, digest: str, *, output: str) -> None:
        """Close a pending attempt with an independently verified output, without resending."""
        self._complete(run_id, role, digest, output, "resolve")

    def result(self, run_id: str, role: str, digest: str) -> str:
        """Return the recorded output of a completed checkpoint; fail if it is not done."""
        run_id, role, digest = _text("run_id", run_id), _text("role", role), _text("digest", digest)
        with self._transaction() as db:
            row = self._checkpoint(db, run_id, role, digest)
        if row is None:
            raise JournalError(f"run {run_id!r} role {role!r} was never claimed")
        if row["status"] != "done":
            raise JournalError(f"run {run_id!r} role {role!r} has no recorded result yet")
        return row["output"]
