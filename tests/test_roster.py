"""Tests for agency.roster catalog and task decomposition."""

from __future__ import annotations

import unittest

from agency.roster import ROLES, SKILLS, TEAMS, select


class TestCatalog(unittest.TestCase):
    def test_roles_has_ten_distinct_specialists(self) -> None:
        self.assertIsInstance(ROLES, dict)
        self.assertEqual(len(ROLES), 10)
        for required in ("planner", "builder", "tester", "reviewer"):
            self.assertIn(required, ROLES)
        for slug, description in ROLES.items():
            self.assertIsInstance(slug, str)
            self.assertTrue(slug.strip())
            self.assertIsInstance(description, str)
            self.assertTrue(description.strip())

    def test_skills_catalog_is_valid(self) -> None:
        self.assertIsInstance(SKILLS, dict)
        self.assertGreaterEqual(len(SKILLS), 10)
        for slug, instructions in SKILLS.items():
            self.assertIsInstance(slug, str)
            self.assertTrue(slug.strip())
            self.assertIsInstance(instructions, str)
            self.assertTrue(instructions.strip())

    def test_teams_has_fourteen_valid_templates(self) -> None:
        self.assertIsInstance(TEAMS, dict)
        self.assertEqual(len(TEAMS), 14)
        self.assertIn("build", TEAMS)
        for team_slug, members in TEAMS.items():
            self.assertIsInstance(team_slug, str)
            self.assertTrue(team_slug.strip())
            self.assertIsInstance(members, tuple)
            self.assertGreater(len(members), 0)
            self.assertEqual(len(members), len(set(members)))
            for role in members:
                self.assertIn(role, ROLES)


class TestSelect(unittest.TestCase):
    def test_build_team_dependencies_and_order(self) -> None:
        plan = select("build", "Add a CSV parser module")
        roles = [step["role"] for step in plan]
        self.assertEqual(roles, ["planner", "tester", "builder", "reviewer"])

        needs_by_role = {step["role"]: step["needs"] for step in plan}
        self.assertEqual(needs_by_role["planner"], [])
        self.assertEqual(needs_by_role["tester"], [])
        self.assertEqual(needs_by_role["builder"], ["planner"])
        self.assertEqual(needs_by_role["reviewer"], ["builder", "tester"])

    def test_all_teams_return_valid_topological_plans(self) -> None:
        expected_keys = {"role", "skill", "guide", "job", "needs"}
        request = "Evaluate and ship a caching layer"
        for team_slug, members in TEAMS.items():
            with self.subTest(team=team_slug):
                plan = select(team_slug, request)
                self.assertEqual(len(plan), len(members))
                seen_roles: list[str] = []
                jobs: set[str] = set()
                for step, expected_role in zip(plan, members):
                    self.assertEqual(set(step.keys()), expected_keys)
                    self.assertEqual(step["role"], expected_role)
                    self.assertIn(step["skill"], SKILLS)
                    self.assertEqual(step["guide"], SKILLS[step["skill"]])
                    self.assertIsInstance(step["job"], str)
                    self.assertIn(request, step["job"])
                    jobs.add(step["job"])
                    self.assertIsInstance(step["needs"], list)
                    for dep in step["needs"]:
                        self.assertIn(dep, seen_roles)
                    seen_roles.append(step["role"])
                self.assertEqual(len(jobs), len(members))

    def test_skill_selection_adapts_to_request_and_role(self) -> None:
        py_plan = select("build", "Implement a Python stdlib CLI parser")
        py_builder = next(step for step in py_plan if step["role"] == "builder")
        self.assertEqual(py_builder["skill"], "python-stdlib")

        api_plan = select("design", "Design a public REST API contract")
        api_architect = next(step for step in api_plan if step["role"] == "architect")
        self.assertEqual(api_architect["skill"], "api-design")

        sec_plan = select("security", "Audit authentication token handling for vulnerabilities")
        sec_auditor = next(step for step in sec_plan if step["role"] == "auditor")
        self.assertEqual(sec_auditor["skill"], "security-audit")

        perf_plan = select("performance", "Profile latency and memory benchmarks")
        perf_analyst = next(step for step in perf_plan if step["role"] == "analyst")
        self.assertEqual(perf_analyst["skill"], "performance")

    def test_unknown_team_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            select("nonexistent-team", "Do something")

    def test_empty_request_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            select("build", "   ")

    def test_returned_needs_lists_are_independent(self) -> None:
        first = select("build", "Add logging")
        first[0]["needs"].append("mutated")
        second = select("build", "Add logging")
        self.assertEqual(second[0]["needs"], [])


if __name__ == "__main__":
    unittest.main()
