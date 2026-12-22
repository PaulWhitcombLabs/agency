"""Tests for OS-isolated acceptance runs.

Policy and refusal tests run everywhere. ``Real*`` tests start an actual
sandbox and are skipped, with the reason, where the host cannot provide one:
a run with those tests skipped is not evidence that isolation works.
"""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agency import acceptance as acc
from agency import isolation as iso

if __package__:
    from .test_acceptance import AcceptanceCase, commit, make_patch, snapshot
else:
    from test_acceptance import AcceptanceCase, commit, make_patch, snapshot

try:
    iso.check()
    UNAVAILABLE = None
except iso.IsolationUnavailable as error:
    UNAVAILABLE = str(error)

GREEN = {
    "pkg/math_ops.py": "def add(a, b):\n    return a + b\n",
    "pkg/format_ops.py": "def label(value):\n    return f'ok:{value}'\n",
}


def good_report():
    """A probe report describing a fully confined process."""
    return {
        "checkout_read": True,
        "checkout_write": False,
        "git_entries": 0,
        "host_read": False,
        "host_write": False,
        "namespaces": {name: f"{name}:[inside]" for name in iso.NAMESPACES},
        "network": False,
        "routes": 0,
        "scratch_write": True,
    }


class IsolationCase(AcceptanceCase):
    def verify(self, revision=None, patch=None, **overrides):
        revision = revision or self.revision
        patch = patch or self.green_patch
        plan = iso.preview(revision, patch, self.allowlist, timeout=30)
        options = {"approval_digest": plan.digest, "approve_tests": True, "timeout": 30, **overrides}
        return iso.verify(self.repo, revision, patch, self.allowlist, **options)


class ApprovalTests(IsolationCase):
    def test_preview_binds_isolation_policy_on_top_of_the_acceptance_digest(self):
        plan = iso.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        plain = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        self.assertEqual(plan.acceptance, plain)
        self.assertNotEqual(plan.digest, plain.digest)
        with mock.patch.object(iso, "POLICY", {**iso.POLICY, "network": "changed"}):
            changed = iso.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        self.assertNotEqual(changed.digest, plan.digest)

    def test_missing_wrong_or_unisolated_approval_starts_nothing(self):
        plain = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        refused = (
            {"approve_tests": False},
            {"approve_tests": 1},
            {"approval_digest": "0" * 64},
            {"approval_digest": None},
            {"approval_digest": "\u00e9"},
            {"approval_digest": plain.digest},
            {"timeout": 31},
        )
        with mock.patch.object(acc.ws, "workspace") as opened, \
                mock.patch.object(iso.subprocess, "run") as run:
            for overrides in refused:
                with self.subTest(overrides=overrides), self.assertRaises(acc.ApprovalError):
                    self.verify(**overrides)
            opened.assert_not_called()
            run.assert_not_called()


class FailClosedTests(IsolationCase):
    def test_unavailable_host_never_falls_back_to_an_unisolated_run(self):
        with mock.patch.object(iso, "_find_bwrap", side_effect=iso.IsolationUnavailable("none")), \
                mock.patch.object(acc.ws, "workspace") as opened, \
                mock.patch.object(iso.subprocess, "run") as run:
            with self.assertRaises(iso.IsolationUnavailable):
                self.verify()
            opened.assert_not_called()
            run.assert_not_called()

    def test_failed_probe_stops_before_project_code_runs(self):
        commands = []

        def refuse(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 1, b"", b"bwrap: not permitted\n")

        # acceptance and workspace share the real subprocess module, so patch only our launcher.
        with mock.patch.object(iso, "_find_bwrap", return_value="/usr/bin/bwrap"), \
                mock.patch.object(iso, "_launch", side_effect=refuse):
            with self.assertRaisesRegex(iso.IsolationUnavailable, "not permitted"):
                self.verify()
        self.assertEqual(len(commands), 1)
        self.assertNotIn(acc._UNITTEST_HARNESS, commands[0])

    def test_changed_acceptance_internals_are_refused_before_running(self):
        def detached(root, timeout):
            raise AssertionError("must not run")

        with mock.patch.object(iso, "_find_bwrap", return_value="/usr/bin/bwrap"), \
                mock.patch.object(acc, "_run_unittest", detached), \
                mock.patch.object(acc.ws, "workspace") as opened:
            with self.assertRaises(iso.IsolationUnavailable):
                self.verify()
            opened.assert_not_called()

    def test_non_linux_is_unavailable(self):
        with mock.patch.object(iso.sys, "platform", "darwin"):
            with self.assertRaises(iso.IsolationUnavailable):
                iso._find_bwrap()

    def test_untrusted_bwrap_binaries_are_refused(self):
        with tempfile.TemporaryDirectory() as holder:
            fake = Path(holder) / "bwrap"
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            fake.chmod(0o777)
            with mock.patch.object(iso.sys, "platform", "linux"), \
                    mock.patch.object(iso, "BWRAP_PATHS", (str(fake),)):
                with self.assertRaises(iso.IsolationUnavailable):
                    iso._find_bwrap()

    def test_every_weakened_report_is_refused(self):
        host = {name: f"{name}:[host]" for name in iso.NAMESPACES}
        self.assertEqual(iso._judge(good_report(), host), iso.CHECKS)
        weakened = [
            {"checkout_read": False},
            {"checkout_write": True},
            {"git_entries": 3},
            {"host_read": True},
            {"host_write": True},
            {"network": True},
            {"routes": 1},
            {"scratch_write": False},
            {"namespaces": {}},
        ]
        weakened += [
            {"namespaces": {**good_report()["namespaces"], name: host[name]}}
            for name in iso.NAMESPACES
        ]
        for change in weakened:
            with self.subTest(change=change), self.assertRaises(iso.IsolationUnavailable):
                iso._judge({**good_report(), **change}, host)
        for junk in ({}, [], None):
            with self.subTest(junk=junk), self.assertRaises(iso.IsolationUnavailable):
                iso._judge(junk, host)


class MountPolicyTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()

    def test_interpreter_prefix_exposing_a_protected_path_is_refused(self):
        secret = self.base / "project"
        secret.mkdir()
        with mock.patch.object(iso.sys, "prefix", str(self.base)):
            with self.assertRaises(iso.IsolationUnavailable):
                iso._system_mounts((secret,))

    def test_symlinked_prefix_cannot_hide_a_protected_path(self):
        secret = self.base / "real" / "project"
        secret.mkdir(parents=True)
        (self.base / "alias").symlink_to(self.base / "real")
        with mock.patch.object(iso.sys, "prefix", str(self.base / "alias")):
            with self.assertRaises(iso.IsolationUnavailable):
                iso._system_mounts((secret,))

    def test_only_the_checkout_and_system_paths_are_mounted_and_read_only(self):
        root, home = self.base / "checkout", self.base / "home"
        prefix = iso._sandbox_prefix("/usr/bin/bwrap", root, home, ["--ro-bind", "/usr", "/usr"])
        self.assertNotIn("--bind", prefix)
        self.assertNotIn("--dev-bind", prefix)
        self.assertNotIn("--share-net", prefix)
        self.assertIn("--unshare-net", prefix)
        self.assertIn("--unshare-user", prefix)
        sources = [prefix[i + 1] for i, part in enumerate(prefix) if part == "--ro-bind"]
        self.assertEqual(sources, ["/usr", str(root)])
        self.assertEqual(prefix[-1], "--")


class EnvironmentTests(unittest.TestCase):
    def test_probe_and_tests_get_a_generic_path_instead_of_the_host_one(self):
        env = {"PATH": "/synthetic/private/bin", "HOME": "/synthetic/home", "LC_ALL": "C"}
        launcher = iso._IsolatedSubprocess("/usr/bin/bwrap", Path("/synthetic/repo"))
        with mock.patch.object(iso, "_system_mounts", return_value=[]), \
                mock.patch.object(iso, "_probe", return_value=iso.CHECKS) as probe, \
                mock.patch.object(iso, "_launch") as launch:
            launcher.run(["program"], cwd=Path("/synthetic/checkout"), env=env)
        expected = {**env, "PATH": os.defpath}
        self.assertEqual(probe.call_args.args[3], expected)
        self.assertEqual(launch.call_args.kwargs["env"], expected)
        self.assertEqual(env["PATH"], "/synthetic/private/bin")  # caller's mapping is untouched


@unittest.skipUnless(sys.platform == "linux", "the probe reads Linux /proc")
class ProbeTests(unittest.TestCase):
    """Run the real probe command directly on the host, where it must be refused."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        base = Path(holder.name).resolve()
        self.root, self.home = base / "checkout", base / "home"
        (self.root / ".git").mkdir(parents=True)
        self.home.mkdir()
        self.env = {"PATH": os.defpath, "HOME": str(self.home), "LC_ALL": "C"}

    def probe_on_host(self, adjust=lambda command: None):
        """Return the probe's own report; ``_probe`` must refuse the unconfined run."""
        finished = []

        def launch(command, **options):
            command = command[1:]  # drop the stand-in sandbox prefix
            adjust(command)
            finished.append(subprocess.run(command, cwd=self.root, **options))
            return finished[-1]

        with mock.patch.object(iso, "_launch", side_effect=launch):
            with self.assertRaisesRegex(iso.IsolationUnavailable, "wrote to the host"):
                iso._probe(["--"], self.root, self.home, self.env)
        return json.loads(finished[0].stdout)

    def test_canary_outside_tmp_is_enough_to_detect_exposure(self):
        def hide_first_canary(command):
            first = command.index(iso._PROBE) + 1
            outer = Path(command[first + 5])
            self.assertFalse(outer.is_relative_to("/tmp"))
            self.assertEqual((outer / "secret").read_text(encoding="ascii"), "synthetic")
            command[first] = str(self.root / "missing")

        report = self.probe_on_host(hide_first_canary)
        self.assertIs(report["host_read"], True)
        self.assertIs(report["host_write"], True)

    def test_outer_canary_hidden_by_the_tmp_mount_is_refused(self):
        with mock.patch.object(iso, "_OUTER_CANARY_DIR", "/tmp"), \
                mock.patch.object(iso, "_launch") as launch:
            with self.assertRaisesRegex(iso.IsolationUnavailable, "outside /tmp"):
                iso._probe(["--"], self.root, self.home, self.env)
            launch.assert_not_called()

    def test_checkout_modules_cannot_shadow_the_probe_imports(self):
        for name in ("json.py", "socket.py"):
            (self.root / name).write_text("raise SystemExit(97)\n", encoding="ascii")
        control = subprocess.run(
            [sys.executable, "-B", "-c", "import socket"], cwd=self.root, env=self.env,
            capture_output=True, check=False)
        self.assertEqual(control.returncode, 97)  # without -I the planted module does load
        self.assertIs(self.probe_on_host()["checkout_read"], True)


class CLITests(IsolationCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = iso.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def patch_args(self):
        path = self.base / "candidate.patch"
        path.write_text(self.green_patch, encoding="utf-8")
        return ["--revision", self.revision, "--patch", str(path),
                "--allow", self.allowlist[0], "--allow", self.allowlist[1]]

    def test_check_reports_unavailable_as_refusal(self):
        with mock.patch.object(iso, "_find_bwrap", side_effect=iso.IsolationUnavailable("none")):
            code, out, err = self.run_cli("check")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Refused", err)

    def test_preview_runs_nothing_and_verify_needs_the_approval_flag(self):
        with mock.patch.object(iso.subprocess, "run") as run:
            code, out, _ = self.run_cli("preview", *self.patch_args())
            self.assertEqual(code, 0)
            digest = json.loads(out)["digest"]
            code, _, err = self.run_cli(
                "verify", "--repo", str(self.repo), *self.patch_args(), "--approval-digest", digest)
            run.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn("approval", err)


@unittest.skipIf(UNAVAILABLE, f"OS isolation unavailable: {UNAVAILABLE}")
class RealIsolationTests(IsolationCase):
    def hostile(self, body):
        """Commit a test module whose single test runs ``body``, and a matching patch."""
        lines = "".join(f"        {line}\n" for line in body.splitlines())
        source = (
            "import os, pathlib, socket, unittest\n\n"
            "class HostileTests(unittest.TestCase):\n"
            "    def test_attempt(self):\n" + lines
        )
        revision = commit(self.repo, {"tests/test_pkg.py": source.encode("utf-8")})
        return revision, make_patch(self.repo, revision, GREEN)

    def test_check_reports_every_named_check(self):
        self.assertEqual(iso.check(), iso.CHECKS)

    def test_excess_read_only_mount_outside_tmp_is_refused(self):
        real_mounts = iso._system_mounts

        def excess(protected):
            return [*real_mounts(protected), "--ro-bind", "/var/tmp", "/var/tmp"]

        with mock.patch.object(iso, "_system_mounts", side_effect=excess):
            with self.assertRaisesRegex(iso.IsolationUnavailable, "host_read_blocked"):
                iso.check()

    def test_green_patch_passes_and_source_is_untouched(self):
        before = snapshot(self.repo)
        receipt = self.verify()
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(receipt.checks, iso.CHECKS)
        self.assertEqual(receipt.acceptance.status, "passed")
        self.assertEqual(receipt.acceptance.tests_run, 1)
        plain = acc.preview(self.revision, self.green_patch, self.allowlist, timeout=30)
        self.assertEqual(receipt.acceptance.digest, plain.digest)
        self.assertNotIn(str(self.base), json.dumps(receipt.as_dict()))

    def test_red_patch_still_fails(self):
        with self.assertRaises(acc.TestFailureError):
            self.verify(patch=self.red_patch)

    def test_project_test_cannot_write_or_read_host_files(self):
        secret = self.base / "secret.txt"
        secret.write_text("synthetic", encoding="ascii")
        escape = self.base / "escape.txt"
        revision, patch = self.hostile(
            f"self.assertFalse(os.path.exists({str(secret)!r}))\n"
            f"self.assertFalse(os.path.exists({str(self.repo)!r}))\n"
            f"with self.assertRaises(OSError):\n"
            f"    pathlib.Path({str(escape)!r}).write_text('x')\n"
            "with self.assertRaises(OSError):\n"
            "    pathlib.Path('pkg/extra.py').write_text('x')\n"
            "pathlib.Path(os.environ['HOME'], 'scratch').write_text('x')"
        )
        self.assertEqual(self.verify(revision, patch).acceptance.tests_run, 1)
        self.assertFalse(escape.exists())

    def test_project_test_cannot_reach_a_host_listener(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
            listener.accept()[0].close()  # control: reachable from the host
            listener.setblocking(False)
            revision, patch = self.hostile(
                "with self.assertRaises(OSError):\n"
                f"    socket.create_connection(('127.0.0.1', {port}), timeout=2)"
            )
            self.assertEqual(self.verify(revision, patch).acceptance.tests_run, 1)
            with self.assertRaises(BlockingIOError):
                listener.accept()

    def test_host_environment_and_git_history_are_hidden(self):
        revision, patch = self.hostile(
            "self.assertNotIn('SYNTHETIC_TOKEN', os.environ)\n"
            "self.assertEqual(os.environ['PATH'], os.defpath)\n"
            "self.assertEqual(os.listdir('.git'), [])\n"
            "self.assertFalse(os.path.exists('/etc/passwd'))"
        )
        host_path = os.environ.get("PATH", os.defpath) + os.pathsep + "/synthetic/private/bin"
        with mock.patch.dict(os.environ, {"SYNTHETIC_TOKEN": "synthetic", "PATH": host_path}):
            self.assertEqual(self.verify(revision, patch).acceptance.tests_run, 1)

    def test_timeout_is_reported(self):
        revision, patch = self.hostile("import time\ntime.sleep(60)")
        plan = iso.preview(revision, patch, self.allowlist, timeout=2)
        with self.assertRaises(acc.TestFailureError) as caught:
            iso.verify(self.repo, revision, patch, self.allowlist,
                       approval_digest=plan.digest, approve_tests=True, timeout=2)
        self.assertTrue(caught.exception.timed_out)


if __name__ == "__main__":
    unittest.main()
