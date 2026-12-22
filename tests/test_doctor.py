"""Synthetic, offline tests. PATH lookups are answered by a scripted stand-in."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import agency
from agency import doctor, providers
from agency.doctor import (EXIT_INCOMPLETE, EXIT_READY, EXIT_UNUSABLE, LIMITED, READY,
                           UNAVAILABLE, diagnose, exit_code, main, render)

MARKER = "synthetic-location-marker"
EVERYTHING = ("git", "gh", "agy", "claude", "chromium")
FEATURES = ["offline", "live", "develop", "pull", "landing", "showcase"]


class Lookup:
    """Stands in for shutil.which: answers only for the given names and records every question."""

    def __init__(self, *names):
        self.names, self.asked = set(names), []

    def __call__(self, name):
        self.asked.append(name)
        return f"/{MARKER}/bin/{name}" if name in self.names else None


def check(*names, version=(3, 12), posix=True):
    return diagnose(which=Lookup(*names), version=version, posix=posix)


def statuses(report):
    return {feature["name"]: feature["status"] for feature in report["features"]}


def feature(report, name):
    return next(item for item in report["features"] if item["name"] == name)


def run_main(argv, *names):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv, which=Lookup(*names))
    return code, out.getvalue(), err.getvalue()


class DiagnoseTests(unittest.TestCase):
    def test_everything_present_makes_every_feature_ready(self):
        report = check(*EVERYTHING)
        self.assertEqual(list(statuses(report)), FEATURES)
        self.assertEqual(set(statuses(report).values()), {READY})
        self.assertTrue(report["ready"])
        self.assertTrue(report["complete"])
        self.assertEqual(report["tools"], dict(git=True, gh=True, agy=True, claude=True, browser=True))
        self.assertEqual(report["providers"], dict(neon=True, claude=True))
        self.assertTrue(all(item["next"] == [] and item["needs"] == [] for item in report["features"]))

    def test_bare_machine_keeps_offline_features_ready(self):
        report = check()
        self.assertEqual(statuses(report), dict(offline=READY, live=UNAVAILABLE, develop=UNAVAILABLE,
                                                pull=UNAVAILABLE, landing=UNAVAILABLE,
                                                showcase=LIMITED))
        self.assertTrue(report["ready"])
        self.assertFalse(report["complete"])
        for item in report["features"]:
            if item["status"] != READY:
                self.assertTrue(item["next"], item["name"])

    def test_unavailable_features_name_what_is_missing(self):
        report = check()
        self.assertEqual(feature(report, "landing")["needs"], ["git"])
        self.assertEqual(feature(report, "pull")["needs"], ["git", "gh"])
        self.assertEqual(feature(report, "live")["needs"], ["a provider CLI (agy or claude)"])
        self.assertEqual(feature(report, "develop")["needs"], ["git", "a provider CLI (agy or claude)"])
        self.assertEqual(feature(check("git"), "pull")["needs"], ["gh"])

    def test_python_below_the_minimum_makes_nothing_usable(self):
        report = check(*EVERYTHING, version=(3, 9))
        self.assertEqual(report["python"], dict(version="3.9", minimum="3.10", ok=False))
        self.assertEqual(set(statuses(report).values()), {UNAVAILABLE})
        self.assertFalse(report["ready"])
        self.assertFalse(report["complete"])
        for item in report["features"]:
            self.assertEqual(item["needs"], ["Python 3.10 or newer"])

    def test_python_versions_compare_as_numbers(self):
        for version, ok in (((3, 10), True), ((3, 14), True), ((4, 0), True), ((2, 7), False)):
            self.assertEqual(check(version=version)["python"]["ok"], ok, version)
        self.assertEqual(check(version=(3, 10))["python"]["version"], "3.10")

    def test_real_interpreter_and_system_are_the_defaults(self):
        report = diagnose(which=Lookup())
        self.assertTrue(report["python"]["ok"])
        self.assertEqual(report["posix"], os.name == "posix")

    def test_one_provider_allows_live_prompts_but_limits_reviewed_patches(self):
        for name, provider in (("agy", "neon"), ("claude", "claude")):
            report = check("git", name)
            self.assertEqual(statuses(report)["live"], READY)
            self.assertEqual(statuses(report)["develop"], LIMITED)
            self.assertEqual(report["providers"][provider], True)
            self.assertEqual(sum(report["providers"].values()), 1)
            self.assertIn("--replacement", " ".join(feature(report, "develop")["next"]))

    def test_provider_without_git_still_cannot_develop(self):
        report = check("agy", "claude")
        self.assertEqual(statuses(report)["live"], READY)
        self.assertEqual(feature(report, "develop")["needs"], ["git"])

    def test_non_posix_system_keeps_only_portable_features(self):
        report = check(*EVERYTHING, posix=False)
        self.assertEqual(statuses(report), dict(offline=READY, live=UNAVAILABLE, develop=UNAVAILABLE,
                                                pull=READY, landing=READY, showcase=UNAVAILABLE))
        for name in ("live", "develop", "showcase"):
            self.assertEqual(feature(report, name)["needs"], ["a POSIX system"])

    def test_any_known_browser_name_counts(self):
        for name in doctor.BROWSERS:
            report = check(name)
            self.assertTrue(report["tools"]["browser"], name)
            self.assertEqual(statuses(report)["showcase"], READY)
        self.assertIn("--browser", " ".join(feature(check(), "showcase")["next"]))

    def test_sign_in_is_described_as_unchecked(self):
        report = check(*EVERYTHING)
        for name in ("live", "pull"):
            self.assertIn("not checked", " ".join(feature(report, name)["notes"]))
        self.assertIn("No tool was run", report["scope"])

    def test_only_expected_names_are_looked_up(self):
        lookup = Lookup(*EVERYTHING)
        diagnose(which=lookup, version=(3, 12), posix=True)
        expected = {"git", "gh", *doctor.PROVIDER_CLIS.values(), *doctor.BROWSERS}
        self.assertEqual(set(lookup.asked), expected)
        self.assertTrue(all(os.sep not in name for name in lookup.asked))

    def test_report_is_plain_data_without_lookup_results(self):
        report = check(*EVERYTHING)
        text = json.dumps(report)
        self.assertNotIn(MARKER, text)
        self.assertTrue(all(type(value) is bool for value in report["tools"].values()))
        self.assertEqual(json.loads(text), report)


class AlignmentTests(unittest.TestCase):
    def test_provider_table_matches_the_built_in_providers(self):
        built_in = {name: cli.executable for name, cli in providers._CLIS.items()}
        self.assertEqual(doctor.PROVIDER_CLIS, built_in)

    def test_browser_names_match_the_showcase_launcher(self):
        source = Path(agency.__file__).parent.joinpath("showcase", "_browser.py").read_text("utf-8")
        listed = ", ".join(f'"{name}"' for name in doctor.BROWSERS)
        self.assertIn(f"[{listed}]", source)

    def test_minimum_python_matches_the_package_metadata(self):
        metadata = Path(agency.__file__).parent.parent / "pyproject.toml"
        if not metadata.is_file():
            self.skipTest("package metadata is not next to an installed package")
        wanted = ".".join(str(part) for part in doctor.MINIMUM_PYTHON)
        self.assertIn(f'requires-python = ">={wanted}"', metadata.read_text("utf-8"))


class ExitCodeTests(unittest.TestCase):
    def test_ready_core_exits_zero_even_when_optional_features_are_missing(self):
        self.assertEqual(exit_code(check()), EXIT_READY)
        self.assertEqual(exit_code(check(*EVERYTHING)), EXIT_READY)

    def test_strict_reports_incomplete_setups(self):
        self.assertEqual(exit_code(check(), strict=True), EXIT_INCOMPLETE)
        self.assertEqual(exit_code(check("git", "gh", "agy", "chromium"), strict=True), EXIT_INCOMPLETE)
        self.assertEqual(exit_code(check(*EVERYTHING), strict=True), EXIT_READY)

    def test_unsupported_python_is_unusable_in_both_modes(self):
        report = check(*EVERYTHING, version=(3, 8))
        self.assertEqual(exit_code(report), EXIT_UNUSABLE)
        self.assertEqual(exit_code(report, strict=True), EXIT_UNUSABLE)

    def test_exit_codes_are_distinct(self):
        self.assertEqual((EXIT_READY, EXIT_INCOMPLETE, EXIT_UNUSABLE), (0, 1, 2))


class CommandTests(unittest.TestCase):
    def test_text_report_explains_each_feature_and_next_steps(self):
        code, out, err = run_main([], "git")
        self.assertEqual((code, err), (EXIT_READY, ""))
        for name in FEATURES:
            self.assertIn(name, out)
        for word in (READY, LIMITED, UNAVAILABLE, "next:", "git found", "gh missing"):
            self.assertIn(word, out)
        self.assertEqual(out, render(check("git", version=doctor._running_version(),
                                           posix=os.name == "posix")) + "\n")

    def test_json_report_matches_diagnose(self):
        code, out, err = run_main(["--json"], *EVERYTHING)
        self.assertEqual((code, err), (EXIT_READY, ""))
        self.assertEqual(json.loads(out), diagnose(which=Lookup(*EVERYTHING)))
        self.assertTrue(out.isascii())

    def test_strict_flag_changes_only_the_exit_code(self):
        relaxed = run_main(["--json"])
        strict = run_main(["--json", "--strict"])
        self.assertEqual((relaxed[0], strict[0]), (EXIT_READY, EXIT_INCOMPLETE))
        self.assertEqual(relaxed[1], strict[1])

    def test_unsupported_python_exits_two_and_still_reports(self):
        with patch.object(doctor, "_running_version", return_value=(3, 9)):
            code, out, _ = run_main([], *EVERYTHING)
        self.assertEqual(code, EXIT_UNUSABLE)
        self.assertIn("Python 3.9", out)
        self.assertIn("3.10", out)

    def test_output_carries_no_paths_or_account_details(self):
        fake = {"HOME": f"/{MARKER}/home", "USER": MARKER + "-user", "LOGNAME": MARKER + "-user",
                "PATH": f"/{MARKER}/bin", "GH_TOKEN": MARKER + "-token"}
        with patch.dict(os.environ, fake, clear=True):
            for argv in ([], ["--json"]):
                _, out, err = run_main(argv, *EVERYTHING)
                self.assertNotIn(MARKER, out + err)
                self.assertNotIn(os.getcwd(), out + err)

    def test_nothing_is_executed(self):
        refuse = AssertionError("the doctor must not start any process")
        with patch.object(subprocess, "Popen", side_effect=refuse), \
                patch.object(subprocess, "run", side_effect=refuse), \
                patch.object(os, "system", side_effect=refuse):
            code, _, _ = run_main(["--json"], *EVERYTHING)
        self.assertEqual(code, EXIT_READY)

    def test_default_lookup_is_the_standard_path_search(self):
        with patch.object(doctor.shutil, "which", return_value=None) as which:
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--json"])
        self.assertEqual(code, EXIT_READY)
        self.assertTrue(which.called)
        self.assertFalse(any(json.loads(out.getvalue())["tools"].values()))

    def test_unknown_option_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as stopped, redirect_stderr(io.StringIO()):
            main(["--run-tools"])
        self.assertEqual(stopped.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
