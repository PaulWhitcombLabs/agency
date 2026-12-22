"""Independent subprocess acceptance tests for ``python3 -m examples.workflow [--json]``.

Each test runs the command from a disposable clean copy of the source checkout
with no live credentials, no external services, and no modifications to the
checkout. Host-dependent tests that require Git and Linux OS isolation are
skipped explicitly with the reason when the host cannot provide them; a skipped
run is not evidence that isolated delivery works.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable
import unittest

from agency import isolation as iso

REPO_ROOT = Path(__file__).resolve().parent.parent
TIMEOUT_SECONDS = 120
CHECKOUT_ENTRIES = (
    "agency",
    "docs",
    "examples",
    "skills",
    "tests",
    "LICENSE",
    "README.md",
    "SHOWCASE.md",
    "pyproject.toml",
)

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_TEXT_SHA_RE = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,64}\b")
_STANDIN_RE = re.compile(
    r"\b(simulat\w*|stand\s*in\w*|deterministic|synthetic|offline|stub\w*|no\s+live|non\s*live|local\s+only)\b"
)
_LIVE_CLAIM_RE = re.compile(
    r"\blive\s+(?:model|provider|llm|api|slack|credentials?)\b"
)
_NEGATION_BEFORE_RE = re.compile(
    r"\b(no|not|never|without|non|zero|false|avoid\w*|forbid\w*|block\w*)\b"
)
_NEGATION_AFTER_RE = re.compile(
    r"\b(not|never|blocked|disabled|forbidden|unused|prohibited|refused|false|none|off|absent|0)\b"
)
_REMOTE_URL_RE = re.compile(r"(?:https?://|ssh://|git://|git@)", re.IGNORECASE)

HAS_GIT = shutil.which("git") is not None
try:
    iso.check()
    ISOLATION_UNAVAILABLE: str | None = None
except iso.IsolationUnavailable as error:
    ISOLATION_UNAVAILABLE = str(error)

if not HAS_GIT:
    HOST_UNSUPPORTED: str | None = "git is required for disposable local Git delivery"
elif ISOLATION_UNAVAILABLE is not None:
    HOST_UNSUPPORTED = f"OS isolation unavailable: {ISOLATION_UNAVAILABLE}"
else:
    HOST_UNSUPPORTED = None


def _ignore_pycache(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name == "__pycache__" or name.endswith((".pyc", ".pyo"))
    }


def _make_clean_checkout(base: Path) -> Path:
    """Create a clean checkout copy containing only project files (no .git or caches)."""
    checkout = base / "checkout"
    checkout.mkdir()
    for entry in CHECKOUT_ENTRIES:
        src = REPO_ROOT / entry
        if not src.exists() or src.is_symlink():
            continue
        dst = checkout / entry
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=False, ignore=_ignore_pycache)
        else:
            shutil.copy2(src, dst)
    return checkout


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Capture non-bytecode files and hashes so mutations to the checkout are detected."""
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or path.suffix in (".pyc", ".pyo"):
            continue
        if path.is_symlink():
            files[rel.as_posix()] = f"symlink:{os.readlink(path)}"
        elif path.is_file():
            files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _base_env(home: Path, tmpdir: Path, **overrides: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "TMPDIR": str(tmpdir),
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    env.update(overrides)
    return env


def _run_workflow(
    checkout: Path,
    *args: str,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "examples.workflow", *args],
        cwd=checkout,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def _normalize(text: str) -> str:
    return re.sub(r"[_-]+", " ", text).lower()


def _parse_json_object(
    case: unittest.TestCase, proc: subprocess.CompletedProcess[str]
) -> dict[str, Any]:
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        case.fail(
            f"stdout is not valid JSON (returncode={proc.returncode}): {error}\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        )
    case.assertIsInstance(
        payload, dict, f"expected JSON object, got {type(payload).__name__}"
    )
    return payload


def _assert_steps_shape(
    case: unittest.TestCase, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    case.assertIn("steps", payload)
    steps = payload["steps"]
    case.assertIsInstance(steps, list)
    for index, item in enumerate(steps):
        case.assertIsInstance(item, dict, f"step {index} must be a JSON object")
        case.assertIn("name", item, f"step {index} missing 'name'")
        case.assertIn("detail", item, f"step {index} missing 'detail'")
        case.assertIsInstance(item["name"], str, f"step {index} 'name' must be a string")
        case.assertIsInstance(
            item["detail"], str, f"step {index} 'detail' must be a string"
        )
        case.assertTrue(item["name"].strip(), f"step {index} 'name' must be non-empty")
        case.assertTrue(
            item["detail"].strip(), f"step {index} 'detail' must be non-empty"
        )
    return steps


def _assert_valid_full_sha(case: unittest.TestCase, payload: dict[str, Any]) -> str:
    case.assertIn("verified_sha", payload)
    sha = payload["verified_sha"]
    case.assertIsInstance(sha, str, "verified_sha must be a string on success")
    case.assertRegex(
        sha,
        _FULL_SHA_RE,
        f"verified_sha must be a full lowercase hex Git SHA, got {sha!r}",
    )
    case.assertGreater(
        len(set(sha)), 1, f"verified_sha looks like a placeholder value: {sha!r}"
    )
    return sha


def _assert_no_live_flag(case: unittest.TestCase, value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            norm_key = str(key).lower().replace("-", "_")
            if norm_key in {
                "live",
                "live_model",
                "live_provider",
                "use_live",
                "uses_live_model",
            }:
                case.assertIsNot(item, True, f"output must not claim {key}=True")
            _assert_no_live_flag(case, item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_live_flag(case, item)


def _assert_no_live_claim_text(case: unittest.TestCase, text: str) -> None:
    normalized = _normalize(text)
    for match in _LIVE_CLAIM_RE.finditer(normalized):
        before = normalized[max(0, match.start() - 40) : match.start()]
        after = normalized[match.end() : match.end() + 40]
        negated = bool(_NEGATION_BEFORE_RE.search(before)) or bool(
            _NEGATION_AFTER_RE.search(after)
        )
        case.assertTrue(
            negated,
            "output appears to claim live model or service usage without negation: "
            f"{normalized[max(0, match.start() - 25) : match.end() + 25]!r}",
        )


def _first_index(
    texts: list[str],
    predicate: Callable[[str], bool],
    *,
    start: int = 0,
    stop: int | None = None,
) -> int | None:
    end = len(texts) if stop is None else min(stop, len(texts))
    for index in range(start, end):
        if predicate(texts[index]):
            return index
    return None


def _is_request(text: str) -> bool:
    return bool(re.search(r"\b(request|prompt|task|goal|objective|fix both helpers)\b", text))


def _is_team(text: str) -> bool:
    return bool(re.search(r"\b(team|roster|assembl\w*|roles?)\b", text))


def _is_skills(text: str) -> bool:
    return bool(re.search(r"\b(skills?|guides?|catalog)\b", text))


def _is_context(text: str) -> bool:
    return bool(re.search(r"\b(context|journal|memor\w*|entries|notes?)\b", text))


def _is_parallel(text: str) -> bool:
    return bool(re.search(r"\b(parallel\w*|concurren\w*|overlap\w*|simultaneous\w*)\b", text))


def _is_review(text: str) -> bool:
    return bool(
        re.search(r"\breview\w*\b", text)
        and re.search(r"\b(independent|patch|diff|author|sha\w*|accept\w*|pre\s*test)\b", text)
    )


def _is_isolated_red(text: str) -> bool:
    return bool(
        re.search(r"\b(isolat\w*|sandbox\w*|bwrap|bubblewrap)\b", text)
        and re.search(r"\b(red|fail\w*|reject\w*)\b", text)
    )


def _is_correction(text: str) -> bool:
    return bool(
        re.search(r"\b(correct\w*|steer\w*|intake|rule)\b", text)
        and re.search(r"\b(approv\w*|digest|slack|repl\w*|watch\w*|appl\w*|consent)\b", text)
    )


def _is_isolated_green(text: str) -> bool:
    return bool(
        re.search(r"\b(isolat\w*|sandbox\w*|bwrap|bubblewrap)\b", text)
        and re.search(r"\b(green|pass\w*|ok|succeed\w*|verified)\b", text)
    )


def _is_delivery(text: str) -> bool:
    return bool(
        re.search(r"\b(deliver\w*|promot\w*|landing|local\s+git)\b", text)
        and re.search(r"\b(verif\w*|git|sha|commit|branch|bare|readback|confirm\w*)\b", text)
    )


def _assert_workflow_stages_in_order(
    case: unittest.TestCase, steps: list[dict[str, Any]]
) -> None:
    case.assertGreaterEqual(
        len(steps),
        5,
        f"expected multi-stage workflow steps, got only {len(steps)}: {steps!r}",
    )
    texts = [_normalize(f"{step['name']} {step['detail']}") for step in steps]
    names = [step["name"] for step in steps]

    idx_request = _first_index(texts, _is_request)
    idx_team = _first_index(texts, _is_team)
    idx_skills = _first_index(texts, _is_skills)
    idx_context = _first_index(texts, _is_context)

    case.assertIsNotNone(idx_request, f"missing request step in {names!r}")
    case.assertIsNotNone(idx_team, f"missing team selection step in {names!r}")
    case.assertIsNotNone(idx_skills, f"missing skills step in {names!r}")
    case.assertIsNotNone(idx_context, f"missing context step in {names!r}")
    assert idx_request is not None and idx_team is not None
    assert idx_skills is not None and idx_context is not None

    idx_parallel = _first_index(texts, _is_parallel, start=idx_team)
    case.assertIsNotNone(
        idx_parallel, f"missing parallel workers step at/after team selection in {names!r}"
    )
    assert idx_parallel is not None

    idx_review = _first_index(texts, _is_review, start=idx_parallel)
    case.assertIsNotNone(
        idx_review, f"missing independent patch review step at/after parallel workers in {names!r}"
    )
    assert idx_review is not None

    idx_red = _first_index(texts, _is_isolated_red, start=idx_review)
    case.assertIsNotNone(
        idx_red, f"missing real isolated red test step at/after review in {names!r}"
    )
    assert idx_red is not None

    case.assertLessEqual(idx_request, idx_red, f"request must precede red test: {names!r}")
    case.assertLessEqual(idx_skills, idx_red, f"skills must precede red test: {names!r}")
    case.assertLessEqual(idx_context, idx_red, f"context must precede red test: {names!r}")

    idx_correction = _first_index(texts, _is_correction, start=idx_red + 1)
    case.assertIsNotNone(
        idx_correction, f"missing approved correction step after red test in {names!r}"
    )
    assert idx_correction is not None

    idx_green = _first_index(texts, _is_isolated_green, start=idx_correction + 1)
    case.assertIsNotNone(
        idx_green, f"missing isolated green test step after correction in {names!r}"
    )
    assert idx_green is not None

    post_correction = " ".join(texts[idx_correction + 1 : idx_green + 1])
    case.assertRegex(
        post_correction,
        r"\b(re\s*run|rerun|re\s*review|rereview|re\s*verif\w*|corrected|revised|updated|second|after|follow\s*up|review\w*)\b",
        f"expected re-run/re-review evidence between correction and isolated green in {names!r}",
    )

    idx_delivery = _first_index(texts, _is_delivery, start=idx_green)
    case.assertIsNotNone(
        idx_delivery,
        f"missing disposable local Git delivery verification step at/after green test in {names!r}",
    )
    assert idx_delivery is not None
    case.assertLess(idx_red, idx_correction)
    case.assertLess(idx_correction, idx_green)
    case.assertLessEqual(idx_green, idx_delivery)


def _write_network_guard(guard_dir: Path) -> None:
    """Install a sitecustomize.py blocking external sockets and urllib calls."""
    guard_dir.mkdir(parents=True, exist_ok=True)
    code = (
        "import http.client\n"
        "import socket\n"
        "import urllib.request\n\n"
        "_ALLOWED_HOSTS = {'127.0.0.1', '::1', 'localhost', ''}\n"
        "_orig_connect = socket.socket.connect\n"
        "_orig_connect_ex = socket.socket.connect_ex\n"
        "_orig_create_connection = socket.create_connection\n\n"
        "def _check(address):\n"
        "    if isinstance(address, tuple) and address:\n"
        "        host = address[0]\n"
        "        if isinstance(host, str) and host not in _ALLOWED_HOSTS:\n"
        "            raise RuntimeError(f'external network blocked: {host!r}')\n\n"
        "def _connect(self, address):\n"
        "    _check(address)\n"
        "    return _orig_connect(self, address)\n\n"
        "def _connect_ex(self, address):\n"
        "    _check(address)\n"
        "    return _orig_connect_ex(self, address)\n\n"
        "def _create_connection(address, *args, **kwargs):\n"
        "    _check(address)\n"
        "    return _orig_create_connection(address, *args, **kwargs)\n\n"
        "def _blocked(*args, **kwargs):\n"
        "    raise RuntimeError('external HTTP/urllib access blocked')\n\n"
        "socket.socket.connect = _connect\n"
        "socket.socket.connect_ex = _connect_ex\n"
        "socket.create_connection = _create_connection\n"
        "urllib.request.urlopen = _blocked\n"
        "http.client.HTTPConnection.connect = _blocked\n"
        "http.client.HTTPSConnection.connect = _blocked\n"
    )
    (guard_dir / "sitecustomize.py").write_text(code, encoding="utf-8")


class _CheckoutTestCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="agency-workflow-test-")
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.checkout = _make_clean_checkout(self.base)
        self.home = self.base / "home"
        self.tmpdir = self.base / "tmp"
        self.home.mkdir()
        self.tmpdir.mkdir()
        self.before = _snapshot_tree(self.checkout)

    def assert_checkout_and_home_clean(self) -> None:
        self.assertEqual(_snapshot_tree(self.checkout), self.before)
        self.assertEqual(list(self.home.iterdir()), [])


class WorkflowFailClosedAndCliTests(_CheckoutTestCase):
    """Contract and fail-closed checks that run on every host without skipping."""

    def test_unknown_argument_exits_nonzero_without_verifying(self) -> None:
        proc = _run_workflow(
            self.checkout,
            "--unknown-option",
            env=_base_env(self.home, self.tmpdir),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(proc.stderr.strip(), "expected usage or error detail on stderr")
        if proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                self.assertNotEqual(parsed.get("status"), "verified")
        self.assert_checkout_and_home_clean()

    def test_missing_git_fails_closed_in_json_and_text_modes(self) -> None:
        empty_bin = self.base / "empty-bin"
        empty_bin.mkdir()
        no_git_env = _base_env(self.home, self.tmpdir, PATH=str(empty_bin))

        json_proc = _run_workflow(self.checkout, "--json", env=no_git_env)
        self.assertNotEqual(
            json_proc.returncode,
            0,
            "workflow must exit nonzero rather than silently passing without git",
        )
        payload = _parse_json_object(self, json_proc)
        self.assertIn(payload.get("status"), ("unavailable", "failed"))
        _assert_steps_shape(self, payload)
        self.assertIn(payload.get("verified_sha"), (None, ""))

        text_proc = _run_workflow(self.checkout, env=no_git_env)
        self.assertNotEqual(text_proc.returncode, 0)
        self.assertTrue((text_proc.stdout + text_proc.stderr).strip())
        self.assert_checkout_and_home_clean()

    def test_unavailable_isolation_fails_closed_without_silent_pass(self) -> None:
        if ISOLATION_UNAVAILABLE is not None:
            env = _base_env(self.home, self.tmpdir)
            expected_statuses = ("unavailable",) if HAS_GIT else ("unavailable", "failed")
        else:
            # agency.isolation refuses a HOME inside Python's base prefix because mounting it exposes HOME.
            exposed_home = str(Path(sys.base_prefix).resolve())
            env = _base_env(self.home, self.tmpdir, HOME=exposed_home)
            expected_statuses = ("unavailable",)

        json_proc = _run_workflow(self.checkout, "--json", env=env)
        self.assertNotEqual(
            json_proc.returncode,
            0,
            "workflow must exit nonzero when OS isolation is unavailable",
        )
        payload = _parse_json_object(self, json_proc)
        self.assertIn(payload.get("status"), expected_statuses)
        _assert_steps_shape(self, payload)
        self.assertIn(payload.get("verified_sha"), (None, ""))
        combined = _normalize(json_proc.stdout + "\n" + json_proc.stderr)
        self.assertRegex(
            combined,
            r"\b(unavail\w*|isolat\w*|sandbox\w*|bwrap|bubblewrap|git|unsupported|linux)\b",
        )

        text_proc = _run_workflow(self.checkout, env=env)
        self.assertNotEqual(text_proc.returncode, 0)
        self.assertTrue((text_proc.stdout + text_proc.stderr).strip())
        self.assert_checkout_and_home_clean()


@unittest.skipIf(HOST_UNSUPPORTED, HOST_UNSUPPORTED or "")
class WorkflowEndToEndAcceptanceTests(_CheckoutTestCase):
    """Real end-to-end command contract tests on a host supporting Git and OS isolation."""

    def test_json_mode_verifies_full_workflow_contract_on_clean_checkout(self) -> None:
        proc = _run_workflow(
            self.checkout, "--json", env=_base_env(self.home, self.tmpdir)
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"expected exit 0, got {proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )
        payload = _parse_json_object(self, proc)
        self.assertEqual(payload.get("status"), "verified")

        steps = _assert_steps_shape(self, payload)
        _assert_workflow_stages_in_order(self, steps)
        _assert_valid_full_sha(self, payload)

        serialized = json.dumps(payload, sort_keys=True)
        normalized = _normalize(serialized)
        self.assertRegex(
            normalized,
            _STANDIN_RE,
            "JSON output must transparently indicate deterministic/stand-in/offline execution",
        )
        self.assertRegex(
            normalized,
            r"\b(slack|thread|repl\w*|watch\w*|inbox)\b",
            "JSON output should surface the Slack/thread stand-in correction path",
        )
        _assert_no_live_flag(self, payload)
        _assert_no_live_claim_text(self, " ".join(f"{s['name']} {s['detail']}" for s in steps))
        self.assert_checkout_and_home_clean()

    def test_text_mode_is_readable_repeatable_and_leaves_checkout_clean(self) -> None:
        env = _base_env(self.home, self.tmpdir)
        first = _run_workflow(self.checkout, env=env)
        self.assertEqual(
            first.returncode,
            0,
            f"text mode failed (exit {first.returncode})\nstdout={first.stdout}\nstderr={first.stderr}",
        )
        self.assertTrue(first.stdout.strip(), "text mode must emit readable output")
        with self.assertRaises(
            json.JSONDecodeError,
            msg="default mode without --json should emit human-readable text, not raw JSON",
        ):
            json.loads(first.stdout)

        normalized = _normalize(first.stdout)
        for label, pattern in (
            ("team/skills/context", r"\b(team|skills?|guides?|context)\b"),
            ("parallel workers", r"\b(parallel\w*|concurren\w*|overlap\w*)\b"),
            ("independent review", r"\breview\w*\b"),
            ("OS isolation", r"\b(isolat\w*|sandbox\w*|bwrap|bubblewrap)\b"),
            ("isolated red test", r"\b(red|fail\w*|reject\w*)\b"),
            ("approved correction", r"\b(correct\w*|steer\w*|intake|rule)\b"),
            ("isolated green test", r"\b(green|pass\w*|ok|succeed\w*)\b"),
            ("local Git delivery", r"\b(deliver\w*|promot\w*|verif\w*|git|branch)\b"),
            ("stand-in disclosure", _STANDIN_RE.pattern),
        ):
            with self.subTest(stage=label):
                self.assertRegex(normalized, pattern)
        self.assertRegex(
            first.stdout,
            _TEXT_SHA_RE,
            "text output should report the verified local Git commit SHA",
        )
        _assert_no_live_claim_text(self, first.stdout)
        self.assert_checkout_and_home_clean()

        # Repeat in the same clean checkout to prove no leftover state causes collisions.
        second = _run_workflow(self.checkout, "--json", env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        payload = _parse_json_object(self, second)
        self.assertEqual(payload.get("status"), "verified")
        _assert_valid_full_sha(self, payload)
        self.assert_checkout_and_home_clean()

    def test_no_external_services_no_credential_leaks_and_genuine_local_git(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None

        guard_dir = self.base / "pyguard"
        _write_network_guard(guard_dir)

        trap_bin = self.base / "trap-bin"
        trap_bin.mkdir()
        git_log = self.base / "git.log"
        trap_log = self.base / "trap.log"

        git_wrapper = trap_bin / "git"
        git_wrapper.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(git_log))}\n"
            f"exec {shlex.quote(real_git)} \"$@\"\n",
            encoding="utf-8",
        )
        git_wrapper.chmod(0o755)

        for tool in ("agy", "claude", "gh", "ssh", "curl", "wget"):
            script = trap_bin / tool
            script.write_text(
                "#!/bin/sh\n"
                f"printf '%s %s\\n' {shlex.quote(tool)} \"$*\" >> {shlex.quote(str(trap_log))}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            script.chmod(0o755)

        canaries = {
            "SLACK_BOT_TOKEN": "synthetic-canary-value-0001",
            "GITHUB_TOKEN": "synthetic-canary-value-0002",
            "GH_TOKEN": "synthetic-canary-value-0003",
            "OPENAI_API_KEY": "synthetic-canary-value-0004",
            "ANTHROPIC_API_KEY": "synthetic-canary-value-0005",
            "GEMINI_API_KEY": "synthetic-canary-value-0006",
        }
        guarded_path = f"{trap_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
        env = _base_env(
            self.home,
            self.tmpdir,
            PATH=guarded_path,
            PYTHONPATH=str(guard_dir),
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            **canaries,
        )

        proc = _run_workflow(self.checkout, "--json", env=env)
        self.assertEqual(
            proc.returncode,
            0,
            f"guarded run failed (exit {proc.returncode})\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )
        payload = _parse_json_object(self, proc)
        self.assertEqual(payload.get("status"), "verified")
        steps = _assert_steps_shape(self, payload)
        _assert_workflow_stages_in_order(self, steps)
        verified_sha = _assert_valid_full_sha(self, payload)

        self.assertFalse(
            trap_log.exists(),
            f"external CLI must never be invoked: {trap_log.read_text(encoding='utf-8') if trap_log.exists() else ''}",
        )
        combined_output = proc.stdout + "\n" + proc.stderr
        for name, value in canaries.items():
            self.assertNotIn(value, combined_output, f"environment variable {name} leaked")

        self.assertTrue(git_log.is_file(), "expected genuine local Git commands to execute")
        git_lines = git_log.read_text(encoding="utf-8").splitlines()
        joined_git = "\n".join(git_lines)
        self.assertTrue(
            any(re.search(r"\binit\b", line) for line in git_lines),
            "expected disposable local Git repository initialization",
        )
        self.assertTrue(
            any(re.search(r"\bclone\b", line) for line in git_lines),
            "expected disposable Git clone during verification or promotion",
        )
        apply_count = sum(
            1
            for line in git_lines
            if re.search(r"\bapply\b", line) and "--check" not in line
        )
        self.assertGreaterEqual(
            apply_count,
            2,
            f"expected real patch application for both red and green runs, saw {apply_count}",
        )
        self.assertTrue(
            any(re.search(r"\bpush\b", line) for line in git_lines),
            "expected real local push to disposable bare repository",
        )
        self.assertTrue(
            any(re.search(r"\bls-remote\b", line) for line in git_lines),
            "expected read-only Git delivery readback verification (ls-remote)",
        )
        self.assertIn(
            verified_sha,
            joined_git,
            "verified_sha must match a real local Git commit produced during this run",
        )
        self.assertIsNone(
            _REMOTE_URL_RE.search(joined_git),
            "local workflow must never pass an external remote URL to Git",
        )
        self.assertNotIn(
            str(self.checkout),
            joined_git,
            "disposable Git operations must not target the checkout directory",
        )
        if not self.base.is_relative_to(REPO_ROOT):
            self.assertNotIn(
                str(REPO_ROOT),
                joined_git,
                "disposable Git operations must not target the host repository checkout",
            )
        self.assert_checkout_and_home_clean()


if __name__ == "__main__":
    unittest.main()
