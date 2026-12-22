"""Guided offline demonstration of Agency memory, team previews, and replay.

    python -m agency.tutorial
    python -m agency.tutorial --json

Runs completely offline with synthetic inputs, an in-process deterministic
simulated provider, and a temporary SQLite journal that is removed on exit.
No user input, subprocesses, network access, or persistent files are used.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os
import re
import sys
import tempfile
import threading
from typing import Any

from .journal import Journal
from .memory import extract_role, run as memory_run

PRIMARY_PROJECT = "support-portal"
OTHER_PROJECT = "billing-portal"
TEAM_NAME = "build"
PROVIDER_SLOT = "claude"
PROVIDER_LABEL = "simulated-offline"
MEMORY_KEY = "hint-placement"
REQUEST = "Update the blank-message validation hint on the support form"

V1_RULE = "Show the blank-message hint in a banner at the top of the form."
OTHER_PROJECT_RULE = "Show invoice errors in the summary sidebar."
V2_RULE = "Show the blank-message hint directly beside the Message field."
REVISION_REASON = (
    "Move the error beside the Message field so keyboard and screen-reader "
    "users see it in context."
)

_NOTE_PATTERN = re.compile(
    r'<note key="hint-placement">\n(.*?)\n</note>',
    re.DOTALL,
)


class _SimulatedProvider:
    """Deterministic in-process provider callback for the offline tutorial."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[dict[str, str]] = []

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.calls)

    def __call__(self, prompt: str) -> str:
        role = extract_role(prompt)
        match = _NOTE_PATTERN.search(prompt)
        rule = match.group(1).strip() if match else "No placement rule provided."
        with self._lock:
            self.calls.append({"role": role, "rule": rule})
        if role == "planner":
            return f"[simulated planner] Plan form update following rule: {rule}"
        if role == "tester":
            return f"[simulated tester] Verify blank-message hint matches rule: {rule}"
        if role == "builder":
            return f"[simulated builder] Applied support-form layout: {rule}"
        if role == "reviewer":
            return f"[simulated reviewer] Confirmed build and tests match rule: {rule}"
        return f"[simulated {role}] Completed task using rule: {rule}"


def _by_role(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(task["role"]): dict(task) for task in report["tasks"]}


def _checkpoints(report: Mapping[str, Any]) -> dict[str, str]:
    return {str(task["role"]): str(task["checkpoint"]) for task in report["tasks"]}


def _digests(report: Mapping[str, Any]) -> dict[str, str]:
    return {str(task["role"]): str(task["digest"]) for task in report["tasks"]}


def run_tutorial() -> dict[str, Any]:
    """Execute the full offline guided demonstration and return a structured report."""
    sim = _SimulatedProvider()

    with tempfile.TemporaryDirectory(prefix="agency-tutorial-") as tmpdir:
        db_path = os.path.join(tmpdir, "tutorial-journal.db")
        support = Journal(db_path, PRIMARY_PROJECT)
        billing = Journal(db_path, OTHER_PROJECT)

        # Step 1: Project memory & project separation
        support.remember(MEMORY_KEY, V1_RULE)
        billing.remember(MEMORY_KEY, OTHER_PROJECT_RULE)
        primary_v1 = support.recall(MEMORY_KEY)
        other_v1 = billing.recall(MEMORY_KEY)
        primary_context = support.context([MEMORY_KEY])

        # Step 2: Offline team preview (sends nothing, hides note values)
        calls_before_preview = sim.call_count
        preview = memory_run(
            support,
            REQUEST,
            run_id="tutorial-v1",
            team=TEAM_NAME,
            provider=PROVIDER_SLOT,
            keys=(MEMORY_KEY,),
            live=False,
            approved=False,
            model=sim,
        )
        preview_calls = sim.call_count - calls_before_preview

        # Step 3: Initial run with the labelled simulated provider
        calls_before_v1 = sim.call_count
        v1_run = memory_run(
            support,
            REQUEST,
            run_id="tutorial-v1",
            team=TEAM_NAME,
            provider=PROVIDER_SLOT,
            keys=(MEMORY_KEY,),
            live=True,
            approved=True,
            model=sim,
            show_output=True,
        )
        v1_calls = sim.call_count - calls_before_v1
        v1_by_role = _by_role(v1_run)
        v1_digests = _digests(v1_run)
        v1_checkpoints = _checkpoints(v1_run)

        # Step 4: Replay with the same run_id (reuses checkpoints, zero provider calls)
        calls_before_replay = sim.call_count
        replay_run = memory_run(
            support,
            REQUEST,
            run_id="tutorial-v1",
            team=TEAM_NAME,
            provider=PROVIDER_SLOT,
            keys=(MEMORY_KEY,),
            live=True,
            approved=True,
            model=sim,
            show_output=True,
        )
        replay_calls = sim.call_count - calls_before_replay
        replay_by_role = _by_role(replay_run)
        replay_digests = _digests(replay_run)
        replay_checkpoints = _checkpoints(replay_run)

        # Step 5: Revise project memory with a reason and re-run under a new run_id
        revision = support.correct(MEMORY_KEY, V2_RULE, REVISION_REASON)
        history = support.history(MEMORY_KEY)
        other_after = billing.recall(MEMORY_KEY)

        calls_before_v2 = sim.call_count
        v2_run = memory_run(
            support,
            REQUEST,
            run_id="tutorial-v2",
            team=TEAM_NAME,
            provider=PROVIDER_SLOT,
            keys=(MEMORY_KEY,),
            live=True,
            approved=True,
            model=sim,
            show_output=True,
        )
        v2_calls = sim.call_count - calls_before_v2
        v2_by_role = _by_role(v2_run)
        v2_digests = _digests(v2_run)
        v2_checkpoints = _checkpoints(v2_run)

    v1_builder = str(v1_by_role["builder"]["output"])
    replay_builder = str(replay_by_role["builder"]["output"])
    v2_builder = str(v2_by_role["builder"]["output"])

    checks = {
        "project_separation": (
            primary_v1 == V1_RULE
            and other_v1 == OTHER_PROJECT_RULE
            and primary_v1 != other_v1
            and primary_context == {MEMORY_KEY: V1_RULE}
        ),
        "preview_sent_nothing": (
            preview["status"] == "preview"
            and preview["executed"] is False
            and preview_calls == 0
            and V1_RULE not in json.dumps(preview)
        ),
        "initial_run_completed": (
            v1_run["status"] == "completed"
            and v1_run["executed"] is True
            and v1_calls == len(v1_run["tasks"])
            and all(state == "sent" for state in v1_checkpoints.values())
            and V1_RULE in v1_builder
        ),
        "replay_reused_checkpoints": (
            replay_run["status"] == "completed"
            and replay_calls == 0
            and all(state == "reused" for state in replay_checkpoints.values())
            and replay_builder == v1_builder
            and replay_digests == v1_digests
        ),
        "memory_revised_with_history": (
            revision == 2
            and len(history) == 2
            and history[0]["value"] == V1_RULE
            and history[1]["value"] == V2_RULE
            and history[1]["reason"] == REVISION_REASON
        ),
        "changed_result_after_revision": (
            v2_run["status"] == "completed"
            and v2_calls == len(v2_run["tasks"])
            and all(state == "sent" for state in v2_checkpoints.values())
            and V2_RULE in v2_builder
            and v2_builder != v1_builder
            and v2_digests != v1_digests
        ),
        "other_project_unaffected": other_after == OTHER_PROJECT_RULE,
        "simulated_provider_only": (
            sim.call_count == v1_calls + v2_calls
            and preview["disclosure"]["model_callback"] is False
            and v1_run["disclosure"]["model_callback"] is True
            and v2_run["disclosure"]["model_callback"] is True
        ),
    }

    steps = [
        {
            "id": "memory",
            "title": "Project memory & separation",
            "summary": (
                f"Stored {MEMORY_KEY!r} independently in {PRIMARY_PROJECT!r} and "
                f"{OTHER_PROJECT!r} in a temporary journal."
            ),
            "data": {
                "key": MEMORY_KEY,
                "primary_project": PRIMARY_PROJECT,
                "primary_value": primary_v1,
                "other_project": OTHER_PROJECT,
                "other_project_value": other_v1,
            },
        },
        {
            "id": "preview",
            "title": "Team preview (offline, zero sends)",
            "summary": (
                f"Previewed team {TEAM_NAME!r} with note key {MEMORY_KEY!r}; "
                "no provider calls were made and note values stayed hidden."
            ),
            "data": {
                "status": preview["status"],
                "executed": preview["executed"],
                "roles": [str(task["role"]) for task in preview["tasks"]],
                "notes": list(preview["notes"]),
                "provider_calls": preview_calls,
            },
        },
        {
            "id": "initial_run",
            "title": "Initial run with simulated provider (v1)",
            "summary": (
                f"Executed run 'tutorial-v1' across {len(v1_run['tasks'])} roles "
                f"using the labelled {PROVIDER_LABEL} callback."
            ),
            "data": {
                "run_id": "tutorial-v1",
                "status": v1_run["status"],
                "executed": v1_run["executed"],
                "provider_calls": v1_calls,
                "checkpoints": v1_checkpoints,
                "digests": v1_digests,
                "builder_output": v1_builder,
            },
        },
        {
            "id": "replay",
            "title": "Replay from checkpoints (zero sends)",
            "summary": (
                "Re-ran 'tutorial-v1' with identical inputs; every role reused its "
                "checkpointed output with 0 provider calls."
            ),
            "data": {
                "run_id": "tutorial-v1",
                "status": replay_run["status"],
                "provider_calls": replay_calls,
                "checkpoints": replay_checkpoints,
                "digests": replay_digests,
                "builder_output": replay_builder,
            },
        },
        {
            "id": "revision_and_rerun",
            "title": "Memory revision & changed result (v2)",
            "summary": (
                f"Corrected {MEMORY_KEY!r} to revision {revision} with a reason, "
                "kept the other project isolated, and ran 'tutorial-v2' to verify "
                "the updated output and digests."
            ),
            "data": {
                "run_id": "tutorial-v2",
                "revision": revision,
                "history": history,
                "other_project_value_after": other_after,
                "status": v2_run["status"],
                "provider_calls": v2_calls,
                "checkpoints": v2_checkpoints,
                "digests": v2_digests,
                "builder_output": v2_builder,
            },
        },
    ]

    return {
        "mode": "offline-tutorial",
        "provider": {
            "label": PROVIDER_LABEL,
            "simulated": True,
            "transport": "in-process deterministic callback",
            "network": False,
            "subprocess": False,
            "persistent_state": False,
        },
        "scenario": {
            "project": PRIMARY_PROJECT,
            "other_project": OTHER_PROJECT,
            "team": TEAM_NAME,
            "request": REQUEST,
            "memory_key": MEMORY_KEY,
        },
        "steps": steps,
        "verification": {
            "passed": all(checks.values()),
            "checks": checks,
        },
    }


def render(report: Mapping[str, Any]) -> str:
    """Format a tutorial report as a guided terminal walkthrough."""
    provider = report["provider"]
    scenario = report["scenario"]
    steps = list(report["steps"])
    verification = report["verification"]
    checks = dict(verification["checks"])
    passed_count = sum(1 for ok in checks.values() if ok)
    total_count = len(checks)
    verdict = "PASS" if verification["passed"] else "FAIL"

    lines = [
        "Agency Offline Guided Tutorial",
        "==============================",
        f"Provider : {provider['label']} ({provider['transport']}; no network, subprocess, or saved files)",
        f"Project  : {scenario['project']} (isolated from {scenario['other_project']})",
        f"Team     : {scenario['team']}  |  Request: {scenario['request']}",
        "",
    ]

    total_steps = len(steps)
    for index, step in enumerate(steps, 1):
        data = step["data"]
        lines.append(f"[{index}/{total_steps}] {step['title']}")
        lines.append(f"  {step['summary']}")
        step_id = step["id"]
        if step_id == "memory":
            lines.append(f"  - {data['primary_project']}/{data['key']}: {data['primary_value']}")
            lines.append(f"  - {data['other_project']}/{data['key']}: {data['other_project_value']}")
        elif step_id == "preview":
            lines.append(
                f"  - status={data['status']} executed={data['executed']} "
                f"provider_calls={data['provider_calls']} roles={', '.join(data['roles'])}"
            )
        elif step_id == "initial_run":
            lines.append(
                f"  - status={data['status']} provider_calls={data['provider_calls']} "
                f"checkpoints={', '.join(f'{r}:{s}' for r, s in data['checkpoints'].items())}"
            )
            lines.append(f"  - builder: {data['builder_output']}")
        elif step_id == "replay":
            lines.append(
                f"  - status={data['status']} provider_calls={data['provider_calls']} "
                f"checkpoints={', '.join(f'{r}:{s}' for r, s in data['checkpoints'].items())}"
            )
            lines.append(f"  - builder (reused): {data['builder_output']}")
        elif step_id == "revision_and_rerun":
            lines.append(f"  - revision={data['revision']} history_entries={len(data['history'])}")
            lines.append(f"  - {scenario['other_project']} unchanged: {data['other_project_value_after']}")
            lines.append(
                f"  - status={data['status']} provider_calls={data['provider_calls']} "
                f"builder: {data['builder_output']}"
            )
        lines.append("")

    lines.append(f"Verification: {verdict} ({passed_count}/{total_count} checks)")
    for name, ok in checks.items():
        mark = "OK" if ok else "FAIL"
        lines.append(f"  [{mark}] {name}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.tutorial",
        description=(
            "Run a guided offline demonstration of project memory, team previews, "
            "checkpoint replay, and revision verification using a simulated provider."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the complete tutorial report as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for the offline guided tutorial."""
    args = _build_parser().parse_args(argv)
    report = run_tutorial()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        print(render(report))
    return 0 if report["verification"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
