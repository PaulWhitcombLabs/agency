"""Scoped durable steering rules for operator-approved behavior corrections."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .context import check_safe_text
from .journal import JournalError, _create_private, _require_private

MAX_SCOPE_LEN = 128
MAX_TEXT_LEN = 2000
MAX_FRAGMENTS = 32
MAX_FRAGMENT_LEN = 256
MAX_ACTIVE_RULES = 50
MAX_HISTORY_LIMIT = 200
MAX_REVISIONS_PER_SCOPE = 500

_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_LINE_SEPARATORS = frozenset({"\u0085", "\u2028", "\u2029"})


def _assert_trusted_operator(approve: bool) -> None:
    if approve is not True:
        raise PermissionError("Explicit operator approval is required.")


def _has_control_chars(value: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or ch in _LINE_SEPARATORS for ch in value
    )


def _validate_scope(value: str) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError("Invalid scope value.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_SCOPE_LEN or not _SCOPE_RE.match(cleaned):
        raise ValueError("Invalid scope value.")
    if ".." in cleaned or "\\" in cleaned:
        raise ValueError("Invalid scope value.")
    check_safe_text(cleaned, "scope")
    return cleaned


def _validate_text(
    value: str, *, max_len: int = MAX_TEXT_LEN, label: str = "text"
) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError("Invalid text field.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise ValueError("Invalid text field.")
    check_safe_text(cleaned, label)
    return cleaned


def _validate_fragments(
    items: Sequence[str], *, label: str = "fragment"
) -> list[str]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("Rule fragments must be a sequence of strings.")
    if len(items) > MAX_FRAGMENTS:
        raise ValueError("Too many rule fragments.")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        frag = _validate_text(item, max_len=MAX_FRAGMENT_LEN, label=label)
        key = frag.casefold()
        if key not in seen:
            seen.add(key)
            out.append(frag)
    return out


def _validate_pair_no_conflicts(required: Sequence[str], forbidden: Sequence[str]) -> None:
    req_cf = [r.casefold() for r in required]
    forb_cf = [f.casefold() for f in forbidden]
    for f in forb_cf:
        for r in req_cf:
            if f in r:
                raise ValueError("Conflicting required and forbidden fragments.")


def _validate_no_conflicts(required: list[str], forbidden: list[str]) -> None:
    if not required and not forbidden:
        raise ValueError("At least one required or forbidden fragment is required.")
    _validate_pair_no_conflicts(required, forbidden)


def _resolve_db_path(db: str | os.PathLike[str]) -> str:
    try:
        raw = os.fspath(db)
    except TypeError:
        raise ValueError("Invalid storage path.") from None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Invalid storage path.")
    abs_path = os.path.abspath(raw)
    if os.path.islink(abs_path):
        raise ValueError("Storage path must not be a symlink.")
    return abs_path


def _open_journal(
    db: str | os.PathLike[str], *, create: bool = True
) -> sqlite3.Connection:
    abs_path = _resolve_db_path(db)
    parent = Path(abs_path).parent
    if create:
        if parent and not os.path.lexists(str(parent)):
            parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        if os.path.islink(str(parent)):
            raise ValueError("Storage directory must not be a symlink.")
        try:
            _create_private(abs_path)
        except OSError:
            raise ValueError("Storage path could not be created safely.") from None
    try:
        _require_private(abs_path)
    except (JournalError, OSError):
        raise ValueError("Storage path must be a private regular file.") from None

    uri = Path(abs_path).as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        if create:
            _ensure_schema(conn)
        else:
            # Not mode=ro: SQLite must still be able to roll back a crashed write.
            conn.execute("PRAGMA query_only=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def _has_schema(conn: sqlite3.Connection) -> bool:
    """Tell whether a database opened for reading holds a steering store."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'steering_revisions'"
    ).fetchone()
    return row is not None


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS steering_revisions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rev_id TEXT NOT NULL UNIQUE,
            project TEXT NOT NULL,
            role TEXT NOT NULL,
            trigger TEXT NOT NULL,
            trigger_cf TEXT NOT NULL,
            version INTEGER NOT NULL,
            active INTEGER NOT NULL,
            supersedes TEXT,
            superseded_by TEXT,
            instruction TEXT NOT NULL,
            required_json TEXT NOT NULL,
            forbidden_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(project, role, trigger_cf, version)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_steering_active
        ON steering_revisions (project, role, active, seq)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_steering_scope
        ON steering_revisions (project, role, trigger_cf, version)
        """
    )


def record(
    db: str | os.PathLike[str],
    project: str,
    role: str,
    trigger: str,
    instruction: str,
    required: Sequence[str],
    forbidden: Sequence[str],
    reason: str,
    *,
    approve: bool = False,
) -> str:
    """Record an operator-approved scoped steering revision and return its id."""
    _assert_trusted_operator(approve)
    proj = _validate_scope(project)
    role_val = _validate_scope(role)
    trig = _validate_text(trigger, max_len=MAX_FRAGMENT_LEN, label="trigger")
    trig_cf = trig.casefold()
    instr = _validate_text(instruction, label="instruction")
    req_list = _validate_fragments(required, label="required")
    forb_list = _validate_fragments(forbidden, label="forbidden")
    _validate_no_conflicts(req_list, forb_list)
    reason_val = _validate_text(reason, label="reason")

    conn = _open_journal(db, create=True)
    try:
        with conn:
            active_rows = conn.execute(
                """
                SELECT required_json, forbidden_json
                FROM steering_revisions
                WHERE project = ? AND role = ? AND active = 1 AND trigger_cf != ?
                """,
                (proj, role_val, trig_cf),
            ).fetchall()
            for active_row in active_rows:
                existing_req = json.loads(str(active_row["required_json"]))
                existing_forb = json.loads(str(active_row["forbidden_json"]))
                _validate_pair_no_conflicts(req_list, existing_forb)
                _validate_pair_no_conflicts(existing_req, forb_list)

            row = conn.execute(
                """
                SELECT rev_id, version FROM steering_revisions
                WHERE project = ? AND role = ? AND trigger_cf = ?
                ORDER BY version DESC LIMIT 1
                """,
                (proj, role_val, trig_cf),
            ).fetchone()
            prev_id = str(row["rev_id"]) if row is not None else None
            next_version = int(row["version"]) + 1 if row is not None else 1
            if next_version > MAX_REVISIONS_PER_SCOPE:
                raise ValueError("Revision limit reached for scope.")

            cur = conn.execute(
                """
                INSERT INTO steering_revisions (
                    rev_id, project, role, trigger, trigger_cf, version, active,
                    supersedes, superseded_by, instruction,
                    required_json, forbidden_json, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    f"pending-{time.time_ns()}",
                    proj,
                    role_val,
                    trig,
                    trig_cf,
                    next_version,
                    prev_id,
                    instr,
                    json.dumps(req_list, ensure_ascii=True),
                    json.dumps(forb_list, ensure_ascii=True),
                    reason_val,
                    time.time(),
                ),
            )
            seq = int(cur.lastrowid)
            rev_id = f"rev-{seq:06d}-v{next_version}"
            conn.execute(
                "UPDATE steering_revisions SET rev_id = ? WHERE seq = ?",
                (rev_id, seq),
            )
            if prev_id is not None:
                conn.execute(
                    """
                    UPDATE steering_revisions
                    SET active = 0, superseded_by = ?
                    WHERE rev_id = ?
                    """,
                    (rev_id, prev_id),
                )
        return rev_id
    finally:
        conn.close()


def select(
    db: str | os.PathLike[str],
    project: str,
    role: str,
    request: str,
) -> list[dict[str, Any]]:
    """Select active steering rules matching project, role, and request."""
    proj = _validate_scope(project)
    role_val = _validate_scope(role)
    if not isinstance(request, str):
        raise ValueError("Invalid request.")
    req_cf = request.casefold()

    abs_path = _resolve_db_path(db)
    if not os.path.lexists(abs_path):
        return []

    conn = _open_journal(abs_path, create=False)
    try:
        if not _has_schema(conn):
            return []
        cur = conn.execute(
            """
            SELECT rev_id, trigger, instruction, required_json, forbidden_json
            FROM steering_revisions
            WHERE project = ? AND role = ? AND active = 1
            ORDER BY seq DESC
            """,
            (proj, role_val),
        )
        explicit_matched: list[dict[str, Any]] = []
        wildcard_matched: list[dict[str, Any]] = []
        for row in cur:
            trig = str(row["trigger"])
            is_wildcard = trig == "*"
            if not is_wildcard and trig.casefold() not in req_cf:
                continue
            if len(explicit_matched) + len(wildcard_matched) >= MAX_ACTIVE_RULES:
                raise ValueError(
                    f"Matching active steering rules exceed limit ({MAX_ACTIVE_RULES})."
                )
            entry = {
                "id": str(row["rev_id"]),
                "instruction": str(row["instruction"]),
                "required": json.loads(str(row["required_json"])),
                "forbidden": json.loads(str(row["forbidden_json"])),
            }
            if is_wildcard:
                wildcard_matched.append(entry)
            else:
                explicit_matched.append(entry)
    finally:
        conn.close()

    return explicit_matched + wildcard_matched


def verify(rules: Iterable[dict[str, Any]], output: str) -> bool:
    """Verify output contains all required fragments and no forbidden fragments (casefold)."""
    if not isinstance(output, str):
        raise TypeError("Output must be a string.")
    out_cf = output.casefold()
    for rule in rules:
        required = rule.get("required", ())
        forbidden = rule.get("forbidden", ())
        for frag in required:
            if not isinstance(frag, str) or frag.casefold() not in out_cf:
                return False
        for frag in forbidden:
            if not isinstance(frag, str) or frag.casefold() in out_cf:
                return False
    return True


def history(
    db: str | os.PathLike[str],
    project: str,
    role: str,
    trigger: str | None = None,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return bounded revision history for a project and role."""
    proj = _validate_scope(project)
    role_val = _validate_scope(role)
    bounded_limit = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    abs_path = _resolve_db_path(db)
    if not os.path.lexists(abs_path):
        return []

    conn = _open_journal(abs_path, create=False)
    try:
        if not _has_schema(conn):
            return []
        if trigger is not None:
            trig_cf = _validate_text(
                trigger, max_len=MAX_FRAGMENT_LEN, label="trigger"
            ).casefold()
            rows = conn.execute(
                """
                SELECT rev_id, trigger, version, active, supersedes, superseded_by, reason
                FROM steering_revisions
                WHERE project = ? AND role = ? AND trigger_cf = ?
                ORDER BY version ASC LIMIT ?
                """,
                (proj, role_val, trig_cf, bounded_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT rev_id, trigger, version, active, supersedes, superseded_by, reason
                FROM steering_revisions
                WHERE project = ? AND role = ?
                ORDER BY seq ASC LIMIT ?
                """,
                (proj, role_val, bounded_limit),
            ).fetchall()
    finally:
        conn.close()

    return [
        {
            "id": str(r["rev_id"]),
            "trigger": str(r["trigger"]),
            "version": int(r["version"]),
            "active": bool(r["active"]),
            "supersedes": r["supersedes"],
            "superseded_by": r["superseded_by"],
            "reason": str(r["reason"]),
        }
        for r in rows
    ]


def _revision_matches(
    db: str | os.PathLike[str],
    rev_id: str,
    project: str,
    role: str,
    trigger: str,
    instruction: str,
    required: Sequence[str],
    forbidden: Sequence[str],
    reason: str,
) -> bool:
    """Tell whether a revision still holds exactly these normalized ``record`` fields."""
    conn = _open_journal(db, create=False)
    try:
        row = conn.execute(
            """
            SELECT 1 FROM steering_revisions
            WHERE rev_id = ? AND project = ? AND role = ? AND trigger = ?
              AND instruction = ? AND required_json = ? AND forbidden_json = ?
              AND reason = ?
            """,
            (
                rev_id,
                project,
                role,
                trigger,
                instruction,
                json.dumps(list(required), ensure_ascii=True),
                json.dumps(list(forbidden), ensure_ascii=True),
                reason,
            ),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="steering", description="Scoped steering rules CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="Record an approved steering revision.")
    p_rec.add_argument("--db", required=True)
    p_rec.add_argument("--project", required=True)
    p_rec.add_argument("--role", required=True)
    p_rec.add_argument("--trigger", required=True)
    p_rec.add_argument("--instruction", required=True)
    p_rec.add_argument("--required", action="append", default=[])
    p_rec.add_argument("--forbidden", action="append", default=[])
    p_rec.add_argument("--reason", required=True)
    p_rec.add_argument("--approve", action="store_true", default=False)

    p_prev = sub.add_parser("preview", help="Preview matching active rules.")
    p_prev.add_argument("--db", required=True)
    p_prev.add_argument("--project", required=True)
    p_prev.add_argument("--role", required=True)
    p_prev.add_argument("--request", required=True)

    p_ver = sub.add_parser("verify", help="Verify output against matching active rules.")
    p_ver.add_argument("--db", required=True)
    p_ver.add_argument("--project", required=True)
    p_ver.add_argument("--role", required=True)
    p_ver.add_argument("--request", required=True)
    p_ver.add_argument("--output", required=True)

    p_hist = sub.add_parser("history", help="Show revision history.")
    p_hist.add_argument("--db", required=True)
    p_hist.add_argument("--project", required=True)
    p_hist.add_argument("--role", required=True)
    p_hist.add_argument("--trigger", default=None)
    p_hist.add_argument("--limit", type=int, default=50)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for record, preview, verify, and history."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "record":
            rev_id = record(
                args.db,
                args.project,
                args.role,
                args.trigger,
                args.instruction,
                args.required,
                args.forbidden,
                args.reason,
                approve=args.approve,
            )
            print(rev_id)
            return 0
        if args.command == "preview":
            rules = select(args.db, args.project, args.role, args.request)
            print(json.dumps(rules, ensure_ascii=True))
            return 0
        if args.command == "verify":
            rules = select(args.db, args.project, args.role, args.request)
            ok = verify(rules, args.output)
            print("PASS" if ok else "FAIL")
            return 0 if ok else 1
        if args.command == "history":
            rows = history(
                args.db,
                args.project,
                args.role,
                trigger=args.trigger,
                limit=args.limit,
            )
            print(json.dumps(rows, ensure_ascii=True))
            return 0
        return 2
    except PermissionError:
        print("Error: operation not permitted.", file=sys.stderr)
        return 2
    except (ValueError, TypeError):
        print("Error: invalid steering input.", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError):
        print("Error: storage operation failed.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
