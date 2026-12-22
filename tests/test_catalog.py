"""Tests for agency.catalog curated guides and explicit JSON catalog import."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agency.catalog import (
    CURATED_SKILLS,
    MAX_CATALOG_BYTES,
    MAX_CUSTOM_SKILLS,
    MAX_GUIDE_CHARS,
    MAX_LIMIT,
    MAX_REQUEST_CHARS,
    MAX_TERMS_PER_SKILL,
    PUBLIC_ROLES,
    CatalogError,
    load_catalog,
    select_skills,
)
from agency.roster import SKILLS, TEAMS, select as roster_select


def _write_json(directory: Path, name: str, payload: object) -> Path:
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestCuratedCatalog(unittest.TestCase):
    def test_all_ten_public_roles_have_curated_guides(self) -> None:
        self.assertEqual(len(PUBLIC_ROLES), 10)
        for role in PUBLIC_ROLES:
            results = select_skills(role, "general project task")
            self.assertGreaterEqual(len(results), 1, f"missing curated skill for {role}")
            for item in results:
                self.assertEqual(set(item.keys()), {"id", "version", "guide", "reason"})
                for key, value in item.items():
                    self.assertIsInstance(value, str, f"{role}.{key} must be str")
                    self.assertTrue(value.strip(), f"{role}.{key} must be non-empty")

    def test_term_matching_selects_relevant_curated_skill(self) -> None:
        results = select_skills("builder", "reduce memory latency and profile cache")
        self.assertEqual(results[0]["id"], "performance")
        self.assertIn("latency", results[0]["reason"])

        audit_results = select_skills("auditor", "verify release changelog and packaging")
        self.assertEqual(audit_results[0]["id"], "release-check")
        self.assertIn("release", audit_results[0]["reason"])

    def test_limit_controls_result_count(self) -> None:
        one = select_skills("builder", "design python api contract", limit=1)
        two = select_skills("builder", "design python api contract", limit=2)
        self.assertEqual(len(one), 1)
        self.assertEqual(len(two), 2)
        self.assertEqual(one[0]["id"], two[0]["id"])

    def test_curated_skills_match_roster_skills(self) -> None:
        ids = [skill["id"] for skill in CURATED_SKILLS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(SKILLS.keys()))

    def test_builtin_selection_equals_roster_across_all_teams(self) -> None:
        requests = (
            "general project task",
            "design python api contract schema",
            "audit security vulnerability and release changelog",
            "profile memory latency benchmark dataset",
        )
        for team in TEAMS:
            for req in requests:
                for item in roster_select(team, req):
                    direct = select_skills(item["role"], req, limit=1)
                    self.assertEqual(direct[0]["id"], item["skill"], f"{team}/{item['role']}")
                    self.assertEqual(direct[0]["guide"], item["guide"], f"{team}/{item['role']}")
                    reused = select_skills(item["role"], req, selected=item, limit=1)
                    self.assertEqual(reused[0]["id"], item["skill"], f"{team}/{item['role']}")
                    self.assertEqual(reused[0]["guide"], item["guide"], f"{team}/{item['role']}")


class TestCustomCatalogMatches(unittest.TestCase):
    def test_explicit_custom_catalog_selected_by_role_and_terms(self) -> None:
        payload = {
            "schema_version": 1,
            "skills": [
                {
                    "id": "sqlite-migrations",
                    "version": "1.2.0",
                    "roles": ["builder", "tester"],
                    "terms": ["sqlite", "migration", "schema"],
                    "guide": "Run additive migrations inside explicit transactions and verify rollback safety.",
                },
                {
                    "id": "docs-style",
                    "version": "1.0",
                    "roles": ["writer"],
                    "terms": ["glossary", "tutorial"],
                    "guide": "Keep examples minimal, runnable, and aligned with current CLI flags.",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "skills.json", payload)
            selected = select_skills(
                "builder",
                "add sqlite schema migration safely",
                catalog_path=path,
                limit=2,
            )
            self.assertEqual(selected[0]["id"], "sqlite-migrations")
            self.assertEqual(selected[0]["version"], "1.2.0")
            self.assertIn("sqlite", selected[0]["reason"])
            self.assertIn("custom", selected[0]["reason"])

            # Role filtering excludes writer-only custom skill for builder
            self.assertTrue(all(item["id"] != "docs-style" for item in selected))

            # Without explicit catalog_path, custom skill is never autoloaded
            without_custom = select_skills("builder", "add sqlite schema migration safely")
            self.assertTrue(all(item["id"] != "sqlite-migrations" for item in without_custom))

            # Passing selected= reuses roster selection and augments with custom catalog
            roster_item = next(
                item for item in roster_select("build", "add sqlite schema migration safely")
                if item["role"] == "builder"
            )
            augmented = select_skills(
                "builder",
                "add sqlite schema migration safely",
                catalog_path=path,
                limit=2,
                selected=roster_item,
            )
            self.assertEqual(augmented[0]["id"], "sqlite-migrations")
            self.assertEqual(augmented[1]["id"], roster_item["skill"])
            self.assertEqual(augmented[1]["guide"], roster_item["guide"])


class TestCatalogRejections(unittest.TestCase):
    def test_invalid_select_arguments_rejected(self) -> None:
        with self.assertRaises(CatalogError):
            select_skills("unknown-role", "build something")
        with self.assertRaises(CatalogError):
            select_skills("builder", "   ")
        with self.assertRaises(CatalogError):
            select_skills("builder", "x" * (MAX_REQUEST_CHARS + 1))
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", limit=0)
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", limit=MAX_LIMIT + 1)
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", limit=True)  # type: ignore[arg-type]
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", selected="bad")  # type: ignore[arg-type]
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", selected={"role": "tester", "skill": "testing"})
        with self.assertRaises(CatalogError):
            select_skills("builder", "valid request", selected={"role": "builder", "skill": "unknown"})

    def test_missing_or_non_regular_catalog_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(CatalogError):
                load_catalog(root / "missing.json")
            with self.assertRaises(CatalogError):
                load_catalog(root)

            target = _write_json(root, "real.json", {"schema_version": 1, "skills": []})
            link = root / "link.json"
            link.symlink_to(target)
            with self.assertRaises(CatalogError):
                load_catalog(link)

    def test_strict_utf8_and_size_budget_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_utf8 = root / "bad_utf8.json"
            bad_utf8.write_bytes(b'{"schema_version": 1, "skills": []}\xff')
            with self.assertRaises(CatalogError):
                load_catalog(bad_utf8)

            oversized = root / "huge.json"
            oversized.write_bytes(b" " * (MAX_CATALOG_BYTES + 1))
            with self.assertRaises(CatalogError):
                load_catalog(oversized)

    def test_narrow_schema_and_duplicate_keys_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Wrong schema version (bool or wrong int)
            for bad_ver in (True, 2, "1"):
                p = _write_json(root, "ver.json", {"schema_version": bad_ver, "skills": []})
                with self.assertRaises(CatalogError):
                    load_catalog(p)

            # Unknown top-level field
            p = _write_json(
                root,
                "extra.json",
                {"schema_version": 1, "skills": [], "command": "echo hi"},
            )
            with self.assertRaises(CatalogError):
                load_catalog(p)

            # Duplicate JSON key
            dup = root / "dup.json"
            dup.write_text('{"schema_version": 1, "schema_version": 1, "skills": []}', encoding="utf-8")
            with self.assertRaises(CatalogError):
                load_catalog(dup)

            # Unknown skill field
            p = _write_json(
                root,
                "extra_skill_key.json",
                {
                    "schema_version": 1,
                    "skills": [
                        {
                            "id": "custom-one",
                            "version": "1.0",
                            "roles": ["builder"],
                            "terms": ["json"],
                            "guide": "Validate JSON strictly.",
                            "exec": "forbidden",
                        }
                    ],
                },
            )
            with self.assertRaises(CatalogError):
                load_catalog(p)

            # Invalid role or duplicate id
            p = _write_json(
                root,
                "bad_role.json",
                {
                    "schema_version": 1,
                    "skills": [
                        {
                            "id": "custom-one",
                            "version": "1.0",
                            "roles": ["not-a-role"],
                            "terms": ["json"],
                            "guide": "Validate JSON strictly.",
                        }
                    ],
                },
            )
            with self.assertRaises(CatalogError):
                load_catalog(p)

            p = _write_json(
                root,
                "dup_id.json",
                {
                    "schema_version": 1,
                    "skills": [
                        {
                            "id": "same-id",
                            "version": "1.0",
                            "roles": ["builder"],
                            "terms": ["json"],
                            "guide": "First guide.",
                        },
                        {
                            "id": "same-id",
                            "version": "1.1",
                            "roles": ["tester"],
                            "terms": ["json"],
                            "guide": "Second guide.",
                        },
                    ],
                },
            )
            with self.assertRaises(CatalogError):
                load_catalog(p)

    def test_skill_budgets_and_control_chars_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Too many skills
            too_many = {
                "schema_version": 1,
                "skills": [
                    {
                        "id": f"skill-{i}",
                        "version": "1.0",
                        "roles": ["builder"],
                        "terms": ["code"],
                        "guide": "Short guide.",
                    }
                    for i in range(MAX_CUSTOM_SKILLS + 1)
                ],
            }
            with self.assertRaises(CatalogError):
                load_catalog(_write_json(root, "many.json", too_many))

            # Too many terms
            many_terms = {
                "schema_version": 1,
                "skills": [
                    {
                        "id": "many-terms",
                        "version": "1.0",
                        "roles": ["builder"],
                        "terms": [f"t{i}" for i in range(MAX_TERMS_PER_SKILL + 1)],
                        "guide": "Short guide.",
                    }
                ],
            }
            with self.assertRaises(CatalogError):
                load_catalog(_write_json(root, "terms.json", many_terms))

            # Guide too long
            long_guide = {
                "schema_version": 1,
                "skills": [
                    {
                        "id": "long-guide",
                        "version": "1.0",
                        "roles": ["builder"],
                        "terms": ["code"],
                        "guide": "a" * (MAX_GUIDE_CHARS + 1),
                    }
                ],
            }
            with self.assertRaises(CatalogError):
                load_catalog(_write_json(root, "long.json", long_guide))

            # Control char / lone surrogate
            ctrl = root / "ctrl.json"
            ctrl.write_text(
                '{"schema_version": 1, "skills": [{"id": "ctrl-test", "version": "1.0", '
                '"roles": ["builder"], "terms": ["code"], "guide": "bad\\u0000text"}]}',
                encoding="utf-8",
            )
            with self.assertRaises(CatalogError):
                load_catalog(ctrl)

            surrogate = root / "surrogate.json"
            surrogate.write_text(
                '{"schema_version": 1, "skills": [{"id": "surr-test", "version": "1.0", '
                '"roles": ["builder"], "terms": ["code"], "guide": "bad\\ud800text"}]}',
                encoding="utf-8",
            )
            with self.assertRaises(CatalogError):
                load_catalog(surrogate)

    def test_harmless_secret_patterns_rejected(self) -> None:
        samples = [
            "-----BEGIN " + "PRIVATE KEY-----\nabcdef",
            "Use token " + "ghp_" + "1234567890abcdef1234567890abcdef1234",
            "Header Bearer " + "syntheticTokenValue1234567890",
            "Config api_key=" + "synthetic_secret_value_9999",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, secret_text in enumerate(samples):
                payload = {
                    "schema_version": 1,
                    "skills": [
                        {
                            "id": f"secret-case-{idx}",
                            "version": "1.0",
                            "roles": ["auditor"],
                            "terms": ["security"],
                            "guide": secret_text,
                        }
                    ],
                }
                path = _write_json(root, f"secret_{idx}.json", payload)
                with self.assertRaises(CatalogError, msg=f"failed to reject sample {idx}"):
                    load_catalog(path)


if __name__ == "__main__":
    unittest.main()
