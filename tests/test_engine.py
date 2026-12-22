"""Behavioral checks for local, deterministic scheduling."""
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from agency import PlanError, Retry, run, sample


def job():
    def task(name, step, inputs, parents):
        return dict(id=name, step=step, role="editor", skill="plain@1",
                    worker="compose", output=name+"-out", context=inputs,
                    depends_on=parents)
    return dict(scenario="copy", slots=2, max_steps=2,
                inputs={"one": "red", "two": "blue", "off_limits": "other"},
                guides={"plain@1": "Combine lines"},
                tasks=[task("A", 1, ["one"], []), task("B", 1, ["two"], []),
                       task("C", 2, ["B-out", "A-out"], ["A", "B"])])


class EngineTests(unittest.TestCase):
    def test_parallel_and_scoped(self):
        barrier = threading.Barrier(2, timeout=3)
        seen = {}

        def join(work):
            seen[work.id] = work.inputs
            if work.id != "C":
                barrier.wait()
            return " / ".join(work.inputs.values())

        result = run(job(), {"compose": join}, grants={"compose"})
        self.assertEqual(result["outputs"]["C-out"], "blue / red")
        self.assertEqual(seen["A"], {"one": "red"})
        self.assertEqual(seen["C"], {"B-out": "blue", "A-out": "red"})
        self.assertEqual(result["summary"]["status"], "complete")

    def test_bad_plans_never_dispatch(self):
        for change, message in (
            (lambda p: p.update(slots=1), "step 1.*slot"),
            (lambda p: p.update(max_steps=1), "step 2.*limit"),
            (lambda p: p["tasks"][1].update(output="A-out"), "step 1.*writer.*A-out"),
            (lambda p: p["tasks"][2].update(step=1), "step 1.*dependency"),
            (lambda p: p["tasks"][2].update(depends_on=["B"]), "step 2.*dependency"),
            (lambda p: p.update(slots=True), "slots"),
            (lambda p: p["tasks"][1].update(command="forbidden"), "unknown"),
        ):
            p = job()
            change(p)
            with self.subTest(message=message), self.assertRaisesRegex(PlanError, message):
                run(p, {"compose": lambda _: self.fail("unexpected call")}, grants={"compose"})

    def test_missing_or_failed_artifact_blocks_only_consumers(self):
        for value in (None, ""):
            p = job()
            result = run(p, {"compose": lambda w: value if w.id == "A" else "ok"},
                         grants={"compose"})
            self.assertEqual(result["outputs"], {"B-out": "ok"})
            self.assertEqual(result["tasks"][2]["status"], "paused")
            self.assertEqual(result["summary"]["status"], "failed")

    def test_explicit_pure_retry(self):
        def worker(work):
            if work.attempt < 3:
                raise Retry()
            return "ok"
        p = job()
        for t in p["tasks"]:
            t["attempts"] = 3
        out = run(p, {"compose": worker}, grants={"compose"})
        self.assertEqual(out["summary"]["status"], "complete")
        self.assertEqual(len([e for e in out["events"] if e["kind"] == "retry"]), 6)
        p["tasks"][0]["attempts"] = 2
        self.assertEqual(run(p, {"compose": worker}, grants={"compose"})["summary"]["status"],
                         "failed")

    def test_demo_offline(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")):
            first = run(sample())
            self.assertEqual(first, run(sample()))
            self.assertEqual(first["summary"]["status"], "paused")
            self.assertIn("sign-in", first["outputs"])
            self.assertNotIn("layout", first["outputs"])
            p = sample()
            p["inputs"]["fields"] = "Message"
            self.assertEqual(run(p)["summary"]["status"], "complete")

    def test_cli(self):
        cmd = [sys.executable, "-B", "-m", "agency", "demo", "--json"]
        output = subprocess.check_output(cmd)
        self.assertEqual(output, subprocess.check_output(cmd))
        self.assertIn("simulation", json.loads(output)["mode"])

    def test_invalid_text_stops_before_dispatch(self):
        for field, key in (("inputs", "one"), ("guides", "plain@1")):
            p = job()
            p[field][key] = "\ud800"
            called = []
            with self.assertRaisesRegex(PlanError, "Unicode"):
                run(p, {"compose": called.append}, grants={"compose"})
            self.assertFalse(called)

    def test_unicode_cli(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            for text, expected in [("\ud800", 2), ("\udfff", 2), ("नमस्ते 日本語 🌊", 0)]:
                p = job()
                p["inputs"]["one"] = text
                path.write_text(json.dumps(p), encoding="ascii")
                if expected == 0:
                    self.assertIn(r"\ud83c\udf0a", path.read_text(encoding="ascii"))
                for mode in ([], ["--json"]):
                    cmd = [sys.executable, "-B", "-m", "agency", "run", str(path), *mode]
                    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=10)
                    self.assertEqual(proc.returncode, expected, (mode, proc.stderr))
                    if expected:
                        self.assertEqual(proc.stdout, "")
                        self.assertIn("Unicode", proc.stderr)
                    elif mode:
                        self.assertEqual(json.loads(proc.stdout)["outputs"]["A-out"], text)
                    else:
                        self.assertIn(text, proc.stdout)

    def test_unpaired_surrogate_from_worker_is_failure(self):
        result = run(job(), {"compose": lambda w: "\udc00"}, grants={"compose"})
        self.assertFalse(result["outputs"])
        self.assertEqual(result["summary"]["status"], "failed")

    def test_help_describes_modes(self):
        help_text = subprocess.check_output(
            [sys.executable, "-B", "-m", "agency", "--help"], encoding="utf-8")
        self.assertIn("scripted", help_text)
        self.assertIn("JSON plan", help_text)

    def test_scope_example_in_readme(self):
        text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        example, = re.findall(r"```python\n(.*?)```", text, re.DOTALL)
        completed = subprocess.run([sys.executable, "-B", "-c", example],
                                   capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
