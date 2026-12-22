"""End-to-end local Agency workflow from a source checkout.

Runs the real Agency modules, SQLite ledgers, local Git repositories, and Linux
bubblewrap sandbox from request to local delivery verification:

    request -> team selection -> skills -> context -> parallel workers
    -> independent patch review -> isolated red test -> approved correction
    -> corrected re-run/re-review & isolated green -> delivery verification

What is simulated (transparent stand-ins, no live models or external services):
- Deterministic role worker runner (adapts ``tests.test_operator_journey.TeamRunner``)
- In-memory Slack transport (reuses ``tests.test_watch.FakeSlack``)
- Deterministic structural reviewer (``examples.workflow_review.review_patch``:
  deterministic structural check of two files and exact digest; no live model or
  semantic guarantee)
- Synthetic post-test signoff timestamps

What is real:
- ``agency.assemble``, ``agency.roster``, ``agency.catalog`` (with checkout ``skills/``),
  ``agency.context``, ``agency.journal``, ``agency.adapt``, ``agency.supervise``,
  ``agency.watch``, ``agency.dispatch``, ``agency.inbox``, ``agency.intake``,
  ``agency.steering``, ``agency.change``, ``agency.isolation``, ``agency.promote``,
  and ``agency.landing``
- Concurrent thread execution across independent roles on a real barrier
- Real Linux bubblewrap sandbox probes and real ``unittest`` runs (both red and green)
- Disposable local source and bare destination Git repositories

Usage:
    python3 -m examples.workflow [--json]
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import json
from pathlib import Path
import shutil
import sys
import threading
from typing import Any

from agency import (
    acceptance,
    adapt,
    assemble,
    bundle,
    change,
    intake,
    isolation,
    journal,
    landing,
    promote,
    steering,
    watch,
    workspace,
)
from examples import workflow_review

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = (REPO_ROOT / "skills").resolve()

REQUEST = "Add python feature for both helpers"
MODE = "local_offline_standins"
STAND_INS: dict[str, str] = {
    "roles": "deterministic in-process role stand-in (no live model)",
    "slack": "in-memory FakeSlack transport stand-in (no external service)",
    "reviewer": (
        "deterministic structural check of two files and exact digest "
        "(no live model or semantic guarantee)"
    ),
}
REAL_COMPONENTS: tuple[str, ...] = (
    "agency.assemble",
    "agency.roster",
    "agency.catalog",
    "agency.context",
    "agency.journal",
    "agency.adapt",
    "agency.supervise",
    "agency.watch",
    "agency.dispatch",
    "agency.inbox",
    "agency.intake",
    "agency.steering",
    "agency.change",
    "agency.isolation",
    "agency.promote",
    "agency.landing",
    "local_git",
    "linux_bwrap_sandbox",
)


def _load_journey_fixtures() -> tuple[Any, Any]:
    """Import existing journey and isolated-delivery test fixtures lazily."""
    try:
        from tests import test_isolated_delivery as delivery
        from tests import test_operator_journey as journey
    except ImportError:
        root_str = str(REPO_ROOT)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from tests import test_isolated_delivery as delivery
        from tests import test_operator_journey as journey
    return journey, delivery


def _sanitize_error(exc: BaseException, temp_root: Path | None = None) -> str:
    """Return a clean diagnostic string without leaking local filesystem paths."""
    if isinstance(exc, OSError):
        reason = exc.errno if exc.errno is not None else type(exc).__name__
        return f"filesystem or OS error ({reason})"
    text = str(exc).strip() or type(exc).__name__
    if temp_root is not None:
        text = text.replace(str(temp_root), "<temp>")
    text = text.replace(str(REPO_ROOT), "<checkout>")
    return text


def _is_isolation_unavailable(exc: BaseException) -> isolation.IsolationUnavailable | None:
    """Unwrap an IsolationUnavailable error even when wrapped by PromotionError."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, isolation.IsolationUnavailable):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _write_skill_manifest(base: Path) -> Path:
    """Write a schema-2 catalog manifest referencing checkout starter guides."""
    manifest = {
        "schema_version": 2,
        "skills_dir": str(SKILLS_DIR),
        "skills": [
            {
                "id": "project-kickoff",
                "version": "1.0.0",
                "roles": ["architect", "planner"],
                "terms": ["feature", "helpers"],
            },
            {
                "id": "prove-checks-both-ways",
                "version": "1.0.0",
                "roles": ["tester"],
                "terms": ["helpers"],
            },
            {
                "id": "delivery-verification",
                "version": "1.0.0",
                "roles": ["reviewer"],
                "terms": ["helpers"],
            },
        ],
    }
    manifest_path = base / "guides.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return manifest_path


def _build_context_entries(project: str) -> list[dict[str, Any]]:
    """Build role-scoped context entries plus negative controls that must be filtered out."""
    return [
        {
            "id": "ctx-arch",
            "project": project,
            "roles": ["architect", "planner"],
            "text": "Keep both helpers in pkg/math_ops.py and pkg/format_ops.py as pure python functions.",
            "priority": 10,
        },
        {
            "id": "ctx-builder",
            "project": project,
            "roles": ["builder"],
            "text": "Update both helpers using stdlib python without changing test files.",
            "priority": 10,
        },
        {
            "id": "ctx-tester",
            "project": project,
            "roles": ["tester", "reviewer"],
            "text": "Verify both helpers in isolated python tests and confirm the delivery branch.",
            "priority": 10,
        },
        {
            "id": "ctx-unrelated-project",
            "project": "other-project",
            "roles": ["architect", "planner", "tester", "builder", "reviewer"],
            "text": "Unrelated project note mentioning both helpers.",
            "priority": 20,
        },
        {
            "id": "ctx-unrelated-topic",
            "project": project,
            "roles": ["architect", "planner", "tester", "builder", "reviewer"],
            "text": "Unmatched note with zero overlapping keywords.",
            "priority": 20,
        },
    ]


def _make_team_runner(
    journey: Any,
    *,
    parallel_roles: tuple[str, str] = ("planner", "tester"),
) -> Any:
    """Create a thread-safe deterministic role runner adapting journey.TeamRunner."""

    class InstrumentedTeamRunner(journey.TeamRunner):
        """Extends journey.TeamRunner with barrier-proven concurrency and prompt capture."""

        def __init__(self) -> None:
            super().__init__()
            self._lock = threading.Lock()
            self._barrier = threading.Barrier(len(parallel_roles), timeout=5.0)
            self.providers: dict[str, str] = {}
            self.hosts: dict[str, str] = {}
            self.thread_ids: dict[str, int] = {}
            self.start_order: list[str] = []
            self.finish_order: list[str] = []
            self.active_roles: set[str] = set()
            self.max_concurrent = 0
            self.concurrent_snapshots: list[list[str]] = []
            self.barrier_arrivals: list[str] = []

        def __call__(
            self,
            role: str,
            provider: str,
            host: str,
            prompt: str,
            timeout: int,
        ) -> str:
            tid = threading.get_ident()
            with self._lock:
                self.prompts[role] = prompt
                self.providers[role] = provider
                self.hosts[role] = host
                self.thread_ids[role] = tid
                self.start_order.append(role)
                self.active_roles.add(role)
                if len(self.active_roles) > self.max_concurrent:
                    self.max_concurrent = len(self.active_roles)
                if len(self.active_roles) >= 2:
                    self.concurrent_snapshots.append(sorted(self.active_roles))
            try:
                if role in parallel_roles:
                    self._barrier.wait()
                    with self._lock:
                        self.barrier_arrivals.append(role)
                if role == journey.ROLE:
                    files = (
                        journey.CORRECTED
                        if journey.FIX.instruction in prompt
                        else journey.UNCORRECTED
                    )
                    return json.dumps({"replacements": files, "summary": REQUEST})
                return f"{role} finished for {REQUEST}"
            finally:
                with self._lock:
                    self.active_roles.discard(role)
                    self.finish_order.append(role)

    return InstrumentedTeamRunner()


def _create_harness(journey: Any) -> Any:
    """Subclass OperatorJourneyTests to reuse its real Git/Slack/sandbox fixtures."""

    class WorkflowHarness(journey.OperatorJourneyTests):
        def runTest(self) -> None:  # pragma: no cover - invoked imperatively
            return None

        def build_spec(self) -> tuple[dict[str, Any], Path, Path]:
            manifest_path = _write_skill_manifest(self.base)
            journal_path = self.base / "journal.sqlite3"
            store = journal.Journal(journal_path, journey.PROJECT)
            store.remember(
                "helper-contract",
                "Feature contract: both helpers return deterministic python outputs.",
            )
            spec: dict[str, Any] = {
                "request": REQUEST,
                "project": journey.PROJECT,
                "routes": [
                    journey._route(
                        "author-a", "architect", "planner", "tester", "builder"
                    ),
                    journey._route("reviewer-b", "reviewer"),
                ],
                "entries": _build_context_entries(journey.PROJECT),
                "catalog_path": str(manifest_path),
                "journal_path": str(journal_path),
                "journal_keys": ["helper-contract"],
                "journal_roles": ["planner", "builder"],
            }
            return spec, manifest_path, journal_path

        def preview_plan(
            self,
            spec: dict[str, Any],
            rules: dict[str, list[str]],
            run_id: str,
        ) -> dict[str, Any]:
            with journey.no_external_access():
                return adapt.preview(
                    spec,
                    steering_db=self.rules_db,
                    rules=rules,
                    run_id=run_id,
                )

        def run_supervised(
            self,
            spec: dict[str, Any],
            rules: dict[str, list[str]],
            run_id: str,
            approval: str,
            runner: Any,
        ) -> dict[str, Any]:
            with journey.no_external_access():
                result = adapt.run(
                    spec,
                    steering_db=self.rules_db,
                    rules=rules,
                    run_id=run_id,
                    approval=approval,
                    state=self.base / f"{run_id}.json",
                    capacity_db=self.base / "capacity.sqlite3",
                    runner=runner,
                    parallel=4,
                    show_output=True,
                )
            self.assertEqual(result["status"], "completed")
            return result

        def review_proposal(
            self,
            planned: dict[str, Any],
            label: str,
            *,
            check_self_review_refusal: bool = False,
        ) -> dict[str, Any]:
            self.patch_path = self.base / f"{label}.patch"
            self.review_path = self.base / f"{label}-review.json"
            roles = planned["roles"]
            if check_self_review_refusal:
                with self.assertRaises(bundle.BundleError):
                    change.preview_change(
                        repo=self.repo,
                        revision=self.revision,
                        generation="gen-1",
                        file_paths=sorted(self.allowlist),
                        request=REQUEST,
                        provider=roles[journey.ROLE]["provider"],
                        reviewer=roles[journey.ROLE]["provider"],
                        patch_output=self.patch_path,
                        review_output=self.review_path,
                        approve_review=True,
                        test_timeout=30,
                        author_model=lambda _prompt: roles[journey.ROLE]["output"],
                        reviewer_model=workflow_review.review_patch,
                    )
                self.assertFalse(self.patch_path.exists())
                self.assertFalse(self.review_path.exists())

            reviewed = change.preview_change(
                repo=self.repo,
                revision=self.revision,
                generation="gen-1",
                file_paths=sorted(self.allowlist),
                request=REQUEST,
                provider=roles[journey.ROLE]["provider"],
                reviewer=roles["reviewer"]["provider"],
                patch_output=self.patch_path,
                review_output=self.review_path,
                approve_review=True,
                test_timeout=30,
                author_model=lambda _prompt: roles[journey.ROLE]["output"],
                reviewer_model=workflow_review.review_patch,
            )
            self.assertEqual(reviewed["status"], "reviewed")
            record = json.loads(self.review_path.read_text(encoding="utf-8"))
            shared = {
                key: record[key]
                for key in (
                    "revision",
                    "generation",
                    "author",
                    "reviewer",
                    "reviewed_patch_sha256",
                    "expected_applied_files_sha256",
                    "approval_digest",
                )
            }
            return {**shared, "pre_test_review": record["review"]}

    return WorkflowHarness("runTest")


def _verify_concurrency_and_prompts(
    harness: Any,
    runner: Any,
    assembled: Mapping[str, Any],
    *,
    excluded_ids: Sequence[str],
    excluded_texts: Sequence[str],
) -> dict[str, Any]:
    """Assert real parallel overlap, DAG order, and role-scoped skills/context delivery."""
    harness.assertEqual(sorted(runner.barrier_arrivals), ["planner", "tester"])
    harness.assertGreaterEqual(runner.max_concurrent, 2)
    harness.assertIn(["planner", "tester"], runner.concurrent_snapshots)
    harness.assertNotEqual(runner.thread_ids["planner"], runner.thread_ids["tester"])

    harness.assertLess(
        runner.finish_order.index("architect"),
        runner.start_order.index("planner"),
    )
    harness.assertLess(
        runner.finish_order.index("architect"),
        runner.start_order.index("tester"),
    )
    harness.assertLess(
        runner.finish_order.index("planner"),
        runner.start_order.index("builder"),
    )
    harness.assertLess(
        runner.finish_order.index("builder"),
        runner.start_order.index("reviewer"),
    )
    harness.assertLess(
        runner.finish_order.index("tester"),
        runner.start_order.index("reviewer"),
    )

    for worker in assembled["workers"]:
        role = str(worker["role"])
        prompt = runner.prompts[role]
        for skill in worker["skills"]:
            harness.assertIn(f"[{skill['id']}]", prompt)
        for ctx in worker["context"]:
            harness.assertIn(f"({ctx['id']})", prompt)
        for excluded_id in excluded_ids:
            harness.assertNotIn(excluded_id, prompt)
        for excluded_text in excluded_texts:
            harness.assertNotIn(excluded_text, prompt)

    harness.assertNotIn("prove-checks-both-ways", runner.prompts["builder"])
    harness.assertNotIn("delivery-verification", runner.prompts["builder"])
    harness.assertNotIn("ctx-tester", runner.prompts["builder"])
    harness.assertNotIn("ctx-builder", runner.prompts["tester"])

    return {
        "roles": ["planner", "tester"],
        "max_concurrent": runner.max_concurrent,
        "distinct_threads": runner.thread_ids["planner"] != runner.thread_ids["tester"],
        "barrier_arrivals": list(runner.barrier_arrivals),
    }


def _envelope(
    *,
    status: str,
    steps: list[dict[str, str]],
    verified_sha: str | None,
    evidence: dict[str, Any] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": status,
        "verified_sha": verified_sha,
        "steps": steps,
        "mode": MODE,
        "stand_ins": dict(STAND_INS),
        "real_components": list(REAL_COMPONENTS),
    }
    if evidence is not None:
        payload["evidence"] = evidence
    if reason is not None:
        payload["reason"] = reason
    return payload


def run_workflow() -> dict[str, Any]:
    """Execute the complete local workflow and return the structured evidence payload."""
    steps: list[dict[str, str]] = []
    current_step = "prerequisites"

    def record(name: str, detail: str) -> None:
        steps.append({"name": name, "detail": detail})

    if shutil.which("git") is None:
        reason = "git executable is not available on PATH"
        record("prerequisites", f"Unavailable: {reason}.")
        return _envelope(status="unavailable", steps=steps, verified_sha=None, reason=reason)

    if not SKILLS_DIR.is_dir():
        reason = "source-checkout skills directory is not present"
        record("prerequisites", f"Unavailable: {reason}.")
        return _envelope(status="unavailable", steps=steps, verified_sha=None, reason=reason)

    try:
        probe_checks = isolation.check()
    except isolation.IsolationUnavailable as exc:
        reason = f"OS isolation unavailable: {_sanitize_error(exc)}"
        record(
            "prerequisites",
            f"Unavailable: {reason}; stopped without unisolated fallback.",
        )
        return _envelope(status="unavailable", steps=steps, verified_sha=None, reason=reason)

    journey, delivery = _load_journey_fixtures()
    harness = _create_harness(journey)
    temp_root: Path | None = None

    try:
        harness.setUp()
        temp_root = harness.base
        source_before = delivery.snapshot(harness.repo)
        spec, _manifest_path, _journal_path = harness.build_spec()

        # 1. Request and disposable local Git fixtures.
        current_step = "request"
        record(
            "request",
            (
                f"Prepared request {REQUEST!r} for project {journey.PROJECT!r} on disposable "
                f"local Git base {harness.revision[:12]} (allowlist={list(harness.allowlist)}, "
                f"sandbox probe checks={len(probe_checks)}/{len(isolation.CHECKS)})."
            ),
        )

        # 2. Real automatic team selection (team omitted from spec).
        current_step = "team_selection"
        with journey.no_external_access():
            assembled = assemble.assemble(**spec)
        harness.assertEqual(assembled["team"], "feature")
        role_names = [str(w["role"]) for w in assembled["workers"]]
        harness.assertEqual(
            role_names, ["architect", "planner", "tester", "builder", "reviewer"]
        )
        providers_by_role = {
            str(w["role"]): str(w["route"]["provider"]) for w in assembled["workers"]
        }
        harness.assertNotEqual(
            providers_by_role[journey.ROLE], providers_by_role["reviewer"]
        )
        record(
            "team_selection",
            (
                f"Selected team {assembled['team']!r} automatically from request with roles "
                f"{', '.join(role_names)} and independent routes "
                f"(builder={providers_by_role[journey.ROLE]}, reviewer={providers_by_role['reviewer']})."
            ),
        )

        # 3. Real skill selection (schema-2 checkout guides + curated built-ins).
        current_step = "skills"
        skills_by_role = {
            str(w["role"]): [str(s["id"]) for s in w["skills"]]
            for w in assembled["workers"]
        }
        harness.assertEqual(skills_by_role["architect"], ["project-kickoff", "architecture"])
        harness.assertEqual(skills_by_role["planner"], ["project-kickoff", "planning"])
        harness.assertEqual(skills_by_role["tester"], ["prove-checks-both-ways", "testing"])
        harness.assertEqual(skills_by_role["builder"], ["python-stdlib", "implementation"])
        harness.assertEqual(skills_by_role["reviewer"], ["delivery-verification", "code-review"])
        record(
            "skills",
            (
                "Bound checkout schema-2 guides and curated skills per role "
                f"(assembly digest {assembled['digest'][:12]}): "
                + "; ".join(f"{r}={','.join(s)}" for r, s in skills_by_role.items())
                + "."
            ),
        )

        # 4. Real scoped context selection (inline entries + private SQLite journal).
        current_step = "context"
        context_by_role = {
            str(w["role"]): [str(c["id"]) for c in w["context"]]
            for w in assembled["workers"]
        }
        harness.assertEqual(context_by_role["architect"], ["ctx-arch"])
        harness.assertEqual(context_by_role["planner"], ["journal:helper-contract", "ctx-arch"])
        harness.assertEqual(context_by_role["tester"], ["ctx-tester"])
        harness.assertEqual(context_by_role["builder"], ["journal:helper-contract", "ctx-builder"])
        harness.assertEqual(context_by_role["reviewer"], ["ctx-tester"])
        excluded_ids = ("ctx-unrelated-project", "ctx-unrelated-topic")
        for ids in context_by_role.values():
            for excluded in excluded_ids:
                harness.assertNotIn(excluded, ids)
        record(
            "context",
            (
                "Selected role-scoped inline and Journal context within budget and excluded "
                f"{', '.join(excluded_ids)}: "
                + "; ".join(f"{r}={','.join(c)}" for r, c in context_by_role.items())
                + "."
            ),
        )

        # 5. First supervised run with real concurrent independent workers.
        current_step = "parallel_workers"
        before_preview = harness.preview_plan(spec, {}, "before")
        before_runner = _make_team_runner(journey)
        first = harness.run_supervised(
            spec, {}, "before", before_preview["digest"], before_runner
        )
        before_parallel = _verify_concurrency_and_prompts(
            harness,
            before_runner,
            assembled,
            excluded_ids=excluded_ids,
            excluded_texts=("Unrelated project note", "Unmatched note"),
        )
        record(
            "parallel_workers",
            (
                f"Ran supervised feature team (run_id='before', digest {before_preview['digest'][:12]}); "
                f"independent roles planner and tester overlapped on distinct threads "
                f"(max_concurrent={before_parallel['max_concurrent']}, barrier proven)."
            ),
        )

        # 6. Independent patch review (and refusal of self-review).
        current_step = "independent_patch_review"
        rejected = harness.review_proposal(
            first, "before", check_self_review_refusal=True
        )
        rejected_isolation = harness.isolation_digest()
        record(
            "independent_patch_review",
            (
                f"Refused self-review (author-a == author-a); independent reviewer "
                f"{rejected['reviewer']!r} (deterministic structural check of two files and "
                f"exact digest; no live model or semantic guarantee) checked patch "
                f"{rejected['reviewed_patch_sha256'][:12]} and bound acceptance digest "
                f"{rejected['approval_digest'][:12]}."
            ),
        )

        # 7. Real isolated RED test inside Linux bubblewrap sandbox.
        current_step = "isolated_red_test"
        with harness.assertRaises(acceptance.TestFailureError) as red_failure:
            harness.isolated(rejected)
        red_exc = red_failure.exception
        harness.assertEqual(red_exc.tests_run, 2)
        harness.assertNotEqual(red_exc.returncode, 0)
        harness.assertFalse(harness.receipt_path.exists())
        harness.assert_undelivered()
        record(
            "isolated_red_test",
            (
                f"Real isolated unittest suite failed as expected on uncorrected proposal "
                f"(tests_run={red_exc.tests_run}, returncode={red_exc.returncode}, "
                f"results_sha256={red_exc.results_sha256[:12]}, no receipt written, undelivered)."
            ),
        )

        # 8. Watched Slack stand-in reply -> digest-approved steering correction.
        current_step = "approved_correction"
        queued, source = harness._watch_reply()
        with journey.no_external_access():
            shown = intake.preview(
                harness.rules_db, source, journey.FIX, scope=journey.SCOPE
            )
            with harness.assertRaises(intake.IntakeError):
                intake.apply(
                    harness.rules_db,
                    source,
                    journey.FIX,
                    scope=journey.SCOPE,
                    approval=queued.text_sha256,
                )
            harness.assertFalse(harness.rules_db.exists())
            applied = intake.apply(
                harness.rules_db,
                source,
                journey.FIX,
                scope=journey.SCOPE,
                approval=shown["digest"],
            )
            harness.assertEqual(applied["status"], "applied")
            selected_rules = steering.select(
                harness.rules_db, journey.PROJECT, journey.ROLE, REQUEST
            )
            harness.assertEqual(
                [rule["id"] for rule in selected_rules], [applied["revision_id"]]
            )
            harness.assertFalse(
                steering.verify(selected_rules, first["roles"][journey.ROLE]["output"])
            )
            watch.dismiss_event(harness.ledger, queued.event)
            harness.assertEqual(watch.pending_events(harness.ledger), [])
        record(
            "approved_correction",
            (
                f"Queued reply hash {queued.text_sha256[:12]} via Slack stand-in, refused "
                f"unpreviewed approval, recorded steering revision {applied['revision_id']} "
                f"(digest {shown['digest'][:12]}), and confirmed prior builder output fails check."
            ),
        )

        # 9. Corrected re-run (with stale-digest refusal + ledger replay) and independent re-review.
        current_step = "corrected_rerun_and_rereview"
        rules = {journey.ROLE: [applied["revision_id"]]}
        stale_digest = harness.preview_plan(spec, {}, "after")["digest"]
        after_runner = _make_team_runner(journey)
        with harness.assertRaises(adapt.supervise_mod.SuperviseError):
            harness.run_supervised(spec, rules, "after", stale_digest, after_runner)
        harness.assertEqual(after_runner.prompts, {})

        after_preview = harness.preview_plan(spec, rules, "after")
        after_approval = after_preview["digest"]
        planned = harness.run_supervised(
            spec, rules, "after", after_approval, after_runner
        )
        after_parallel = _verify_concurrency_and_prompts(
            harness,
            after_runner,
            assembled,
            excluded_ids=excluded_ids,
            excluded_texts=("Unrelated project note", "Unmatched note", journey.REPLY),
        )
        output = planned["roles"][journey.ROLE]["output"]
        harness.assertTrue(steering.verify(selected_rules, output))
        harness.assertIn(applied["revision_id"], after_runner.prompts[journey.ROLE])
        harness.assertIn(journey.FIX.instruction, after_runner.prompts[journey.ROLE])
        harness.assertIn(output, after_runner.prompts["reviewer"])

        idle_runner = _make_team_runner(journey)
        saved = harness.run_supervised(spec, rules, "after", after_approval, idle_runner)
        harness.assertEqual(idle_runner.prompts, {})
        harness.assertEqual(saved["roles"], planned["roles"])
        harness.assertEqual(
            saved["roles"][journey.ROLE]["output_sha256"],
            hashlib.sha256(output.encode("utf-8")).hexdigest(),
        )

        shared = harness.review_proposal(saved, "after")
        harness.assertNotEqual(
            shared["reviewed_patch_sha256"], rejected["reviewed_patch_sha256"]
        )
        record(
            "corrected_rerun_and_rereview",
            (
                f"Refused stale digest, re-ran corrected team concurrently "
                f"(max_concurrent={after_parallel['max_concurrent']}, steering verified, "
                f"raw reply excluded, ledger replay ran 0 roles), and independently checked "
                f"new patch {shared['reviewed_patch_sha256'][:12]} with deterministic "
                f"structural review of two files and exact digest."
            ),
        )

        # 10. Real isolated GREEN test (with stale isolation-digest refusal).
        current_step = "isolated_green_test"
        with harness.assertRaises(change.ChangeApprovalError):
            harness.isolated(shared, isolation_digest=rejected_isolation)
        harness.assertFalse(harness.receipt_path.exists())

        isolation_digest = harness.isolation_digest()
        tested = harness.isolated(shared)
        harness.assertEqual(tested["receipt"]["status"], "passed")
        harness.assertEqual(tested["receipt"]["tests_run"], 2)
        harness.assertEqual(
            tested["isolation"], delivery.isolation_claim(isolation_digest)
        )
        record(
            "isolated_green_test",
            (
                f"Refused prior isolation digest; real isolated unittest suite passed "
                f"(tests_run={tested['receipt']['tests_run']} incl. sandbox-only .git check, "
                f"checks={len(tested['isolation']['checks'])}/{len(isolation.CHECKS)}, "
                f"results_sha256={tested['receipt']['results_sha256'][:12]})."
            ),
        )

        # 11. Gated local bare Git promotion and independent delivery verification.
        current_step = "delivery_verification"
        promo_args = {
            **harness.args(shared, tested, isolation_digest),
            "require_isolation": True,
        }
        promo_preview = promote.preview_promotion(**promo_args)
        with harness.assertRaisesRegex(promote.PromotionError, "approval does not match"):
            promote.promote_change(
                approval=after_approval, approve_tests=True, **promo_args
            )
        with harness.assertRaisesRegex(promote.PromotionError, "approve_tests=True"):
            promote.promote_change(
                approval=promo_preview["approval"], **promo_args
            )
        harness.assert_undelivered()

        delivered_result = promote.promote_change(
            approval=promo_preview["approval"], approve_tests=True, **promo_args
        )
        harness.assertEqual(delivered_result["status"], "delivered")
        rerun_tests = delivered_result["isolation_rerun_result"]["tests_run"]
        harness.assertEqual(rerun_tests, 2)

        verified_sha = str(delivered_result["commit"])
        harness.assertTrue(landing._is_valid_sha(verified_sha))
        harness.assertTrue(
            landing.verify_branch(str(harness.dest), delivery.TOPIC, verified_sha)
        )
        harness.assertFalse(
            landing.verify_branch(str(harness.dest), delivery.TOPIC, harness.revision)
        )
        harness.assertTrue(
            landing.verify_branch(str(harness.dest), "main", harness.revision)
        )
        harness.assertEqual(
            delivery.git(
                harness.dest, "rev-list", "--parents", "-n", "1", verified_sha
            ),
            f"{verified_sha} {harness.revision}",
        )
        proposal = json.loads(output)["replacements"]
        changed_files = delivery.git(
            harness.dest, "diff-tree", "-r", "--name-only", harness.revision, verified_sha
        ).splitlines()
        harness.assertEqual(changed_files, sorted(proposal))
        for name, text in proposal.items():
            harness.assertEqual(
                delivery.git(harness.dest, "show", f"{verified_sha}:{name}"),
                text.strip(),
            )
            harness.assertEqual(
                workspace._git(
                    harness.dest, "cat-file", "blob", f"{verified_sha}:{name}", scratch=False
                ),
                text.encode("utf-8"),
            )
        harness.assertEqual(delivery.snapshot(harness.repo), source_before)

        record(
            "delivery_verification",
            (
                f"Refused bad digest and missing test consent; promoted with fresh isolated "
                f"rerun (tests_run={rerun_tests}) to local bare branch {delivery.TOPIC!r} at "
                f"{verified_sha} (parent={harness.revision[:12]}, main unchanged, "
                f"{len(changed_files)} files matched byte-for-byte, source untouched)."
            ),
        )

        evidence = {
            "project": journey.PROJECT,
            "request": REQUEST,
            "team": assembled["team"],
            "roles": role_names,
            "assembly_digest": assembled["digest"],
            "skills_by_role": skills_by_role,
            "context_by_role": context_by_role,
            "excluded_context": list(excluded_ids),
            "parallel_workers": {
                "before": before_parallel,
                "after": after_parallel,
            },
            "red_test": {
                "patch_sha256": rejected["reviewed_patch_sha256"],
                "tests_run": red_exc.tests_run,
                "returncode": red_exc.returncode,
                "results_sha256": red_exc.results_sha256,
            },
            "correction": {
                "revision_id": applied["revision_id"],
                "queued_text_sha256": queued.text_sha256,
                "rejected_prior_output": True,
                "accepted_corrected_output": True,
            },
            "green_test": {
                "patch_sha256": shared["reviewed_patch_sha256"],
                "isolation_digest": isolation_digest,
                "tests_run": tested["receipt"]["tests_run"],
                "results_sha256": tested["receipt"]["results_sha256"],
                "isolation_checks": list(tested["isolation"]["checks"]),
            },
            "delivery": {
                "base_branch": "main",
                "base_sha": harness.revision,
                "topic_branch": delivery.TOPIC,
                "verified_sha": verified_sha,
                "changed_files": changed_files,
                "rerun_tests_run": rerun_tests,
                "source_unchanged": True,
            },
        }
        return _envelope(
            status="verified",
            steps=steps,
            verified_sha=verified_sha,
            evidence=evidence,
        )
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        unavail = _is_isolation_unavailable(exc)
        if unavail is not None:
            reason = f"OS isolation unavailable: {_sanitize_error(unavail, temp_root)}"
            record(current_step, f"Unavailable: {reason}.")
            return _envelope(
                status="unavailable",
                steps=steps,
                verified_sha=None,
                reason=reason,
            )
        reason = _sanitize_error(exc, temp_root)
        record(current_step, f"Failed: {reason}.")
        return _envelope(
            status="failed",
            steps=steps,
            verified_sha=None,
            reason=reason,
        )
    finally:
        harness.doCleanups()


def render_report(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable summary of the workflow report."""
    lines = [
        f"Agency workflow   status={report['status']}   mode={report['mode']}",
        (
            "Stand-ins: simulated roles and in-memory Slack; reviewer is a deterministic "
            "structural check of two files and exact digest (no live model or semantic guarantee)."
        ),
        "Real boundaries: Agency modules, SQLite ledgers, local Git, and Linux bubblewrap sandbox.",
        "",
    ]
    for index, step in enumerate(report["steps"], 1):
        lines.append(f"  {index:>2}. {step['name']}: {step['detail']}")
    lines.append("")
    if report["status"] == "verified":
        delivery_info = report.get("evidence", {}).get("delivery", {})
        branch = delivery_info.get("topic_branch", "agency/isolated-fix")
        lines.append(f"Verified local Git SHA: {report['verified_sha']} (branch {branch})")
    else:
        lines.append(f"Stopped ({report['status']}): {report.get('reason', 'unknown error')}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m examples.workflow",
        description=(
            "Run the end-to-end local Agency workflow with deterministic stand-ins, "
            "real isolated acceptance tests, and disposable local Git delivery."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the structured JSON verification report to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = run_workflow()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
    else:
        print(render_report(report))
    if report["status"] == "verified":
        return 0
    if report["status"] == "unavailable":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
