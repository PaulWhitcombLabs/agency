import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agency import acceptance as acc
from agency import workspace as ws


def git(cwd, *args):
    """Run git for a synthetic fixture, isolated from any user configuration."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    }
    command = [
        "git",
        "-c", "user.name=Fixture",
        "-c", "user.email=fixture.invalid",
        "-c", "commit.gpgsign=false",
        *args,
    ]
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, check=True)
    return done.stdout.decode("utf-8").strip()


def commit(repo, files):
    """Write the given files, commit everything and return the commit id."""
    for name, data in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "fixture")
    return git(repo, "rev-parse", "HEAD")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(repo):
    """Everything about the source that acceptance verification must leave untouched."""
    hooks = repo / ".git" / "hooks"
    return (
        git(repo, "rev-parse", "HEAD"),
        git(repo, "symbolic-ref", "HEAD"),
        git(repo, "for-each-ref"),
        git(repo, "status", "--porcelain"),
        (repo / ".git" / "config").read_bytes(),
        sorted(p.name for p in hooks.iterdir()) if hooks.is_dir() else [],
        sorted(p.name for p in repo.iterdir()),
    )


def make_patch(repo: Path, revision: str, changes: dict[str, str]) -> str:
    """Produce a real unified Git patch for tracked files using workspace.py."""
    with ws.workspace(repo, revision) as root:
        for relative, replacement in changes.items():
            original = digest((root / relative).read_bytes())
            ws.apply_change(root, relative, original, replacement)
        return ws.patch(root)


@unittest.skipUnless(shutil.which("git"), "git is required for acceptance fixtures")
class AcceptanceCase(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo = self.base / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "--template=")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        self.revision = commit(
            self.repo,
            {
                "pkg/__init__.py": b"",
                "pkg/math_ops.py": b"def add(a, b):\n    return a - b\n",
                "pkg/format_ops.py": b"def label(value):\n    return f'bad:{value}'\n",
                "pkg/extra.py": b"VALUE = 1\n",
                "tests/__init__.py": b"",
                "tests/test_pkg.py": (
                    b"import unittest\n"
                    b"from pkg.math_ops import add\n"
                    b"from pkg.format_ops import label\n\n"
                    b"class PkgTests(unittest.TestCase):\n"
                    b"    def test_add_and_label(self):\n"
                    b"        self.assertEqual(add(2, 3), 5)\n"
                    b"        self.assertEqual(label(5), 'ok:5')\n"
                ),
            },
        )
        self.allowlist = ("pkg/math_ops.py", "pkg/format_ops.py")
        self.green_patch = make_patch(
            self.repo,
            self.revision,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )
        self.red_patch = make_patch(
            self.repo,
            self.revision,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a * b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )


class TwoFileRedGreenTests(AcceptanceCase):
    def test_two_file_patch_green_returns_structured_receipt_without_contents(self):
        before = snapshot(self.repo)
        plan = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        receipt = acc.verify(
            self.repo,
            self.revision,
            self.green_patch,
            self.allowlist,
            approval_digest=plan.digest,
            approve_tests=True,
            timeout=30,
        )
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(receipt.revision, self.revision)
        self.assertEqual(receipt.digest, plan.digest)
        self.assertEqual(receipt.patch_sha256, digest(self.green_patch.encode("utf-8")))
        self.assertEqual(len(receipt.actual_diff_sha256), 64)
        self.assertEqual(len(receipt.applied_files_sha256), 64)
        self.assertEqual(len(receipt.tests_sha256), 64)
        self.assertEqual(len(receipt.results_sha256), 64)
        self.assertEqual(receipt.changed_files, ("pkg/format_ops.py", "pkg/math_ops.py"))
        self.assertEqual(receipt.returncode, 0)
        self.assertEqual(receipt.tests_run, 1)

        serialized = json.dumps(receipt.as_dict(), sort_keys=True)
        self.assertNotIn("return a + b", serialized)
        self.assertNotIn("diff --git", serialized)
        self.assertNotIn("test_add_and_label", serialized)
        self.assertNotIn("Ran 1 test", serialized)

    def test_two_file_patch_red_raises_test_failure(self):
        before = snapshot(self.repo)
        plan = acc.preview(self.revision, self.red_patch, self.allowlist, timeout=30)
        with self.assertRaises(acc.TestFailureError) as caught:
            acc.verify(
                self.repo,
                self.revision,
                self.red_patch,
                self.allowlist,
                approval_digest=plan.digest,
                approve_tests=True,
                timeout=30,
            )
        self.assertEqual(snapshot(self.repo), before)
        self.assertNotEqual(caught.exception.returncode, 0)
        self.assertEqual(len(caught.exception.results_sha256), 64)

    def test_zero_tests_is_never_green(self):
        empty_tests_rev = commit(
            self.repo,
            {
                "tests/test_pkg.py": b"# no test cases here\n",
            },
        )
        patch_text = make_patch(
            self.repo,
            empty_tests_rev,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )
        plan = acc.preview(empty_tests_rev, patch_text, self.allowlist, timeout=30)
        with self.assertRaises(acc.TestFailureError) as caught:
            acc.verify(
                self.repo,
                empty_tests_rev,
                patch_text,
                self.allowlist,
                approval_digest=plan.digest,
                approve_tests=True,
                timeout=30,
            )
        self.assertEqual(caught.exception.tests_run, 0)

    def test_forged_stderr_with_early_sys_exit_zero_is_rejected(self):
        forged_rev = commit(
            self.repo,
            {
                "tests/test_pkg.py": (
                    b"import sys\n"
                    b"sys.stderr.write('Ran 99 tests in 0.001s\\n\\nOK\\n')\n"
                    b"sys.exit(0)\n"
                ),
            },
        )
        patch_text = make_patch(
            self.repo,
            forged_rev,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )
        plan = acc.preview(forged_rev, patch_text, self.allowlist, timeout=30)
        with self.assertRaises(acc.TestFailureError) as caught:
            acc.verify(
                self.repo,
                forged_rev,
                patch_text,
                self.allowlist,
                approval_digest=plan.digest,
                approve_tests=True,
                timeout=30,
            )
        self.assertEqual(caught.exception.returncode, 1)
        self.assertNotEqual(caught.exception.tests_run, 99)
        self.assertEqual(caught.exception.tests_run, 1)
        self.assertEqual(len(caught.exception.results_sha256), 64)

    def test_early_os_exit_zero_inside_test_is_rejected(self):
        early_exit_rev = commit(
            self.repo,
            {
                "tests/test_pkg.py": (
                    b"import os, sys, unittest\n\n"
                    b"class EarlyExitTests(unittest.TestCase):\n"
                    b"    def test_exits_early(self):\n"
                    b"        sys.stderr.write('Ran 1 test in 0.001s\\n\\nOK\\n')\n"
                    b"        sys.stderr.flush()\n"
                    b"        os._exit(0)\n"
                ),
            },
        )
        patch_text = make_patch(
            self.repo,
            early_exit_rev,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )
        plan = acc.preview(early_exit_rev, patch_text, self.allowlist, timeout=30)
        with self.assertRaises(acc.TestFailureError) as caught:
            acc.verify(
                self.repo,
                early_exit_rev,
                patch_text,
                self.allowlist,
                approval_digest=plan.digest,
                approve_tests=True,
                timeout=30,
            )
        self.assertEqual(caught.exception.tests_run, 0)

    def test_all_skipped_tests_is_rejected(self):
        skipped_rev = commit(
            self.repo,
            {
                "tests/test_pkg.py": (
                    b"import unittest\n\n"
                    b"class SkippedTests(unittest.TestCase):\n"
                    b"    @unittest.skip('skipped')\n"
                    b"    def test_skipped(self):\n"
                    b"        self.fail('should not run')\n"
                ),
            },
        )
        patch_text = make_patch(
            self.repo,
            skipped_rev,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
        )
        plan = acc.preview(skipped_rev, patch_text, self.allowlist, timeout=30)
        with self.assertRaises(acc.TestFailureError):
            acc.verify(
                self.repo,
                skipped_rev,
                patch_text,
                self.allowlist,
                approval_digest=plan.digest,
                approve_tests=True,
                timeout=30,
            )


class ApprovalTests(AcceptanceCase):
    def test_wrong_digest_and_missing_explicit_approval_are_refused(self):
        plan = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        with mock.patch.object(acc.ws, "workspace") as opened:
            with self.assertRaises(acc.ApprovalError):
                acc.verify(
                    self.repo,
                    self.revision,
                    self.green_patch,
                    self.allowlist,
                    approval_digest="0" * 64,
                    approve_tests=True,
                    timeout=30,
                )
            with self.assertRaises(acc.ApprovalError):
                acc.verify(
                    self.repo,
                    self.revision,
                    self.green_patch,
                    self.allowlist,
                    approval_digest=plan.digest,
                    approve_tests=False,
                    timeout=30,
                )
            with self.assertRaises(acc.ApprovalError):
                acc.verify(
                    self.repo,
                    self.revision,
                    self.green_patch,
                    self.allowlist,
                    approval_digest=plan.digest,
                    approve_tests=True,
                    timeout=60,  # timeout mismatch invalidates digest
                )
            opened.assert_not_called()


class ValidationTests(AcceptanceCase):
    def test_extra_file_outside_allowlist_is_rejected(self):
        extra_patch = make_patch(
            self.repo,
            self.revision,
            {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/extra.py": "VALUE = 2\n",
            },
        )
        with self.assertRaises(acc.PatchValidationError):
            acc.preview(self.revision, extra_patch, self.allowlist)

    def test_changed_test_files_and_sensitive_paths_are_rejected(self):
        bad_allowlists = (
            ("tests/test_pkg.py",),
            ("pkg/test_helper.py",),
            ("pkg/helper_test.py",),
            ("pkg/conftest.py",),
            (".env",),
            (".github/workflows/ci.yml",),
            (".git/config",),
            ("pyproject.toml",),
            ("../escape.py",),
            ("/etc/passwd",),
        )
        for bad in bad_allowlists:
            with self.subTest(allowlist=bad), self.assertRaises(acc.PatchValidationError):
                acc.preview(self.revision, self.green_patch, bad)

    def test_file_creation_deletion_mode_symlink_and_binary_patches_are_rejected(self):
        bad_patches = (
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\nnew file mode 100644\n--- /dev/null\n+++ b/pkg/math_ops.py\n@@ -0,0 +1 @@\n+x\n",
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\ndeleted file mode 100644\n--- a/pkg/math_ops.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\nold mode 100644\nnew mode 100755\n--- a/pkg/math_ops.py\n+++ b/pkg/math_ops.py\n@@ -1 +1 @@\n-a\n+b\n",
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\nnew file mode 120000\n--- /dev/null\n+++ b/pkg/math_ops.py\n@@ -0,0 +1 @@\n+link\n",
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\nGIT binary patch\nliteral 0\n",
        )
        for bad in bad_patches:
            with self.subTest(patch=bad[:40]), self.assertRaises(acc.PatchValidationError):
                acc.preview(self.revision, bad, self.allowlist)


class EnvironmentAndCLITests(AcceptanceCase):
    def test_unittest_runs_without_shell_with_temp_home_and_no_credentials(self):
        plan = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=25)
        real_run = subprocess.run
        recorded = []

        def spy(command, **kwargs):
            recorded.append((command, kwargs))
            return real_run(command, **kwargs)

        leaked = {"HOME": "/should/not/leak", "AWS_SECRET_ACCESS_KEY": "secret", "GITHUB_TOKEN": "tok"}
        with mock.patch.dict(os.environ, leaked):
            with mock.patch.object(acc.subprocess, "run", side_effect=spy):
                acc.verify(
                    self.repo,
                    self.revision,
                    self.green_patch,
                    self.allowlist,
                    approval_digest=plan.digest,
                    approve_tests=True,
                    timeout=25,
                )

        git_program = shutil.which("git")
        expected_git_subcommands = {
            "clone",
            "remote",
            "cat-file",
            "ls-tree",
            "checkout",
            "rev-parse",
            "ls-files",
            "apply",
            "diff",
            "status",
        }
        git_calls = []
        unittest_calls = []
        other_calls = []
        for command, kwargs in recorded:
            self.assertIsInstance(command, list)
            self.assertFalse(kwargs.get("shell"))
            if command and command[0] == git_program:
                git_calls.append((command, kwargs))
            elif command and command[0] == sys.executable:
                unittest_calls.append((command, kwargs))
            else:
                other_calls.append((command, kwargs))

        self.assertEqual(other_calls, [])
        self.assertGreaterEqual(len(git_calls), 1)
        for command, kwargs in git_calls:
            # Skip git binary and leading -c key=val config pairs
            idx = 1
            while idx + 1 < len(command) and command[idx] == "-c":
                idx += 2
            self.assertLess(idx, len(command))
            self.assertIn(command[idx], expected_git_subcommands)
            git_env = kwargs["env"]
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", git_env)
            self.assertNotIn("GITHUB_TOKEN", git_env)

        self.assertEqual(len(unittest_calls), 1)
        command, kwargs = unittest_calls[0]
        self.assertEqual(command[:4], [sys.executable, "-I", "-B", "-c"])
        self.assertEqual(len(command), 7)
        self.assertEqual(kwargs.get("timeout"), 25)
        self.assertEqual(len(kwargs.get("pass_fds", ())), 1)
        env = kwargs["env"]
        self.assertNotEqual(env["HOME"], "/should/not/leak")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_cli_preview_and_verify(self):
        patch_file = self.base / "candidate.patch"
        patch_file.write_text(self.green_patch, encoding="utf-8")

        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = acc.main([
                "preview",
                "--revision", self.revision,
                "--patch", str(patch_file),
                "--allow", "pkg/math_ops.py",
                "--allow", "pkg/format_ops.py",
            ])
        self.assertEqual(code, 0)
        preview_data = json.loads(out.getvalue())
        self.assertEqual(len(preview_data["digest"]), 64)

        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = acc.main([
                "verify",
                "--repo", str(self.repo),
                "--revision", self.revision,
                "--patch", str(patch_file),
                "--allow", "pkg/math_ops.py",
                "--allow", "pkg/format_ops.py",
                "--approval-digest", preview_data["digest"],
                "--approve-tests",
            ])
        self.assertEqual(code, 0)
        receipt_data = json.loads(out.getvalue())
        self.assertEqual(receipt_data["status"], "passed")
        self.assertEqual(receipt_data["digest"], preview_data["digest"])


if __name__ == "__main__":
    unittest.main()
