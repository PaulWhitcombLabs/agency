"""Regression tests for destination checks in agency.promote.

Fixtures come from test_promote: temporary repositories and stubbed model
calls only. No hook or custom command is installed or run.
"""
from __future__ import annotations

import os
import shutil
import unittest

from agency import promote

try:
    from . import test_promote as fixtures
except ImportError:
    import test_promote as fixtures

_git = fixtures._git
_TOPIC = fixtures._TOPIC


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class PromotionGuardTests(unittest.TestCase):
    # Borrow the helpers without subclassing, so the original tests do not run twice.
    setUp = fixtures.PromoteTests.setUp
    _evidence = fixtures.PromoteTests._evidence
    _args = fixtures.PromoteTests._args
    _refs = fixtures.PromoteTests._refs
    _deliver = fixtures.PromoteTests._deliver
    _refused = fixtures.PromoteTests._refused

    def _move_main(self, ref: str = "refs/heads/main") -> str:
        """Push a new commit to one destination ref and return its id."""
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "moved")
        _git(self.repo, "push", "--quiet", str(self.dest), f"HEAD:{ref}")
        return _git(self.repo, "rev-parse", "HEAD")

    def _enter_redirecting_cwd(self) -> None:
        """Work from a repository whose local config rewrites the destination to a mirror."""
        mirror = self.base / "mirror.git"
        _git(self.base, "init", "--quiet", "--bare", "--template=", str(mirror))
        _git(self.repo, "push", "--quiet", str(mirror), f"{self.revision}:refs/heads/main")
        caller = self.base / "caller"
        _git(self.base, "init", "--quiet", "--template=", str(caller))
        _git(caller, "config", f"url.{mirror}.insteadOf", str(self.dest))
        previous = os.getcwd()
        os.chdir(caller)
        # Cleanups run last-in first-out: leave the directory before it is removed.
        self.addCleanup(os.chdir, previous)

    def test_cwd_mirror_cannot_hide_a_moved_base(self) -> None:
        self._enter_redirecting_cwd()
        self._move_main()  # only the real destination moves; the mirror still looks current
        before = self._refs()
        with self.assertRaises(promote.PromotionError):
            promote.preview_promotion(**self._args())
        self.assertEqual(self._refs(), before)

    def test_cwd_mirror_does_not_affect_a_current_delivery(self) -> None:
        self._enter_redirecting_cwd()
        result = self._deliver()
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(_git(self.dest, "rev-parse", f"refs/heads/{_TOPIC}"), result["commit"])

    def test_unrelated_ref_ending_in_the_base_name_is_ignored(self) -> None:
        other = self._move_main("refs/original/refs/heads/main")
        result = self._deliver()
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(_git(self.dest, "rev-parse", "refs/heads/main"), self.revision)
        self.assertEqual(_git(self.dest, "rev-parse", "refs/original/refs/heads/main"), other)

    def test_dangling_topic_symref_is_refused_and_its_target_is_not_written(self) -> None:
        topic = f"refs/heads/{_TOPIC}"
        for target in ("refs/heads/agency/elsewhere", "refs/heads/release"):
            with self.subTest(target=target):
                _git(self.dest, "symbolic-ref", topic, target)
                self._refused()
                self.assertEqual(_git(self.dest, "symbolic-ref", topic), target)
                self.assertNotIn(target, self._refs())

    def test_destination_with_worktree_config_is_refused(self) -> None:
        # Inert setting: the file's presence is what must be refused.
        (self.dest / "config.worktree").write_text(
            "[core]\n\tlogAllRefUpdates = false\n", encoding="utf-8")
        for enabled in (False, True):
            with self.subTest(extension_enabled=enabled):
                if enabled:
                    _git(self.dest, "config", "--file", str(self.dest / "config"),
                         "extensions.worktreeConfig", "true")
                self._refused()


if __name__ == "__main__":
    unittest.main()
