"""Synthetic local-only tests for agency.promote.

Every repository, reviewer and receipt here is a temporary fixture. Model calls
are stubbed, and the only destination is a bare repository inside a temporary
directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from agency import bundle, change, landing, promote

_FIXED = "def add(a, b):\n    return a + b\n"
_TOPIC = "agency/fix-add"


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _author(_prompt: str) -> str:
    return json.dumps({"replacements": {"pkg/math_ops.py": _FIXED,
                                        "pkg/other.py": "VALUE = 2\n"},
                       "summary": "fix"})


def _reviewer(prompt: str) -> str:
    sha = prompt.split("patch_sha256:", 1)[1].split()[0]
    return json.dumps({"decision": "accept", "sha256": sha, "reason": "matches"})


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class PromoteTests(unittest.TestCase):
    def setUp(self) -> None:
        live = mock.patch.object(bundle.providers, "run_model",
                                 side_effect=AssertionError("no live model in tests"))
        live.start()
        self.addCleanup(live.stop)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "--quiet", "--template=")
        _git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        files = {
            "pkg/__init__.py": "",
            "pkg/math_ops.py": "def add(a, b):\n    return a - b\n",
            "pkg/other.py": "VALUE = 1\n",
            "tests/__init__.py": "",
            "tests/test_pkg.py": (
                "import unittest\nfrom pkg.math_ops import add\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
            ),
        }
        for name, text in files.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "--quiet", "-m", "initial fixture")
        self.revision = _git(self.repo, "rev-parse", "HEAD")

        self.dest = self.base / "dest.git"
        _git(self.base, "init", "--quiet", "--bare", "--template=", str(self.dest))
        _git(self.repo, "push", "--quiet", str(self.dest), f"{self.revision}:refs/heads/main")

        self.patch = self.base / "change.patch"
        self.evidence = self._evidence()

    def _evidence(self) -> dict:
        """Run the existing three change phases and return finalize_change inputs."""
        files = ["pkg/math_ops.py", "pkg/other.py"]
        first = change.preview_change(
            repo=self.repo, revision=self.revision, generation="gen-1", file_paths=files,
            request="Fix add", provider="author-a", reviewer="reviewer-b",
            patch_output=self.patch, approve_review=True,
            author_model=_author, reviewer_model=_reviewer)
        shared = dict(
            revision=self.revision, generation="gen-1", author="author-a", reviewer="reviewer-b",
            reviewed_patch_sha256=first["reviewed_patch_sha256"],
            expected_applied_files_sha256=first["expected_applied_files_sha256"],
            approval_digest=first["approval_digest"], pre_test_review=first["review"])
        tested = change.verify_change(repo=self.repo, patch_path=self.patch, allowlist=files,
                                      approve_tests=True, **shared)
        signoff = {
            "kind": "post_test_signoff", "decision": "accept", "author": "author-a",
            "provider": "reviewer-b", "revision": self.revision, "generation": "gen-1",
            "patch_sha256": first["reviewed_patch_sha256"],
            "applied_files_sha256": first["expected_applied_files_sha256"],
            "approval_digest": first["approval_digest"],
            "tests_sha256": tested["receipt"]["tests_sha256"],
            "results_sha256": tested["receipt"]["results_sha256"],
        }
        return dict(shared, test_receipt=tested, review_result=signoff,
                    active_reviewers=["reviewer-b"], tests_completed_at=100,
                    review_dispatched_at=110, review_decided_at=120)

    def _args(self, **overrides) -> dict:
        args = dict(repo=self.repo, patch_path=self.patch, destination=str(self.dest),
                    topic_branch=_TOPIC, evidence=self.evidence)
        args.update(overrides)
        return args

    def _refs(self) -> str:
        return _git(self.dest, "for-each-ref")

    def _deliver(self, **overrides) -> dict:
        args = self._args(**overrides)
        approval = promote.preview_promotion(**args)["approval"]
        return promote.promote_change(approval=approval, **args)

    def _refused(self, **overrides) -> None:
        before = self._refs()
        with self.assertRaises(promote.PromotionError):
            self._deliver(**overrides)
        self.assertEqual(self._refs(), before)

    def test_preview_writes_nothing(self) -> None:
        before = self._refs()
        plan = promote.preview_promotion(**self._args())
        self.assertEqual(plan["status"], "preview")
        self.assertEqual(len(plan["approval"]), 64)
        self.assertEqual(self._refs(), before)

    def test_delivers_exact_bytes_on_one_child_and_leaves_main_and_source(self) -> None:
        source = (_git(self.repo, "for-each-ref"), _git(self.repo, "status", "--porcelain"))
        result = self._deliver()
        self.assertEqual(result["status"], "delivered")
        commit = result["commit"]
        self.assertTrue(landing.verify_branch(str(self.dest), _TOPIC, commit))
        self.assertTrue(landing.verify_branch(str(self.dest), "main", self.revision))
        self.assertEqual(_git(self.dest, "rev-list", "--parents", "-n", "1", commit),
                         f"{commit} {self.revision}")
        self.assertEqual(_git(self.dest, "show", f"{commit}:pkg/math_ops.py"), _FIXED.strip())
        self.assertEqual(_git(self.dest, "diff-tree", "-r", "--name-only", self.revision, commit),
                         "pkg/math_ops.py\npkg/other.py")
        self.assertEqual(
            (_git(self.repo, "for-each-ref"), _git(self.repo, "status", "--porcelain")), source)

    def test_retry_is_idempotent_and_pushes_once(self) -> None:
        first = self._deliver()
        refs = self._refs()
        second = self._deliver()
        self.assertEqual(second["status"], "already_delivered")
        self.assertEqual(second["commit"], first["commit"])
        self.assertEqual(self._refs(), refs)

    def test_wrong_approval_is_refused(self) -> None:
        before = self._refs()
        for approval in ("0" * 64, "", None):
            with self.assertRaises(promote.PromotionError):
                promote.promote_change(approval=approval, **self._args())
        self.assertEqual(self._refs(), before)

    def test_existing_different_topic_is_never_overwritten(self) -> None:
        _git(self.repo, "push", "--quiet", str(self.dest), f"{self.revision}:refs/heads/{_TOPIC}")
        self._refused()

    def test_moved_base_makes_the_receipt_stale(self) -> None:
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "moved")
        _git(self.repo, "push", "--quiet", str(self.dest), "HEAD:refs/heads/main")
        self._refused()

    def test_stale_or_changed_evidence_is_refused(self) -> None:
        for key, value in (("generation", "gen-2"),
                           ("review_result", dict(self.evidence["review_result"],
                                                  results_sha256="0" * 64))):
            with self.subTest(key=key):
                self._refused(evidence=dict(self.evidence, **{key: value}))

    def test_changed_patch_bytes_are_refused(self) -> None:
        self.patch.write_bytes(self.patch.read_bytes() + b"\n")
        self._refused()

    def test_protected_and_unplain_branch_names_are_refused(self) -> None:
        for name in ("main", "master", "topic", "agency/../main", "agency/x.lock", "-agency/x"):
            with self.subTest(name=name):
                self._refused(topic_branch=name)

    def test_only_a_separate_local_bare_repository_is_accepted(self) -> None:
        for destination in ("https://example.invalid/repo.git", "file://" + str(self.dest),
                            "dest.git", str(self.repo), str(self.repo / ".git"),
                            str(self.base / "missing.git")):
            with self.subTest(destination=destination):
                self._refused(destination=destination)

    def test_destination_with_a_hook_is_refused(self) -> None:
        hooks = self.dest / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "pre-receive").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self._refused()

    def test_destination_with_redirecting_config_is_refused(self) -> None:
        _git(self.dest, "config", "core.hooksPath", str(self.base))
        self._refused()


if __name__ == "__main__":
    unittest.main()
