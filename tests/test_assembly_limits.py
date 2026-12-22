"""Integration tests for request length limits across agency.assemble and agency.catalog."""

from __future__ import annotations

import unittest

from agency import assemble as assemble_mod
from agency import catalog as catalog_mod
from agency import roster as roster_mod


def _make_request(length: int) -> str:
    prefix = "build parser test "
    if length <= len(prefix):
        raise ValueError("length must exceed prefix length")
    text = prefix + ("a" * (length - len(prefix)))
    assert len(text) == length
    return text


def _public_routes() -> list[dict[str, object]]:
    return [
        {
            "provider": "local-sim",
            "host": "localhost",
            "roles": list(roster_mod.ROLES.keys()),
            "slots": 4,
            "used": 1,
            "available": True,
            "remaining": 20,
            "cost": 0,
        }
    ]


def _role_entries() -> list[dict[str, object]]:
    return [
        {
            "id": "ctx-parser",
            "project": "sample-cli",
            "roles": ["planner", "builder", "tester", "reviewer"],
            "text": "The parser test suite validates boundary inputs deterministically.",
            "priority": 10,
        }
    ]


class AssemblyLimitsIntegrationTests(unittest.TestCase):
    def test_max_request_chars_matches_catalog_source(self) -> None:
        self.assertEqual(catalog_mod.MAX_REQUEST_CHARS, 4096)
        self.assertEqual(assemble_mod.MAX_REQUEST_CHARS, catalog_mod.MAX_REQUEST_CHARS)

    def test_4096_chars_accepted_in_catalog_and_assemble(self) -> None:
        request = _make_request(4096)
        routes = _public_routes()
        entries = _role_entries()

        for role in roster_mod.TEAMS["build"]:
            skills = catalog_mod.select_skills(role, request)
            self.assertTrue(skills)

        preview = assemble_mod.assemble(
            request,
            project="sample-cli",
            routes=routes,
            entries=entries,
            team="build",
        )
        self.assertEqual(preview["project"], "sample-cli")
        self.assertEqual(preview["team"], "build")
        self.assertEqual(len(preview["request"]), 4096)
        self.assertEqual(len(preview["workers"]), len(roster_mod.TEAMS["build"]))
        self.assertEqual(len(preview["digest"]), 64)

    def test_over_limit_boundaries_rejected_consistently(self) -> None:
        routes = _public_routes()
        entries = _role_entries()

        for length in (4097, 8192, 8193):
            with self.subTest(length=length):
                request = _make_request(length)

                with self.assertRaises(catalog_mod.CatalogError):
                    catalog_mod.select_skills("builder", request)

                with self.assertRaises(ValueError) as ctx:
                    assemble_mod.assemble(
                        request,
                        project="sample-cli",
                        routes=routes,
                        entries=entries,
                        team="build",
                    )
                self.assertIn(str(catalog_mod.MAX_REQUEST_CHARS), str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
