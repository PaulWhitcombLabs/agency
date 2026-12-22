"""Regression checks that published guide examples and cross-references work as written."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agency import supervise

ROOT = Path(__file__).resolve().parent.parent
SUPERVISION_PAGE = ROOT / "docs" / "supervision.md"
SKILLS_DIR = ROOT / "skills"


def _first_block(text: str, heading: str, language: str) -> str:
    """Return the first fenced block of ``language`` after ``heading``."""
    section = text.split(f"\n{heading}\n", 1)[1]
    return section.split(f"\n```{language}\n", 1)[1].split("\n```", 1)[0]


class SupervisionPreviewExampleTests(unittest.TestCase):
    def test_documented_offline_preview_runs_as_written(self) -> None:
        page = SUPERVISION_PAGE.read_text(encoding="utf-8")
        spec = _first_block(page, "## Complete Usable Example", "json")
        command = _first_block(page, "### Step 1: Offline Preview", "bash")
        words = shlex.split(command.replace("\\\n", " "))
        self.assertEqual(words[:4], ["python", "-m", "agency.supervise", "spec.json"])
        self.assertNotIn("--approve", words)

        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "spec.json").write_text(spec, encoding="utf-8")
            blocked = AssertionError("preview must stay offline")
            try:
                os.chdir(tmp)
                with patch.object(socket.socket, "connect", side_effect=blocked), \
                        patch.object(socket.socket, "connect_ex", side_effect=blocked), \
                        patch.object(socket, "create_connection", side_effect=blocked), \
                        patch.object(subprocess, "Popen", side_effect=blocked), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = supervise.main(words[3:])
            finally:
                os.chdir(previous)
            written = sorted(path.name for path in Path(tmp).rglob("*"))

        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["mode"], "preview")
        self.assertRegex(result["digest"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(result["slots"], {"local": 2})
        self.assertFalse(result["remote_consent"])
        self.assertEqual(result["remote_hosts"], [])
        self.assertIn("assembled", result)
        self.assertEqual(written, ["spec.json"])


class GuideReferenceTests(unittest.TestCase):
    def test_guides_refer_only_to_supplied_guides(self) -> None:
        supplied = {path.parent.name for path in SKILLS_DIR.glob("*/SKILL.md")}
        self.assertTrue(supplied)
        missing = [
            f"{path.parent.name}: {name}"
            for path in sorted(SKILLS_DIR.glob("*/SKILL.md"))
            for name in re.findall(
                r"\b[Uu]se\s+`([a-z0-9]+(?:-[a-z0-9]+)+)`\s+instead\b",
                path.read_text(encoding="utf-8"),
            )
            if name not in supplied
        ]
        self.assertEqual(missing, [], "Guides name guides that are not supplied")


if __name__ == "__main__":
    unittest.main()
