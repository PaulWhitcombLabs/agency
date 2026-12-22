"""CLI preview failures must not disclose local paths or dispatch providers."""

from __future__ import annotations

import errno
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agency import __main__ as agency_main
from agency import assemble as assemble_mod
from agency import providers
from agency import supervise as supervise_mod
from agency.journal import Journal

try:
    from .test_assemble import _sample_entries, _sample_routes
except ImportError:  # discovery started inside tests/
    from test_assemble import _sample_entries, _sample_routes


class TestPreviewFailurePrivacy(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "fixture-private-dir"
        self.root.mkdir()

    def _assert_safe_failure(self, extra: dict, target: Path) -> str:
        payload = {
            "project": "demo-app",
            "request": "Add a CSV parser module",
            "routes": _sample_routes(),
            "entries": _sample_entries(),
            **extra,
        }
        input_path = self.root / "input.json"
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        stdout = io.StringIO()
        stderr = io.StringIO()
        # Guard both the public model entry point and the CLI process launcher.
        with patch.object(providers, "run_model") as model, patch.object(
            providers, "_run_cli"
        ) as cli:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = assemble_mod.main([str(input_path)])

        model.assert_not_called()
        cli.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        error = json.loads(stderr.getvalue())
        self.assertEqual(set(error), {"error"})
        self.assertIsInstance(error["error"], str)
        self.assertTrue(error["error"])
        for private in (target.name, self.root.name, str(self.root.parent)):
            self.assertNotIn(private, error["error"])
        return error["error"]

    def test_missing_usage_db(self) -> None:
        ledger = self.root / "fixture-ledger.db"
        message = self._assert_safe_failure({"usage_db": str(ledger)}, ledger)
        self.assertEqual(message, "capacity ledger not found")
        self.assertFalse(ledger.exists())

    def test_usage_ledger_os_failure(self) -> None:
        ledger = self.root / "fixture-ledger.db"
        ledger.touch()
        failure = OSError(errno.EIO, "Input/output error", str(ledger))
        with patch.object(
            assemble_mod.routing, "_open_ledger", side_effect=failure
        ) as opened:
            self._assert_safe_failure({"usage_db": str(ledger)}, ledger)
        opened.assert_called_once()

    def test_catalog_read_permission_error(self) -> None:
        catalog = self.root / "fixture-catalog.json"
        catalog.write_text('{"schema_version": 1, "skills": []}', encoding="utf-8")
        # The default build team has four roles. Routes must cover all of them,
        # or planning fails on quota before the catalog is ever read. The route
        # must also be unpaid: no role here names a preferred provider.
        routes = _sample_routes()
        routes[0]["remaining"] = 4
        routes[0]["cost"] = 0
        real_read_bytes = Path.read_bytes
        denied = []

        def read_bytes(path: Path) -> bytes:
            if path == catalog:
                denied.append(path)
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_read_bytes(path)

        with patch.object(Path, "read_bytes", read_bytes):
            self._assert_safe_failure(
                {"catalog_path": str(catalog), "routes": routes}, catalog
            )
        self.assertEqual(denied, [catalog])

    def _assert_safe_is_file_denial(self, extra: dict, target: Path) -> None:
        real_is_file = Path.is_file
        denied = []

        def is_file(path: Path, *args, **kwargs) -> bool:
            if path == target:
                denied.append(path)
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_is_file(path, *args, **kwargs)

        with patch.object(Path, "is_file", is_file):
            self._assert_safe_failure(extra, target)
        self.assertEqual(denied, [target])

    def test_input_is_file_permission_error(self) -> None:
        # _assert_safe_failure writes its valid payload to this path.
        self._assert_safe_is_file_denial({}, self.root / "input.json")

    def test_journal_is_file_permission_error(self) -> None:
        journal = self.root / "fixture-journal.db"
        Journal(journal, "demo-app").remember("parser_spec", "Use strict parsing.")
        self._assert_safe_is_file_denial(
            {
                "journal_path": str(journal),
                "journal_keys": ["parser_spec"],
                "journal_roles": ["builder"],
            },
            journal,
        )


class TestSupervisePreviewFailurePrivacy(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "fixture-private-dir"
        self.root.mkdir()

    def _assert_safe_failure(self, failure: Exception, target: Path) -> None:
        spec_path = self.root / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "project": "demo-app",
                    "request": "Add a CSV parser module",
                    "routes": _sample_routes(),
                    "entries": _sample_entries(),
                }
            ),
            encoding="utf-8",
        )
        argv = [
            str(spec_path),
            "--run-id",
            "fixture-run",
            "--state",
            str(self.root / "state.json"),
            "--capacity-db",
            str(self.root / "capacity.db"),
        ]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(
            supervise_mod, "assemble", side_effect=failure
        ) as assembled, patch.object(providers, "run_model") as model, patch.object(
            providers, "_run_cli"
        ) as cli, patch.object(supervise_mod.remote, "run_remote") as remote_run:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = supervise_mod.main(argv)

        assembled.assert_called_once()
        model.assert_not_called()
        cli.assert_not_called()
        remote_run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [spec_path])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        error = json.loads(stderr.getvalue())
        self.assertEqual(set(error), {"error"})
        self.assertIsInstance(error["error"], str)
        self.assertTrue(error["error"])
        for private in (target.name, self.root.name, str(self.root.parent)):
            self.assertNotIn(private, error["error"])

    def test_multi_hop_os_error(self) -> None:
        catalog = self.root / "fixture-catalog.json"
        # OSError -> RuntimeError -> ValueError, each wrapper repeating the path.
        # preview() adds a fourth link, so the OSError is not the direct cause.
        try:
            try:
                try:
                    raise PermissionError(errno.EACCES, "Permission denied", str(catalog))
                except OSError as exc:
                    raise RuntimeError(f"catalog read failed: {exc}") from exc
            except RuntimeError as exc:
                raise ValueError(f"cannot load catalog: {exc}") from exc
        except ValueError as exc:
            failure = exc
        self._assert_safe_failure(failure, catalog)

    def test_sqlite_operational_error_with_path(self) -> None:
        # Injected: assemble() does not wrap sqlite3 errors in preview().
        ledger = self.root / "fixture-ledger.db"
        failure = sqlite3.OperationalError(f"unable to open database file: {ledger}")
        self._assert_safe_failure(failure, ledger)


class TestRunCommandFailurePrivacy(unittest.TestCase):
    def test_plan_read_permission_error(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plan = Path(tmp.name) / "fixture-private-dir" / "fixture-plan.json"
        failure = PermissionError(errno.EACCES, "Permission denied", str(plan))
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(
            agency_main, "read_plan", side_effect=failure
        ) as read, patch.object(agency_main, "run") as run:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = agency_main.main(["run", str(plan)])

        read.assert_called_once_with(plan)
        run.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        message = stderr.getvalue()
        self.assertTrue(message.startswith("Stopped. "))
        self.assertEqual(len(message.splitlines()), 1)
        for private in (plan.name, plan.parent.name, tmp.name):
            self.assertNotIn(private, message)


if __name__ == "__main__":
    unittest.main()
