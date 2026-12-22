"""Offline example of opt-in shipped and local SKILL.md guide selection.

    python3 -m examples.select_guides
    python3 -m examples.select_guides --json

Demonstrates ``agency.catalog`` and ``agency.assemble`` with:
1. The four shipped checkout guides mapped to roles in a ``feature`` preview
   covering request kickoff, spec contracts, two-way checks, and delivery.
2. Two synthetic project-local ``SKILL.md`` files written in a temporary folder
   and tested across request variants (match one, match both, and nonmatch) to
   show schema 2 ranking and opt-in exclusion without writing to the checkout.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from agency.assemble import assemble
from agency.catalog import (
    SKILLS_DIR_SCHEMA_VERSION,
    load_catalog,
    select_skills,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_SKILLS_DIR = REPO_ROOT / "skills"
PROJECT = "sample-cli"
OTHER_PROJECT = "other-project"
CATALOG_ROLE = "builder"
CATALOG_LIMIT = 4

SHIPPED_REQUEST = (
    "Kick off a feature for a python csv validator module with a role spec, "
    "two-way checks, and branch delivery verification"
)

SHIPPED_SELECTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "project-kickoff",
        "version": "1.0.0",
        "roles": ("planner",),
        "terms": ("kick-off", "kickoff", "scope", "project-kickoff"),
    },
    {
        "id": "agent-spec-writer",
        "version": "1.0.0",
        "roles": ("architect",),
        "terms": ("spec", "role", "agent-spec-writer"),
    },
    {
        "id": "prove-checks-both-ways",
        "version": "1.0.0",
        "roles": ("tester",),
        "terms": ("validator", "checks", "prove-checks-both-ways"),
    },
    {
        "id": "delivery-verification",
        "version": "1.0.0",
        "roles": ("reviewer",),
        "terms": ("branch", "delivery", "delivery-verification"),
    },
)

SHIPPED_COVERAGE_ROLES: tuple[tuple[str, str], ...] = (
    ("request", "planner"),
    ("spec", "architect"),
    ("checks", "tester"),
    ("delivery", "reviewer"),
)

LOCAL_SKILLS: tuple[dict[str, Any], ...] = (
    {
        "id": "csv-dialect",
        "version": "1.0.0",
        "roles": ("builder", "tester"),
        "terms": ("csv", "delimiter"),
        "description": "Enforce strict CSV header and delimiter rules in sample-cli.",
        "body": (
            "# CSV Dialect Checklist\n\n"
            "Require explicit headers, reject ragged rows, and keep CSV parsing deterministic."
        ),
    },
    {
        "id": "cli-exit-codes",
        "version": "1.0.0",
        "roles": ("builder", "tester"),
        "terms": ("cli", "stderr", "exit-codes"),
        "description": "Standardize sample-cli exit codes and stderr error summaries.",
        "body": (
            "# CLI Exit Codes Checklist\n\n"
            "Return 0 on valid input, 2 on malformed input, and keep stderr messages concise."
        ),
    },
)

LOCAL_VARIANTS: tuple[tuple[str, str], ...] = (
    ("match_one", "Parse a csv file with strict delimiter checks"),
    ("match_both", "Parse a csv file in the cli and report stderr exit codes"),
    ("nonmatch", "Format a plain summary table"),
)


def _routes() -> list[dict[str, Any]]:
    return [
        {
            "provider": "local-sim",
            "host": "local",
            "roles": ["architect", "planner", "tester", "builder", "reviewer"],
            "slots": 5,
            "used": 0,
            "available": True,
            "cost": 0,
        }
    ]


def _shipped_entries() -> list[dict[str, Any]]:
    return [
        {
            "id": "ctx-spec-boundary",
            "project": PROJECT,
            "roles": ["architect", "planner"],
            "text": "Define csv validator module spec plus role scope before editing code.",
            "priority": 10,
        },
        {
            "id": "ctx-stdlib-module",
            "project": PROJECT,
            "roles": ["builder"],
            "text": "Implement python csv validator module using standard library only.",
            "priority": 10,
        },
        {
            "id": "ctx-negative-checks",
            "project": PROJECT,
            "roles": ["tester"],
            "text": "Verify csv validator checks pass valid rows, reject ragged rows.",
            "priority": 10,
        },
        {
            "id": "ctx-branch-delivery",
            "project": PROJECT,
            "roles": ["reviewer"],
            "text": "Confirm branch delivery verification before reporting feature complete.",
            "priority": 10,
        },
        {
            "id": "ctx-other-project",
            "project": OTHER_PROJECT,
            "roles": ["architect", "planner", "tester", "builder", "reviewer"],
            "text": "Unrelated python csv validator feature note from another project.",
            "priority": 100,
        },
    ]


def _local_entries() -> list[dict[str, Any]]:
    return [
        {
            "id": "ctx-csv-rules",
            "project": PROJECT,
            "roles": ["builder", "tester"],
            "text": "Reject ragged csv rows under strict delimiter rules.",
            "priority": 10,
        },
        {
            "id": "ctx-cli-errors",
            "project": PROJECT,
            "roles": ["builder", "reviewer"],
            "text": "Report cli stderr diagnostics using consistent exit codes.",
            "priority": 10,
        },
        {
            "id": "ctx-other-project",
            "project": OTHER_PROJECT,
            "roles": ["planner", "tester", "builder", "reviewer"],
            "text": "Unrelated csv cli stderr note from another project.",
            "priority": 100,
        },
    ]


def _write_manifest(
    path: Path,
    skills_dir: str,
    selections: Sequence[Mapping[str, Any]],
) -> Path:
    payload = {
        "schema_version": SKILLS_DIR_SCHEMA_VERSION,
        "skills_dir": skills_dir,
        "skills": [
            {
                "id": str(item["id"]),
                "version": str(item["version"]),
                "roles": [str(role) for role in item["roles"]],
                "terms": [str(term) for term in item["terms"]],
            }
            for item in selections
        ],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_local_skill(skills_root: Path, spec: Mapping[str, Any]) -> Path:
    skill_id = str(spec["id"])
    folder = skills_root / skill_id
    folder.mkdir(parents=True, exist_ok=True)
    skill_path = folder / "SKILL.md"
    content = (
        f"---\n"
        f"name: {skill_id}\n"
        f"description: {spec['description']}\n"
        f"---\n\n"
        f"{spec['body']}\n"
    )
    skill_path.write_text(content, encoding="utf-8")
    return skill_path


def _summarize_skill(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item["id"]),
        "version": str(item["version"]),
        "reason": str(item["reason"]),
        "guide_chars": len(str(item["guide"])),
    }


def _summarize_worker(worker: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": str(worker["role"]),
        "depends": [str(dep) for dep in worker["depends"]],
        "skills": [_summarize_skill(skill) for skill in worker["skills"]],
        "context": [
            {
                "id": str(entry["id"]),
                "reason": str(entry["reason"]),
                "text": str(entry["text"]),
            }
            for entry in worker["context"]
        ],
        "route": {
            "provider": str(worker["route"]["provider"]),
            "host": str(worker["route"]["host"]),
        },
    }


def run() -> dict[str, Any]:
    """Run the offline guide selection example and return a JSON-serializable report."""
    with tempfile.TemporaryDirectory(prefix="agency-select-guides-") as tmpdir:
        root = Path(tmpdir)

        shipped_manifest = _write_manifest(
            root / "shipped-guides.json",
            str(SHIPPED_SKILLS_DIR),
            SHIPPED_SELECTIONS,
        )
        shipped_loaded = load_catalog(shipped_manifest)
        baseline_preview = assemble(
            SHIPPED_REQUEST,
            project=PROJECT,
            team="feature",
            routes=_routes(),
            entries=_shipped_entries(),
        )
        shipped_preview = assemble(
            SHIPPED_REQUEST,
            project=PROJECT,
            team="feature",
            routes=_routes(),
            entries=_shipped_entries(),
            catalog_path=shipped_manifest,
        )

        local_skills_dir = root / "local-skills"
        for spec in LOCAL_SKILLS:
            _write_local_skill(local_skills_dir, spec)
        local_manifest = _write_manifest(
            root / "local-guides.json",
            "local-skills",
            LOCAL_SKILLS,
        )
        local_loaded = load_catalog(local_manifest)

        variants: dict[str, dict[str, Any]] = {}
        for variant_name, request in LOCAL_VARIANTS:
            ranked = select_skills(
                CATALOG_ROLE,
                request,
                catalog_path=local_manifest,
                limit=CATALOG_LIMIT,
            )
            preview = assemble(
                request,
                project=PROJECT,
                team="build",
                routes=_routes(),
                entries=_local_entries(),
                catalog_path=local_manifest,
            )
            variants[variant_name] = {
                "request": request,
                "digest": str(preview["digest"]),
                "catalog_ranking": [_summarize_skill(skill) for skill in ranked],
                "workers": [_summarize_worker(worker) for worker in preview["workers"]],
            }

    shipped_workers = [_summarize_worker(worker) for worker in shipped_preview["workers"]]
    by_role = {worker["role"]: worker for worker in shipped_workers}
    coverage = {
        stage: {
            "role": role,
            "guide": by_role[role]["skills"][0]["id"],
            "reason": by_role[role]["skills"][0]["reason"],
        }
        for stage, role in SHIPPED_COVERAGE_ROLES
    }

    return {
        "mode": "offline-guide-selection",
        "project": PROJECT,
        "shipped_preview": {
            "team": str(shipped_preview["team"]),
            "request": str(shipped_preview["request"]),
            "manifest_guides": [str(entry["id"]) for entry in shipped_loaded],
            "coverage": coverage,
            "digest": str(shipped_preview["digest"]),
            "baseline_digest": str(baseline_preview["digest"]),
            "baseline_role_guides": {
                str(worker["role"]): [str(skill["id"]) for skill in worker["skills"]]
                for worker in baseline_preview["workers"]
            },
            "workers": shipped_workers,
        },
        "local_variants": {
            "team": "build",
            "manifest_order": [str(entry["id"]) for entry in local_loaded],
            "catalog_role": CATALOG_ROLE,
            "catalog_limit": CATALOG_LIMIT,
            "variants": variants,
        },
    }


def render(report: Mapping[str, Any]) -> str:
    """Format the guide selection report for concise terminal reading."""
    shipped = report["shipped_preview"]
    local = report["local_variants"]

    lines = [
        "Agency Offline Guide Selection Example",
        "======================================",
        f"Project: {report['project']} (offline preview; no network or checkout writes)",
        "",
        f"1. Shipped guides in a '{shipped['team']}' preview (schema 2 opt-in)",
        f"   Request : {shipped['request']}",
        f"   Digest  : {shipped['digest'][:16]}... "
        f"(no-catalog baseline: {shipped['baseline_digest'][:16]}...)",
        "   Coverage:",
    ]
    for stage, info in shipped["coverage"].items():
        lines.append(f"     {stage:<8} -> {info['role']:<9}: {info['guide']}")

    lines.append("   Workers:")
    for worker in shipped["workers"]:
        deps = ", ".join(worker["depends"]) if worker["depends"] else "none"
        guides = ", ".join(f"{s['id']} [{s['reason']}]" for s in worker["skills"])
        context_items = (
            ", ".join(f"{c['id']} [{c['reason']}]" for c in worker["context"])
            if worker["context"]
            else "none"
        )
        lines.append(f"     - {worker['role']} (depends: {deps}):")
        lines.append(f"         guides : {guides}")
        lines.append(f"         context: {context_items}")

    lines.append("")
    lines.append(
        f"2. Temporary local SKILL.md guides in a '{local['team']}' preview "
        f"(manifest order: {', '.join(local['manifest_order'])})"
    )
    for name, variant in local["variants"].items():
        ranking = ", ".join(
            f"{s['id']} [{s['reason']}]" for s in variant["catalog_ranking"]
        )
        lines.append(f"   [{name}] {variant['request']}")
        lines.append(
            f"     catalog ({local['catalog_role']}, limit={local['catalog_limit']}): {ranking}"
        )
        lines.append(f"     assembled (digest {variant['digest'][:12]}...):")
        for worker in variant["workers"]:
            guides = ", ".join(s["id"] for s in worker["skills"])
            ctx_ids = ", ".join(c["id"] for c in worker["context"]) or "none"
            lines.append(
                f"       - {worker['role']:<8}: guides={guides} | context={ctx_ids}"
            )

    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m examples.select_guides",
        description=(
            "Offline example of opt-in shipped and local SKILL.md guide selection "
            "using agency.catalog and agency.assemble."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the structured example output as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for the offline guide selection example."""
    args = _build_parser().parse_args(argv)
    report = run()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
