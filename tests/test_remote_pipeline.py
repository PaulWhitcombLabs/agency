"""End-to-end POSIX process transport tests for agency.remote."""
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

import agency
from agency import remote

_PACKAGE_ROOT = str(Path(agency.__file__).resolve().parent.parent)


def _write_fake_ssh(
    directory: str,
    *,
    expected_host: str,
    sentinel_path: str | None = None,
    tamper_mode: str = "none",
) -> str:
    """Create a synthetic executable that stands in for ssh and runs agency.remote."""
    script_body = f"""#!{sys.executable}
import hashlib
import json
import os
import subprocess
import sys

sentinel = {sentinel_path!r}
if sentinel:
    with open(sentinel, "w", encoding="utf-8") as handle:
        handle.write("called\\n")

assert sys.argv[-3:] == ["--", {expected_host!r}, {remote.REMOTE_COMMAND!r}], sys.argv

receiver_code = '''
import sys
sys.path.insert(0, sys.argv[1])
from agency import remote

def fake_provider(provider: str, request: str, *, timeout: int = 90) -> str:
    return f"reply:{{provider}}:{{timeout}}:{{request}}:✓"

raise SystemExit(remote.main(["--receive"], runner=fake_provider))
'''

raw_in = sys.stdin.buffer.read()
proc = subprocess.run(
    [sys.executable, "-c", receiver_code, {_PACKAGE_ROOT!r}],
    input=raw_in,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    check=False,
)

raw_out = proc.stdout
mode = {tamper_mode!r}
if mode == "tamper_reply" and proc.returncode == 0:
    body = json.loads(raw_out.decode("utf-8"))
    body["reply"] = body["reply"] + " [tampered]"
    raw_out = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
elif mode == "mismatch_id" and proc.returncode == 0:
    body = json.loads(raw_out.decode("utf-8"))
    wrong_id = "0" * 32 if body["id"] != "0" * 32 else "1" * 32
    body["id"] = wrong_id
    canonical = json.dumps(
        {{"id": wrong_id, "ok": True, "reply": body["reply"], "version": body["version"]}},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    body["digest"] = hashlib.sha256(canonical).hexdigest()
    raw_out = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("utf-8")

sys.stdout.buffer.write(raw_out)
sys.stdout.buffer.flush()
raise SystemExit(proc.returncode)
"""
    path = Path(directory) / "fake_ssh"
    path.write_text(script_body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


@unittest.skipUnless(os.name == "posix", "POSIX executable transport test")
class RemotePipelineTests(unittest.TestCase):
    def test_preview_without_approval_does_not_invoke_transport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = str(Path(tmp) / "ssh_called.flag")
            fake_ssh = _write_fake_ssh(
                tmp,
                expected_host="worker-box",
                sentinel_path=sentinel,
            )

            with self.assertRaises(remote.RemoteError):
                remote.run_remote(
                    host="worker-box",
                    provider="claude",
                    request="Preview only",
                    timeout=15,
                    approve=False,
                    ssh_executable=fake_ssh,
                )
            self.assertFalse(Path(sentinel).exists())

            out = io.StringIO()
            err = io.StringIO()
            code = remote.main(
                [
                    "--host", "worker-box",
                    "--provider", "claude",
                    "--request", "Preview only",
                    "--timeout", "15",
                ],
                stdout=out,
                stderr=err,
                ssh_executable=fake_ssh,
            )
            self.assertNotEqual(code, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("approval", err.getvalue().lower())
            self.assertFalse(Path(sentinel).exists())

    def test_round_trip_unicode_across_fresh_receiver_and_different_cwd(self) -> None:
        prompt = "Status check: café — 日本語 — résumé — 🚀"
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other_cwd:
            fake_ssh = _write_fake_ssh(tmp, expected_host="worker-box")
            previous_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                reply = remote.run_remote(
                    host="worker-box",
                    provider="neon",
                    request=prompt,
                    timeout=20,
                    approve=True,
                    ssh_executable=fake_ssh,
                )
            finally:
                os.chdir(previous_cwd)

            self.assertEqual(reply, f"reply:neon:20:{prompt}:✓")

    def test_mismatched_reply_digest_and_id_are_rejected(self) -> None:
        for mode in ("tamper_reply", "mismatch_id"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    fake_ssh = _write_fake_ssh(
                        tmp,
                        expected_host="worker-box",
                        tamper_mode=mode,
                    )
                    with self.assertRaises(remote.RemoteError):
                        remote.run_remote(
                            host="worker-box",
                            provider="claude",
                            request="Verify integrity",
                            timeout=15,
                            approve=True,
                            ssh_executable=fake_ssh,
                        )


if __name__ == "__main__":
    unittest.main()
