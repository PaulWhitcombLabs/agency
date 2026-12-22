"""Apply operator-approved steering rules to supervised team runs.

Connects ``agency.steering`` (scoped, durable, operator-approved rules) to
``agency.supervise`` (digest-approved DAG execution), reusing both stores:

- The operator explicitly selects rule revisions per role. Selection is never
  automatic and each rule must be active for the project, role and request via
  ``steering.select``.
- The selected revisions (exact revision ids, trigger, version, instructions,
  and required/forbidden literals) are translated into ``supervise``'s native
  declarative ``rules`` mapping, so the approval digest binds every selected
  field without unbound callable policies.
- ``supervise`` natively injects instructions and exact revision ids into only
  the selected role's prompt and enforces required/forbidden literals before
  marking a role done, so downstream roles never start from non-compliant
  output.
- This module never records, edits or retires steering rules: control policy
  comes only from the operator-written store, never from model text.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import capacity, steering
from . import supervise as supervise_mod
from .assemble import _compute_digest
from .context import check_safe_text
from .queue import QueueError

STEERING_HEADER = "Policy Instructions:"

Runner = Callable[[str, str, str, str, int], str]


class AdaptError(RuntimeError):
    """Raised when steering selection or approval fails closed."""


def _resolve(
    spec: dict[str, Any],
    steering_db: str | Path,
    rules: Mapping[str, Sequence[str]],
    *,
    run_id: str,
    timeout: int,
) -> tuple[str, dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Validate the explicit selection against the live store; return (project, selected, matching_digests)."""
    if not isinstance(rules, Mapping):
        raise AdaptError("rules must map role names to revision ids")
    base = supervise_mod.preview(spec, run_id=run_id, timeout=timeout)
    assembled = base["assembled"]
    project = str(assembled["project"])
    request = str(assembled["request"])
    known_roles = {str(w["role"]) for w in assembled["workers"]}

    selected: dict[str, list[dict[str, Any]]] = {}
    matching_digests: dict[str, str] = {}
    for role in sorted(rules):
        ids = rules[role]
        if type(role) is not str or role not in known_roles:
            raise AdaptError("rule selection names a role outside this team")
        if isinstance(ids, (str, bytes)) or not isinstance(ids, Sequence) or not ids:
            raise AdaptError("each selected role needs at least one revision id")
        try:
            active = {
                str(r["id"]): r
                for r in steering.select(steering_db, project, role, request)
            }
            meta_by_id = {
                str(h["id"]): h
                for h in steering.history(
                    steering_db, project, role, limit=steering.MAX_HISTORY_LIMIT
                )
            }
        except (ValueError, TypeError, sqlite3.Error):
            raise AdaptError("steering store could not be read for this selection") from None
        matching_digests[role] = _compute_digest(
            {"project": project, "role": role, "active_ids": sorted(active)}
        )
        chosen: list[dict[str, Any]] = []
        seen: set[str] = set()
        for rid in ids:
            if type(rid) is not str or not rid.strip():
                raise AdaptError("revision ids must be non-empty strings")
            rid = rid.strip()
            if rid in seen:
                continue
            seen.add(rid)
            rule = active.get(rid)
            if rule is None:
                raise AdaptError(
                    "selected rule is not an active match for this project, role and request"
                )
            try:
                check_safe_text(str(rule["instruction"]), "steering instruction")
            except ValueError:
                raise AdaptError("selected rule instruction failed the safety check") from None
            meta = meta_by_id.get(rid)
            trigger = str(meta["trigger"]) if meta is not None else ""
            if meta is not None:
                version = int(meta["version"])
            else:
                _, _, ver_part = rid.rpartition("-v")
                version = int(ver_part) if ver_part.isdigit() else 0
            chosen.append(
                {
                    "id": rid,
                    "trigger": trigger,
                    "version": version,
                    "instruction": str(rule["instruction"]),
                    "required": [str(x) for x in rule["required"]],
                    "forbidden": [str(x) for x in rule["forbidden"]],
                }
            )
        selected[role] = chosen
    return project, selected, matching_digests


def _selection_digest(project: str, selected: Mapping[str, Any]) -> str:
    return _compute_digest({"project": project, "roles": selected})


def _supervise_rules(
    selected: Mapping[str, Sequence[dict[str, Any]]],
    matching_digests: Mapping[str, str] | None = None,
) -> dict[str, dict[str, list[str]]] | None:
    if not selected:
        return None
    out: dict[str, dict[str, list[str]]] = {}
    for role in sorted(selected):
        instructions: list[str] = []
        revisions: list[str] = []
        required: list[str] = []
        forbidden: list[str] = []
        for rule in selected[role]:
            instructions.append(str(rule["instruction"]))
            revisions.append(
                f"{rule['id']} (trigger={rule['trigger']}, version={rule['version']})"
            )
            required.extend(str(x) for x in rule["required"])
            forbidden.extend(str(x) for x in rule["forbidden"])
        if matching_digests and role in matching_digests:
            revisions.append(f"active-set={matching_digests[role]}")
        out[role] = {
            "instructions": instructions,
            "revisions": revisions,
            "required": required,
            "forbidden": forbidden,
        }
    return out


def _steering_summary(project: str, selected: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "project": project,
        "selection_digest": _selection_digest(project, selected),
        "roles": selected,
    }


def preview(
    spec: dict[str, Any],
    *,
    steering_db: str | Path,
    rules: Mapping[str, Sequence[str]],
    run_id: str,
    timeout: int = 180,
) -> dict[str, Any]:
    """Offline preview: approval digest bound to the exact selected rules."""
    project, selected, matching_digests = _resolve(
        spec, steering_db, rules, run_id=run_id, timeout=timeout
    )
    prev = supervise_mod.preview(
        spec,
        run_id=run_id,
        timeout=timeout,
        rules=_supervise_rules(selected, matching_digests),
    )
    assembled = prev["assembled"]
    return {
        "mode": "preview",
        "run_id": prev["run_id"],
        "digest": prev["digest"],
        "timeout": prev["timeout"],
        "slots": prev["slots"],
        "team": assembled["team"],
        "roles": [str(w["role"]) for w in assembled["workers"]],
        "steering": _steering_summary(project, selected),
    }


def run(
    spec: dict[str, Any],
    *,
    steering_db: str | Path,
    rules: Mapping[str, Sequence[str]],
    run_id: str,
    approval: str | None,
    state: str | Path,
    capacity_db: str | Path,
    timeout: int = 180,
    parallel: int = 4,
    runner: Runner | None = None,
    show_output: bool = False,
) -> dict[str, Any]:
    """Execute under supervise with approved steering; stale approvals fail closed."""
    if approval is None:
        raise AdaptError("an approval digest from preview is required to run")
    project, selected, matching_digests = _resolve(
        spec, steering_db, rules, run_id=run_id, timeout=timeout
    )
    result = supervise_mod.supervise(
        spec,
        run_id=run_id,
        state=state,
        capacity_db=capacity_db,
        approval=approval,
        timeout=timeout,
        parallel=parallel,
        runner=runner,
        rules=_supervise_rules(selected, matching_digests),
        show_output=show_output,
    )
    result["steering"] = _steering_summary(project, selected)
    return result


def _parse_rules(items: Sequence[str]) -> dict[str, list[str]]:
    rules: dict[str, list[str]] = {}
    for item in items:
        role, sep, rid = item.partition("=")
        role, rid = role.strip(), rid.strip()
        if not sep or not role or not rid:
            raise AdaptError("--rule must look like ROLE=REVISION_ID")
        rules.setdefault(role, []).append(rid)
    return rules


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.adapt",
        description="Preview or run a supervised team with operator-selected steering.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "run"):
        p = sub.add_parser(name)
        p.add_argument("spec", help="Path to UTF-8 JSON spec file for agency.assemble.")
        p.add_argument("--run-id", required=True)
        p.add_argument("--steering-db", required=True)
        p.add_argument(
            "--rule",
            action="append",
            default=[],
            help="Explicit selection ROLE=REVISION_ID (repeatable).",
        )
        p.add_argument("--timeout", type=int, default=180)
        if name == "run":
            p.add_argument("--approve", required=True, help="Digest from preview.")
            p.add_argument("--state", required=True)
            p.add_argument("--capacity-db", required=True)
            p.add_argument("--parallel", type=int, default=4)
            p.add_argument("--show-output", action="store_true")
    return parser


def _safe_message(exc: BaseException) -> str:
    """Error text for the CLI; OS error text and private paths are redacted."""
    generic = "filesystem operation failed"
    if isinstance(exc, OSError):
        return generic
    # Database and queue error text may carry private paths; never echo it.
    if isinstance(exc, sqlite3.Error):
        return "database operation failed"
    if isinstance(exc, QueueError):
        return "queue operation failed"
    message = str(exc)
    cause = exc.__cause__ or exc.__context__
    while cause is not None:
        if isinstance(cause, OSError):
            detail = str(cause)
            # Keep static messages; drop any that echo the OS error or a path.
            if (detail and detail in message) or "/" in message or "\\" in message:
                return generic
            break
        cause = cause.__cause__ or cause.__context__
    return message


def main(argv:Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        rules = _parse_rules(args.rule)
        spec = supervise_mod._load_spec_file(args.spec)
        if args.command == "preview":
            result = preview(
                spec,
                steering_db=args.steering_db,
                rules=rules,
                run_id=args.run_id,
                timeout=args.timeout,
            )
        else:
            result = run(
                spec,
                steering_db=args.steering_db,
                rules=rules,
                run_id=args.run_id,
                approval=args.approve,
                state=args.state,
                capacity_db=args.capacity_db,
                timeout=args.timeout,
                parallel=args.parallel,
                runner=runner,
                show_output=bool(args.show_output),
            )
    except (
        AdaptError,
        supervise_mod.SuperviseError,
        capacity.CapacityError,
        QueueError,
        sqlite3.Error,
        ValueError,
        OSError,
    ) as exc:
        print(json.dumps({"error": _safe_message(exc)}, indent=2), file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
