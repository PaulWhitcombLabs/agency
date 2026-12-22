"""Offline unit tests for agency.remote using fixture ssh wrappers and fake runners."""
import errno
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agency import remote


def _write_fixture_script(directory: str, name: str, body: str) -> str:
    path = Path(directory) / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


class HostValidationTests(unittest.TestCase):
    def test_valid_ssh_aliases(self) -> None:
        for alias in ("mybox", "worker-01", "gpu_node", "box.lan", "a"):
            self.assertEqual(remote.validate_host(alias), alias)

    def test_rejects_options_logins_ips_and_metacharacters(self) -> None:
        invalid = (
            "",
            "   ",
            "-oProxyCommand=id",
            "--help",
            "user@mybox",
            "127.0.0.1",
            "10.0.0.5",
            "::1",
            "[::1]",
            "mybox:22",
            "mybox/path",
            "mybox;id",
            "mybox $(id)",
            "mybox\nnext",
            "my..box",
            ".mybox",
            "mybox.",
            "a" * 65,
        )
        for bad in invalid:
            with self.subTest(host=bad):
                with self.assertRaises(remote.RemoteError):
                    remote.validate_host(bad)


class CommandAndApprovalTests(unittest.TestCase):
    def test_build_ssh_command_is_hardened_and_fixed(self) -> None:
        argv = remote.build_ssh_command("/usr/bin/ssh", "mybox", timeout=180)
        self.assertEqual(argv[0], "/usr/bin/ssh")
        self.assertIn("-T", argv)
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("ForwardAgent=no", argv)
        self.assertIn("ForwardX11=no", argv)
        self.assertIn("ClearAllForwardings=yes", argv)
        self.assertIn("PermitLocalCommand=no", argv)
        self.assertIn("ControlMaster=no", argv)
        self.assertIn("ControlPath=none", argv)
        self.assertIn("ControlPersist=no", argv)
        self.assertIn("Tunnel=no", argv)
        self.assertEqual(argv[-3:], ["--", "mybox", remote.REMOTE_COMMAND])

    def test_refuses_without_explicit_approval(self) -> None:
        with self.assertRaises(remote.RemoteError):
            remote.run_remote(
                host="mybox",
                provider="claude",
                request="Hello",
                timeout=30,
                approve=False,
            )

    def test_cli_refuses_without_approve_flag(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = remote.main(
            ["--host", "mybox", "--provider", "claude", "--request", "Hello", "--timeout", "30"],
            stdout=out,
            stderr=err,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("approval", err.getvalue().lower())


class ReceiverTests(unittest.TestCase):
    def _make_payload(self, **overrides: object) -> bytes:
        base: dict[str, object] = {
            "version": remote.PROTOCOL_VERSION,
            "id": "0123456789abcdef0123456789abcdef",
            "approved": True,
            "provider": "claude",
            "request": "Summarize status.",
            "timeout": 30,
        }
        base.update(overrides)
        if "digest" not in overrides:
            base["digest"] = remote.compute_request_digest(
                version=int(base["version"]),  # type: ignore[arg-type]
                request_id=str(base["id"]),
                approved=bool(base["approved"]),
                provider=str(base["provider"]),
                request=str(base["request"]),
                timeout=int(base["timeout"]),  # type: ignore[arg-type]
            )
        return json.dumps(base).encode("utf-8")

    def test_receiver_accepts_valid_payload_and_binds_response(self) -> None:
        calls: list[tuple[str, str, int]] = []

        def fake_runner(provider: str, prompt: str, *, timeout: int = 90) -> str:
            calls.append((provider, prompt, timeout))
            return "  all clear  "

        stdin = io.BytesIO(self._make_payload(provider="neon"))
        stdout = io.BytesIO()
        code = remote.receive_request(stdin, stdout, runner=fake_runner)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("neon", "Summarize status.", 30)])

        body = json.loads(stdout.getvalue().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(body["reply"], "all clear")
        expected_digest = remote.compute_response_digest(
            version=remote.PROTOCOL_VERSION,
            request_id=body["id"],
            ok=True,
            reply=body["reply"],
        )
        self.assertEqual(body["digest"], expected_digest)

    def test_receiver_rejects_unapproved_or_bad_digest_or_provider(self) -> None:
        def fake_runner(provider: str, prompt: str, *, timeout: int = 90) -> str:
            raise AssertionError("runner must not be called")

        cases = (
            self._make_payload(approved=False),
            self._make_payload(provider="codex"),
            self._make_payload(digest="0" * 64),
            b"not-json",
            b"{}",
        )
        for raw in cases:
            with self.subTest(raw=raw[:32]):
                stdout = io.BytesIO()
                code = remote.receive_request(io.BytesIO(raw), stdout, runner=fake_runner)
                self.assertNotEqual(code, 0)
                body = json.loads(stdout.getvalue().decode("utf-8"))
                self.assertFalse(body["ok"])

    def test_receiver_hides_runner_exception_secrets(self) -> None:
        def failing_runner(provider: str, prompt: str, *, timeout: int = 90) -> str:
            raise RuntimeError("TOP_SECRET_TOKEN_12345")

        stdout = io.BytesIO()
        code = remote.receive_request(
            io.BytesIO(self._make_payload()),
            stdout,
            runner=failing_runner,
        )
        self.assertNotEqual(code, 0)
        text = stdout.getvalue().decode("utf-8")
        self.assertNotIn("TOP_SECRET_TOKEN_12345", text)
        body = json.loads(text)
        self.assertFalse(body["ok"])


class FixtureTransportTests(unittest.TestCase):
    def test_cli_happy_path_with_fixture_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                """
import hashlib, json, sys
assert sys.argv[-1] == "python3 -m agency.remote --receive"
req = json.loads(sys.stdin.read())
reply = f"echo:{req['provider']}:{req['request']}"
canonical = json.dumps(
    {"id": req["id"], "ok": True, "reply": reply, "version": 1},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {
    "version": 1,
    "id": req["id"],
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}
sys.stdout.write(json.dumps(resp))
""",
            )
            out = io.StringIO()
            err = io.StringIO()
            code = remote.main(
                [
                    "--host", "mybox",
                    "--provider", "claude",
                    "--request", "Check status",
                    "--timeout", "15",
                    "--approve",
                ],
                stdout=out,
                stderr=err,
                ssh_executable=ssh_script,
            )
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(out.getvalue().strip(), "echo:claude:Check status")

    def test_sender_rejects_malformed_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                "import sys\nsys.stdout.write('not valid json')\n",
            )
            with self.assertRaises(remote.RemoteError):
                remote.run_remote(
                    host="mybox",
                    provider="claude",
                    request="Hello",
                    timeout=10,
                    approve=True,
                    ssh_executable=ssh_script,
                )

    def test_sender_rejects_wrong_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                """
import hashlib, json, sys
_ = sys.stdin.read()
wrong_id = "f" * 32
reply = "ok"
canonical = json.dumps(
    {"id": wrong_id, "ok": True, "reply": reply, "version": 1},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {
    "version": 1,
    "id": wrong_id,
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}
sys.stdout.write(json.dumps(resp))
""",
            )
            with self.assertRaises(remote.RemoteError):
                remote.run_remote(
                    host="mybox",
                    provider="neon",
                    request="Hello",
                    timeout=10,
                    approve=True,
                    ssh_executable=ssh_script,
                )

    def test_sender_handles_nonzero_exit_without_leaking_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                "import sys\nsys.stderr.write('SECRET_REMOTE_STDERR_999')\nsys.exit(255)\n",
            )
            with self.assertRaises(remote.RemoteError) as ctx:
                remote.run_remote(
                    host="mybox",
                    provider="claude",
                    request="Hello",
                    timeout=10,
                    approve=True,
                    ssh_executable=ssh_script,
                )
            self.assertNotIn("SECRET_REMOTE_STDERR_999", str(ctx.exception))

    def test_sender_succeeds_without_waitid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok-no-waitid"
canonical = json.dumps(
    {"id": req["id"], "ok": True, "reply": reply, "version": 1},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {
    "version": 1,
    "id": req["id"],
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}
sys.stdout.write(json.dumps(resp))
""",
            )
            with mock.patch.object(remote, "_has_waitid", return_value=False):
                reply = remote.run_remote(
                    host="mybox",
                    provider="claude",
                    request="Hello",
                    timeout=10,
                    approve=True,
                    ssh_executable=ssh_script,
                )
            self.assertEqual(reply, "ok-no-waitid")

    def test_sender_times_out_and_cleans_up_without_waitid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                "import time\ntime.sleep(30)\n",
            )
            with mock.patch.object(remote, "_has_waitid", return_value=False):
                with self.assertRaises(remote.RemoteError) as ctx:
                    remote.run_remote(
                        host="mybox",
                        provider="claude",
                        request="Hello",
                        timeout=1,
                        approve=True,
                        ssh_executable=ssh_script,
                    )
            self.assertIn("timed out", str(ctx.exception).lower())

    def test_sender_falls_back_when_waitid_raises_enosys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ssh_script = _write_fixture_script(
                tmp,
                "fake_ssh",
                """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok-enosys"
canonical = json.dumps(
    {"id": req["id"], "ok": True, "reply": reply, "version": 1},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {
    "version": 1,
    "id": req["id"],
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}
sys.stdout.write(json.dumps(resp))
""",
            )
            with (
                mock.patch.object(remote, "_has_waitid", return_value=True),
                mock.patch.object(
                    remote,
                    "_exited_within",
                    side_effect=OSError(errno.ENOSYS, "waitid not supported"),
                ),
            ):
                reply = remote.run_remote(
                    host="mybox",
                    provider="claude",
                    request="Hello",
                    timeout=10,
                    approve=True,
                    ssh_executable=ssh_script,
                )
            self.assertEqual(reply, "ok-enosys")


# Two-, three- and four-byte UTF-8 characters, all escaped on the wire.
_WIDE_UNITS = ("\u00e9", "\u20ac", "\U0001f600")


def _text_of_size(unit: str, size: int) -> str:
    """Return mostly non-ASCII text that is exactly size bytes of UTF-8."""
    count, padding = divmod(size, len(unit.encode("utf-8")))
    return unit * count + "a" * padding


def _write_receiver_fixture(directory: str, prompt: str, reply: str) -> str:
    """Write a local ssh stand-in that runs the real receiver with a fake runner.

    prompt and reply are Python expressions, so large texts stay out of the script.
    """
    root = str(Path(remote.__file__).resolve().parents[1])
    return _write_fixture_script(
        directory,
        "fake_ssh",
        f"""
import sys
sys.path.insert(0, {root!a})
from agency import remote

def runner(provider, prompt, *, timeout):
    if prompt != {prompt}:
        raise ValueError("prompt changed in transit")
    return {reply}

sys.exit(remote.receive_request(sys.stdin.buffer, sys.stdout.buffer, runner=runner))
""",
    )


class NonAsciiWireLimitTests(unittest.TestCase):
    def _run(self, ssh_script: str, request: str) -> str:
        return remote.run_remote(
            host="mybox",
            provider="claude",
            request=request,
            timeout=60,
            approve=True,
            ssh_executable=ssh_script,
        )

    def test_content_limits_are_unchanged(self) -> None:
        self.assertEqual(remote.MAX_PROMPT_BYTES, 100_000)
        self.assertEqual(remote.MAX_OUTPUT_BYTES, 1_000_000)

    def test_max_size_non_ascii_prompt_reaches_receiver(self) -> None:
        for unit in _WIDE_UNITS:
            with self.subTest(unit=ascii(unit)), tempfile.TemporaryDirectory() as tmp:
                prompt = _text_of_size(unit, remote.MAX_PROMPT_BYTES)
                self.assertEqual(len(prompt.encode("utf-8")), remote.MAX_PROMPT_BYTES)
                count, padding = divmod(remote.MAX_PROMPT_BYTES, len(unit.encode("utf-8")))
                expected = f"{unit!a} * {count} + 'a' * {padding}"
                ssh_script = _write_receiver_fixture(tmp, expected, "'ok'")
                self.assertEqual(self._run(ssh_script, prompt), "ok")

    def test_max_size_non_ascii_reply_reaches_sender(self) -> None:
        for unit in _WIDE_UNITS:
            with self.subTest(unit=ascii(unit)), tempfile.TemporaryDirectory() as tmp:
                reply = _text_of_size(unit, remote.MAX_OUTPUT_BYTES)
                self.assertEqual(len(reply.encode("utf-8")), remote.MAX_OUTPUT_BYTES)
                count, padding = divmod(remote.MAX_OUTPUT_BYTES, len(unit.encode("utf-8")))
                produced = f"{unit!a} * {count} + 'a' * {padding}"
                ssh_script = _write_receiver_fixture(tmp, "'Hello'", produced)
                received = self._run(ssh_script, "Hello")
                # Compare as a boolean to avoid dumping a huge diff on failure.
                self.assertTrue(received == reply, "reply changed in transit")

    # The over-limit cases are mostly ASCII so that they stay small on the wire
    # and are rejected by the content limit rather than by a transport bound.

    def test_sender_and_receiver_reject_prompt_one_byte_over_limit(self) -> None:
        prompt = "a" * (remote.MAX_PROMPT_BYTES - 1) + "\u00e9"
        with mock.patch.object(remote, "_run_ssh") as run_ssh:
            with self.assertRaisesRegex(remote.RemoteError, "request exceeds"):
                self._run("unused-ssh", prompt)
        run_ssh.assert_not_called()

        request_id = "0" * 32
        payload = {
            "version": remote.PROTOCOL_VERSION,
            "id": request_id,
            "approved": True,
            "provider": "claude",
            "request": prompt,
            "timeout": 30,
            "digest": remote.compute_request_digest(
                version=remote.PROTOCOL_VERSION,
                request_id=request_id,
                approved=True,
                provider="claude",
                request=prompt,
                timeout=30,
            ),
        }
        runner = mock.Mock()
        stdout = io.BytesIO()
        code = remote.receive_request(
            io.BytesIO(json.dumps(payload).encode("utf-8")), stdout, runner=runner,
        )
        self.assertNotEqual(code, 0)
        self.assertIn("request exceeds", json.loads(stdout.getvalue())["error"])
        runner.assert_not_called()

    def test_sender_and_receiver_reject_reply_one_byte_over_limit(self) -> None:
        reply = "a" * (remote.MAX_OUTPUT_BYTES - 1) + "\u00e9"
        request_id = "0" * 32
        raw = json.dumps({
            "version": remote.PROTOCOL_VERSION,
            "id": request_id,
            "ok": True,
            "reply": reply,
            "digest": remote.compute_response_digest(
                version=remote.PROTOCOL_VERSION,
                request_id=request_id,
                ok=True,
                reply=reply,
            ),
        }).encode("utf-8")
        with self.assertRaisesRegex(remote.RemoteError, "exceeds output limit"):
            remote._decode_response(raw, request_id)

        with tempfile.TemporaryDirectory() as tmp:
            produced = f"'a' * {remote.MAX_OUTPUT_BYTES - 1} + '\\u00e9'"
            ssh_script = _write_receiver_fixture(tmp, "'Hello'", produced)
            # The receiver refuses and exits non-zero, so no reply is returned.
            with self.assertRaisesRegex(remote.RemoteError, "exited with status 1"):
                self._run(ssh_script, "Hello")


if __name__ == "__main__":
    unittest.main()
