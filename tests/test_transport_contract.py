"""Adversarial stdlib process-level transport contract tests for agency.remote.

Uses synthetic local fixture executables standing in for OpenSSH. Never
contacts any network host or external service and uses no credentials.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import agency
from agency import remote

_PACKAGE_ROOT = str(Path(agency.__file__).resolve().parent.parent)


def _write_executable(directory: str, name: str, body: str) -> str:
    path = Path(directory) / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


def _signed_request(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "version": remote.PROTOCOL_VERSION,
        "id": "0123456789abcdef0123456789abcdef",
        "approved": True,
        "provider": "claude",
        "request": "Contract check",
        "timeout": 15,
    }
    body.update(overrides)
    if "digest" not in overrides:
        body["digest"] = remote.compute_request_digest(
            version=body["version"],  # type: ignore[arg-type]
            request_id=str(body["id"]),
            approved=body["approved"],  # type: ignore[arg-type]
            provider=str(body["provider"]),
            request=str(body["request"]),
            timeout=body["timeout"],  # type: ignore[arg-type]
        )
    return body


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_until_dead(pids: list[int], *, deadline_s: float = 3.0) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if not any(_pid_is_alive(pid) for pid in pids):
            return True
        time.sleep(0.05)
    return not any(_pid_is_alive(pid) for pid in pids)


def _wait_for_file(path: Path, *, deadline_s: float = 5.0) -> str:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


@unittest.skipUnless(os.name == "posix", "POSIX executable transport test")
class OutboundContractTests(unittest.TestCase):
    def test_outbound_envelope_has_exact_schema_no_extraneous_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture_path = Path(tmp) / "outbound.bin"
            fake_ssh = _write_executable(
                tmp,
                "fake_ssh",
                f"""
import hashlib, json, sys
raw = sys.stdin.buffer.read()
with open({str(capture_path)!r}, "wb") as fh:
    fh.write(raw)
req = json.loads(raw.decode("utf-8"))
reply = "ok"
canonical = json.dumps(
    {{"id": req["id"], "ok": True, "reply": reply, "version": 1}},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {{
    "version": 1,
    "id": req["id"],
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}}
sys.stdout.buffer.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
""",
            )
            reply = remote.run_remote(
                host="worker-box",
                provider="claude",
                request="Check outbound bytes — café",
                timeout=25,
                approve=True,
                ssh_executable=fake_ssh,
            )
            self.assertEqual(reply, "ok")

            raw = capture_path.read_bytes()
            # Must be pure ASCII compact JSON with no leading/trailing whitespace or extra bytes.
            text = raw.decode("ascii")
            parsed = json.loads(text)
            expected_keys = {"version", "id", "approved", "provider", "request", "timeout", "digest"}
            self.assertEqual(set(parsed.keys()), expected_keys)
            reencoded = json.dumps(parsed, separators=(",", ":"), ensure_ascii=True)
            self.assertEqual(text, reencoded)
            self.assertEqual(parsed["version"], remote.PROTOCOL_VERSION)
            self.assertIs(parsed["approved"], True)
            self.assertEqual(parsed["provider"], "claude")
            self.assertEqual(parsed["request"], "Check outbound bytes — café")
            self.assertEqual(parsed["timeout"], 25)
            self.assertEqual(
                parsed["digest"],
                remote.compute_request_digest(
                    version=parsed["version"],
                    request_id=parsed["id"],
                    approved=parsed["approved"],
                    provider=parsed["provider"],
                    request=parsed["request"],
                    timeout=parsed["timeout"],
                ),
            )

    def test_outbound_environment_and_cwd_strip_secrets_and_unrelated_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "meta.json"
            fake_ssh = _write_executable(
                tmp,
                "fake_ssh",
                f"""
import hashlib, json, os, sys
raw = sys.stdin.buffer.read()
req = json.loads(raw.decode("utf-8"))
meta = {{
    "env": dict(os.environ),
    "cwd": os.getcwd(),
    "cwd_entries": os.listdir(os.getcwd()),
    "argv": sys.argv,
}}
with open({str(meta_path)!r}, "w", encoding="utf-8") as fh:
    json.dump(meta, fh)
reply = "env-ok"
canonical = json.dumps(
    {{"id": req["id"], "ok": True, "reply": reply, "version": 1}},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode("utf-8")
resp = {{
    "version": 1,
    "id": req["id"],
    "ok": True,
    "reply": reply,
    "digest": hashlib.sha256(canonical).hexdigest(),
}}
sys.stdout.buffer.write(json.dumps(resp).encode("utf-8"))
""",
            )
            injected_env = {
                "FAKE_API_KEY": "should-not-leak-1",
                "FAKE_AUTH_TOKEN": "should-not-leak-2",
                "FAKE_SECRET_VALUE": "should-not-leak-3",
                "FAKE_PASSWORD": "should-not-leak-4",
                "UNRELATED_CUSTOM_VAR": "should-not-leak-5",
            }
            with mock.patch.dict(os.environ, injected_env, clear=False):
                reply = remote.run_remote(
                    host="worker-box",
                    provider="neon",
                    request="Verify env isolation",
                    timeout=60,
                    approve=True,
                    ssh_executable=fake_ssh,
                )
            self.assertEqual(reply, "env-ok")

            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            child_env: dict[str, str] = meta["env"]
            allowed_names = set(remote._ENV_ALLOWED) | {"NO_COLOR"}
            for key in child_env:
                self.assertIn(key, allowed_names, f"unexpected env var forwarded: {key}")
            for secret_key in injected_env:
                self.assertNotIn(secret_key, child_env)
            self.assertEqual(child_env.get("NO_COLOR"), "1")

            # Child must run in an isolated empty temp directory, not caller cwd.
            self.assertNotEqual(meta["cwd"], os.getcwd())
            self.assertEqual(meta["cwd_entries"], [])
            # ConnectTimeout must be clamped to 15 even when timeout=60.
            self.assertIn("ConnectTimeout=15", meta["argv"])
            self.assertEqual(meta["argv"][-3:], ["--", "worker-box", remote.REMOTE_COMMAND])


@unittest.skipUnless(os.name == "posix", "POSIX executable transport test")
class CancellationContractTests(unittest.TestCase):
    def _write_spawning_ssh(self, directory: str, pids_path: Path) -> str:
        return _write_executable(
            directory,
            "ssh",
            f"""
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(pids_path)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}} {{child.pid}}\\n")
    fh.flush()
time.sleep(60)
""",
        )

    def test_timeout_on_default_waitid_path_kills_ssh_and_grandchild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pids_path = Path(tmp) / "pids.txt"
            fake_ssh = self._write_spawning_ssh(tmp, pids_path)
            with self.assertRaises(remote.RemoteError) as ctx:
                remote.run_remote(
                    host="worker-box",
                    provider="claude",
                    request="Hang until timeout",
                    timeout=1,
                    approve=True,
                    ssh_executable=fake_ssh,
                )
            self.assertIn("timed out", str(ctx.exception).lower())
            pids = [int(tok) for tok in _wait_for_file(pids_path).split()]
            self.assertEqual(len(pids), 2)
            self.assertTrue(
                _wait_until_dead(pids),
                f"leaked process group members after timeout: {pids}",
            )

    def test_keyboard_interrupt_kills_ssh_and_grandchild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pids_path = Path(tmp) / "pids.txt"
            fake_ssh = self._write_spawning_ssh(tmp, pids_path)

            def interrupt_after_spawn(pid: int, timeout: int) -> bool:
                _wait_for_file(pids_path)
                raise KeyboardInterrupt("simulated user cancel")

            with (
                mock.patch.object(remote, "_has_waitid", return_value=True),
                mock.patch.object(remote, "_exited_within", side_effect=interrupt_after_spawn),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    remote.run_remote(
                        host="worker-box",
                        provider="claude",
                        request="Cancel mid-flight",
                        timeout=30,
                        approve=True,
                        ssh_executable=fake_ssh,
                    )

            pids = [int(tok) for tok in pids_path.read_text(encoding="utf-8").split()]
            self.assertEqual(len(pids), 2)
            self.assertTrue(
                _wait_until_dead(pids),
                f"leaked process group members after KeyboardInterrupt: {pids}",
            )

    def test_sigint_to_sender_process_cleans_up_ssh_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pids_path = Path(tmp) / "pids.txt"
            fake_ssh = self._write_spawning_ssh(tmp, pids_path)
            env = dict(os.environ)
            # Only the fixture directory: a lookup can never reach a real ssh.
            # The fixture's absolute shebang needs no PATH to execute.
            env["PATH"] = tmp
            self.assertEqual(shutil.which("ssh", path=env["PATH"]), fake_ssh)
            env["PYTHONPATH"] = _PACKAGE_ROOT
            sender = subprocess.Popen(
                [
                    sys.executable, "-m", "agency.remote",
                    "--host", "worker-box",
                    "--provider", "claude",
                    "--request", "Cancel via SIGINT",
                    "--timeout", "30",
                    "--approve",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                pids = [int(tok) for tok in _wait_for_file(pids_path).split()]
                sender.send_signal(signal.SIGINT)
                sender.wait(timeout=5)
            finally:
                if sender.poll() is None:
                    sender.kill()
                    sender.wait(timeout=5)
                if sender.stdout is not None:
                    sender.stdout.close()
                if sender.stderr is not None:
                    sender.stderr.close()

            self.assertNotEqual(sender.returncode, 0)
            self.assertEqual(len(pids), 2)
            self.assertTrue(
                _wait_until_dead(pids),
                f"leaked ssh process group after SIGINT to sender: {pids}",
            )


@unittest.skipUnless(os.name == "posix", "POSIX executable transport test")
class SenderMalformedEnvelopeTests(unittest.TestCase):
    def _run_with_response_script(self, body: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_ssh = _write_executable(tmp, "fake_ssh", body)
            with self.assertRaises(remote.RemoteError):
                remote.run_remote(
                    host="worker-box",
                    provider="claude",
                    request="Check malformed response",
                    timeout=10,
                    approve=True,
                    ssh_executable=fake_ssh,
                )

    def test_sender_rejects_malformed_response_envelopes(self) -> None:
        cases: dict[str, str] = {
            "extra_key": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
resp = {"version": 1, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest(), "extra": 1}
sys.stdout.write(json.dumps(resp))
""",
            "missing_digest": """
import json, sys
req = json.loads(sys.stdin.read())
sys.stdout.write(json.dumps({"version": 1, "id": req["id"], "ok": True, "reply": "ok"}))
""",
            "wrong_version_int": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 2}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
sys.stdout.write(json.dumps({"version": 2, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}))
""",
            "boolean_version": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
sys.stdout.write(json.dumps({"version": True, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}))
""",
            "non_bool_ok": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
sys.stdout.write(json.dumps({"version": 1, "id": req["id"], "ok": 1, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}))
""",
            "ok_false": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": False, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
sys.stdout.write(json.dumps({"version": 1, "id": req["id"], "ok": False, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}))
""",
            "whitespace_reply": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "   \\n\\t  "
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
sys.stdout.write(json.dumps({"version": 1, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}))
""",
            "non_dict_json": """
import sys
_ = sys.stdin.read()
sys.stdout.write('["not", "a", "dict"]')
""",
            "non_utf8_bytes": """
import sys
_ = sys.stdin.buffer.read()
sys.stdout.buffer.write(b"\\xff\\xfe\\x80\\x81")
""",
            "trailing_garbage": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
resp = {"version": 1, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest()}
sys.stdout.write(json.dumps(resp) + "\\nTRAILING_DATA")
""",
            "uppercase_digest": """
import hashlib, json, sys
req = json.loads(sys.stdin.read())
reply = "ok"
c = json.dumps({"id": req["id"], "ok": True, "reply": reply, "version": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
resp = {"version": 1, "id": req["id"], "ok": True, "reply": reply, "digest": hashlib.sha256(c).hexdigest().upper()}
sys.stdout.write(json.dumps(resp))
""",
        }
        for name, script in cases.items():
            with self.subTest(case=name):
                self._run_with_response_script(script)

    def test_sender_rejects_oversized_response_stream(self) -> None:
        oversize = remote.MAX_RESPONSE_BYTES + 1024
        with tempfile.TemporaryDirectory() as tmp:
            fake_ssh = _write_executable(
                tmp,
                "fake_ssh",
                f"""
import sys
_ = sys.stdin.buffer.read()
sys.stdout.buffer.write(b"x" * {oversize})
""",
            )
            with self.assertRaises(remote.RemoteError) as ctx:
                remote.run_remote(
                    host="worker-box",
                    provider="claude",
                    request="Check oversize response",
                    timeout=10,
                    approve=True,
                    ssh_executable=fake_ssh,
                )
            self.assertIn("too much output", str(ctx.exception).lower())


@unittest.skipUnless(os.name == "posix", "POSIX executable transport test")
class ReceiverProcessMalformedEnvelopeTests(unittest.TestCase):
    def _run_receiver(self, raw_input: bytes) -> tuple[int, bytes, bytes]:
        env = dict(os.environ)
        env["PYTHONPATH"] = _PACKAGE_ROOT
        proc = subprocess.run(
            [sys.executable, "-m", "agency.remote", "--receive"],
            input=raw_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=10,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def test_receiver_process_rejects_malformed_request_envelopes(self) -> None:
        extra_key = _signed_request()
        extra_key["extra"] = "unexpected"

        bad_version = _signed_request(version=2)
        bool_version = _signed_request()
        bool_version["version"] = True

        bad_id = _signed_request(id="NOT_HEX_ID_123456")
        bool_approved = _signed_request()
        bool_approved["approved"] = 1

        null_req = _signed_request(request="hello\x00world")
        blank_req = _signed_request(request="   \t\n  ")
        zero_timeout = _signed_request(timeout=0)
        bool_timeout = _signed_request()
        bool_timeout["timeout"] = True

        cases: dict[str, bytes] = {
            "empty_stdin": b"",
            "truncated_json": b'{"version":1,"id":"0123456789abcdef',
            "non_utf8": b"\xff\xfe\x00\x01",
            "extra_key": json.dumps(extra_key).encode("utf-8"),
            "wrong_version": json.dumps(bad_version).encode("utf-8"),
            "boolean_version": json.dumps(bool_version).encode("utf-8"),
            "invalid_id": json.dumps(bad_id).encode("utf-8"),
            "non_bool_approved": json.dumps(bool_approved).encode("utf-8"),
            "null_byte_request": json.dumps(null_req).encode("utf-8"),
            "whitespace_request": json.dumps(blank_req).encode("utf-8"),
            "zero_timeout": json.dumps(zero_timeout).encode("utf-8"),
            "boolean_timeout": json.dumps(bool_timeout).encode("utf-8"),
        }

        for name, payload in cases.items():
            with self.subTest(case=name):
                code, out, err = self._run_receiver(payload)
                self.assertNotEqual(code, 0)
                self.assertEqual(err, b"")
                body = json.loads(out.decode("utf-8"))
                self.assertIs(body["ok"], False)
                self.assertEqual(body["version"], remote.PROTOCOL_VERSION)
                self.assertIn("error", body)

    def test_receiver_process_rejects_oversized_request_payload(self) -> None:
        raw = b"{" + b" " * (remote.MAX_PAYLOAD_BYTES + 64) + b"}"
        code, out, err = self._run_receiver(raw)
        self.assertNotEqual(code, 0)
        self.assertEqual(err, b"")
        body = json.loads(out.decode("utf-8"))
        self.assertIs(body["ok"], False)
        self.assertIn("limit", body["error"].lower())

    def test_receiver_process_rejects_empty_and_oversized_runner_output(self) -> None:
        valid_payload = json.dumps(_signed_request()).encode("utf-8")
        for label, runner_expr in (
            ("empty_reply", 'lambda p, r, *, timeout=90: "   \\n  "'),
            ("oversized_reply", f'lambda p, r, *, timeout=90: "a" * {remote.MAX_OUTPUT_BYTES + 1}'),
        ):
            with self.subTest(case=label):
                code_str = (
                    "import sys\n"
                    f"sys.path.insert(0, {_PACKAGE_ROOT!r})\n"
                    "from agency import remote\n"
                    f"raise SystemExit(remote.main(['--receive'], runner={runner_expr}))\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", code_str],
                    input=valid_payload,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, b"")
                body = json.loads(proc.stdout.decode("utf-8"))
                self.assertIs(body["ok"], False)
                self.assertEqual(body["id"], "0123456789abcdef0123456789abcdef")


if __name__ == "__main__":
    unittest.main()
