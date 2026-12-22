"""Tests for owner routing policy, usage ledger, and pool wiring in agency.assemble."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agency import assemble as assemble_mod
from agency import capacity, supervise
from agency.routing import RoutingError


def _all_roles() -> list[str]:
    return [
        "planner",
        "builder",
        "tester",
        "reviewer",
        "researcher",
        "architect",
        "debugger",
        "writer",
        "analyst",
        "auditor",
    ]


def _two_host_routes() -> list[dict]:
    roles = _all_roles()
    return [
        {
            "provider": "local-alpha",
            "host": "localhost",
            "roles": roles,
            "slots": 1,
            "used": 0,
            "available": True,
            "remaining": 10,
            "cost": 0,
        },
        {
            "provider": "remote-beta",
            "host": "hosted",
            "roles": roles,
            "slots": 2,
            "used": 0,
            "available": True,
            "remaining": 10,
            "cost": 0,
        },
    ]


def _sample_entries() -> list[dict]:
    return [
        {
            "id": "ctx-parser",
            "project": "sample-cli",
            "roles": ["debugger", "builder", "planner"],
            "text": "The cli parser rejects empty arguments with exit code 2.",
            "priority": 10,
        },
        {
            "id": "ctx-tests",
            "project": "sample-cli",
            "roles": ["tester", "reviewer"],
            "text": "Keep python test coverage deterministic without network calls.",
            "priority": 5,
        },
    ]


class TestBackwardCompatibilityAndDigest(unittest.TestCase):
    def test_old_spec_shape_and_digest_unchanged(self) -> None:
        result = assemble_mod.assemble(
            "Fix bug in python cli parser test coverage",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
        )
        self.assertEqual(
            set(result.keys()),
            {"project", "request", "team", "workers", "digest"},
        )
        before_digest = {k: v for k, v in result.items() if k != "digest"}
        canonical = json.dumps(
            before_digest,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(result["digest"], hashlib.sha256(canonical).hexdigest())

    def test_digest_covers_effective_routing_policy_and_chosen_route(self) -> None:
        base = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            route_policy={"local_only": False},
        )
        again = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            route_policy={"local_only": False},
        )
        self.assertEqual(base["digest"], again["digest"])
        self.assertIn("routing_policy", base)

        local_only = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            route_policy={"local_only": True},
        )
        self.assertNotEqual(base["digest"], local_only["digest"])

        preferred = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            preferred_by_role={"reviewer": "remote-beta"},
        )
        self.assertNotEqual(base["digest"], preferred["digest"])
        by_role = {w["role"]: w for w in preferred["workers"]}
        self.assertEqual(by_role["reviewer"]["route"]["provider"], "remote-beta")
        self.assertEqual(by_role["reviewer"]["route"]["host"], "remote")


class TestRoutePolicyAndPreferredByRole(unittest.TestCase):
    def test_route_policy_filters_routes_and_fails_closed(self) -> None:
        result = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            route_policy={"blocked_providers": ["local-alpha"]},
        )
        for worker in result["workers"]:
            self.assertEqual(worker["route"]["provider"], "remote-beta")
            self.assertEqual(worker["route"]["host"], "remote")

        with self.assertRaises(RoutingError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                route_policy={
                    "local_only": True,
                    "blocked_providers": ["local-alpha"],
                },
            )

    def test_route_policy_rejects_unknown_keys(self) -> None:
        with self.assertRaises(ValueError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                route_policy={"allow_fallback": True},
            )

    def test_preferred_by_role_selects_and_fails_closed(self) -> None:
        result = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            preferred_by_role={"builder": "remote-beta"},
        )
        by_role = {w["role"]: w for w in result["workers"]}
        self.assertEqual(by_role["builder"]["route"]["provider"], "remote-beta")
        self.assertEqual(by_role["planner"]["route"]["provider"], "local-alpha")

        with self.assertRaises(RoutingError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                preferred_by_role={"builder": "missing-provider"},
            )

    def test_preferred_by_role_rejects_paths_and_secrets(self) -> None:
        secret = "-".join(("sk", "1234567890" + "abcdefghijklmnop"))
        with self.assertRaises(ValueError) as ctx:
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                preferred_by_role={"builder": secret},
            )
        self.assertNotIn(secret, str(ctx.exception))

        with self.assertRaises(ValueError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                preferred_by_role={"builder": "../local-alpha"},
            )

    def test_no_configured_routes_fail(self) -> None:
        with self.assertRaises(ValueError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=[],
                entries=_sample_entries(),
            )


class TestUsageLedgerEndToEnd(unittest.TestCase):
    def test_route_choice_switched_by_real_slot_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "capacity.sqlite"
            # Initialize ledger with a released claim so the DB exists with 0 active claims.
            capacity.allocate(db_path, "init-job", {"local": 1, "remote": 2}, ["local", "remote"])
            capacity.release(db_path, "init-job", "local", verified=True)

            before = assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                usage_db=db_path,
            )
            for worker in before["workers"]:
                self.assertEqual(worker["route"]["provider"], "local-alpha")
                self.assertEqual(worker["route"]["host"], "local")
            # Local DB path must never leak into the assembled output.
            self.assertNotIn(str(db_path), json.dumps(before))

            # Claim the single local slot; assembly must now switch to remote-beta.
            claimed_host = capacity.allocate(
                db_path,
                "active-job-1",
                {"local": 1, "remote": 2},
                ["local", "remote"],
            )
            self.assertEqual(claimed_host, "local")

            after = assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                usage_db=db_path,
            )
            for worker in after["workers"]:
                self.assertEqual(worker["route"]["provider"], "remote-beta")
                self.assertEqual(worker["route"]["host"], "remote")
            self.assertNotEqual(before["digest"], after["digest"])
            self.assertNotIn(str(db_path), json.dumps(after))


class TestPoolAllowanceWiring(unittest.TestCase):
    def _pool_spec(
        self,
        *,
        observed_at: int | None,
        remaining_pct: int | None = 50,
        exhausted: bool = False,
        group: str = "shared-team",
        max_jobs: int = 2,
        active: int = 0,
        allow_unknown: bool = False,
        max_observation_age: int = 300,
    ) -> dict:
        return {
            "policy": {
                "models": {
                    "local-alpha": ["model-a"],
                    "remote-beta": ["model-b"],
                },
                "routes": {
                    "local-alpha": ["local"],
                    "remote-beta": ["remote"],
                },
                "max_observation_age": max_observation_age,
                "group_budgets": {group: max_jobs},
            },
            "pools": {
                "local-alpha": {
                    "group": group,
                    "models": ["model-a"],
                    "routes": ["local"],
                    "subscription": True,
                    "exhausted": exhausted,
                    "allow_unknown": allow_unknown,
                    "max_jobs": max_jobs,
                    "active": active,
                    "observed_at": observed_at,
                    "reset_at": None,
                    "remaining_pct": remaining_pct,
                },
                "remote-beta": {
                    "group": group,
                    "models": ["model-b"],
                    "routes": ["remote"],
                    "subscription": True,
                    "exhausted": exhausted,
                    "allow_unknown": allow_unknown,
                    "max_jobs": max_jobs,
                    "active": active,
                    "observed_at": observed_at,
                    "reset_at": None,
                    "remaining_pct": remaining_pct,
                },
            },
        }

    def test_fresh_pool_allows_routing(self) -> None:
        now = int(time.time())
        pools_cfg = self._pool_spec(observed_at=now - 10, remaining_pct=80)
        result = assemble_mod.assemble(
            "Add a CSV parser module",
            project="sample-cli",
            routes=_two_host_routes(),
            entries=_sample_entries(),
            pools=pools_cfg,
        )
        self.assertEqual(result["workers"][0]["route"]["provider"], "local-alpha")
        self.assertIn("routing_policy", result)
        self.assertIn("pools", result["routing_policy"])

    def test_stale_observation_refused_with_explanation(self) -> None:
        now = int(time.time())
        pools_cfg = self._pool_spec(
            observed_at=now - 600,
            remaining_pct=80,
            max_observation_age=60,
        )
        with self.assertRaises(RoutingError) as ctx:
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                pools=pools_cfg,
            )
        self.assertIn("expired", str(ctx.exception).lower())

    def test_permissive_overrides_rejected(self) -> None:
        now = int(time.time())
        bad_allow = self._pool_spec(
            observed_at=None,
            remaining_pct=None,
            allow_unknown=True,
        )
        with self.assertRaises(ValueError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                pools=bad_allow,
            )

        bad_now = self._pool_spec(observed_at=now - 10)
        bad_now["now"] = now
        with self.assertRaises(ValueError):
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                pools=bad_now,
            )

    def test_shared_group_exhaustion_refuses_all_group_providers(self) -> None:
        now = int(time.time())
        exhausted_group = self._pool_spec(
            observed_at=now - 5,
            remaining_pct=0,
            exhausted=False,
            group="shared-team",
        )
        with self.assertRaises(RoutingError) as ctx:
            assemble_mod.assemble(
                "Add a CSV parser module",
                project="sample-cli",
                routes=_two_host_routes(),
                entries=_sample_entries(),
                pools=exhausted_group,
            )
        msg = str(ctx.exception).lower()
        self.assertIn("shared-team", msg)
        self.assertIn("exhausted", msg)


class TestSupervisorPreviewAndDocsSample(unittest.TestCase):
    def test_supervisor_preview_works_unchanged_and_keeps_paths_out_of_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "capacity.sqlite"
            capacity.allocate(db_path, "init-job", {"local": 1, "remote": 2}, ["local", "remote"])
            capacity.release(db_path, "init-job", "local", verified=True)

            spec = {
                "request": "Add a CSV parser module",
                "project": "sample-cli",
                "routes": _two_host_routes(),
                "entries": _sample_entries(),
                "route_policy": {"local_only": True},
                "preferred_by_role": {"builder": "local-alpha"},
                "usage_db": str(db_path),
            }
            prev = supervise.preview(spec, run_id="run-policy-1")
            self.assertEqual(prev["mode"], "preview")
            self.assertEqual(len(prev["digest"]), 64)
            self.assertNotIn(str(db_path), json.dumps(prev))

            for worker in prev["assembled"]["workers"]:
                prompt = supervise._build_role_prompt(
                    prev["assembled"]["request"],
                    worker,
                    {},
                )
                self.assertNotIn(str(db_path), prompt)

    def test_documentation_sample_runs_via_cli(self) -> None:
        docs_path = Path(__file__).resolve().parent.parent / "docs" / "assembly.md"
        doc_text = docs_path.read_text(encoding="utf-8")
        marker = "```json\n"
        start = doc_text.index(marker) + len(marker)
        end = doc_text.index("\n```", start)
        sample_payload = json.loads(doc_text[start:end])

        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = Path(tmpdir) / "assembly-example.json"
            input_path.write_text(json.dumps(sample_payload), encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = assemble_mod.main([str(input_path)])

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["project"], "sample-cli")
        self.assertEqual(parsed["team"], "bugfix")
        self.assertEqual(len(parsed["digest"]), 64)


if __name__ == "__main__":
    unittest.main()
