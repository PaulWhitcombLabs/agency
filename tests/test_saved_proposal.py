"""A saved supervised proposal taken through the agency.change CLI.

supervise (synthetic local runner) -> saved replacement files ->
``agency.change preview --replacement FILE=PATH`` -> verify -> finalize.
Only the review transport is mocked; no provider or remote host is contacted.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from agency import providers, remote, supervise

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Modules, not TestCase classes, so the reused suites are not collected twice.
import test_change as change_fixtures  # noqa: E402
import test_supervise as supervise_fixtures  # noqa: E402

FILES = ("pkg/math_ops.py", "pkg/format_ops.py")
LF_PROPOSAL = {
    "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
    "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
}


@unittest.skipUnless(shutil.which("git"), "git is required for synthetic fixtures")
class SavedProposalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.transport = self._patch(
            providers, "run_model", side_effect=AssertionError("no model call expected")
        )
        self._patch(remote, "run_remote", side_effect=AssertionError("no remote call expected"))

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo, self.revision = change_fixtures._make_repo(self.base)

    def _patch(self, target: object, name: str, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def _main(self, argv: list[str]) -> tuple[int, str, str]:
        # The existing CLI capture helper does not use its instance.
        return change_fixtures.ChangeWorkflowTests._main(self, argv)

    def _supervised_proposal(self, replacements: dict[str, str]) -> dict[str, str]:
        """Run the real supervisor and return the builder's proposed file texts."""
        spec = supervise_fixtures._sample_spec()
        approved = supervise.preview(spec, run_id="run-saved", timeout=120)

        def runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
            if role == "builder":
                # JSON keeps each file's newlines intact; supervise strips the reply.
                return json.dumps({"replacements": replacements})
            return f"synthetic {role} result"

        run = supervise.supervise(
            spec,
            run_id="run-saved",
            state=self.base / "state.json",
            capacity_db=self.base / "capacity.db",
            approval=approved["digest"],
            timeout=120,
            runner=runner,
            show_output=True,
        )
        self.assertEqual(run["status"], "completed")
        return json.loads(run["roles"]["builder"]["output"])["replacements"]

    def _save(self, replacements: dict[str, str]) -> dict[str, Path]:
        folder = self.base / "proposal"
        folder.mkdir()
        saved = {}
        for file_path, text in replacements.items():
            target = folder / Path(file_path).name
            target.write_bytes(text.encode("utf-8"))
            saved[file_path] = target
        return saved

    def _preview_args(self, patch_out: Path, review_out: Path, specs: list[str]) -> list[str]:
        argv = [
            "preview",
            "--repo", str(self.repo),
            "--revision", self.revision,
            "--generation", "gen-1",
            "--request", "Fix add and label",
            "--provider", "author-a",
            "--reviewer", "reviewer-b",
            "--patch-output", str(patch_out),
            "--review-output", str(review_out),
        ]
        for file_path in FILES:
            argv += ["--file", file_path]
        for spec in specs:
            argv += ["--replacement", spec]
        return argv

    def _check_journey(self, proposal: dict[str, str]) -> None:
        before = change_fixtures._repo_snapshot(self.repo)
        returned = self._supervised_proposal(proposal)
        self.assertEqual(returned, proposal)
        saved = self._save(returned)
        self.transport.assert_not_called()

        def reviewer(provider: str, prompt: str, **_kwargs: object) -> str:
            self.assertEqual(provider, "reviewer-b")
            return json.dumps({
                "decision": "accept",
                "sha256": change_fixtures._extract_patch_sha256(prompt),
                "reason": "Saved proposal matches request",
            })

        self.transport.side_effect = reviewer
        patch_out = self.base / "saved.patch"
        review_out = self.base / "review.json"
        specs = [f"{file_path}={path}" for file_path, path in saved.items()]
        code, stdout, stderr = self._main(
            self._preview_args(patch_out, review_out, specs) + ["--approve-review"]
        )
        self.assertEqual(code, 0, stderr)
        phase1 = json.loads(stdout)
        self.assertEqual(phase1["status"], "reviewed")
        self.assertEqual(self.transport.call_count, 1)

        # Hash of the exact saved bytes: no newline was added, removed or converted.
        exact = hashlib.sha256()
        for file_path in sorted(saved):
            exact.update(file_path.encode("utf-8") + b"\0" + saved[file_path].read_bytes() + b"\0")
        self.assertEqual(phase1["expected_applied_files_sha256"], exact.hexdigest())
        self.assertEqual(
            phase1["reviewed_patch_sha256"], hashlib.sha256(patch_out.read_bytes()).hexdigest()
        )

        receipt_out = self.base / "receipt.json"
        verify_args = change_fixtures.ChangeWorkflowTests._verify_cli_args(
            self, phase1, patch_out, review_out, receipt_out
        )
        code, stdout, stderr = self._main(verify_args)
        self.assertEqual(code, 0, stderr)
        receipt = json.loads(receipt_out.read_text(encoding="utf-8"))["receipt"]
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["applied_files_sha256"], exact.hexdigest())
        self.assertGreater(receipt["tests_run"], 0)

        signoff_out = self.base / "signoff.json"
        change_fixtures._write_json(
            signoff_out, change_fixtures._make_signoff(phase1, receipt=receipt)
        )
        finalize_args = change_fixtures.ChangeWorkflowTests._finalize_cli_args(
            self, phase1, review_out, receipt_out, signoff_out
        )
        with change_fixtures._no_test_execution("during finalize"):
            code, stdout, stderr = self._main(finalize_args)
        self.assertEqual(code, 0, stderr)
        final = json.loads(stdout)
        self.assertEqual(final["status"], "passed")
        self.assertEqual(final["gate_errors"], [])

        self.assertEqual(self.transport.call_count, 1)
        self.assertEqual(change_fixtures._repo_snapshot(self.repo), before)

    def test_lf_proposal_reaches_finalize(self) -> None:
        self._check_journey(dict(LF_PROPOSAL))

    def test_crlf_and_missing_final_newline_are_preserved(self) -> None:
        self._check_journey({
            "pkg/math_ops.py": LF_PROPOSAL["pkg/math_ops.py"].replace("\n", "\r\n"),
            "pkg/format_ops.py": LF_PROPOSAL["pkg/format_ops.py"].rstrip("\n"),
        })

    def _assert_refused(self, specs: list[str], *extra: str) -> None:
        patch_out = self.base / "refused.patch"
        review_out = self.base / "refused_review.json"
        code, stdout, stderr = self._main(
            self._preview_args(patch_out, review_out, specs) + list(extra)
        )
        self.assertEqual(code, 2, stderr)
        self.assertEqual(stdout, "")
        payload = json.loads(stderr)
        self.assertEqual(payload["status"], "error")
        self.assertIn("replacement", payload["error"])
        self.assertFalse(patch_out.exists())
        self.assertFalse(review_out.exists())
        self.transport.assert_not_called()

    def test_malformed_replacement_specs_are_refused(self) -> None:
        saved = self._save(LF_PROPOSAL)
        math_spec, format_spec = (f"{name}={saved[name]}" for name in FILES)
        cases = {
            "no separator": [math_spec, "pkg/format_ops.py"],
            "empty file": [math_spec, f"={saved['pkg/format_ops.py']}"],
            "empty path": [math_spec, "pkg/format_ops.py="],
            "duplicate file": [math_spec, format_spec, math_spec],
            "missing file": [math_spec],
            "unrequested file": [math_spec, format_spec, f"pkg/__init__.py={saved[FILES[0]]}"],
        }
        for label, specs in cases.items():
            for extra in ((), ("--approve-review",)):
                with self.subTest(case=label, extra=extra):
                    self._assert_refused(specs, *extra)

    def test_absent_replacement_file_is_refused_on_approval(self) -> None:
        saved = self._save(LF_PROPOSAL)
        self._assert_refused(
            [
                f"pkg/math_ops.py={saved['pkg/math_ops.py']}",
                f"pkg/format_ops.py={self.base / 'absent.py'}",
            ],
            "--approve-review",
        )


if __name__ == "__main__":
    unittest.main()
