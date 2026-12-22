"""Tests for agency.landing git readback verification."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agency.landing import main, verify_branch


def _run_git(args: list[str], cwd: Path) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Test Committer",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class LandingVerificationTests(unittest.TestCase):
    """Synthetic local-bare-repo and fail-closed tests for agency.landing."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bare = self.root / "remote.git"
        self.work = self.root / "work"
        self.bare.mkdir()
        self.work.mkdir()

        _run_git(["init", "--bare"], cwd=self.bare)
        _run_git(["init", "-b", "main"], cwd=self.work)
        (self.work / "README.txt").write_text("hello\n", encoding="utf-8")
        _run_git(["add", "README.txt"], cwd=self.work)
        _run_git(["commit", "-m", "initial"], cwd=self.work)
        self.head_sha = _run_git(["rev-parse", "HEAD"], cwd=self.work)
        _run_git(["remote", "add", "origin", str(self.bare)], cwd=self.work)
        _run_git(["push", "origin", "main"], cwd=self.work)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_verify_good_branch_and_sha(self) -> None:
        self.assertTrue(verify_branch(str(self.bare), "main", self.head_sha))

    def test_verify_wrong_branch_returns_false(self) -> None:
        self.assertFalse(verify_branch(str(self.bare), "other", self.head_sha))

    def test_verify_wrong_sha_returns_false(self) -> None:
        wrong_sha = ("0" if self.head_sha[0] != "0" else "1") + self.head_sha[1:]
        self.assertFalse(verify_branch(str(self.bare), "main", wrong_sha))

    def test_malformed_sha_fails_closed(self) -> None:
        bad_shas = [
            "",
            self.head_sha[:7],
            self.head_sha.upper(),
            "g" * 40,
            f"-{self.head_sha[1:]}",
            f"{self.head_sha}\n",
        ]
        for bad in bad_shas:
            with self.subTest(expected=bad):
                self.assertFalse(verify_branch(str(self.bare), "main", bad))

    def test_malformed_branch_fails_closed(self) -> None:
        bad_branches = [
            "",
            "-main",
            "/main",
            "main/",
            "a//b",
            "a..b",
            "a@{b}",
            "main.lock",
            "bad branch",
            "bad~1",
            "bad^1",
            "bad:ref",
            "bad*glob",
            "bad?char",
            "bad[0]",
            "bad\\slash",
            ".hidden",
        ]
        for bad in bad_branches:
            with self.subTest(branch=bad):
                self.assertFalse(verify_branch(str(self.bare), bad, self.head_sha))

    def test_malformed_and_disallowed_remotes_fail_closed(self) -> None:
        bad_remotes = [
            "",
            "relative/path.git",
            str(self.root / "missing.git"),
            str(self.work),  # non-bare working tree
            "--upload-pack=sh",
            "http://example.com/org/repo.git",
            "git://example.com/org/repo.git",
            "ssh://git@example/org/repo.git",
            "file://" + str(self.bare),
            "ext::sh -c echo",
            "https://user:pass@example/org/repo.git",
            "https://user@example/org/repo.git",
            "https://example.com/org/repo.git?foo=1",
            "https://example.com/org/repo.git#frag",
            "https:///no-host/repo.git",
            "https://example.com/repo.git\n",
        ]
        for bad in bad_remotes:
            with self.subTest(remote=bad):
                self.assertFalse(verify_branch(bad, "main", self.head_sha))

    def test_invalid_timeout_fails_closed(self) -> None:
        self.assertFalse(verify_branch(str(self.bare), "main", self.head_sha, timeout=0))
        self.assertFalse(verify_branch(str(self.bare), "main", self.head_sha, timeout=-5))

    def test_fail_closed_on_subprocess_timeout_or_error(self) -> None:
        with mock.patch("agency.landing.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertFalse(verify_branch(str(self.bare), "main", self.head_sha, timeout=1))

        with mock.patch("agency.landing.subprocess.run", side_effect=OSError("git missing")):
            self.assertFalse(verify_branch(str(self.bare), "main", self.head_sha))

    def test_https_command_hardening_without_network(self) -> None:
        remote = "https://example.com/org/repo.git"
        fake_stdout = f"{self.head_sha}\trefs/heads/main\n"
        completed = subprocess.CompletedProcess(args=["git"], returncode=0, stdout=fake_stdout, stderr="")

        with mock.patch("agency.landing.subprocess.run", return_value=completed) as run_mock:
            self.assertTrue(verify_branch(remote, "main", self.head_sha, timeout=12))

        cmd = run_mock.call_args.args[0]
        env = run_mock.call_args.kwargs["env"]
        self.assertIn("ls-remote", cmd)
        self.assertIn("--refs", cmd)
        self.assertIn("--", cmd)
        self.assertEqual(cmd[-2:], [remote, "refs/heads/main"])
        self.assertIn("http.followRedirects=false", cmd)
        self.assertIn("protocol.ext.allow=never", cmd)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_cli_exit_codes(self) -> None:
        self.assertEqual(
            main(["--remote", str(self.bare), "--branch", "main", "--expected", self.head_sha]),
            0,
        )
        self.assertEqual(
            main(["--remote", str(self.bare), "--branch", "wrong", "--expected", self.head_sha]),
            1,
        )
        self.assertEqual(
            main(["--remote=--upload-pack=evil", "--branch", "main", "--expected", self.head_sha]),
            1,
        )


if __name__ == "__main__":
    unittest.main()
