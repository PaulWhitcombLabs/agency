"""The bundled launcher runs Agency from a plugin folder without touching it.

The launcher runs in a copy of the package whose path has a space, from an
unrelated folder that holds look-alike modules. Negative controls at the end
break the launcher in a disposable copy and require the matching problem.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = "scripts/agency_cli.py"
HOSTILE = 'raise SystemExit("HOSTILE " + __file__)\n'
PROBE = """import json, sys
print(json.dumps([sys.argv[1:], sys.stdin.read()]))
sys.exit(7)
"""


class Sandbox:
    """A copied plugin, an unrelated working folder and a hostile PYTHONPATH."""

    def __init__(self, base: Path):
        self.plugin = base / "plugin folder"
        self.cwd = base / "user cwd"
        fake = base / "fake path"
        for name in ("agency", "scripts"):
            for path in sorted((ROOT / name).rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    target = self.plugin / path.relative_to(ROOT)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(path.read_bytes())
        for folder in (self.cwd, fake):
            (folder / "agency").mkdir(parents=True)
            for name in ("agency/__init__.py", "json.py", "argparse.py"):
                (folder / name).write_text(HOSTILE, encoding="utf-8")
        for name in ("runpy.py", "sqlite3.py"):
            (fake / name).write_text(HOSTILE, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        self.env["PYTHONPATH"] = os.pathsep.join((str(fake), str(self.cwd)))

    @property
    def launcher(self) -> Path:
        return self.plugin / LAUNCHER

    def run(self, *arguments, options=(), stdin="", cwd=None):
        return subprocess.run(
            [sys.executable, *options, str(self.launcher), *arguments], cwd=cwd or self.cwd,
            env=self.env, input=stdin, capture_output=True, text=True, timeout=60)

    def snapshot(self) -> dict:
        return {
            path.relative_to(self.plugin).as_posix():
                (path.stat().st_mode,
                 hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "")
            for path in self.plugin.rglob("*")
        }


def command_problems(box: Sandbox) -> list:
    """doctor, tutorial and team preview work and leave the plugin unchanged."""
    problems = []
    before = box.snapshot()
    for arguments, expected in (
            (("doctor",), "python"),
            (("tutorial",), ""),
            (("team", "Fix the parser"), '"preview"')):
        done = box.run(*arguments)
        output = done.stdout + done.stderr
        if "HOSTILE" in output:
            problems.append(f"{arguments[0]}: ran a look-alike module")
        elif done.returncode != 0 or expected not in output.lower():
            problems.append(f"{arguments[0]}: failed with exit {done.returncode}: {output[-300:]}")
    if box.snapshot() != before:
        problems.append("plugin folder changed")
    return problems


def passthrough_problems(box: Sandbox) -> list:
    """Arguments, standard input and exit status reach the command unchanged."""
    (box.plugin / "agency/doctor.py").write_text(PROBE, encoding="utf-8")
    arguments = ["a  b", '"q"', "$HOME", "*", "--help-me", ""]
    done = box.run("doctor", *arguments, stdin="line one\nline two\n")
    problems = []
    if done.returncode != 7:
        problems.append(f"exit status not passed through: {done.returncode}")
    try:
        seen_arguments, seen_input = json.loads(done.stdout)
    except ValueError:
        return problems + [f"probe did not report: {(done.stdout + done.stderr)[-300:]}"]
    if seen_arguments != arguments:
        problems.append(f"arguments changed: {seen_arguments}")
    if seen_input != "line one\nline two\n":
        problems.append(f"standard input changed: {seen_input!r}")
    return problems


def unknown_problems(box: Sandbox) -> list:
    problems = []
    # intake exists in the package but has no command line.
    for name in ("nosuch", "intake", "../doctor", "__init__"):
        done = box.run(name)
        if done.returncode != 2 or "usage" not in done.stderr.lower():
            problems.append(f"unknown command {name!r}: exit {done.returncode}, expected 2 and usage")
    return problems


def inside_problems(box: Sandbox) -> list:
    """No command runs from inside the plugin; a look-alike sibling still works."""
    problems = []
    write = ("memory", "--db", "notes.db", "--project", "p", "remember", "key", "value")
    link = box.plugin.parent / "link to plugin"
    link.symlink_to(box.plugin / "scripts", target_is_directory=True)
    before = box.snapshot()
    for label, folder in (("root", box.plugin), ("subfolder", box.plugin / "agency"),
                          ("symlink", link)):
        done = box.run(*write, cwd=folder, options=("-I",))
        if (done.returncode != 2 or "project folder" not in done.stderr
                or "python3 -m agency" not in done.stderr or "Traceback" in done.stderr):
            problems.append(f"{label}: not refused: exit {done.returncode}: {done.stderr[-300:]}")
    if box.snapshot() != before:
        problems.append("plugin folder changed")
    done = box.run("--help", cwd=box.plugin, options=("-I",))
    if done.returncode != 0 or "usage" not in done.stdout:
        problems.append(f"launcher help refused: exit {done.returncode}")
    sibling = box.plugin.parent / (box.plugin.name + " sibling")
    sibling.mkdir()
    done = box.run(*write, cwd=sibling, options=("-I",))
    if done.returncode != 0 or not (sibling / "notes.db").is_file():
        problems.append(f"sibling: did not work: exit {done.returncode}: {done.stderr[-300:]}")
    return problems


def deleted_folder_problems(box: Sandbox) -> list:
    """A current folder that no longer exists gives a message, not a traceback."""
    gone = box.plugin.parent / "gone"
    gone.mkdir()
    remove_then_run = ("import os, runpy, sys; os.rmdir(os.getcwd()); path = sys.argv[1]; "
                       "sys.argv = [path, 'doctor']; runpy.run_path(path, run_name='__main__')")
    done = subprocess.run([sys.executable, "-I", "-B", "-c", remove_then_run, str(box.launcher)],
                          cwd=gone, capture_output=True, text=True, timeout=60)
    if done.returncode != 2 or "project folder" not in done.stderr or "Traceback" in done.stderr:
        return [f"deleted folder: exit {done.returncode}: {done.stderr[-300:]}"]
    return []


def modules_with_command_line() -> set:
    return {
        path.stem for path in (ROOT / "agency").glob("*.py")
        if path.stem != "__main__" and 'if __name__ == "__main__":' in path.read_text(encoding="utf-8")
    }


def listed_modules(source: str) -> set:
    """The module-level collection of names that holds "doctor"."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            strings = {n.value for n in ast.walk(node.value)
                       if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            if "doctor" in strings and "team" in strings:
                return strings
    return set()


def module_list_problems(source: str) -> list:
    wanted, listed = modules_with_command_line(), listed_modules(source)
    return ([f"module not offered: {n}" for n in sorted(wanted - listed)]
            + [f"module without a command line: {n}" for n in sorted(listed - wanted)])


def syntax_problems(source: str) -> list:
    """Old interpreters must be able to parse the file to reach the message."""
    try:
        tree = ast.parse(source, feature_version=(3, 7))
        source.encode("ascii")
    except (SyntaxError, UnicodeError) as error:
        return [f"old syntax: {type(error).__name__}"]
    new = (ast.JoinedStr, ast.AnnAssign, ast.NamedExpr, ast.AsyncFunctionDef)
    problems = [f"old syntax: {type(n).__name__}" for n in ast.walk(tree) if isinstance(n, new)]
    problems += ["old syntax: annotation" for n in ast.walk(tree)
                 if (isinstance(n, ast.arg) and n.annotation)
                 or (isinstance(n, ast.FunctionDef) and n.returns)]
    return problems


def version_message_problems(box: Sandbox) -> list:
    """Run the launcher while the interpreter claims to be Python 3.9."""
    pretend = ("import runpy, sys; sys.version_info = (3, 9, 0, 'final', 0); "
               "path = sys.argv[1]; sys.argv = [path, 'doctor']; "
               "runpy.run_path(path, run_name='__main__')")
    done = subprocess.run([sys.executable, "-I", "-B", "-c", pretend, str(box.launcher)],
                          cwd=box.plugin.parent, capture_output=True, text=True, timeout=60)
    if done.returncode == 0 or "3.10" not in done.stderr or "Traceback" in done.stderr:
        return [f"no clear message on an old Python: exit {done.returncode}"]
    return []


class PluginLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.assertTrue((ROOT / LAUNCHER).is_file(), f"{LAUNCHER} is missing")
        self.source = (ROOT / LAUNCHER).read_text(encoding="utf-8")

    def test_commands_ignore_hostile_modules_and_change_nothing(self):
        self.assertEqual(command_problems(Sandbox(self.base)), [])

    def test_documented_isolated_form(self):
        done = Sandbox(self.base).run("--version", options=("-I",))
        self.assertEqual((done.returncode, done.stdout[:7]), (0, "agency "), done.stderr)

    def test_arguments_input_and_exit_status_pass_through(self):
        self.assertEqual(passthrough_problems(Sandbox(self.base)), [])

    def test_unknown_command_exits_2(self):
        self.assertEqual(unknown_problems(Sandbox(self.base)), [])

    def test_offers_exactly_the_modules_with_a_command_line(self):
        self.assertEqual(module_list_problems(self.source), [])

    def test_old_python_gets_a_message(self):
        self.assertEqual(syntax_problems(self.source), [])
        self.assertEqual(version_message_problems(Sandbox(self.base)), [])

    @unittest.skipIf(os.name == "nt", "needs symlinks")
    def test_refuses_to_run_from_inside_the_plugin(self):
        self.assertEqual(inside_problems(Sandbox(self.base)), [])

    @unittest.skipIf(os.name == "nt", "a current folder cannot be removed")
    def test_deleted_current_folder_gets_a_message(self):
        self.assertEqual(deleted_folder_problems(Sandbox(self.base)), [])

    # Negative controls: each breaks a disposable copy and expects that problem.

    def _broken(self, name: str, source: str) -> Sandbox:
        box = Sandbox(self.base / name)
        box.launcher.write_text(source, encoding="utf-8")
        return box

    def _assert_reports(self, problems: list, expected: str):
        self.assertTrue(any(expected in p for p in problems), f"expected {expected!r} in {problems}")

    def test_control_naive_launcher_is_caught(self):
        naive = ("import os, runpy, sys\n"
                 "sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
                 "runpy.run_module('agency.' + sys.argv.pop(1), run_name='__main__', alter_sys=True)\n")
        self._assert_reports(command_problems(self._broken("naive", naive)), "look-alike")

    def test_control_bytecode_is_caught(self):
        self.assertIn("sys.dont_write_bytecode = True", self.source)
        box = self._broken("bytecode", self.source.replace(
            "sys.dont_write_bytecode = True", "sys.dont_write_bytecode = False"))
        self._assert_reports(command_problems(box), "plugin folder changed")

    def test_control_lost_exit_status_arguments_and_input_are_caught(self):
        lossy = ("import os, subprocess, sys\n"
                 "root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
                 "done = subprocess.run([sys.executable, '-B', '-m', 'agency.' + sys.argv[1],\n"
                 "                       *' '.join(sys.argv[2:]).split()], input=b'', cwd=root,\n"
                 "                      env={})\n")
        problems = passthrough_problems(self._broken("lossy", lossy))
        for expected in ("exit status", "arguments changed", "standard input changed"):
            self._assert_reports(problems, expected)

    def test_control_accepting_any_command_is_caught(self):
        self._assert_reports(unknown_problems(self._broken("any", "import sys\nsys.exit(0)\n")),
                             "unknown command 'nosuch'")

    @unittest.skipIf(os.name == "nt", "needs symlinks")
    def test_control_wrong_folder_check_is_caught(self):
        check = "(here + os.sep).startswith(root + os.sep)"
        self.assertIn(check, self.source)
        unguarded = self._broken("unguarded", self.source.replace(check, "False"))
        problems = inside_problems(unguarded)
        for expected in ("root: not refused", "plugin folder changed"):
            self._assert_reports(problems, expected)
        prefix = self._broken("prefix", self.source.replace(check, "here.startswith(root)"))
        self._assert_reports(inside_problems(prefix), "sibling: did not work")

    def test_control_module_list_drift_is_caught(self):
        self.assertIn('"doctor", ', self.source)
        self._assert_reports(module_list_problems(self.source.replace('"watch",', '"intake",')),
                             "module not offered: watch")
        self._assert_reports(module_list_problems(self.source.replace('"watch",', '"intake",')),
                             "module without a command line: intake")

    def test_control_new_syntax_and_missing_message_are_caught(self):
        self._assert_reports(syntax_problems(self.source + "\nx = f'{1}'\n"), "JoinedStr")
        self.assertIn("(3, 10)", self.source)
        box = self._broken("old", self.source.replace("(3, 10)", "(3, 0)"))
        self._assert_reports(version_message_problems(box), "no clear message")


if __name__ == "__main__":
    unittest.main()
