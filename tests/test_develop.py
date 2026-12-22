"""Synthetic tests for agency.develop using temporary git repos and fake models."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout

from agency import develop
from agency.workspace import StaleChange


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


class DevelopTests(unittest.TestCase):
    def test_preview_default_makes_no_external_calls_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "def greet():\n    return 'hi'\n"})
            out = base / "out.patch"

            def forbidden(_prompt: str) -> str:
                raise AssertionError("external model must not be called in preview mode")

            result = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Return hello instead of hi",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=False,
                author_model=forbidden,
                reviewer_model=forbidden,
            )

            self.assertEqual(result["status"], "preview")
            self.assertFalse(result["approved"])
            self.assertFalse(result["saved"])
            self.assertFalse(result["applied"])
            self.assertFalse(out.exists())

    def test_approved_pass_saves_patch_and_does_not_mutate_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = "def greet() -> str:\n    return 'hi'\n"
            updated = "def greet() -> str:\n    return 'hello'\n"
            repo, rev = _make_repo(base, {"app.py": original})
            out = base / "change.patch"

            def fake_author(_prompt: str) -> str:
                return json.dumps({"replacement": updated, "summary": "Update greeting"})

            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "Looks good"})

            result = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Return hello instead of hi",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=fake_author,
                reviewer_model=fake_reviewer,
            )

            self.assertEqual(result["status"], "accepted")
            self.assertTrue(result["saved"])
            self.assertFalse(result["applied"])
            self.assertTrue(out.exists())

            saved_diff = out.read_text(encoding="utf-8")
            expected_diff_sha = hashlib.sha256(saved_diff.encode("utf-8")).hexdigest()
            expected_rev_diff_sha = hashlib.sha256(
                f"{rev}\n{saved_diff}".encode("utf-8")
            ).hexdigest()
            self.assertEqual(result["diff_sha256"], expected_diff_sha)
            self.assertEqual(result["revision_diff_sha256"], expected_rev_diff_sha)
            self.assertEqual(result["revision"], rev)

            # Source repository must remain completely untouched.
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), original)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), rev)

    def test_reviewer_rejection_does_not_save_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = "x = 1\n"
            repo, rev = _make_repo(base, {"app.py": original})
            out = base / "rejected.patch"

            def fake_author(_prompt: str) -> str:
                return json.dumps({"replacement": "x = 2\n", "summary": "Change x"})

            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "reject", "sha256": digest, "reason": "Unwanted"})

            result = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Change x to 2",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=fake_author,
                reviewer_model=fake_reviewer,
            )

            self.assertEqual(result["status"], "rejected")
            self.assertFalse(result["saved"])
            self.assertFalse(out.exists())
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), original)

    def test_same_provider_and_reviewer_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            out = base / "out.patch"

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="app.py",
                    request="Change x",
                    provider="claude",
                    reviewer="claude",
                    output=out,
                    approve=True,
                )

    def test_stale_expected_sha256_raises_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            out = base / "stale.patch"

            def fake_author(_prompt: str) -> str:
                return json.dumps({"replacement": "x = 2\n", "summary": "Change x"})

            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "ok"})

            with self.assertRaises(StaleChange):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="app.py",
                    request="Change x",
                    provider="claude",
                    reviewer="neon",
                    output=out,
                    approve=True,
                    expected_sha256="0" * 64,
                    author_model=fake_author,
                    reviewer_model=fake_reviewer,
                )
            self.assertFalse(out.exists())

    def test_refuses_to_overwrite_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            out = base / "existing.patch"
            out.write_text("existing content", encoding="utf-8")

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="app.py",
                    request="Change x",
                    provider="claude",
                    reviewer="neon",
                    output=out,
                    approve=True,
                )
            self.assertEqual(out.read_text(encoding="utf-8"), "existing content")

    def test_rejects_sensitive_path_secret_material_and_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            big_text = "a" * (12 * 1024)
            pem_header = "".join(["-----", "BEGIN ", "PRIVATE ", "KEY", "-----"])
            secret_text = f"KEY = '{pem_header}'\n"
            repo, rev = _make_repo(
                base,
                {
                    ".env": "FOO=bar\n",
                    "big.txt": big_text,
                    "leak.py": secret_text,
                },
            )

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path=".env",
                    request="Edit env",
                    provider="claude",
                    reviewer="neon",
                    output=base / "a.patch",
                    approve=True,
                )

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="big.txt",
                    request="Edit big",
                    provider="claude",
                    reviewer="neon",
                    output=base / "b.patch",
                    approve=True,
                )

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="leak.py",
                    request="Edit leak",
                    provider="claude",
                    reviewer="neon",
                    output=base / "c.patch",
                    approve=True,
                )

    def test_python_compile_only_rejects_syntax_error_and_never_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            marker = base / "executed.txt"

            # 1. Syntax error is rejected.
            def bad_syntax_author(_prompt: str) -> str:
                return json.dumps({"replacement": "def broken(:\n", "summary": "bad"})

            with self.assertRaises(develop.DevelopError):
                develop.develop(
                    repo=repo,
                    revision=rev,
                    file_path="app.py",
                    request="Break syntax",
                    provider="claude",
                    reviewer="neon",
                    output=base / "bad.patch",
                    approve=True,
                    author_model=bad_syntax_author,
                )

            # 2. Side-effecting top-level code is compiled only, never executed.
            side_effect_code = f"open({str(marker)!r}, 'w').write('ran')\n"

            def side_effect_author(_prompt: str) -> str:
                return json.dumps({"replacement": side_effect_code, "summary": "side effect"})

            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "ok"})

            out = base / "side.patch"
            result = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Add code",
                provider="claude",
                reviewer="neon",
                output=out,
                approve=True,
                author_model=side_effect_author,
                reviewer_model=fake_reviewer,
            )
            self.assertEqual(result["status"], "accepted")
            self.assertFalse(marker.exists())

    def test_replacement_path_requires_approval_and_independent_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            cand = base / "candidate.py"
            cand.write_text("x = 42\n", encoding="utf-8")
            out = base / "cand.patch"

            # Without approval: preview only.
            preview = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Set x to 42",
                provider=None,
                reviewer="neon",
                output=out,
                approve=False,
                replacement_path=cand,
            )
            self.assertEqual(preview["status"], "preview")
            self.assertFalse(out.exists())

            # With approval: reviewed and saved.
            def fake_reviewer(prompt: str) -> str:
                digest = _extract_patch_sha256(prompt)
                return json.dumps({"decision": "accept", "sha256": digest, "reason": "verified"})

            accepted = develop.develop(
                repo=repo,
                revision=rev,
                file_path="app.py",
                request="Set x to 42",
                provider=None,
                reviewer="neon",
                output=out,
                approve=True,
                replacement_path=cand,
                reviewer_model=fake_reviewer,
            )
            self.assertEqual(accepted["status"], "accepted")
            self.assertTrue(accepted["saved"])
            self.assertTrue(out.exists())

    def test_cli_preview_outputs_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, rev = _make_repo(base, {"app.py": "x = 1\n"})
            out = base / "cli.patch"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = develop.main([
                    "--repo", str(repo),
                    "--revision", rev,
                    "--file", "app.py",
                    "--request", "Update x",
                    "--provider", "claude",
                    "--reviewer", "neon",
                    "--output", str(out),
                ])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "preview")
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
