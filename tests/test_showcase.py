"""The negative controls use the very same acceptance gate as the browser run."""

import json
import os
import select
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agency import showcase
from agency.showcase import _fixture
from agency.showcase._browser import chromium


class Controls(unittest.TestCase):
    def test_foreign_destinations_blocked(self):
        url = "http://127.0.0.1:44310/run"
        for wrong in ["https://example.invalid", url + "@foreign", "file:///etc",
                      "http://127.0.0.1:44311/run", url + "/other"]:
            with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):
                showcase.guard(wrong, "GET", url)

    def test_missing_browser_cannot_be_reported_as_success(self):
        with tempfile.TemporaryDirectory() as path:
            with self.assertRaises(RuntimeError):
                showcase.run(output_dir=Path(path), trace={}, browser="/missing/browser")
            self.assertEqual(list(Path(path).iterdir()), [])

    def test_existing_files_survive(self):
        with tempfile.TemporaryDirectory() as path:
            report = Path(path) / "index.html"
            report.write_text("original")
            with self.assertRaises(RuntimeError):
                showcase.run(output_dir=Path(path), trace={})
            self.assertEqual(report.read_text(), "original")

    def test_broken_and_stale_health(self):
        for health in [{}, {"run": "old", "revision": 1}, {"run": "right", "revision": 2}]:
            with self.assertRaises(RuntimeError):
                showcase.healthy(health, "right", 1)


@unittest.skipUnless(os.environ.get("AGENCY_TEST_BROWSER") == "1",
                     "Set AGENCY_TEST_BROWSER=1 to run local Chrome measurements.")
class Screens(unittest.TestCase):
    def test_forbidden_origin_is_stopped_before_connection(self):
        # A second local port is outside the permitted origin. No external host is used.
        with socket.socket() as trap:
            trap.bind(("127.0.0.1", 0))
            trap.listen()
            other = "http://127.0.0.1:%d/blocked" % trap.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "outside the fixture"):
                with chromium(None) as page:
                    page.base = "http://127.0.0.1:1/form"
                    page.call("Page.navigate", url=other)
            self.assertFalse(select.select([trap], [], [], .1)[0])

    def test_real_faults_abort_without_publishing_evidence(self):
        original = _fixture.FORM
        controls = [
            ("duplicate hint", ".append(hint);", ".append(hint, hint.cloneNode(true));", "duplicate"),
            ("misplaced baseline", "version === 1", "false", "location"),
            ("misplaced revision", "version === 1", "true", "location"),
            ("duplicate request", "sent = submit();",
             "sent = signedIn && field.value ? Promise.all([submit(), submit()]).then(() => true) : submit();",
             "evidence"),
            ("wrong marker", "JSON.stringify({marker, message",
             "JSON.stringify({marker:'1111111111111111', message", "complete"),
            ("replayed marker", "marker = key;",
             "marker = sessionStorage.first || (sessionStorage.first = key);", "evidence"),
        ]
        for name, old, new, reason in controls:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                form = original.replace(old, new)
                self.assertNotEqual(form, original)
                with patch.object(_fixture, "FORM", form), self.assertRaisesRegex(RuntimeError, reason):
                    showcase.run(output_dir=Path(folder), trace={})
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_complete_measurement(self):
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path) / "Résumé 1"
            result = showcase.run(output_dir=folder, trace={"tasks": [], "events": []})
            json.dumps(result)
            self.assertTrue((folder / result["index"]).is_file())
            self.assertEqual(result["browser_exit"], 0)
            self.assertEqual(result["network"], {"scope": "fixture", "loopback_requests": 12,
                                                 "form_loads": 8, "submissions": 4,
                                                 "external_requests": 0})
            self.assertEqual(len(result["cases"]), 8)
            self.assertEqual(len({c["marker"] for c in result["cases"]}), 8)
            for v in (1, 2):
                cases = [c for c in result["cases"] if c["version"] == v]
                self.assertEqual([c["count"] for c in cases], [0, 0, 1, 1])
                self.assertEqual([c["total"] for c in cases], [0, 0, 1, 2])
                self.assertEqual(cases[0]["text"], "Please enter a message.")
                self.assertIn("sign in", cases[1]["text"].lower())
                self.assertEqual(cases[0]["placement_pass"], v == 2)
                for c in cases:
                    self.assertTrue(c["complete"])
                    self.assertTrue((folder / c["screen"]).read_bytes().startswith(b"\x89PNG"))
                bad = dict(cases[0], hints=2)
                with self.assertRaises(RuntimeError):
                    showcase.verify(bad)
                bad = dict(cases[0], hint_box=cases[0]["field_box"])
                with self.assertRaises(RuntimeError):
                    showcase.verify(bad)
                for change in [{"count": 2}, {"posts": 2}, {"complete": False}]:
                    with self.assertRaises(RuntimeError):
                        showcase.verify(dict(cases[2], **change))
