import errno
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
from agency.providers import ProviderError, register_model, run_model, supported_providers

FAKE = """#!{python}
import json, os, sys, time
from pathlib import Path
me = Path(__file__).resolve()
mode = (me.parent / "mode").read_text()
args = sys.argv[1:]
seen = dict(argv=args, stdin=sys.stdin.read(), cwd=os.getcwd(), files=os.listdir("."),
            env=dict(os.environ))
if "--settings" in args:
    seen["settings"] = json.loads(args[args.index("--settings") + 1])
Path(str(me) + ".json").write_text(json.dumps(seen))
if mode == "fail":
    sys.stderr.write((me.parent / "stderr").read_text())
    sys.exit(3)
if mode == "hang":
    time.sleep(30)
if mode == "flood":
    sys.stdout.write("x" * 3_000_000)
elif mode == "notjson":
    print("not json at all")
elif me.name == "agy":
    status = "REFUSED" if mode == "refuse" else "SUCCESS"
    num_turns = 2 if mode == "turns" else 1
    print(json.dumps(dict(status=status, num_turns=num_turns, response="neon says hi")))
else:
    print("  claude says hi  ")
"""
SECRET = "synthetic-credential-value"


class CliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.bin, self.home = root / "bin", root / "home"
        self.bin.mkdir()
        self.home.mkdir()
        for name in ("agy", "claude", "codex", "grok"):
            fake = self.bin / name
            fake.write_text(FAKE.format(python=sys.executable))
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.mode("ok")
        env = patch.dict(os.environ, {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "DEMO_API_KEY": SECRET,
            providers.NEON_MODEL_ENV: "gemini-4-neon-high",
        })
        env.start()
        self.addCleanup(env.stop)

    def mode(self, name):
        (self.bin / "mode").write_text(name)

    def seen(self, name):
        return json.loads((self.bin / (name + ".json")).read_text())

    def test_default_providers_exclude_unsafe_or_unregistered(self):
        self.assertEqual(supported_providers(), ("neon", "claude"))
        for name in ("codex", "grok", "agy", "/bin/sh", "../claude", ""):
            with self.assertRaises(ProviderError):
                run_model(name, "hello")
        self.assertEqual(sorted(p.name for p in self.bin.glob("*.json")), [])

    def test_claude_gets_prompt_on_stdin_with_tools_disabled(self):
        self.assertEqual(run_model("claude", "say hi"), "claude says hi")
        seen = self.seen("claude")
        self.assertEqual(seen["argv"], [
            "-p", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--setting-sources", "", "--output-format", "text"])
        self.assertEqual(seen["stdin"], "say hi")
        self.assertEqual(seen["files"], [])
        self.assertNotEqual(seen["cwd"], os.getcwd())
        self.assertFalse(Path(seen["cwd"]).exists())
        self.assertNotIn("DEMO_API_KEY", seen["env"])
        self.assertNotIn(SECRET, json.dumps(seen["env"]))

    def test_neon_uses_fixed_flags_and_reads_success_response(self):
        self.assertEqual(run_model("neon", "say hi", timeout=7), "neon says hi")
        seen = self.seen("agy")
        argv = seen["argv"]
        expected_settings = {
            "permissions": {
                "deny": [
                    "read_file(*)", "write_file(*)", "command(*)",
                    "read_url(*)", "execute_url(*)", "mcp(*)",
                ]
            }
        }
        self.assertEqual(argv, [
            "--no-server", "--disable-slash-commands", "--model",
            "gemini-4-neon-high", "--settings", json.dumps(expected_settings),
            "--output-format", "json", "--print-timeout", "7s", "--print",
            "Use no tools. Answer only this brief:\nsay hi",
        ])
        self.assertEqual(seen["settings"], providers.NEON_SETTINGS)
        self.assertEqual(seen["settings"], expected_settings)
        self.assertEqual(seen["files"], [])
        self.assertEqual(seen["stdin"], "")
        self.assertEqual(seen["env"].get("XDG_RUNTIME_DIR"), "/run/user/1000")
        self.assertEqual(seen["env"].get("DBUS_SESSION_BUS_ADDRESS"),
                         "unix:path=/run/user/1000/bus")
        self.assertNotIn(SECRET, json.dumps(seen["env"]))

    def test_neon_sends_exactly_the_configured_model(self):
        self.assertEqual(providers.NEON_MODEL_ENV, "AGENCY_NEON_MODEL")
        for model in ("gemini-4-neon", "gemini-4-neon-xhigh", "gemini-4.5-neon-low"):
            with self.subTest(model=model), \
                 patch.dict(os.environ, {providers.NEON_MODEL_ENV: model}):
                self.assertEqual(run_model("neon", "say hi"), "neon says hi")
                seen = self.seen("agy")
                self.assertEqual(seen["argv"].count("--model"), 1)
                self.assertEqual(seen["argv"][seen["argv"].index("--model") + 1], model)
                self.assertNotIn(providers.NEON_MODEL_ENV, seen["env"])

    def test_neon_without_a_configured_model_never_starts(self):
        del os.environ[providers.NEON_MODEL_ENV]  # restored by the setUp patch
        with self.assertRaisesRegex(ProviderError, "AGENCY_NEON_MODEL"):
            run_model("neon", "say hi")
        self.assertEqual(list(self.bin.glob("*.json")), [])
        self.assertEqual(run_model("claude", "say hi"), "claude says hi")

    def test_neon_rejects_invalid_models_without_echo_or_process(self):
        for model in ("", " ", "neon", "default", "claude-opus", "gemini-4-pro",
                      "--settings", "-gemini-4-neon", "gemini-4-neon --yolo",
                      "gemini-4-neon-high\n", " gemini-4-neon", "gemini-4-neon;id",
                      "gemini-4-neon-$(id)", "gemini-4-neon-", "gemini-4-neon--high",
                      "GEMINI-4-NEON", "gemini-\u0664-neon", "gemini-4-neon-" + "x" * 17,
                      SECRET):
            with self.subTest(model=model), \
                 patch.dict(os.environ, {providers.NEON_MODEL_ENV: model}):
                with self.assertRaises(ProviderError) as caught:
                    run_model("neon", "say hi")
                self.assertEqual(str(caught.exception), providers.NEON_MODEL_ERROR)
        self.assertEqual(list(self.bin.glob("*.json")), [])

    def test_neon_rejects_other_status_and_non_json(self):
        self.mode("refuse")
        with self.assertRaisesRegex(ProviderError, "neon"):
            run_model("neon", "say hi")
        self.mode("turns")
        with self.assertRaisesRegex(ProviderError, "neon"):
            run_model("neon", "say hi")
        self.mode("notjson")
        with self.assertRaisesRegex(ProviderError, "neon"):
            run_model("neon", "say hi")

    def test_failure_is_scrubbed(self):
        self.mode("fail")
        (self.bin / "stderr").write_text(
            f"auth failed token=abc123 for fixture-contact-42 with {SECRET} "
            f"in {self.home}/.config Authorization: Bearer zzz999 "
            "sk-synthetic0123456789 " + "A1b2C3d4" * 6)
        with self.assertRaises(ProviderError) as caught:
            run_model("claude", "private prompt text")
        text = str(caught.exception)
        self.assertIn("status 3", text)
        for leak in ("auth failed", "abc123", "fixture-contact-42", SECRET,
                     str(self.home), "zzz999", "sk-synthetic0123456789",
                     "A1b2C3d4A1b2", "private prompt text"):
            self.assertNotIn(leak, text)
        self.assertLess(len(text), 500)
        self.assertIsNone(caught.exception.__cause__)

    def test_timeout_stops_the_process_group(self):
        self.mode("hang")
        began = time.monotonic()
        with self.assertRaisesRegex(ProviderError, "timed out"):
            run_model("claude", "say hi", timeout=1)
        self.assertLess(time.monotonic() - began, 15)

    def test_missing_waitid_fallback_success_nonzero_and_timeout(self):
        with patch.object(providers, "_has_waitid", return_value=False):
            with patch.object(providers, "_kill_group", wraps=providers._kill_group) as kill:
                self.assertEqual(run_model("claude", "say hi"), "claude says hi")
                kill.assert_not_called()

            self.mode("fail")
            (self.bin / "stderr").write_text("boom")
            with patch.object(providers, "_kill_group", wraps=providers._kill_group) as kill:
                with self.assertRaisesRegex(ProviderError, "status 3"):
                    run_model("claude", "say hi")
                kill.assert_not_called()

            self.mode("hang")
            began = time.monotonic()
            with patch.object(providers, "_kill_group", wraps=providers._kill_group) as kill:
                with self.assertRaisesRegex(ProviderError, "timed out"):
                    run_model("claude", "say hi", timeout=1)
                kill.assert_called_once()
            self.assertLess(time.monotonic() - began, 15)

    def test_unsupported_waitid_oserror_falls_back_without_signaling_reaped(self):
        with patch.object(providers, "_has_waitid", return_value=True), \
             patch.object(providers.os, "waitid", side_effect=OSError(errno.ENOSYS, "enosys"),
                          create=True), \
             patch.object(providers, "_kill_group", wraps=providers._kill_group) as kill:
            self.assertEqual(run_model("claude", "say hi"), "claude says hi")
            kill.assert_not_called()

    def test_oversized_output_is_rejected(self):
        self.mode("flood")
        with self.assertRaisesRegex(ProviderError, "too much output"):
            run_model("claude", "say hi")

    def test_missing_cli_fails_without_fallback(self):
        (self.bin / "claude").unlink()
        with self.assertRaisesRegex(ProviderError, "not installed"):
            run_model("claude", "say hi")
        self.assertEqual(list(self.bin.glob("*.json")), [])

    def test_invalid_requests_never_start_a_process(self):
        for prompt in ("", "   ", "nul\0byte", "x" * (providers.MAX_PROMPT_BYTES + 1), b"hi"):
            with self.assertRaises(ProviderError):
                run_model("claude", prompt)
        for timeout in (0, -1, 601, 1.5, True, "90"):
            with self.assertRaises(ProviderError):
                run_model("claude", "say hi", timeout=timeout)
        self.assertEqual(list(self.bin.glob("*.json")), [])


class CallbackTests(unittest.TestCase):
    def add(self, name, fn):
        register_model(name, fn)
        self.addCleanup(providers.unregister_model, name)

    def test_registered_callback_is_explicit_and_listed(self):
        calls = []
        self.add("grok", lambda prompt, timeout: calls.append((prompt, timeout)) or "ok")
        self.assertEqual(supported_providers(), ("neon", "claude", "grok"))
        with patch("subprocess.Popen", side_effect=AssertionError("process")):
            self.assertEqual(run_model("grok", "hello", timeout=5), "ok")
        self.assertEqual(calls, [("hello", 5)])
        providers.unregister_model("grok")
        self.assertEqual(supported_providers(), ("neon", "claude"))
        with self.assertRaises(ProviderError):
            run_model("grok", "hello")

    def test_registration_cannot_replace_a_provider(self):
        self.add("local", lambda prompt, timeout: "ok")
        for name, fn in (("local", lambda p, t: "x"), ("claude", lambda p, t: "x"),
                         ("neon", lambda p, t: "x"), ("Bad Name", lambda p, t: "x"),
                         ("/bin/sh", lambda p, t: "x"), ("other", "not callable")):
            with self.assertRaises(ProviderError):
                register_model(name, fn)
        self.assertEqual(run_model("local", "hello"), "ok")

    def test_callback_failures_are_scrubbed(self):
        def broken(prompt, timeout):
            raise RuntimeError("token=abc123 " + prompt)
        self.add("broken", broken)
        self.add("wrong", lambda prompt, timeout: 42)
        self.add("huge", lambda prompt, timeout: "x" * (providers.MAX_OUTPUT_BYTES + 1))
        with self.assertRaises(ProviderError) as caught:
            run_model("broken", "private prompt text")
        self.assertEqual(str(caught.exception), "broken callback failed")
        self.assertNotIn("RuntimeError", str(caught.exception))
        self.assertNotIn("abc123", str(caught.exception))
        self.assertNotIn("private prompt text", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        for name in ("wrong", "huge"):
            with self.assertRaises(ProviderError):
                run_model(name, "hello")


if __name__ == "__main__":
    unittest.main()
