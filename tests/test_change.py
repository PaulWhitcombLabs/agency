"""End-to-end synthetic tests for agency.change paired workflow."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agency import acceptance, bundle, change, providers, workspace


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    }
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _make_repo(base: Path) -> tuple[Path, str]:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--template=")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    files = {
        "pkg/__init__.py": "",
        "pkg/math_ops.py": "def add(a, b):\n    return a - b\n",
        "pkg/format_ops.py": "def label(value):\n    return f'bad:{value}'\n",
        "tests/__init__.py": "",
        "tests/test_pkg.py": (
            "import unittest\n"
            "from pkg.math_ops import add\n"
            "from pkg.format_ops import label\n\n"
            "class PkgTests(unittest.TestCase):\n"
            "    def test_add_and_label(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "        self.assertEqual(label(5), 'ok:5')\n"
        ),
    }
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "initial fixture")
    revision = _git(repo, "rev-parse", "HEAD")
    return repo, revision


def _repo_snapshot(repo: Path) -> tuple[str, str, str]:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "for-each-ref"),
        _git(repo, "status", "--porcelain"),
    )


def _extract_patch_sha256(prompt: str) -> str:
    match = re.search(r"^patch_sha256:\s*([0-9a-f]{64})$", prompt, re.MULTILINE)
    if not match:
        raise AssertionError("patch_sha256 not found in review prompt")
    return match.group(1)


def _forbidden_model(_prompt: str) -> str:
    raise AssertionError("offline test must not call model here")


def _make_signoff(
    phase1: dict[str, object],
    *,
    generation: str = "gen-1",
    author: str = "author-a",
    reviewer: str = "reviewer-b",
    applied_files_sha256: str | None = None,
    approval_digest: str | None = None,
    patch_sha256: str | None = None,
    receipt: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a signoff; pass the actual ``receipt`` to bind it to a completed test run."""
    signoff: dict[str, object] = {
        "kind": "post_test_signoff",
        "decision": "accept",
        "author": author,
        "provider": reviewer,
        "revision": phase1["revision"],
        "generation": generation,
        "patch_sha256": patch_sha256 or phase1["reviewed_patch_sha256"],
        "applied_files_sha256": applied_files_sha256 or phase1["expected_applied_files_sha256"],
        "approval_digest": approval_digest or phase1["approval_digest"],
        "reason": "Independent post-test evidence signoff",
    }
    if receipt is not None:
        signoff["tests_sha256"] = receipt["tests_sha256"]
        signoff["results_sha256"] = receipt["results_sha256"]
    return signoff


def _no_test_execution(reason: str):
    return mock.patch.object(
        acceptance,
        "verify",
        side_effect=AssertionError(f"acceptance.verify must not run {reason}"),
    )


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


class ChangeHelperContractTests(unittest.TestCase):
    """Pin the file helper contracts that must survive reuse of shared helpers."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()

    def test_patch_read_failures_raise_change_approval_error(self) -> None:
        missing = self.base / "missing.patch"
        with self.assertRaisesRegex(change.ChangeApprovalError, "must be a pathlib.Path"):
            change._read_patch_text(str(missing))
        with self.assertRaisesRegex(change.ChangeApprovalError, "could not read patch file"):
            change._read_patch_text(missing)

        binary = self.base / "binary.patch"
        binary.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(change.ChangeApprovalError, "not valid UTF-8"):
            change._read_patch_text(binary)

        text = self.base / "text.patch"
        text.write_bytes("caf\u00e9\n".encode("utf-8"))
        self.assertEqual(change._read_patch_text(text), "caf\u00e9\n")
        with mock.patch.object(acceptance, "MAX_PATCH_BYTES", 4):
            with self.assertRaisesRegex(change.ChangeApprovalError, "exceeds size limit"):
                change._read_patch_text(text)

    def test_saved_record_is_exclusive_owner_only_and_never_overwritten(self) -> None:
        out = self.base / "record.json"
        change._write_new_json(out, {"b": 1, "a": "caf\u00e9"})
        expected = b'{\n  "a": "caf\\u00e9",\n  "b": 1\n}\n'
        self.assertEqual(out.read_bytes(), expected)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

        with self.assertRaisesRegex(change.ChangeError, "receipt_output path already exists"):
            change._write_new_json(out, {}, "receipt_output")
        self.assertEqual(out.read_bytes(), expected)

        with self.assertRaisesRegex(change.ChangeError, "could not create review_output file"):
            change._write_new_json(self.base / "absent" / "record.json", {})

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are required")
    def test_saved_record_refuses_dangling_symlink(self) -> None:
        target = self.base / "target.json"
        link = self.base / "link.json"
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("symlinks are not permitted here")
        with self.assertRaises(change.ChangeError):
            change._write_new_json(link, {})
        self.assertFalse(target.exists())


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class ChangeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(
            bundle.providers,
            "run_model",
            side_effect=AssertionError("live provider model must never be called in unit tests"),
        )
        self.run_model_mock = patcher.start()
        self.addCleanup(patcher.stop)

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo, self.revision = _make_repo(self.base)
        self.files = ["pkg/math_ops.py", "pkg/format_ops.py"]

    def _green_author(self, _prompt: str) -> str:
        return json.dumps({
            "replacements": {
                "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
            "summary": "Fix add and label in two files",
        })

    def _red_author(self, _prompt: str) -> str:
        return json.dumps({
            "replacements": {
                "pkg/math_ops.py": "def add(a, b):\n    return a * b\n",
                "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
            },
            "summary": "Still broken add implementation",
        })

    def _accepting_reviewer(self, prompt: str) -> str:
        sha = _extract_patch_sha256(prompt)
        return json.dumps({
            "decision": "accept",
            "sha256": sha,
            "reason": "Two-file patch matches request",
        })

    def _review(self, name: str, *, author_model=None, with_record: bool = False):
        """Phase 1 with offline stubs; returns (patch path, review record path or None, result)."""
        patch_out = self.base / f"{name}.patch"
        review_out = self.base / f"{name}_review.json" if with_record else None
        phase1 = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=self.files,
            request="Fix add and label",
            provider="author-a",
            reviewer="reviewer-b",
            patch_output=patch_out,
            review_output=review_out,
            approve_review=True,
            author_model=author_model or self._green_author,
            reviewer_model=self._accepting_reviewer,
        )
        self.assertEqual(phase1["status"], "reviewed")
        return patch_out, review_out, phase1

    def _run_tests(self, patch_out: Path, phase1: dict, **overrides):
        """Phase 2 (API): one acceptance run producing a test receipt record."""
        kwargs = dict(
            repo=self.repo,
            revision=self.revision,
            patch_path=patch_out,
            allowlist=self.files,
            reviewed_patch_sha256=phase1["reviewed_patch_sha256"],
            expected_applied_files_sha256=phase1["expected_applied_files_sha256"],
            approval_digest=phase1["approval_digest"],
            approve_tests=True,
            generation="gen-1",
            author="author-a",
            reviewer="reviewer-b",
            pre_test_review=phase1["review"],
        )
        kwargs.update(overrides)
        return change.verify_change(**kwargs)

    def _finalize(self, phase1: dict, test_receipt, signoff, **overrides):
        """Phase 3 (API): bind signoff to the receipt and run the gate without executing tests."""
        kwargs = dict(
            test_receipt=test_receipt,
            revision=self.revision,
            reviewed_patch_sha256=phase1["reviewed_patch_sha256"],
            expected_applied_files_sha256=phase1["expected_applied_files_sha256"],
            approval_digest=phase1["approval_digest"],
            generation="gen-1",
            author="author-a",
            reviewer="reviewer-b",
            active_reviewers=["reviewer-b"],
            pre_test_review=phase1["review"],
            review_result=signoff,
            tests_completed_at=100,
            review_dispatched_at=110,
            review_decided_at=120,
        )
        kwargs.update(overrides)
        return change.finalize_change(**kwargs)

    def _verify_cli_args(self, phase1: dict, patch_out: Path, review_out: Path, receipt_out: Path) -> list[str]:
        return [
            "verify",
            "--repo", str(self.repo),
            "--revision", self.revision,
            "--patch", str(patch_out),
            "--allow", "pkg/math_ops.py",
            "--allow", "pkg/format_ops.py",
            "--reviewed-patch-sha256", phase1["reviewed_patch_sha256"],
            "--approval-digest", phase1["approval_digest"],
            "--approve-tests",
            "--generation", "gen-1",
            "--author", "author-a",
            "--reviewer", "reviewer-b",
            "--review-record", str(review_out),
            "--receipt-output", str(receipt_out),
        ]

    def _finalize_cli_args(self, phase1: dict, review_out: Path, receipt_out: Path, signoff_out: Path) -> list[str]:
        return [
            "finalize",
            "--revision", self.revision,
            "--reviewed-patch-sha256", phase1["reviewed_patch_sha256"],
            "--approval-digest", phase1["approval_digest"],
            "--generation", "gen-1",
            "--author", "author-a",
            "--reviewer", "reviewer-b",
            "--active-reviewer", "reviewer-b",
            "--review-record", str(review_out),
            "--receipt-record", str(receipt_out),
            "--signoff-record", str(signoff_out),
            "--tests-completed-at", "100",
            "--review-dispatched-at", "110",
            "--review-decided-at", "120",
        ]

    def _main(self, argv: list[str]) -> tuple[int, str, str]:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = change.main(argv)
        return code, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_preview_default_makes_no_calls_or_writes(self) -> None:
        patch_out = self.base / "preview.patch"
        review_out = self.base / "review.json"
        before = _repo_snapshot(self.repo)

        result = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=self.files,
            request="Fix add and label",
            provider="author-a",
            reviewer="reviewer-b",
            patch_output=patch_out,
            review_output=review_out,
            approve_review=False,
            author_model=_forbidden_model,
            reviewer_model=_forbidden_model,
        )

        self.assertEqual(result["status"], "preview")
        self.assertFalse(result["approved"])
        self.assertEqual(result["generation"], "gen-1")
        self.assertIsNone(result["expected_applied_files_sha256"])
        self.assertFalse(patch_out.exists())
        self.assertFalse(review_out.exists())
        self.assertEqual(_repo_snapshot(self.repo), before)

    def _preview_cli_args(
        self,
        patch_out: Path,
        *extra: str,
        files: list[str] | None = None,
        repo: Path | None = None,
    ) -> list[str]:
        args = [
            "preview",
            "--repo", str(repo or self.repo),
            "--revision", self.revision,
            "--generation", "gen-1",
            "--request", "Fix add and label",
            "--provider", "author-a",
            "--reviewer", "reviewer-b",
            "--patch-output", str(patch_out),
        ]
        for file_path in files or self.files:
            args += ["--file", file_path]
        return args + list(extra)

    def _assert_cli_error(self, code: int, stdout: str, stderr: str) -> str:
        """A refused CLI run prints exactly one JSON error object and no traceback."""
        self.assertEqual(code, 2, stderr)
        self.assertEqual(stdout, "")
        self.assertNotIn("Traceback", stderr)
        payload = json.loads(stderr)
        self.assertEqual(set(payload), {"status", "error"})
        self.assertEqual(payload["status"], "error")
        return payload["error"]

    def test_preview_rejects_invalid_acceptance_inputs_before_any_call_read_or_write(self) -> None:
        """Inputs acceptance would refuse later must fail before bundle spends anything."""
        before = _repo_snapshot(self.repo)
        cases = (
            ("test file target", ["pkg/math_ops.py", "tests/test_pkg.py"], acceptance.DEFAULT_TIMEOUT_SECONDS),
            ("sensitive target", ["pkg/math_ops.py", "setup.py"], acceptance.DEFAULT_TIMEOUT_SECONDS),
            ("zero test_timeout", self.files, 0),
            ("oversized test_timeout", self.files, acceptance.MAX_TIMEOUT_SECONDS + 1),
            ("boolean test_timeout", self.files, True),
        )
        no_reads = mock.patch.object(
            workspace,
            "workspace",
            side_effect=AssertionError("no workspace may be created for inputs acceptance refuses"),
        )
        with no_reads:
            for approve in (False, True):
                for label, files, test_timeout in cases:
                    with self.subTest(approve_review=approve, case=label):
                        patch_out = self.base / "refused.patch"
                        review_out = self.base / "refused_review.json"
                        with self.assertRaises(acceptance.PatchValidationError):
                            change.preview_change(
                                repo=self.repo,
                                revision=self.revision,
                                generation="gen-1",
                                file_paths=files,
                                request="Fix add and label",
                                provider="author-a",
                                reviewer="reviewer-b",
                                patch_output=patch_out,
                                review_output=review_out,
                                approve_review=approve,
                                test_timeout=test_timeout,
                                author_model=_forbidden_model,
                                reviewer_model=_forbidden_model,
                            )
                        self.assertFalse(patch_out.exists())
                        self.assertFalse(review_out.exists())

            # CLI: same refusals, exit 2 with a JSON error and nothing saved.
            for extra, files in (
                (("--approve-review",), ["pkg/math_ops.py", "tests/test_pkg.py"]),
                ((), ["pkg/math_ops.py", "tests/test_pkg.py"]),
                (("--approve-review", "--test-timeout", "0"), self.files),
                (("--test-timeout", "0"), self.files),
            ):
                with self.subTest(cli_extra=extra, files=files):
                    patch_out = self.base / "refused_cli.patch"
                    code, stdout, stderr = self._main(self._preview_cli_args(patch_out, *extra, files=files))
                    self._assert_cli_error(code, stdout, stderr)
                    self.assertFalse(patch_out.exists())

        self.run_model_mock.assert_not_called()
        self.assertEqual(_repo_snapshot(self.repo), before)

    def test_preview_accepts_valid_targets_and_boundary_test_timeout(self) -> None:
        """The early check must not narrow what acceptance already allows."""
        patch_out = self.base / "boundary.patch"
        result = change.preview_change(
            repo=self.repo,
            revision=self.revision,
            generation="gen-1",
            file_paths=self.files,
            request="Fix add and label",
            provider="author-a",
            reviewer="reviewer-b",
            patch_output=patch_out,
            approve_review=True,
            test_timeout=acceptance.MAX_TIMEOUT_SECONDS,
            author_model=self._green_author,
            reviewer_model=self._accepting_reviewer,
        )
        self.assertEqual(result["status"], "reviewed")
        self.assertTrue(patch_out.is_file())
        self.assertEqual(result["acceptance_preview"]["timeout"], acceptance.MAX_TIMEOUT_SECONDS)
        self.assertEqual(result["acceptance_preview"]["allowlist"], sorted(self.files))

        # CLI: an unapproved preview of valid inputs still succeeds without calls or writes.
        cli_patch = self.base / "boundary_cli.patch"
        code, stdout, stderr = self._main(self._preview_cli_args(cli_patch, "--test-timeout", "1"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "preview")
        self.assertFalse(cli_patch.exists())
        self.run_model_mock.assert_not_called()

    def test_cli_reports_provider_failure_without_traceback_or_raw_provider_data(self) -> None:
        patch_out = self.base / "provider_fail.patch"
        argv = self._preview_cli_args(patch_out, "--approve-review")

        # The provider layer refuses: its already-sanitized message is reported as JSON.
        self.run_model_mock.side_effect = providers.ProviderError("author-a exited with status 1")
        code, stdout, stderr = self._main(argv)
        self.assertEqual(self._assert_cli_error(code, stdout, stderr), "author-a exited with status 1")
        self.assertFalse(patch_out.exists())

        # The provider answers with unusable raw text: none of it reaches the CLI output.
        marker = "RAW-PROVIDER-REPLY-MARKER"
        self.run_model_mock.side_effect = None
        self.run_model_mock.return_value = f"{marker} this is not JSON"
        code, stdout, stderr = self._main(argv)
        self._assert_cli_error(code, stdout, stderr)
        self.assertNotIn(marker, stdout + stderr)
        self.assertFalse(patch_out.exists())

    def test_cli_reports_workspace_failure_without_traceback(self) -> None:
        not_a_repo = self.base / "not_a_repo"
        not_a_repo.mkdir()
        patch_out = self.base / "workspace_fail.patch"

        code, stdout, stderr = self._main(
            self._preview_cli_args(patch_out, "--approve-review", repo=not_a_repo)
        )

        self.assertIn("repository must be a local directory", self._assert_cli_error(code, stdout, stderr))
        self.assertFalse(patch_out.exists())
        self.run_model_mock.assert_not_called()

    def _candidates(self) -> dict[str, Path]:
        """Write operator-reviewed full-file candidates outside the repository."""
        folder = self.base / "candidates"
        folder.mkdir()
        contents = json.loads(self._green_author(""))["replacements"]
        candidates = {}
        for file_path, text in contents.items():
            candidates[file_path] = folder / Path(file_path).name
            candidates[file_path].write_text(text, encoding="utf-8")
        return candidates

    @staticmethod
    def _replacement_args(candidates: dict[str, Path]) -> list[str]:
        args: list[str] = []
        for file_path, path in candidates.items():
            args += ["--replacement", f"{file_path}={path}"]
        return args

    def test_cli_replacement_preview_makes_no_calls_reads_or_writes(self) -> None:
        candidates = self._candidates()
        patch_out = self.base / "candidate_preview.patch"
        review_out = self.base / "candidate_preview.json"
        before = _repo_snapshot(self.repo)

        with mock.patch.object(
            workspace, "workspace", side_effect=AssertionError("preview must not create a workspace")
        ), mock.patch.object(
            bundle.develop,
            "_read_candidate_replacement",
            side_effect=AssertionError("preview must not read candidates"),
        ):
            code, stdout, stderr = self._main(self._preview_cli_args(
                patch_out, "--review-output", str(review_out), *self._replacement_args(candidates)
            ))

        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "preview")
        self.assertFalse(result["approved"])
        self.assertEqual(
            result["bundle"]["replacements"],
            {file_path: str(path) for file_path, path in candidates.items()},
        )
        self.run_model_mock.assert_not_called()
        self.assertFalse(patch_out.exists())
        self.assertFalse(review_out.exists())
        self.assertEqual(_repo_snapshot(self.repo), before)

    def test_cli_approved_replacement_review_calls_only_the_reviewer(self) -> None:
        candidates = self._candidates()
        contents = {path: path.read_bytes() for path in candidates.values()}
        patch_out = self.base / "candidate.patch"
        review_out = self.base / "candidate.json"
        before = _repo_snapshot(self.repo)
        self.run_model_mock.side_effect = (
            lambda _provider, prompt, **_kwargs: self._accepting_reviewer(prompt)
        )

        with _no_test_execution("during candidate review"):
            code, stdout, stderr = self._main(self._preview_cli_args(
                patch_out,
                "--review-output", str(review_out),
                "--approve-review",
                *self._replacement_args(candidates),
            ))

        self.assertEqual(code, 0, stderr)
        self.assertEqual([call.args[0] for call in self.run_model_mock.call_args_list], ["reviewer-b"])
        result = json.loads(stdout)
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["author"], "author-a")
        self.assertEqual(
            result["bundle"]["replacement_sha256"],
            {fp: hashlib.sha256(contents[path]).hexdigest() for fp, path in candidates.items()},
        )
        self.assertEqual(
            result["reviewed_patch_sha256"], hashlib.sha256(patch_out.read_bytes()).hexdigest()
        )
        record = json.loads(review_out.read_text(encoding="utf-8"))
        self.assertEqual(record["kind"], "pre_test_review")
        self.assertEqual(record["reviewed_patch_sha256"], result["reviewed_patch_sha256"])
        self.assertEqual({path: path.read_bytes() for path in contents}, contents)
        self.assertEqual(_repo_snapshot(self.repo), before)

    def _assert_replacements_refused(self, specs: list[str], message: str, *, approve: bool) -> None:
        patch_out = self.base / "refused_candidate.patch"
        review_out = self.base / "refused_candidate.json"
        before = _repo_snapshot(self.repo)
        extra = ["--review-output", str(review_out)]
        for spec in specs:
            extra += ["--replacement", spec]
        if approve:
            extra.append("--approve-review")

        code, stdout, stderr = self._main(self._preview_cli_args(patch_out, *extra))

        self.assertIn(message, self._assert_cli_error(code, stdout, stderr))
        self.run_model_mock.assert_not_called()
        self.assertFalse(patch_out.exists())
        self.assertFalse(review_out.exists())
        self.assertEqual(_repo_snapshot(self.repo), before)

    def test_cli_refuses_malformed_or_mismatched_replacements_without_effects(self) -> None:
        candidates = self._candidates()
        math_spec, format_spec = self._replacement_args(candidates)[1::2]
        cases = (
            ("no separator", ["pkg/math_ops.py", format_spec], "FILE=PATH"),
            ("empty file", ["=candidate.py", format_spec], "non-empty FILE=PATH"),
            ("empty path", ["pkg/math_ops.py=", format_spec], "non-empty FILE=PATH"),
            ("duplicate file", [math_spec, math_spec, format_spec], "duplicate file path"),
            ("file without candidate", [math_spec], "must exactly match"),
            ("undeclared file", [math_spec, format_spec, "pkg/__init__.py=extra.py"], "must exactly match"),
        )
        for approve in (False, True):
            for label, specs, message in cases:
                with self.subTest(approve_review=approve, case=label):
                    self._assert_replacements_refused(specs, message, approve=approve)

    def test_cli_refuses_missing_replacement_file_without_effects(self) -> None:
        candidates = self._candidates()
        candidates["pkg/format_ops.py"].unlink()
        self._assert_replacements_refused(
            self._replacement_args(candidates)[1::2], "could not be inspected", approve=True
        )

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are required")
    def test_cli_refuses_symlinked_replacement_without_effects(self) -> None:
        candidates = self._candidates()
        link = self.base / "linked_candidate.py"
        try:
            os.symlink(candidates["pkg/format_ops.py"], link)
        except OSError:
            self.skipTest("symlinks are not permitted here")
        candidates["pkg/format_ops.py"] = link
        self._assert_replacements_refused(
            self._replacement_args(candidates)[1::2], "not a symlink", approve=True
        )

    def test_end_to_end_red_before_green_after_two_files_and_cli(self) -> None:
        before = _repo_snapshot(self.repo)

        # Confirm baseline revision is red in a real disposable clone.
        with workspace.workspace(self.repo, self.revision) as clone_root:
            baseline = subprocess.run(
                [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=clone_root,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertNotEqual(baseline.returncode, 0)

        # Phase 1: Preview & independent pre-test patch review with offline stubs.
        patch_out, review_out, phase1 = self._review("green", with_record=True)
        self.assertTrue(patch_out.is_file())
        self.assertTrue(review_out.is_file())
        reviewed_sha = phase1["reviewed_patch_sha256"]
        expected_applied_sha = phase1["expected_applied_files_sha256"]
        approval_digest = phase1["approval_digest"]
        self.assertEqual(
            reviewed_sha,
            hashlib.sha256(patch_out.read_bytes()).hexdigest(),
        )
        self.assertRegex(expected_applied_sha, r"^[0-9a-f]{64}$")
        self.assertEqual(
            phase1["acceptance_preview"]["patched_files"],
            ["pkg/format_ops.py", "pkg/math_ops.py"],
        )

        # Phase 2 (Python API): exact approval -> real workspace clone -> unittest, exactly once.
        api_receipt_out = self.base / "green_api_receipt.json"
        with mock.patch.object(acceptance, "verify", wraps=acceptance.verify) as verify_spy:
            phase2 = self._run_tests(patch_out, phase1, receipt_output=api_receipt_out)
        self.assertEqual(verify_spy.call_count, 1)

        self.assertEqual(phase2["kind"], "test_receipt")
        self.assertEqual(phase2["status"], "tests_passed")
        self.assertNotIn("review", phase2)
        self.assertNotIn("gate_errors", phase2)
        self.assertEqual(phase2["revision"], self.revision)
        self.assertEqual(phase2["reviewed_patch_sha256"], reviewed_sha)
        self.assertEqual(phase2["expected_applied_files_sha256"], expected_applied_sha)
        receipt = phase2["receipt"]
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["revision"], self.revision)
        self.assertEqual(receipt["actual_diff_sha256"], reviewed_sha)
        self.assertEqual(receipt["applied_files_sha256"], expected_applied_sha)
        self.assertEqual(receipt["digest"], approval_digest)
        self.assertEqual(receipt["changed_files"], ["pkg/format_ops.py", "pkg/math_ops.py"])
        self.assertGreater(receipt["tests_run"], 0)
        self.assertEqual(receipt["returncode"], 0)
        saved_receipt = json.loads(api_receipt_out.read_text(encoding="utf-8"))
        self.assertEqual(saved_receipt["kind"], "test_receipt")
        self.assertEqual(saved_receipt["receipt"], receipt)

        # Phase 3 (Python API): signoff written after the run, bound to the actual receipt.
        signoff = _make_signoff(phase1, receipt=receipt)
        with _no_test_execution("during finalize"):
            phase3 = self._finalize(
                phase1,
                phase2,
                signoff,
                active_reviewers=["reviewer-b", "reviewer-c"],
            )
            from_saved = self._finalize(phase1, saved_receipt, signoff)
        self.assertEqual(phase3["status"], "passed")
        self.assertEqual(phase3["gate_errors"], [])
        self.assertEqual(phase3["receipt"], receipt)
        self.assertEqual(phase3["review"], signoff)
        self.assertEqual(from_saved["status"], "passed")

        # Phase 2 (CLI): verify writes its own receipt record from a separate run.
        cli_receipt_out = self.base / "green_cli_receipt.json"
        code, stdout, stderr = self._main(
            self._verify_cli_args(phase1, patch_out, review_out, cli_receipt_out)
        )
        self.assertEqual(code, 0, stderr)
        cli_phase2 = json.loads(stdout)
        self.assertEqual(cli_phase2["status"], "tests_passed")
        cli_record = json.loads(cli_receipt_out.read_text(encoding="utf-8"))
        self.assertEqual(cli_record["receipt"], cli_phase2["receipt"])
        self.assertEqual(cli_record["receipt"]["actual_diff_sha256"], reviewed_sha)
        self.assertEqual(cli_record["receipt"]["applied_files_sha256"], expected_applied_sha)

        # Phase 3 (CLI): finalize with a signoff bound to the CLI run's receipt, no re-execution.
        signoff_out = self.base / "green_signoff.json"
        _write_json(signoff_out, _make_signoff(phase1, receipt=cli_record["receipt"]))
        with _no_test_execution("during CLI finalize"):
            code, stdout, stderr = self._main(
                self._finalize_cli_args(phase1, review_out, cli_receipt_out, signoff_out)
            )
        self.assertEqual(code, 0, stderr)
        cli_payload = json.loads(stdout)
        self.assertEqual(cli_payload["status"], "passed")
        self.assertEqual(cli_payload["gate_errors"], [])
        self.assertEqual(cli_payload["receipt"], cli_record["receipt"])

        # Source repo must remain completely untouched.
        self.assertEqual(_repo_snapshot(self.repo), before)

    def test_regression_pre_supplied_signoff_is_refused_before_tests(self) -> None:
        """A signoff that exists before the test run must never count as a later review."""
        patch_out, review_out, phase1 = self._review("presigned", with_record=True)
        early_signoff = _make_signoff(phase1)
        signoff_out = self.base / "presigned_signoff.json"
        _write_json(signoff_out, early_signoff)
        receipt_out = self.base / "presigned_receipt.json"

        with _no_test_execution("when a signoff is supplied before tests"):
            with self.assertRaises(change.ChangeApprovalError):
                self._run_tests(patch_out, phase1, review_result=early_signoff)

            code, _stdout, stderr = self._main(
                self._verify_cli_args(phase1, patch_out, review_out, receipt_out)
                + ["--signoff-record", str(signoff_out)]
            )
            self.assertEqual(code, 2)
            self.assertIn("before tests run", stderr)
        self.assertFalse(receipt_out.exists())

        # After a real run, the same early signoff still cannot be finalized:
        # it carries no digests from the run it claims to have reviewed.
        phase2 = self._run_tests(patch_out, phase1, receipt_output=receipt_out)
        with _no_test_execution("during finalize"):
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, phase2, early_signoff)

            code, _stdout, stderr = self._main(
                self._finalize_cli_args(phase1, review_out, receipt_out, signoff_out)
            )
            self.assertEqual(code, 2)
            self.assertIn("prepared before the test receipt", stderr)

    def test_finalize_rejects_stale_or_changed_results(self) -> None:
        patch_out, review_out, phase1 = self._review("stale", with_record=True)
        receipt_out = self.base / "stale_receipt.json"

        first = self._run_tests(patch_out, phase1)
        second = self._run_tests(patch_out, phase1, receipt_output=receipt_out)
        # Each run yields its own result digest; the test-suite digest is stable.
        self.assertNotEqual(first["receipt"]["results_sha256"], second["receipt"]["results_sha256"])
        self.assertEqual(first["receipt"]["tests_sha256"], second["receipt"]["tests_sha256"])

        stale_signoff = _make_signoff(phase1, receipt=first["receipt"])
        current_signoff = _make_signoff(phase1, receipt=second["receipt"])

        with _no_test_execution("during finalize"):
            # Signoff bound to an earlier run does not cover the later receipt.
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, second, stale_signoff)

            # Signoff naming a different test-suite digest is refused.
            wrong_tests = dict(current_signoff, tests_sha256="0" * 64)
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, second, wrong_tests)

            # A receipt whose results changed after signoff is refused.
            changed = dict(second, receipt=dict(second["receipt"], results_sha256="1" * 64))
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, changed, current_signoff)

            # A receipt record for another generation is refused.
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, dict(second, generation="gen-2"), current_signoff)

            # A record that is not a test receipt is refused.
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, dict(second, kind="pre_test_review"), current_signoff)

            # CLI: stale signoff against the saved later receipt.
            signoff_out = self.base / "stale_signoff.json"
            _write_json(signoff_out, stale_signoff)
            cli_args = self._finalize_cli_args(phase1, review_out, receipt_out, signoff_out)
            code, _stdout, stderr = self._main(cli_args)
            self.assertEqual(code, 2)
            self.assertIn("stale or changed results", stderr)

            # CLI: the matching signoff for that receipt passes.
            signoff_out.write_text(json.dumps(current_signoff), encoding="utf-8")
            code, stdout, stderr = self._main(cli_args)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(json.loads(stdout)["status"], "passed")

            # CLI: receipt record edited after signoff is refused.
            saved = json.loads(receipt_out.read_text(encoding="utf-8"))
            saved["receipt"]["results_sha256"] = "1" * 64
            _write_json(receipt_out, saved)
            code, _stdout, stderr = self._main(cli_args)
            self.assertEqual(code, 2)
            self.assertIn("stale or changed results", stderr)

            # The current signoff still finalizes against the unchanged in-memory receipt.
            self.assertEqual(self._finalize(phase1, second, current_signoff)["status"], "passed")

    def test_red_patch_fails_verification(self) -> None:
        patch_out, _review_out, phase1 = self._review("red", author_model=self._red_author)
        receipt_out = self.base / "red_receipt.json"

        with self.assertRaises(acceptance.TestFailureError):
            self._run_tests(patch_out, phase1, receipt_output=receipt_out)
        self.assertFalse(receipt_out.exists())

    def test_refuses_changed_patch_after_review(self) -> None:
        patch_out, _review_out, phase1 = self._review("tampered")

        # Mutate the saved patch after review.
        original_text = patch_out.read_text(encoding="utf-8")
        patch_out.write_text(original_text + "\n", encoding="utf-8")

        with _no_test_execution("for changed patch"):
            with self.assertRaises(change.ChangeApprovalError):
                self._run_tests(patch_out, phase1)

    def test_refuses_existing_receipt_output_before_tests(self) -> None:
        patch_out, _review_out, phase1 = self._review("receipt_exists")
        receipt_out = self.base / "receipt_exists.json"
        receipt_out.write_text("{}", encoding="utf-8")

        with _no_test_execution("when receipt_output already exists"):
            with self.assertRaises(change.ChangeError):
                self._run_tests(patch_out, phase1, receipt_output=receipt_out)
        self.assertEqual(receipt_out.read_text(encoding="utf-8"), "{}")

    def test_refuses_tampered_expected_applied_files_sha256(self) -> None:
        patch_out, _review_out, phase1 = self._review("applied_tamper")
        wrong_applied_sha = "0" * 64

        phase2 = self._run_tests(
            patch_out,
            phase1,
            expected_applied_files_sha256=wrong_applied_sha,
        )
        signoff = _make_signoff(
            phase1,
            applied_files_sha256=wrong_applied_sha,
            receipt=phase2["receipt"],
        )

        with self.assertRaises(change.ChangeGateError):
            self._finalize(
                phase1,
                phase2,
                signoff,
                expected_applied_files_sha256=wrong_applied_sha,
            )

    def test_refuses_reusing_pre_test_review_as_post_test_signoff(self) -> None:
        patch_out, review_out, phase1 = self._review("reuse_review", with_record=True)
        receipt_out = self.base / "reuse_review_receipt.json"
        phase2 = self._run_tests(patch_out, phase1, receipt_output=receipt_out)

        with _no_test_execution("during finalize"):
            # API must reject reusing the pre-test review object as the post-test signoff.
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, phase2, phase1["review"])

            # API must also reject a signoff missing approval_digest.
            incomplete_signoff = _make_signoff(phase1, receipt=phase2["receipt"])
            del incomplete_signoff["approval_digest"]
            with self.assertRaises(change.ChangeApprovalError):
                self._finalize(phase1, phase2, incomplete_signoff)

            # CLI must reject passing the pre-test review file as --signoff-record.
            code, _stdout, _stderr = self._main(
                self._finalize_cli_args(phase1, review_out, receipt_out, review_out)
            )
            self.assertEqual(code, 2)

            # CLI must reject passing the receipt record file as --signoff-record.
            code, _stdout, _stderr = self._main(
                self._finalize_cli_args(phase1, review_out, receipt_out, receipt_out)
            )
            self.assertEqual(code, 2)

    def test_refuses_saved_record_tampering_in_cli(self) -> None:
        patch_out, review_out, phase1 = self._review("cli_tamper", with_record=True)
        receipt_out = self.base / "cli_tamper_receipt.json"
        base_args = self._verify_cli_args(phase1, patch_out, review_out, receipt_out)

        original_review = json.loads(review_out.read_text(encoding="utf-8"))
        with _no_test_execution("for tampered saved record"):
            for field, bad_value in (
                ("author", "other-author"),
                ("reviewer", "other-reviewer"),
                ("generation", "gen-2"),
                ("approval_digest", "f" * 64),
            ):
                tampered = dict(original_review)
                tampered[field] = bad_value
                _write_json(review_out, tampered)
                code, _stdout, _stderr = self._main(base_args)
                self.assertEqual(code, 2, f"expected refusal when review record {field} is tampered")
        self.assertFalse(receipt_out.exists())

    def test_refuses_reviewer_equals_author(self) -> None:
        patch_out = self.base / "same_actor.patch"
        with self.assertRaises(bundle.BundleError):
            change.preview_change(
                repo=self.repo,
                revision=self.revision,
                generation="gen-1",
                file_paths=self.files,
                request="Fix add and label",
                provider="same-actor",
                reviewer="same-actor",
                patch_output=patch_out,
                approve_review=False,
            )

        valid_patch, _review_out, phase1 = self._review("valid_for_actor_check")

        with _no_test_execution("when reviewer == author"):
            with self.assertRaises(change.ChangeApprovalError):
                self._run_tests(valid_patch, phase1, author="reviewer-b", reviewer="reviewer-b")

        phase2 = self._run_tests(valid_patch, phase1)
        signoff = _make_signoff(
            phase1,
            author="reviewer-b",
            reviewer="reviewer-b",
            receipt=phase2["receipt"],
        )
        with self.assertRaises(change.ChangeApprovalError):
            self._finalize(phase1, phase2, signoff, author="reviewer-b", reviewer="reviewer-b")

    def test_refuses_missing_test_approval_and_out_of_order_timestamps(self) -> None:
        patch_out, _review_out, phase1 = self._review("gate_checks")

        with _no_test_execution("without explicit test approval"):
            with self.assertRaises(change.ChangeApprovalError):
                self._run_tests(patch_out, phase1, approve_tests=False)

        phase2 = self._run_tests(patch_out, phase1)
        signoff = _make_signoff(phase1, receipt=phase2["receipt"])

        with self.assertRaises(change.ChangeGateError):
            self._finalize(
                phase1,
                phase2,
                signoff,
                tests_completed_at=200,
                review_dispatched_at=150,
                review_decided_at=160,
            )


if __name__ == "__main__":
    unittest.main()
