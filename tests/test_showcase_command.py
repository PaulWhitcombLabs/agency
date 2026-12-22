"""A measured run must fail if the actual browser cannot run."""
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


class ShowcaseCommandTests(unittest.TestCase):
    def test_missing_browser_never_falls_back_to_simulation(self):
        with TemporaryDirectory() as root:
            directory = Path(root) / "report"
            result = subprocess.run(
                [sys.executable, "-B", "-m", "agency", "showcase",
                 "--out", str(directory), "--browser", str(Path(root) / "missing")],
                capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Stopped", result.stderr)
            self.assertFalse((directory / "index.html").exists())
