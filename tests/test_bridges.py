import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agency import providers
from agency.bridges import register_bridge
from agency.providers import ProviderError, run_model, supported_providers

ADAPTER = """#!{python}
import json, os, sys, time
from pathlib import Path

me = Path(__file__).resolve()
mode = (me.parent / "mode").read_text(encoding="utf-8").strip()
raw_stdin = sys.stdin.read()
seen = dict(
    argv=sys.argv[1:],
    stdin=raw_stdin,
    cwd=os.getcwd(),
    files=os.listdir("."),
    env=dict(os.environ),
)
Path(str(me) + ".seen.json").write_text(json.dumps(seen), encoding="utf-8")

if mode == "fail":
    sys.stderr.write("secret-stderr-token=abc123")
    sys.exit(4)
if mode == "hang":
    time.sleep(30)
if mode == "flood":
    sys.stdout.write("x" * 3_000_000)
    sys.exit(0)
if mode == "notjson":
    print("not json at all")
    sys.exit(0)
if mode == "listjson":
    print(json.dumps(["not", "an", "object"]))
    sys.exit(0)

req = json.loads(raw_stdin)
req_id = req.get("request_id")

if mode == "missing_id":
    print(json.dumps(dict(text="hello")))
elif mode == "wrong_id":
    print(json.dumps(dict(request_id="wrong-id", text="hello")))
elif mode == "bad_id_type":
    print(json.dumps(dict(request_id=123, text="hello")))
elif mode == "missing_text":
    print(json.dumps(dict(request_id=req_id)))
elif mode == "bad_text_type":
    print(json.dumps(dict(request_id=req_id, text=42)))
elif mode == "empty_text":
    print(json.dumps(dict(request_id=req_id, text="   ")))
else:
    print(json.dumps(dict(request_id=req_id, text=f"  bridge:{me.name}:{req['prompt']}  ")))
"""

SECRET = "synthetic-bridge-secret-value"


def render_adapter() -> str:
    # Only the interpreter placeholder is replaced; str.format would raise
    # KeyError on the literal braces in the adapter's f-string.
    return ADAPTER.replace("{python}", sys.executable)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.bin = root / "bin"
        self.home = root / "home"
        self.bin.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        self.mode("ok")
        env = patch.dict(
            os.environ,
            {
                "PATH": str(self.bin),
                "HOME": str(self.home),
                "DEMO_API_KEY": SECRET,
                "OPENAI_API_KEY": SECRET,
                "XAI_API_KEY": SECRET,
                "ANTHROPIC_API_KEY": SECRET,
                "AUTH_TOKEN": SECRET,
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def mode(self, name: str) -> None:
        (self.bin / "mode").write_text(name, encoding="utf-8")

    def make_adapter(self, filename: str, mode_bits: int = 0o700) -> Path:
        path = self.bin / filename
        path.write_text(render_adapter(), encoding="utf-8")
        path.chmod(mode_bits)
        return path

    def seen(self, path: Path) -> dict:
        return json.loads(Path(str(path) + ".seen.json").read_text(encoding="utf-8"))

    def register(self, name: str, executable, *, approve=True) -> None:
        register_bridge(name, executable, approve=approve)
        self.addCleanup(providers.unregister_model, name)

    def test_adapter_template_keeps_literal_braces(self):
        with self.assertRaises(KeyError):
            ADAPTER.format(python=sys.executable)
        rendered = render_adapter()
        self.assertTrue(rendered.startswith("#!" + sys.executable + "\n"))
        self.assertNotIn("{python}", rendered)
        self.assertIn("{me.name}", rendered)
        self.assertIn("{req['prompt']}", rendered)

    def test_requires_explicit_boolean_approval(self):
        exe = self.make_adapter("grok-adapter")
        with self.assertRaises(ProviderError):
            register_bridge("grok", str(exe))
        for bad_approve in (False, None, 1, "yes"):
            with self.assertRaises(ProviderError):
                register_bridge("grok", str(exe), approve=bad_approve)  # type: ignore[arg-type]
        self.assertNotIn("grok", supported_providers())

    def test_rejects_relative_and_invalid_paths(self):
        exe = self.make_adapter("codex-adapter")
        rel = os.path.relpath(exe, os.getcwd())
        for bad_path in (
            rel,
            "codex-adapter",
            "./codex-adapter",
            "",
            "   ",
            str(self.bin),
            str(self.bin / "missing-adapter"),
            str(exe) + "\0extra",
            b"/bin/true",
            None,
        ):
            with self.assertRaises(ProviderError):
                register_bridge("codex", bad_path, approve=True)  # type: ignore[arg-type]
        self.assertNotIn("codex", supported_providers())

    def test_rejects_symlink_executable(self):
        exe = self.make_adapter("real-adapter")
        link = self.bin / "link-adapter"
        link.symlink_to(exe)
        with self.assertRaises(ProviderError):
            register_bridge("grok", str(link), approve=True)
        self.assertNotIn("grok", supported_providers())

    def test_rejects_unsafe_mode_and_ownership(self):
        for name, bits in (
            ("not-exec", 0o600),
            ("group-write", 0o720),
            ("world-write", 0o702),
            ("group-world-write", 0o777),
        ):
            exe = self.make_adapter(name, mode_bits=bits)
            with self.assertRaises(ProviderError):
                register_bridge("grok", str(exe), approve=True)

        exe = self.make_adapter("special-bits", mode_bits=0o700)
        real_stat = os.lstat(exe)
        for bad_mode in (real_stat.st_mode | stat.S_ISUID, real_stat.st_mode | stat.S_ISGID):
            fake_stat = os.stat_result(
                (bad_mode, *real_stat[1:])
            )
            with patch("agency.bridges.os.lstat", return_value=fake_stat):
                with self.assertRaises(ProviderError):
                    register_bridge("grok", str(exe), approve=True)

        other_uid = os.geteuid() + 1
        if other_uid == 0:
            other_uid = 1
        fake_owner_stat = os.stat_result(
            (real_stat.st_mode, real_stat.st_ino, real_stat.st_dev, real_stat.st_nlink,
             other_uid, real_stat.st_gid, real_stat.st_size,
             real_stat.st_atime, real_stat.st_mtime, real_stat.st_ctime)
        )
        with patch("agency.bridges.os.lstat", return_value=fake_owner_stat):
            with self.assertRaises(ProviderError):
                register_bridge("grok", str(exe), approve=True)

    def test_cannot_replace_existing_provider(self):
        exe = self.make_adapter("adapter")
        for existing in ("claude", "neon"):
            with self.assertRaises(ProviderError):
                register_bridge(existing, str(exe), approve=True)
        self.register("grok", str(exe), approve=True)
        with self.assertRaises(ProviderError):
            register_bridge("grok", str(exe), approve=True)

    def test_bridge_roundtrip_protocol_and_environment(self):
        grok_exe = self.make_adapter("grok-adapter")
        codex_exe = self.make_adapter("codex-adapter")
        self.register("grok", str(grok_exe), approve=True)
        self.register("codex", codex_exe, approve=True)

        self.assertIn("grok", supported_providers())
        self.assertIn("codex", supported_providers())

        reply = run_model("grok", "hello bridge", timeout=7)
        self.assertEqual(reply, "bridge:grok-adapter:hello bridge")

        seen = self.seen(grok_exe)
        self.assertEqual(seen["argv"], [])
        self.assertEqual(seen["files"], [])
        self.assertNotEqual(seen["cwd"], os.getcwd())
        self.assertFalse(Path(seen["cwd"]).exists())

        raw_stdin = seen["stdin"]
        self.assertTrue(raw_stdin.endswith("\n"))
        self.assertEqual(raw_stdin.count("\n"), 1)
        payload = json.loads(raw_stdin)
        self.assertEqual(payload["prompt"], "hello bridge")
        self.assertEqual(payload["timeout"], 7)
        self.assertIsInstance(payload["request_id"], str)
        self.assertTrue(payload["request_id"].strip())

        env = seen["env"]
        self.assertEqual(env.get("HOME"), str(self.home))
        for key in ("DEMO_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY", "ANTHROPIC_API_KEY", "AUTH_TOKEN"):
            self.assertNotIn(key, env)
        self.assertNotIn(SECRET, json.dumps(env))

        codex_reply = run_model("codex", "second check", timeout=5)
        self.assertEqual(codex_reply, "bridge:codex-adapter:second check")

    def test_rejects_bad_output_and_oversized_response(self):
        exe = self.make_adapter("grok-adapter")
        self.register("grok", str(exe), approve=True)
        for bad_mode in (
            "notjson",
            "listjson",
            "missing_id",
            "wrong_id",
            "bad_id_type",
            "missing_text",
            "bad_text_type",
            "empty_text",
            "flood",
        ):
            self.mode(bad_mode)
            with self.subTest(mode=bad_mode):
                with self.assertRaises(ProviderError):
                    run_model("grok", "hello")

    def test_rejects_failure_and_timeout_without_fallback(self):
        exe = self.make_adapter("grok-adapter")
        self.register("grok", str(exe), approve=True)

        self.mode("fail")
        with self.assertRaises(ProviderError) as caught:
            run_model("grok", "private prompt text")
        msg = str(caught.exception)
        self.assertNotIn("secret-stderr-token", msg)
        self.assertNotIn("abc123", msg)
        self.assertNotIn("private prompt text", msg)
        self.assertIsNone(caught.exception.__cause__)

        self.mode("hang")
        began = time.monotonic()
        with self.assertRaises(ProviderError):
            run_model("grok", "hello", timeout=1)
        self.assertLess(time.monotonic() - began, 15)

    def test_revalidates_executable_before_execution(self):
        exe = self.make_adapter("grok-adapter")
        self.register("grok", str(exe), approve=True)
        exe.chmod(0o777)
        with self.assertRaises(ProviderError):
            run_model("grok", "hello")
        self.assertFalse(Path(str(exe) + ".seen.json").exists())


if __name__ == "__main__":
    unittest.main()
