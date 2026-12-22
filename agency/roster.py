"""Public catalog of specialist roles, skills, team templates, and task decomposition."""

from __future__ import annotations

import re

ROLES: dict[str, str] = {
    "planner": "Decompose goals into clear milestones, interfaces, and acceptance criteria.",
    "builder": "Implement production code, data structures, and integrations cleanly.",
    "tester": "Design and write automated tests, edge-case checks, and verification suites.",
    "reviewer": "Audit code, tests, and deliverables for correctness, clarity, and regressions.",
    "researcher": "Gather evidence, compare approaches, and synthesize technical or domain findings.",
    "architect": "Define system boundaries, module contracts, data flow, and trade-offs.",
    "debugger": "Isolate root causes, reproduce failures, and verify minimal targeted fixes.",
    "writer": "Produce clear documentation, user guides, changelogs, and technical summaries.",
    "analyst": "Evaluate metrics, benchmarks, risks, and quantitative trade-offs.",
    "auditor": "Verify security, compliance, licensing, and release-readiness constraints.",
}

SKILLS: dict[str, str] = {
    "planning": "Break the request into ordered, testable steps with explicit inputs, outputs, and acceptance criteria.",
    "implementation": "Implement minimal, readable, well-structured changes that satisfy the specification without unrelated edits.",
    "python-stdlib": "Write clean Python 3.10+ code using only the standard library, with type hints and small functions.",
    "testing": "Write deterministic, fast, isolated tests covering happy paths, boundaries, and error conditions.",
    "code-review": "Inspect deliverables for correctness, edge cases, contract adherence, readability, and missing tests.",
    "research": "Compare options systematically, cite concrete evidence, and summarize trade-offs concisely.",
    "architecture": "Define clear module boundaries, typed interfaces, and explicit trade-offs before implementation.",
    "api-design": "Design consistent, backwards-compatible public APIs with explicit error handling and clear contracts.",
    "debugging": "Reproduce the failure, isolate the minimal root cause, and confirm the fix prevents regression.",
    "documentation": "Write accurate, concise documentation with concrete examples and clear structure.",
    "data-analysis": "Inspect datasets or metrics, validate assumptions, and present clear quantitative conclusions.",
    "performance": "Identify bottlenecks, measure latency or memory impact, and recommend targeted optimizations.",
    "security-audit": "Check for unsafe input handling, secret exposure, privilege leaks, and boundary risks.",
    "release-check": "Verify packaging, versioning, changelog accuracy, test pass status, and clean release artifacts.",
}

TEAMS: dict[str, tuple[str, ...]] = {
    "build": ("planner", "tester", "builder", "reviewer"),
    "feature": ("architect", "planner", "tester", "builder", "reviewer"),
    "bugfix": ("debugger", "tester", "builder", "reviewer"),
    "refactor": ("architect", "tester", "builder", "reviewer"),
    "research": ("researcher", "analyst", "writer", "reviewer"),
    "design": ("researcher", "architect", "planner", "reviewer"),
    "review": ("reviewer", "auditor", "writer"),
    "docs": ("researcher", "writer", "reviewer"),
    "release": ("tester", "auditor", "writer", "reviewer"),
    "security": ("researcher", "auditor", "builder", "tester", "reviewer"),
    "performance": ("analyst", "debugger", "builder", "tester", "reviewer"),
    "prototype": ("planner", "builder", "tester"),
    "investigation": ("researcher", "debugger", "analyst", "writer"),
    "migration": ("architect", "planner", "tester", "builder", "auditor", "reviewer"),
}

_TEAM_NEEDS: dict[str, dict[str, tuple[str, ...]]] = {
    "build": {
        "planner": (),
        "tester": (),
        "builder": ("planner",),
        "reviewer": ("builder", "tester"),
    },
    "feature": {
        "architect": (),
        "planner": ("architect",),
        "tester": ("architect",),
        "builder": ("planner",),
        "reviewer": ("builder", "tester"),
    },
    "bugfix": {
        "debugger": (),
        "tester": ("debugger",),
        "builder": ("debugger",),
        "reviewer": ("builder", "tester"),
    },
    "refactor": {
        "architect": (),
        "tester": ("architect",),
        "builder": ("architect",),
        "reviewer": ("builder", "tester"),
    },
    "research": {
        "researcher": (),
        "analyst": ("researcher",),
        "writer": ("analyst",),
        "reviewer": ("writer",),
    },
    "design": {
        "researcher": (),
        "architect": ("researcher",),
        "planner": ("architect",),
        "reviewer": ("planner",),
    },
    "review": {
        "reviewer": (),
        "auditor": (),
        "writer": ("reviewer", "auditor"),
    },
    "docs": {
        "researcher": (),
        "writer": ("researcher",),
        "reviewer": ("writer",),
    },
    "release": {
        "tester": (),
        "auditor": (),
        "writer": ("tester", "auditor"),
        "reviewer": ("writer",),
    },
    "security": {
        "researcher": (),
        "auditor": ("researcher",),
        "builder": ("auditor",),
        "tester": ("auditor",),
        "reviewer": ("builder", "tester"),
    },
    "performance": {
        "analyst": (),
        "debugger": ("analyst",),
        "builder": ("debugger",),
        "tester": ("analyst",),
        "reviewer": ("builder", "tester"),
    },
    "prototype": {
        "planner": (),
        "builder": ("planner",),
        "tester": ("builder",),
    },
    "investigation": {
        "researcher": (),
        "debugger": ("researcher",),
        "analyst": ("debugger",),
        "writer": ("analyst",),
    },
    "migration": {
        "architect": (),
        "planner": ("architect",),
        "tester": ("architect",),
        "builder": ("planner",),
        "auditor": ("builder",),
        "reviewer": ("builder", "tester", "auditor"),
    },
}

_ROLE_DEFAULT_SKILL: dict[str, str] = {
    "planner": "planning",
    "builder": "implementation",
    "tester": "testing",
    "reviewer": "code-review",
    "researcher": "research",
    "architect": "architecture",
    "debugger": "debugging",
    "writer": "documentation",
    "analyst": "data-analysis",
    "auditor": "security-audit",
}

_ROLE_SKILL_RULES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "planner": (
        ("api-design", ("api", "endpoint", "contract", "interface", "schema")),
        ("release-check", ("release", "milestone", "version", "changelog")),
    ),
    "builder": (
        ("python-stdlib", ("python", "stdlib", "cli", "module", "package")),
        ("api-design", ("api", "endpoint", "contract", "interface", "schema")),
        ("performance", ("performance", "latency", "memory", "benchmark", "cache", "optimize")),
    ),
    "tester": (
        ("performance", ("benchmark", "latency", "load", "throughput")),
        ("security-audit", ("security", "auth", "token", "vulnerability", "secret")),
    ),
    "reviewer": (
        ("security-audit", ("security", "auth", "token", "vulnerability", "secret")),
        ("release-check", ("release", "version", "changelog", "publish")),
    ),
    "researcher": (
        ("data-analysis", ("data", "dataset", "metric", "benchmark", "statistics")),
        ("security-audit", ("security", "threat", "vulnerability", "cve")),
    ),
    "architect": (
        ("api-design", ("api", "endpoint", "contract", "interface", "schema")),
        ("performance", ("performance", "scale", "latency", "throughput", "cache")),
    ),
    "debugger": (
        ("performance", ("performance", "latency", "memory", "profile", "slow")),
    ),
    "writer": (
        ("release-check", ("release", "changelog", "version", "notes")),
    ),
    "analyst": (
        ("performance", ("performance", "latency", "memory", "benchmark", "throughput")),
    ),
    "auditor": (
        ("release-check", ("release", "changelog", "version", "packaging")),
    ),
}

_ROLE_VERBS: dict[str, str] = {
    "planner": "Produce an ordered implementation plan and acceptance criteria for",
    "builder": "Implement the deliverable for",
    "tester": "Write automated tests and edge-case checks for",
    "reviewer": "Review all outputs for correctness, clarity, and regressions on",
    "researcher": "Research options, constraints, and prior art for",
    "architect": "Define the module boundaries, contracts, and trade-offs for",
    "debugger": "Reproduce and isolate the root cause for",
    "writer": "Draft clear documentation and usage guidance for",
    "analyst": "Analyze metrics, risks, and quantitative trade-offs for",
    "auditor": "Audit security, boundary, and release constraints for",
}


def _tokens(text: str) -> set[str]:
    """Extract lowercase alphanumeric tokens from free-form request text."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _pick_skill(role: str, request: str) -> str:
    """Select the best matching skill slug for a role and request."""
    words = _tokens(request)
    for skill, keywords in _ROLE_SKILL_RULES.get(role, ()):
        if any(keyword in words for keyword in keywords):
            return skill
    return _ROLE_DEFAULT_SKILL[role]


def _build_job(role: str, request: str, needs: list[str]) -> str:
    """Create a concrete role-specific task prompt from the request."""
    prompt = f"{_ROLE_VERBS[role]}: {request}."
    if needs:
        upstream = ", ".join(needs)
        return f"Using outputs from {upstream}, {prompt[0].lower()}{prompt[1:]}"
    return prompt


def select(team: str, request: str) -> list[dict]:
    """Decompose a request into an ordered list of role assignments for a team."""
    if team not in TEAMS:
        raise ValueError(f"Unknown team: {team!r}")
    cleaned = request.strip()
    if not cleaned:
        raise ValueError("Request must be a non-empty string")

    members = TEAMS[team]
    team_needs = _TEAM_NEEDS[team]
    plan: list[dict] = []
    for role in members:
        skill = _pick_skill(role, cleaned)
        needs = list(team_needs[role])
        plan.append(
            {
                "role": role,
                "skill": skill,
                "guide": SKILLS[skill],
                "job": _build_job(role, cleaned, needs),
                "needs": needs,
            }
        )
    return plan
