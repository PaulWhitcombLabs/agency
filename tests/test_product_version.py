"""The package, its metadata and the command line report one product version."""
from contextlib import redirect_stdout
import io
import unittest

import agency
from agency.__main__ import main

try:
    from .test_distribution import REPO_ROOT, _read_pyproject_version
except ImportError:
    from test_distribution import REPO_ROOT, _read_pyproject_version

PRODUCT_VERSION = "1.0.0"


class ProductVersionTests(unittest.TestCase):
    def test_package_reports_product_version(self):
        self.assertEqual(agency.__version__, PRODUCT_VERSION)
        self.assertTrue(agency.__doc__.startswith(f"Agency {PRODUCT_VERSION}."))

    def test_package_metadata_matches(self):
        pyproject = REPO_ROOT / "pyproject.toml"
        if not pyproject.is_file():
            self.skipTest("source tree files not present: pyproject.toml")
        self.assertEqual(_read_pyproject_version(pyproject), agency.__version__)

    def test_version_option_prints_package_version(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as stopped:
            main(["--version"])
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(out.getvalue(), f"agency {agency.__version__}\n")

    def test_demo_heading_uses_package_version(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["demo"]), 0)
        self.assertTrue(out.getvalue().startswith(f"Agency {agency.__version__} "))


if __name__ == "__main__":
    unittest.main()
