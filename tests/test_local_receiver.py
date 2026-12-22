"""Offline local loopback subprocess tests for agency.remote --receive.

Exercises the full ``python -m agency.remote --receive`` -> ``agency.providers``
wiring using synthetic fixture CLIs on an isolated PATH with a fresh HOME, no
SSH, no real accounts, and no network access.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agency import remote

try:
    from .test_remote import _write_fixture_script
except ImportError:
    from test_remote import _write_fixture_script

REPO_ROOT = Path(__file__).resolve().parent.parent
ECHO_MARKER = "synthetic-echo-ok"
AMBIENT_SECRET = "synthetic-ambient-secret-do-not-leak"
REQUEST_ID = "0123456789abcdef0123456789abcdef"
NEON_MODEL = "gemini-4-neon-test"

_CLAUDE_FIXTURE = f"""
import json, os, sys
from pathlib import Path

me = Path(__file__).resolve()
prompt = sys.stdin.read()
Path(str(me) + ".json").write_text(
    json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}),
    encoding="utf-8",
)
sys.stdout.write(f"{ECHO_MARKER}:{{prompt}}")
"""

_AGY_FIXTURE = f"""
import json, os, sys
from pathlib import Path

me = Path(__file__).resolve()
args = sys.argv[1:]
prompt = args[args.index("--print") + 1]
prefix = "Use no tools. Answer only this brief:\\n"
if prompt.startswith(prefix):
    prompt = prompt[len(prefix):]
Path(str(me) + ".json").write_text(
    json.dumps({{"argv": args, "cwd": os.getcwd(), "env": dict(os.environ)}}),
    encoding="utf-8",
)
sys.stdout.write(json.dumps({{
    "status": "SUCCESS",
    "num_turns": 1,
    "response": f"{ECHO_MARKER}:{{prompt}}",
}}))
"""


class LocalReceiverLoopbackTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="agency-loopback-")
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.bin_dir = root / "bin"
        self.home_dir = root / "home"
        self.tmp_dir = root / "tmp"
        self.work_dir = root / "work"
        for directory in (self.bin_dir, self.home_dir, self.tmp_dir, self.work_dir):
            directory.mkdir(mode=0o700)
        _write_fixture_script(str(self.bin_dir), "claude", _CLAUDE_FIXTURE)
        _write_fixture_script(str(self.bin_dir), "agy", _AGY_FIXTURE)

    def _receiver_env(self) -> dict[str, str]:
        return {
            "PATH": str(self.bin_dir),
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.tmp_dir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONPATH": str(REPO_ROOT),
            "AGENCY_NEON_MODEL": NEON_MODEL,
            "AMBIENT_API_KEY": AMBIENT_SECRET,
            "AMBIENT_SECRET_TOKEN": AMBIENT_SECRET,
        }

    def _make_payload(self, **overrides: object) -> bytes:
        envelope: dict[str, object] = {
            "version": remote.PROTOCOL_VERSION,
            "id": REQUEST_ID,
            "approved": True,
            "provider": "claude",
            "request": "Synthetic status check",
            "timeout": 15,
        }
        envelope.update(overrides)
        if "digest" not in overrides:
            envelope["digest"] = remote.compute_request_digest(
                version=envelope["version"],  # type: ignore[arg-type]
                request_id=str(envelope["id"]),
                approved=bool(envelope["approved"]),
                provider=str(envelope["provider"]),
                request=str(envelope["request"]),
                timeout=int(envelope["timeout"]),  # type: ignore[arg-type]
            )
        return json.dumps(envelope, separators=(",", ":"), ensure_ascii=True).encode("utf-8")

    def _run_receiver(self, payload: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "agency.remote", "--receive"],
            input=payload,
            capture_output=True,
            cwd=str(self.work_dir),
            env=self._receiver_env(),
            timeout=20,
            check=False,
        )

    def _assert_child_isolated(self, cli_name: str) -> None:
        recorded = self.bin_dir / f"{cli_name}.json"
        self.assertTrue(recorded.exists(), f"expected {cli_name} fixture to run")
        seen = json.loads(recorded.read_text(encoding="utf-8"))
        env = seen["env"]
        self.assertNotIn("AMBIENT_API_KEY", env)
        self.assertNotIn("AMBIENT_SECRET_TOKEN", env)
        self.assertNotIn(AMBIENT_SECRET, json.dumps(env))
        self.assertEqual(env.get("HOME"), str(self.home_dir))
        self.assertEqual(env.get("PATH"), str(self.bin_dir))
        self.assertEqual(env.get("NO_COLOR"), "1")
        self.assertNotEqual(seen["cwd"], str(self.work_dir))
        self.assertFalse(Path(seen["cwd"]).exists())

    def test_claude_unicode_roundtrip_and_no_ambient_secret(self) -> None:
        unicode_prompt = "Unicode check: café, naïve, 日本語, Ελληνικά, 🚀"
        proc = self._run_receiver(
            self._make_payload(provider="claude", request=unicode_prompt)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertNotIn(AMBIENT_SECRET.encode("utf-8"), proc.stdout)
        self.assertNotIn(AMBIENT_SECRET.encode("utf-8"), proc.stderr)

        reply = remote._decode_response(proc.stdout, REQUEST_ID)
        self.assertEqual(reply, f"{ECHO_MARKER}:{unicode_prompt}")
        self._assert_child_isolated("claude")

    def test_neon_unicode_roundtrip_and_no_ambient_secret(self) -> None:
        unicode_prompt = "Neon check: résumé, über, 東京, кириллица, ✅"
        proc = self._run_receiver(
            self._make_payload(provider="neon", request=unicode_prompt)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertNotIn(AMBIENT_SECRET.encode("utf-8"), proc.stdout)
        self.assertNotIn(AMBIENT_SECRET.encode("utf-8"), proc.stderr)

        reply = remote._decode_response(proc.stdout, REQUEST_ID)
        self.assertEqual(reply, f"{ECHO_MARKER}:{unicode_prompt}")
        self._assert_child_isolated("agy")
        seen = json.loads((self.bin_dir / "agy.json").read_text(encoding="utf-8"))
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], NEON_MODEL)
        # The receiver reads the model setting; the CLI child must not inherit it.
        self.assertNotIn("AGENCY_NEON_MODEL", seen["env"])

    def test_disallowed_protocol_rejected_without_invoking_provider(self) -> None:
        cases = (
            ("version-2", self._make_payload(version=remote.PROTOCOL_VERSION + 1)),
            ("version-0", self._make_payload(version=0)),
            ("version-str", self._make_payload(version="1")),
            ("unapproved", self._make_payload(approved=False)),
            ("disallowed-provider", self._make_payload(provider="codex")),
            ("bad-digest", self._make_payload(digest="0" * 64)),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                proc = self._run_receiver(payload)
                self.assertNotEqual(proc.returncode, 0)
                body = json.loads(proc.stdout.decode("utf-8"))
                self.assertFalse(body["ok"])
                self.assertTrue(body.get("error"))
                self.assertNotIn(AMBIENT_SECRET, proc.stdout.decode("utf-8", "replace"))
        self.assertEqual(list(self.bin_dir.glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
