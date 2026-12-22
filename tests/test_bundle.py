"""Synthetic tests for agency.bundle using temporary git repos and fake models."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from agency import bundle


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _make_repo(base: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    revision = _git(repo, "rev-parse", "HEAD")
    return repo, revision


def _extract_patch_sha256(prompt: str) -> str:
    match = re.search(r"^patch_sha256:\s*([0-9a-f]{64})$", prompt, re.MULTILINE)
    if not match:
        raise AssertionError("patch_sha256 not found in review prompt")
    return match.group(1)


def _forbidden_model(_prompt: str) -> str:
    raise AssertionError("external model must not be called")


def _expected_applied_files_sha256(changed_files: dict[str, str]) -> str:
    hasher = hashlib.sha256()
    for rel in sorted(changed_files):
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(changed_files[rel].encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


class BundleTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(
            bundle.providers,
            "run_model",
            side_effect=AssertionError("live provider model must never be called in unit tests"),
        )
        self.run_model_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_preview_default_makes_no_calls_or_reads_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(
                base,
                {"a.py": "A = 1\n", "b.py": "B = 2\n"},
            )
            out = base / "preview.patch"

            result = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Increment A and B",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=False,
                author_model=_forbidden_model,
                reviewer_model=_forbidden_model,
            )

            self.assertEqual(result["status"], "preview")
            self.assertFalse(result["approved"])
            self.assertFalse(result["saved"])
            self.assertFalse(result["applied"])
            self.assertEqual(result["files"], ["a.py", "b.py"])
            self.assertEqual(result["author"], "claude")
            self.assertEqual(result["reviewer"], "neon")
            self.assertEqual(result["revision"], rev)
            self.assertFalse(out.exists())
            self.run_model_mock.assert_not_called()

    def test_approved_multi_file_author_pass_saves_whole_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            orig_a = "A = 1\n"
            orig_b = "B = 2\n"
            repo, rev = _make_repo(base, {"a.py": orig_a, "b.py": orig_b})
            out = base / "bundle.patch"
            author_calls = 0

            def fake_author(_prompt: str) -> str:
                nonlocal author_calls
                author_calls += 1
                return json.dumps({
                    "replacements": {"a.py": "A = 10\n", "b.py": "B = 20\n"},
                    "summary": "Scale A and B by 10",
                })

            def fake_reviewer(prompt: str) -> str:
                self.assertIn("a.py", prompt)
                self.assertIn("b.py", prompt)
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "Verified"})

            result = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Scale A and B by 10",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=fake_author,
                reviewer_model=fake_reviewer,
            )

            self.assertEqual(author_calls, 1)
            self.assertEqual(result["status"], "accepted")
            self.assertTrue(result["saved"])
            self.assertFalse(result["applied"])
            self.assertTrue(out.exists())

            saved_diff = out.read_text(encoding="utf-8")
            self.assertIn("a.py", saved_diff)
            self.assertIn("b.py", saved_diff)
            expected_sha = hashlib.sha256(saved_diff.encode("utf-8")).hexdigest()
            expected_rev_sha = hashlib.sha256(f"{rev}\n{saved_diff}".encode("utf-8")).hexdigest()
            expected_applied = _expected_applied_files_sha256({"a.py": "A = 10\n", "b.py": "B = 20\n"})
            self.assertEqual(result["author"], "claude")
            self.assertEqual(result["reviewer"], "neon")
            self.assertEqual(result["revision"], rev)
            self.assertEqual(result["diff_sha256"], expected_sha)
            self.assertEqual(result["revision_diff_sha256"], expected_rev_sha)
            self.assertEqual(result["applied_files_sha256"], expected_applied)
            self.assertEqual(
                result["replacement_sha256"]["a.py"],
                hashlib.sha256(b"A = 10\n").hexdigest(),
            )
            self.assertEqual(
                result["replacement_sha256"]["b.py"],
                hashlib.sha256(b"B = 20\n").hexdigest(),
            )

            # Source repository must remain untouched.
            self.assertEqual((repo / "a.py").read_text(encoding="utf-8"), orig_a)
            self.assertEqual((repo / "b.py").read_text(encoding="utf-8"), orig_b)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_approved_local_replacements_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})
            cand_a = base / "cand_a.py"
            cand_b = base / "cand_b.py"
            cand_a.write_text("A = 3\n", encoding="utf-8")
            cand_b.write_text("B = 4\n", encoding="utf-8")
            out = base / "local.patch"

            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "ok"})

            result = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Update A and B",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                replacements={"a.py": cand_a, "b.py": cand_b},
                author_model=_forbidden_model,
                reviewer_model=fake_reviewer,
            )

            self.assertEqual(result["status"], "accepted")
            self.assertTrue(result["saved"])
            self.assertTrue(out.exists())
            self.assertEqual(result["author"], "claude")
            self.assertEqual(result["provider"], "claude")
            self.assertEqual(result["reviewer"], "neon")
            self.assertEqual(result["revision"], rev)
            self.assertEqual(
                result["applied_files_sha256"],
                _expected_applied_files_sha256({"a.py": "A = 3\n", "b.py": "B = 4\n"}),
            )
            self.assertEqual(
                result["replacement_sha256"]["a.py"],
                hashlib.sha256(b"A = 3\n").hexdigest(),
            )
            self.assertEqual(
                result["replacement_sha256"]["b.py"],
                hashlib.sha256(b"B = 4\n").hexdigest(),
            )

    def test_review_rejection_and_tampered_sha_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})

            def fake_author(_prompt: str) -> str:
                return json.dumps({
                    "replacements": {"a.py": "A = 9\n", "b.py": "B = 8\n"},
                    "summary": "Change values",
                })

            # 1. Explicit reject.
            out_rej = base / "rej.patch"
            res_rej = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Change values",
                provider="claude",
                reviewer="neon",
                output=out_rej,
                approve=True,
                author_model=fake_author,
                reviewer_model=lambda p: json.dumps({
                    "decision": "reject",
                    "sha256": _extract_patch_sha256(p),
                    "reason": "Not approved",
                }),
            )
            self.assertEqual(res_rej["status"], "rejected")
            self.assertFalse(res_rej["saved"])
            self.assertFalse(out_rej.exists())

            # 2. Tampered patch SHA in reviewer reply fails closed.
            out_tamper = base / "tamper.patch"
            res_tamper = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Change values",
                provider="claude",
                reviewer="neon",
                output=out_tamper,
                approve=True,
                author_model=fake_author,
                reviewer_model=lambda _p: json.dumps({
                    "decision": "accept",
                    "sha256": "0" * 64,
                    "reason": "Wrong digest",
                }),
            )
            self.assertEqual(res_tamper["status"], "rejected")
            self.assertFalse(res_tamper["saved"])
            self.assertFalse(out_tamper.exists())

            # 3. Reviewer exception fails closed.
            out_err = base / "err.patch"

            def broken_reviewer(_prompt: str) -> str:
                raise RuntimeError("reviewer crashed")

            res_err = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Change values",
                provider="claude",
                reviewer="neon",
                output=out_err,
                approve=True,
                author_model=fake_author,
                reviewer_model=broken_reviewer,
            )
            self.assertEqual(res_err["status"], "rejected")
            self.assertFalse(res_err["saved"])
            self.assertFalse(out_err.exists())

    def test_refuses_duplicates_mismatched_sets_same_provider_and_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})

            # Duplicate file_paths.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "a.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "dup.patch",
                    approve=False,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Same provider and reviewer.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "b.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="claude",
                    output=base / "same.patch",
                    approve=False,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Existing output path.
            existing = base / "exists.patch"
            existing.write_text("keep", encoding="utf-8")
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=existing,
                    approve=False,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Mismatched local replacements keys.
            cand_a = base / "cand_a.py"
            cand_a.write_text("A = 2\n", encoding="utf-8")
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "b.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "mismatch_local.patch",
                    approve=False,
                    replacements={"a.py": cand_a},
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Missing or empty author identity even when replacements are provided.
            cand_b = base / "cand_b.py"
            cand_b.write_text("B = 3\n", encoding="utf-8")
            for bad_provider in (None, "", "   "):
                with self.assertRaises(bundle.BundleError):
                    bundle.develop_many(
                        repo=repo,
                        revision=rev,
                        file_paths=["a.py", "b.py"],
                        request="Edit",
                        provider=bad_provider,
                        reviewer="neon",
                        output=base / "no_author.patch",
                        approve=False,
                        replacements={"a.py": cand_a, "b.py": cand_b},
                        author_model=_forbidden_model,
                        reviewer_model=_forbidden_model,
                    )

            # Same provider and reviewer even when replacements are provided.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "b.py"],
                    request="Edit",
                    provider="neon",
                    reviewer="neon",
                    output=base / "same_with_rep.patch",
                    approve=False,
                    replacements={"a.py": cand_a, "b.py": cand_b},
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Mismatched author model reply keys.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "b.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "mismatch_model.patch",
                    approve=True,
                    author_model=lambda _p: json.dumps({
                        "replacements": {"a.py": "A = 2\n"},
                        "summary": "Missing b.py",
                    }),
                    reviewer_model=_forbidden_model,
                )
            self.run_model_mock.assert_not_called()

    def test_refuses_symlinks_hardlinks_unsafe_names_secrets_and_aggregate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pem_header = "".join(["-----", "BEGIN ", "PRIVATE ", "KEY", "-----"])
            big_chunk = "x" * (10 * 1024)
            repo, rev = _make_repo(
                base,
                {
                    "a.py": "A = 1\n",
                    "b.py": "B = 2\n",
                    "leak.py": f"K = '{pem_header}'\n",
                    "f1.txt": big_chunk,
                    "f2.txt": big_chunk,
                    "f3.txt": big_chunk,
                    "f4.txt": big_chunk,
                    "f5.txt": big_chunk,
                },
            )

            # Unsafe name.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=[".env"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "unsafe.patch",
                    approve=False,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Secret in source file.
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["leak.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "secret.patch",
                    approve=True,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Aggregate source size limit (5 * 10 KiB = 50 KiB > 48 KiB).
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["f1.txt", "f2.txt", "f3.txt", "f4.txt", "f5.txt"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "agg.patch",
                    approve=True,
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Symlink replacement candidate.
            real_a = base / "real_a.py"
            real_a.write_text("A = 2\n", encoding="utf-8")
            sym_a = base / "sym_a.py"
            sym_a.symlink_to(real_a)
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "sym.patch",
                    approve=True,
                    replacements={"a.py": sym_a},
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )

            # Hardlink replacement candidate.
            hard_a = base / "hard_a.py"
            os.link(real_a, hard_a)
            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py"],
                    request="Edit",
                    provider="claude",
                    reviewer="neon",
                    output=base / "hard.patch",
                    approve=True,
                    replacements={"a.py": hard_a},
                    author_model=_forbidden_model,
                    reviewer_model=_forbidden_model,
                )
            self.run_model_mock.assert_not_called()

    def test_python_static_syntax_check_rejects_errors_and_never_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})
            marker = base / "ran.txt"

            with self.assertRaises(bundle.BundleError):
                bundle.develop_many(
                    repo=repo,
                    revision=rev,
                    file_paths=["a.py", "b.py"],
                    request="Break b.py",
                    provider="claude",
                    reviewer="neon",
                    output=base / "syntax.patch",
                    approve=True,
                    author_model=lambda _p: json.dumps({
                        "replacements": {"a.py": "A = 2\n", "b.py": "def broken(:\n"},
                        "summary": "Broken",
                    }),
                    reviewer_model=_forbidden_model,
                )

            side_effect = f"open({str(marker)!r}, 'w').write('x')\n"
            out = base / "safe.patch"
            res = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Add code",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=lambda _p: json.dumps({
                    "replacements": {"a.py": side_effect, "b.py": "B = 3\n"},
                    "summary": "Update both",
                }),
                reviewer_model=lambda p: json.dumps({
                    "decision": "accept",
                    "sha256": _extract_patch_sha256(p),
                    "reason": "ok",
                }),
            )
            self.assertEqual(res["status"], "accepted")
            self.assertFalse(marker.exists())

    def test_cli_preview_and_replacement_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})
            out = base / "cli.patch"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = bundle.main([
                    "--repo", str(repo),
                    "--revision", rev,
                    "--file", "a.py",
                    "--file", "b.py",
                    "--request", "Update both",
                    "--provider", "claude",
                    "--reviewer", "neon",
                    "--output", str(out),
                ])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "preview")
            self.assertEqual(payload["files"], ["a.py", "b.py"])
            self.assertEqual(payload["author"], "claude")
            self.assertFalse(out.exists())

            # Invalid --replacement spec returns exit code 1.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                bad_code = bundle.main([
                    "--repo", str(repo),
                    "--revision", rev,
                    "--file", "a.py",
                    "--request", "Update",
                    "--reviewer", "neon",
                    "--output", str(out),
                    "--replacement", "missing_equals_sign",
                ])
            self.assertEqual(bad_code, 1)
            self.run_model_mock.assert_not_called()

    def test_applied_files_sha256_hashes_only_changed_tracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"a.py": "A = 1\n", "b.py": "B = 2\n"})
            out = base / "partial.patch"

            result = bundle.develop_many(
                repo=repo,
                revision=rev,
                file_paths=["a.py", "b.py"],
                request="Update only a.py",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=lambda _p: json.dumps({
                    "replacements": {"a.py": "A = 42\n", "b.py": "B = 2\n"},
                    "summary": "Update A only",
                }),
                reviewer_model=lambda p: json.dumps({
                    "decision": "accept",
                    "sha256": _extract_patch_sha256(p),
                    "reason": "ok",
                }),
            )

            self.assertEqual(result["status"], "accepted")
            self.assertEqual(
                result["applied_files_sha256"],
                _expected_applied_files_sha256({"a.py": "A = 42\n"}),
            )
            self.run_model_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
