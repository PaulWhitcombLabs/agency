"""Check that the offline CLI walkthrough in docs/corrections.md is complete.

Steps 1-4 are replayed in order inside an empty directory. Documented text is
never given to a shell: only ``mkdir``, a quoted here-document that writes a
file, and the ``agency.steering`` / ``agency.adapt preview`` CLIs are
understood, and each is carried out in process. Anything else fails the check.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agency import adapt, steering

DOC = Path(__file__).resolve().parents[1] / "docs" / "corrections.md"
START = "## Equivalent CLI Walkthrough"
END = "### 5."
DEMO = "./steering-demo"
HEREDOC = re.compile(
    r"cat\s+(?:>\s*(\S+)\s+<<\s*'(\w+)'|<<\s*'(\w+)'\s+>\s*(\S+))\s*"
)


def _offline_commands(text: str) -> list[tuple[str, str | None]]:
    """Return (command line, here-document body or None) pairs for steps 1-4."""
    section = text[text.index(START) :]
    section = section[: section.index(END)]
    commands: list[tuple[str, str | None]] = []
    for block in re.findall(r"^```sh\n(.*?)^```$", section, re.DOTALL | re.MULTILINE):
        lines = iter(block.replace("\\\n", " ").splitlines())
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = HEREDOC.fullmatch(line)
            if match is None:
                commands.append((line, None))
                continue
            end = match[2] or match[3]
            body: list[str] = []
            for inner in lines:
                if inner == end:
                    break
                body.append(inner)
            else:
                raise AssertionError(f"unterminated here-document: {line}")
            commands.append((line, "\n".join(body) + "\n"))
    return commands


class CorrectionDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-correction-docs-")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

        forbidden = AssertionError("external access is forbidden")
        for target, name in ((socket, "create_connection"), (subprocess, "Popen")):
            guard = patch.object(target, name, side_effect=forbidden)
            guard.start()
            self.addCleanup(guard.stop)

    def _check_paths(self, tokens: list[str]) -> None:
        """Keep every path the document names inside the demo directory."""
        for token in tokens:
            self.assertNotIn("..", token)
            self.assertFalse(token.startswith(("~", "/")) or "=/" in token, token)
            if "/" in token:
                self.assertTrue(token == DEMO or token.startswith(DEMO + "/"), token)

    def _replay(self, line: str, body: str | None) -> str:
        if body is not None:
            match = HEREDOC.fullmatch(line)
            assert match is not None
            target = match[1] or match[4]
            self._check_paths([target])
            self.assertTrue(target.startswith(DEMO + "/"), target)
            Path(target).write_text(body, encoding="utf-8")
            return ""

        tokens = shlex.split(line)
        if tokens[0] == "mkdir":
            self.assertEqual(tokens, ["mkdir", "-m", "0700", DEMO])
            Path(DEMO).mkdir(mode=0o700)
            return ""

        self.assertEqual(tokens[:2], ["python3", "-m"], line)
        module, args = tokens[2], tokens[3:]
        self.assertIn(module, ("agency.steering", "agency.adapt"), line)
        self._check_paths(args)
        if module == "agency.adapt":
            self.assertEqual(args[:1], ["preview"], line)
            self.assertTrue(
                Path(args[1]).is_file(),
                f"the walkthrough reads {args[1]} before any step creates it",
            )
        main = adapt.main if module == "agency.adapt" else steering.main
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(args)
        self.assertEqual(status, 0, f"{line}\n{err.getvalue()}")
        return out.getvalue()

    def test_offline_preview_sequence_is_complete(self) -> None:
        commands = _offline_commands(DOC.read_text(encoding="utf-8"))
        outputs = [self._replay(line, body) for line, body in commands]

        previews = [
            output
            for (line, _), output in zip(commands, outputs)
            if line.startswith("python3 -m agency.adapt preview ")
        ]
        self.assertEqual(len(previews), 1, "expected one offline adapt preview")
        shown = json.loads(previews[0])
        self.assertRegex(shown["digest"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(
            [rule["id"] for rule in shown["steering"]["roles"]["planner"]],
            ["rev-000001-v1"],
        )

        # The printed digest must be the one the library derives from the files
        # the walkthrough created, and must depend on the selected rule.
        spec = json.loads(Path(DEMO, "spec.json").read_text(encoding="utf-8"))
        db = Path(DEMO, "steering.sqlite3")
        selected = adapt.preview(
            spec,
            steering_db=db,
            rules={"planner": ["rev-000001-v1"]},
            run_id="hint-v1",
        )
        unsteered = adapt.preview(spec, steering_db=db, rules={}, run_id="hint-v1")
        self.assertEqual(shown["digest"], selected["digest"])
        self.assertNotEqual(shown["digest"], unsteered["digest"])

    def test_missing_spec_step_fails_the_check(self) -> None:
        commands = _offline_commands(DOC.read_text(encoding="utf-8"))
        without_spec = [(line, body) for line, body in commands if body is None]
        self.assertEqual(len(without_spec), len(commands) - 1)

        with self.assertRaisesRegex(AssertionError, "before any step creates it"):
            for line, body in without_spec:
                self._replay(line, body)


if __name__ == "__main__":
    unittest.main()
