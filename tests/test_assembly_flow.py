"""Independent functional acceptance tests for the offline agency.assemble CLI."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_OF_PROJECT_SENTINEL = "OUT_OF_PROJECT_SENTINEL_MARKER"


def _run_assemble_cli(input_path: Path) -> subprocess.CompletedProcess[str]:
    """Execute the real offline assemble entrypoint in a fresh Python interpreter."""
    return subprocess.run(
        [sys.executable, "-B", "-m", "agency.assemble", str(input_path)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _build_catalog(guide_text: str) -> dict:
    return {
        "schema_version": 1,
        "skills": [
            {
                "id": "csv-parser-guide",
                "version": "1.0.0",
                "roles": ["builder"],
                "terms": ["csv", "parser"],
                "guide": guide_text,
            }
        ],
    }


def _build_request_payload(
    *,
    catalog_path: Path,
    request: str = "Build a python stdlib csv parser module",
    routes: list[dict] | None = None,
) -> dict:
    active_routes = routes if routes is not None else [
        {
            "provider": "inactive-provider",
            "host": "local",
            "roles": ["planner", "tester", "builder", "reviewer"],
            "slots": 4,
            "used": 0,
            "available": False,
            "remaining": 10,
            "cost": 0,
        },
        {
            "provider": "local-runner",
            "host": "localhost",
            "roles": ["planner", "builder"],
            "slots": 3,
            "used": 1,
            "available": True,
            "remaining": 5,
            "cost": 0,
        },
        {
            "provider": "remote-runner",
            "host": "cloud",
            "roles": ["tester", "reviewer"],
            "slots": 2,
            "used": 0,
            "available": True,
            "remaining": 4,
            "cost": 0,
        },
    ]
    return {
        "project": "widget-cli",
        "request": request,
        "catalog_path": str(catalog_path),
        "routes": active_routes,
        "entries": [
            {
                "id": "ctx-in-project",
                "project": "widget-cli",
                "roles": ["planner", "builder"],
                "text": "The csv parser module must keep stdlib compatibility.",
                "priority": 10,
            },
            {
                "id": "ctx-other-project",
                "project": "other-workspace",
                "roles": ["planner", "tester", "builder", "reviewer"],
                "text": f"{OUT_OF_PROJECT_SENTINEL} csv parser module stdlib.",
                "priority": 99,
            },
        ],
    }


class TestAssemblyFlowAcceptance(unittest.TestCase):
    def test_offline_assemble_end_to_end_and_digest_sensitivity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            catalog_path = _write_json(
                tmp / "catalog.json",
                _build_catalog(
                    "Parse CSV rows with explicit delimiter handling and UTF-8 decoding."
                ),
            )
            input_path = _write_json(
                tmp / "request.json",
                _build_request_payload(catalog_path=catalog_path),
            )

            baseline_proc = _run_assemble_cli(input_path)
            self.assertEqual(baseline_proc.returncode, 0, msg=baseline_proc.stderr)
            self.assertEqual(baseline_proc.stderr, "")
            self.assertNotIn(OUT_OF_PROJECT_SENTINEL, baseline_proc.stdout)

            baseline = json.loads(baseline_proc.stdout)
            self.assertEqual(baseline["project"], "widget-cli")
            self.assertEqual(baseline["team"], "build")
            self.assertIsInstance(baseline.get("digest"), str)
            self.assertEqual(len(baseline["digest"]), 64)

            workers = baseline["workers"]
            self.assertEqual(
                [w["role"] for w in workers],
                ["planner", "tester", "builder", "reviewer"],
            )
            by_role = {w["role"]: w for w in workers}

            # Real worker dependencies from agency.roster for the build team.
            self.assertEqual(by_role["planner"]["depends"], [])
            self.assertEqual(by_role["tester"]["depends"], [])
            self.assertEqual(by_role["builder"]["depends"], ["planner"])
            self.assertEqual(by_role["reviewer"]["depends"], ["builder", "tester"])

            # Real routing: local/remote selection and no inactive route.
            self.assertEqual(by_role["planner"]["route"]["provider"], "local-runner")
            self.assertEqual(by_role["planner"]["route"]["host"], "local")
            self.assertEqual(by_role["builder"]["route"]["provider"], "local-runner")
            self.assertEqual(by_role["builder"]["route"]["host"], "local")
            self.assertEqual(by_role["tester"]["route"]["provider"], "remote-runner")
            self.assertEqual(by_role["tester"]["route"]["host"], "remote")
            self.assertEqual(by_role["reviewer"]["route"]["provider"], "remote-runner")
            self.assertEqual(by_role["reviewer"]["route"]["host"], "remote")
            for worker in workers:
                self.assertNotEqual(worker["route"]["provider"], "inactive-provider")

            # Presence of selected custom skill for builder.
            builder_skill_ids = [skill["id"] for skill in by_role["builder"]["skills"]]
            self.assertIn("csv-parser-guide", builder_skill_ids)

            # In-project context present and out-of-project sentinel excluded.
            self.assertEqual(
                [item["id"] for item in by_role["planner"]["context"]],
                ["ctx-in-project"],
            )
            self.assertEqual(
                [item["id"] for item in by_role["builder"]["context"]],
                ["ctx-in-project"],
            )
            for worker in workers:
                for item in worker["context"]:
                    self.assertNotEqual(item["id"], "ctx-other-project")
                    self.assertNotIn(OUT_OF_PROJECT_SENTINEL, item["text"])

            # Digest changes when the selected guide text is altered.
            _write_json(
                catalog_path,
                _build_catalog(
                    "Parse CSV rows with strict header validation and UTF-8 decoding."
                ),
            )
            altered_guide_proc = _run_assemble_cli(input_path)
            self.assertEqual(
                altered_guide_proc.returncode, 0, msg=altered_guide_proc.stderr
            )
            altered_guide = json.loads(altered_guide_proc.stdout)
            self.assertNotEqual(altered_guide["digest"], baseline["digest"])

            # Digest changes when the request input is altered.
            altered_input_path = _write_json(
                tmp / "request_altered.json",
                _build_request_payload(
                    catalog_path=catalog_path,
                    request="Build a python stdlib csv parser utility",
                ),
            )
            altered_input_proc = _run_assemble_cli(altered_input_path)
            self.assertEqual(
                altered_input_proc.returncode, 0, msg=altered_input_proc.stderr
            )
            altered_input = json.loads(altered_input_proc.stdout)
            self.assertNotEqual(altered_input["digest"], altered_guide["digest"])

    def test_all_routes_full_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            catalog_path = _write_json(
                tmp / "catalog.json",
                _build_catalog(
                    "Parse CSV rows with explicit delimiter handling and UTF-8 decoding."
                ),
            )
            full_routes = [
                {
                    "provider": "local-runner",
                    "host": "localhost",
                    "roles": ["planner", "builder"],
                    "slots": 2,
                    "used": 2,
                    "available": True,
                    "remaining": 5,
                    "cost": 0,
                },
                {
                    "provider": "remote-runner",
                    "host": "cloud",
                    "roles": ["tester", "reviewer"],
                    "slots": 1,
                    "used": 1,
                    "available": True,
                    "remaining": 4,
                    "cost": 0,
                },
            ]
            input_path = _write_json(
                tmp / "request_full.json",
                _build_request_payload(
                    catalog_path=catalog_path,
                    routes=full_routes,
                ),
            )

            proc = _run_assemble_cli(input_path)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            error_payload = json.loads(proc.stderr)
            self.assertIn("error", error_payload)
            self.assertTrue(error_payload["error"])


if __name__ == "__main__":
    unittest.main()
