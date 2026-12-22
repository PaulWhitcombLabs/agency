"""Digest-bound acceptance verification for reviewed unified Git patches.

Workflow:
1. Run ``preview`` offline to validate the pinned revision, unified Git patch,
   explicit allowlist of tracked UTF-8 files, fixed stdlib ``unittest`` command,
   and timeout, producing a canonical SHA-256 approval digest.
2. Run ``verify`` with the exact approval digest and explicit test approval to
   apply the patch inside ``agency.workspace.workspace``'s disposable detached
   Git clone and execute the fixed ``unittest`` command.

CLI usage:
    python3 -m agency.acceptance preview --revision <40-hex> --patch <file> --allow <path> [--allow <path> ...] [--timeout 60]
    python3 -m agency.acceptance verify --repo <dir> --revision <40-hex> --patch <file> --allow <path> [...] --approval-digest <64-hex> --approve-tests [--timeout 60]

Authority limits:
- Trusted developer inputs only. This module narrows git and test execution; it
  is not a security sandbox and does not contain hostile code.
- Never modifies the source repository and never creates git commits, branches,
  tags, or pushes.
- No custom shell commands, no network access, and no dependency installs.
- Code execution is refused unless the exact preview digest and explicit test
  approval are both supplied.
- On success, returns a structured receipt containing SHA-256 hashes of the
  actual diff, test suite, and test results, never raw diff or output contents.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
from typing import Iterable

from . import workspace as ws

__all__ = [
    "AcceptanceError",
    "AcceptancePreview",
    "AcceptanceReceipt",
    "ApprovalError",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_OUTPUT_BYTES",
    "MAX_PATCH_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "PatchValidationError",
    "TestFailureError",
    "UNITTEST_ARGS",
    "main",
    "preview",
    "verify",
]

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 600
MAX_PATCH_BYTES = ws.MAX_FILE_BYTES
MAX_OUTPUT_BYTES = 65_536
MAX_RESULT_BYTES = 4_096

UNITTEST_ARGS = ("-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v")
CANONICAL_COMMAND = ("python3", *UNITTEST_ARGS)

_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$")
_UNITTEST_HARNESS = """
import json
import os
import sys
import unittest

fd = int(sys.argv[1])
nonce = sys.argv[2]
sys.path.insert(0, os.getcwd())

loader = unittest.TestLoader()
suite = loader.discover(start_dir="tests", top_level_dir=".")
discovered = suite.countTestCases()
runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=2)
result = runner.run(suite)

payload = {
    "completed": True,
    "discovered": discovered,
    "errors": len(result.errors),
    "expected_failures": len(result.expectedFailures),
    "failures": len(result.failures),
    "nonce": nonce,
    "skipped": len(result.skipped),
    "tests_run": result.testsRun,
    "unexpected_successes": len(result.unexpectedSuccesses),
    "was_successful": bool(result.wasSuccessful()),
}
data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
with os.fdopen(fd, "wb") as handle:
    handle.write(data)
    handle.flush()

sys.exit(0 if result.wasSuccessful() else 1)
""".strip()
_FORBIDDEN_PATCH_PREFIXES = (
    "new file mode ",
    "deleted file mode ",
    "old mode ",
    "new mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "GIT binary patch",
    "Binary files ",
)
_SENSITIVE_FILENAMES = frozenset({
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "makefile",
    "dockerfile",
    "requirements.txt",
    "secrets",
    "credentials",
    "id_rsa",
    "id_ed25519",
})
_SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".env"})


class AcceptanceError(Exception):
    """Base error for acceptance preview or verification failures."""


class PatchValidationError(AcceptanceError):
    """The revision, allowlist, timeout, or unified patch failed validation."""


class ApprovalError(AcceptanceError):
    """Test execution was not authorized by an exact digest and explicit approval."""


class TestFailureError(AcceptanceError):
    """The fixed unittest suite failed, timed out, or ran zero tests."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int,
        tests_run: int,
        results_sha256: str,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.tests_run = tests_run
        self.results_sha256 = results_sha256
        self.timed_out = timed_out


@dataclass(frozen=True)
class AcceptancePreview:
    """Offline preview binding all execution parameters into one approval digest."""

    digest: str
    revision: str
    patch_sha256: str
    allowlist: tuple[str, ...]
    patched_files: tuple[str, ...]
    command: tuple[str, ...]
    timeout: int

    def as_dict(self) -> dict[str, object]:
        return {
            "allowlist": list(self.allowlist),
            "command": list(self.command),
            "digest": self.digest,
            "patch_sha256": self.patch_sha256,
            "patched_files": list(self.patched_files),
            "revision": self.revision,
            "timeout": self.timeout,
        }


@dataclass(frozen=True)
class AcceptanceReceipt:
    """Structured receipt for a passing acceptance run, containing hashes only."""

    status: str
    digest: str
    revision: str
    patch_sha256: str
    actual_diff_sha256: str
    applied_files_sha256: str
    tests_sha256: str
    results_sha256: str
    allowlist: tuple[str, ...]
    changed_files: tuple[str, ...]
    command: tuple[str, ...]
    timeout: int
    tests_run: int
    returncode: int
    output_truncated: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "actual_diff_sha256": self.actual_diff_sha256,
            "allowlist": list(self.allowlist),
            "applied_files_sha256": self.applied_files_sha256,
            "changed_files": list(self.changed_files),
            "command": list(self.command),
            "digest": self.digest,
            "output_truncated": self.output_truncated,
            "patch_sha256": self.patch_sha256,
            "results_sha256": self.results_sha256,
            "returncode": self.returncode,
            "revision": self.revision,
            "status": self.status,
            "tests_run": self.tests_run,
            "tests_sha256": self.tests_sha256,
            "timeout": self.timeout,
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_sha256(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return _sha256_bytes(encoded)


def _validate_timeout(timeout: int) -> int:
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        raise PatchValidationError("timeout must be an integer number of seconds")
    if timeout < 1 or timeout > MAX_TIMEOUT_SECONDS:
        raise PatchValidationError(f"timeout must be between 1 and {MAX_TIMEOUT_SECONDS} seconds")
    return timeout


def _validate_target_path(relative: str) -> str:
    """Reject unsafe paths, test files, and sensitive files or directories."""
    try:
        clean = ws._safe_relative(relative)
    except ws.WorkspaceError as error:
        raise PatchValidationError(str(error)) from error

    parts = clean.split("/")
    for part in parts:
        if part.startswith("."):
            raise PatchValidationError(f"sensitive hidden path is not allowed: {clean}")

    if parts[0].casefold() in {"tests", "test"}:
        raise PatchValidationError(f"changing test files is not allowed: {clean}")

    filename = parts[-1].casefold()
    if filename.startswith("test_") or filename.endswith("_test.py") or filename == "conftest.py":
        raise PatchValidationError(f"changing test files is not allowed: {clean}")

    if filename in _SENSITIVE_FILENAMES or Path(filename).suffix.casefold() in _SENSITIVE_SUFFIXES:
        raise PatchValidationError(f"sensitive path is not allowed: {clean}")

    return clean


def _validate_allowlist(allowlist: Iterable[str]) -> tuple[str, ...]:
    if isinstance(allowlist, (str, bytes)):
        raise PatchValidationError("allowlist must be a sequence of relative file paths")
    paths: set[str] = set()
    for item in allowlist:
        paths.add(_validate_target_path(item))
    if not paths:
        raise PatchValidationError("allowlist must contain at least one file")
    return tuple(sorted(paths))


def _parse_patch(patch_text: str, allowlist: tuple[str, ...]) -> tuple[str, ...]:
    """Validate unified Git patch structure and return sorted modified file paths."""
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise PatchValidationError("patch must be non-empty UTF-8 text")
    try:
        raw = patch_text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PatchValidationError("patch is not valid UTF-8 text") from error
    if len(raw) > MAX_PATCH_BYTES:
        raise PatchValidationError("patch exceeds size limit")

    allowed = set(allowlist)
    seen: set[str] = set()
    current_path: str | None = None
    in_hunk = False
    saw_minus = False
    saw_plus = False
    saw_hunk = False

    def finish_section() -> None:
        if current_path is not None and not (saw_minus and saw_plus and saw_hunk):
            raise PatchValidationError(f"incomplete diff section for {current_path}")

    for line in patch_text.splitlines():
        header = _DIFF_HEADER.match(line)
        if header is not None:
            finish_section()
            left, right = header.group(1), header.group(2)
            if left != right:
                raise PatchValidationError("file renames or mismatched diff paths are not allowed")
            path = _validate_target_path(left)
            if path not in allowed:
                raise PatchValidationError(f"patch modifies unexpected file outside allowlist: {path}")
            if path in seen:
                raise PatchValidationError(f"duplicate diff section for {path}")
            seen.add(path)
            current_path = path
            in_hunk = False
            saw_minus = False
            saw_plus = False
            saw_hunk = False
            continue

        if current_path is None:
            raise PatchValidationError("patch must begin with a unified 'diff --git' header")

        if line.startswith("@@ "):
            in_hunk = True
            saw_hunk = True
            continue

        if not in_hunk:
            if any(line.startswith(prefix) for prefix in _FORBIDDEN_PATCH_PREFIXES):
                raise PatchValidationError(f"unsupported patch operation: {line}")
            if line.startswith("index "):
                parts = line.split()
                if len(parts) >= 3 and parts[2] not in ("100644", "100755"):
                    raise PatchValidationError(f"unsupported file mode in patch: {parts[2]}")
            elif line.startswith("--- "):
                if line != f"--- a/{current_path}":
                    raise PatchValidationError(f"invalid source header for {current_path}")
                saw_minus = True
            elif line.startswith("+++ "):
                if line != f"+++ b/{current_path}":
                    raise PatchValidationError(f"invalid target header for {current_path}")
                saw_plus = True

    finish_section()
    if not seen:
        raise PatchValidationError("patch does not modify any files")
    return tuple(sorted(seen))


def preview(
    revision: str,
    patch_text: str,
    allowlist: Iterable[str],
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> AcceptancePreview:
    """Validate inputs offline and compute the approval digest without running code."""
    try:
        commit = ws._commit_id(revision)
    except ws.WorkspaceError as error:
        raise PatchValidationError(str(error)) from error

    bounded_timeout = _validate_timeout(timeout)
    canonical_allowlist = _validate_allowlist(allowlist)
    patched_files = _parse_patch(patch_text, canonical_allowlist)
    patch_sha256 = _sha256_bytes(patch_text.encode("utf-8"))

    digest = _canonical_json_sha256({
        "allowlist": list(canonical_allowlist),
        "command": list(CANONICAL_COMMAND),
        "patch_sha256": patch_sha256,
        "revision": commit,
        "timeout": bounded_timeout,
    })
    return AcceptancePreview(
        digest=digest,
        revision=commit,
        patch_sha256=patch_sha256,
        allowlist=canonical_allowlist,
        patched_files=patched_files,
        command=CANONICAL_COMMAND,
        timeout=bounded_timeout,
    )


def _require_tracked_utf8(root: Path, relative: str) -> None:
    """Confirm a path is a tracked regular UTF-8 file within the size limit."""
    try:
        target = ws._plain_target(root, relative)
        ws._require_tracked(root, relative)
    except ws.WorkspaceError as error:
        raise PatchValidationError(f"{relative}: {error}") from error

    try:
        data = target.read_bytes()
    except OSError as error:
        raise PatchValidationError(f"{relative}: could not be read") from error
    if len(data) > ws.MAX_FILE_BYTES:
        raise PatchValidationError(f"{relative}: exceeds size limit")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PatchValidationError(f"{relative}: is not valid UTF-8 text") from error


def _hash_tests_tree(root: Path) -> str:
    """Deterministically hash all regular files under root/tests without following symlinks."""
    tests_dir = root / "tests"
    hasher = hashlib.sha256()
    if not tests_dir.exists():
        return hasher.hexdigest()
    if tests_dir.is_symlink() or not tests_dir.is_dir():
        raise PatchValidationError("tests directory must be a real directory")

    entries: list[Path] = []
    for current, dirs, files in os.walk(tests_dir, followlinks=False):
        dirs.sort()
        files.sort()
        base = Path(current)
        for name in dirs:
            if (base / name).is_symlink():
                raise PatchValidationError("tests directory contains a symlink")
        for name in files:
            candidate = base / name
            info = os.lstat(candidate)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise PatchValidationError("tests directory contains a non-regular file")
            entries.append(candidate)

    for path in sorted(entries):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        hasher.update(rel)
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _verify_worktree_changes(root: Path, allowlist: tuple[str, ...]) -> tuple[str, ...]:
    """Ensure only allowlisted tracked files were modified, with no mode or untracked changes."""
    summary = ws._git(root, "diff", "--summary", "HEAD", "--")
    if summary.strip():
        raise PatchValidationError("patch introduced mode, creation, deletion, or rename changes")

    status_raw = ws._git(root, "status", "--porcelain", "-z", "--untracked-files=all")
    allowed = set(allowlist)
    changed: list[str] = []
    for entry in status_raw.split(b"\0"):
        if not entry:
            continue
        if len(entry) < 4:
            raise PatchValidationError("unexpected git status output")
        code = entry[:2].decode("ascii", "replace")
        path = entry[3:].decode("utf-8", "strict")
        if code != " M":
            raise PatchValidationError(f"unexpected file status '{code}' for {path}")
        clean = _validate_target_path(path)
        if clean not in allowed:
            raise PatchValidationError(f"unexpected modified file outside allowlist: {clean}")
        _require_tracked_utf8(root, clean)
        changed.append(clean)

    if not changed:
        raise PatchValidationError("patch produced no working-tree changes")
    return tuple(sorted(changed))


def _hash_applied_files(root: Path, changed_files: tuple[str, ...]) -> str:
    """Deterministically hash the exact post-patch bytes of all changed files."""
    hasher = hashlib.sha256()
    for relative in sorted(changed_files):
        target = ws._plain_target(root, relative)
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(target.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _bound_output(data: bytes | None) -> tuple[bytes, bool]:
    raw = data or b""
    if len(raw) > MAX_OUTPUT_BYTES:
        return raw[:MAX_OUTPUT_BYTES], True
    return raw, False


def _read_pipe_bounded(read_fd: int, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = os.read(read_fd, 4096)
        if not chunk:
            break
        remaining = limit - total
        if remaining > 0:
            chunks.append(chunk[:remaining])
            total += min(len(chunk), remaining)
        if len(chunk) > remaining:
            truncated = True
    return b"".join(chunks), truncated


def _is_nonneg_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_harness_result(raw: bytes, truncated: bool, expected_nonce: str) -> dict[str, object] | None:
    """Independently validate the structured JSON result captured from the harness pipe."""
    if truncated or not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    nonce = parsed.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(nonce, expected_nonce):
        return None
    if not isinstance(parsed.get("completed"), bool) or not isinstance(parsed.get("was_successful"), bool):
        return None
    for key in ("discovered", "tests_run", "failures", "errors", "skipped", "expected_failures", "unexpected_successes"):
        if not _is_nonneg_int(parsed.get(key)):
            return None
    return parsed


def _run_unittest(root: Path, timeout: int) -> tuple[int, int, str, bool]:
    """Run an isolated stdlib unittest harness with structured result capture via pipe.

    Explicitly does not provide a malicious code sandbox guarantee; it prevents
    false positives from forged stderr output, early exits, or zero executed tests.
    """
    test_home = root.parent / "home"
    test_home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(test_home),
        "TMPDIR": str(test_home),
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
    }
    nonce = secrets.token_hex(32)
    read_fd, write_fd = os.pipe()
    write_closed = False
    command = [sys.executable, "-I", "-B", "-c", _UNITTEST_HARNESS, str(write_fd), nonce]
    try:
        try:
            done = subprocess.run(
                command,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                pass_fds=(write_fd,),
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            stdout_b, out_trunc = _bound_output(error.stdout if isinstance(error.stdout, bytes) else None)
            stderr_b, err_trunc = _bound_output(error.stderr if isinstance(error.stderr, bytes) else None)
            results_sha256 = _canonical_json_sha256({
                "output_truncated": out_trunc or err_trunc,
                "returncode": -1,
                "stderr_sha256": _sha256_bytes(stderr_b),
                "stdout_sha256": _sha256_bytes(stdout_b),
                "tests_run": 0,
                "timed_out": True,
            })
            raise TestFailureError(
                f"unittest timed out after {timeout}s",
                returncode=-1,
                tests_run=0,
                results_sha256=results_sha256,
                timed_out=True,
            ) from error
        except OSError as error:
            raise AcceptanceError("unittest process could not be started") from error
        finally:
            os.close(write_fd)
            write_closed = True

        result_raw, result_trunc = _read_pipe_bounded(read_fd, MAX_RESULT_BYTES)
    finally:
        if not write_closed:
            os.close(write_fd)
        os.close(read_fd)

    stdout_b, out_trunc = _bound_output(done.stdout)
    stderr_b, err_trunc = _bound_output(done.stderr)
    truncated = out_trunc or err_trunc
    structured = _parse_harness_result(result_raw, result_trunc, nonce)
    tests_run = int(structured["tests_run"]) if structured is not None else 0

    results_sha256 = _canonical_json_sha256({
        "output_truncated": truncated,
        "returncode": done.returncode,
        "stderr_sha256": _sha256_bytes(stderr_b),
        "stdout_sha256": _sha256_bytes(stdout_b),
        "structured_result_sha256": _sha256_bytes(result_raw),
        "structured_valid": structured is not None,
        "tests_run": tests_run,
        "timed_out": False,
    })

    if done.returncode != 0:
        raise TestFailureError(
            f"unittest failed with status {done.returncode}",
            returncode=done.returncode,
            tests_run=tests_run,
            results_sha256=results_sha256,
        )
    if structured is None or structured["completed"] is not True:
        raise TestFailureError(
            "unittest exited without producing a valid structured result",
            returncode=done.returncode,
            tests_run=0,
            results_sha256=results_sha256,
        )
    discovered = int(structured["discovered"])
    failures = int(structured["failures"])
    errors = int(structured["errors"])
    skipped = int(structured["skipped"])
    unexpected_successes = int(structured["unexpected_successes"])
    if discovered <= 0 or tests_run <= 0:
        raise TestFailureError(
            "unittest ran zero tests; zero tests is never green",
            returncode=done.returncode,
            tests_run=0,
            results_sha256=results_sha256,
        )
    if tests_run != discovered:
        raise TestFailureError(
            f"unittest ran {tests_run} of {discovered} discovered tests",
            returncode=done.returncode,
            tests_run=tests_run,
            results_sha256=results_sha256,
        )
    if (
        structured["was_successful"] is not True
        or failures > 0
        or errors > 0
        or unexpected_successes > 0
    ):
        raise TestFailureError(
            "unittest reported failures or errors",
            returncode=done.returncode,
            tests_run=tests_run,
            results_sha256=results_sha256,
        )
    if tests_run <= skipped:
        raise TestFailureError(
            "all discovered tests were skipped; zero executed tests is never green",
            returncode=done.returncode,
            tests_run=tests_run,
            results_sha256=results_sha256,
        )
    return done.returncode, tests_run, results_sha256, truncated


def verify(
    repo: Path,
    revision: str,
    patch_text: str,
    allowlist: Iterable[str],
    *,
    approval_digest: str,
    approve_tests: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> AcceptanceReceipt:
    """Apply an approved patch in a disposable workspace and run the fixed unittest suite."""
    plan = preview(revision, patch_text, allowlist, timeout=timeout)
    if approve_tests is not True:
        raise ApprovalError("explicit test approval is required before executing tests")
    if not isinstance(approval_digest, str) or not hmac.compare_digest(approval_digest, plan.digest):
        raise ApprovalError("approval digest does not match the offline preview")

    try:
        with ws.workspace(repo, plan.revision) as root:
            for path in plan.allowlist:
                _require_tracked_utf8(root, path)

            patch_bytes = patch_text.encode("utf-8")
            patch_file = root.parent / "candidate.patch"
            patch_file.write_bytes(patch_bytes)
            try:
                if not hmac.compare_digest(_sha256_bytes(patch_file.read_bytes()), plan.patch_sha256):
                    raise PatchValidationError("patch bytes on disk do not match approved digest")
                ws._git(root, "apply", "--check", "--", str(patch_file))
                ws._git(root, "apply", "--", str(patch_file))
            finally:
                patch_file.unlink(missing_ok=True)

            changed_files = _verify_worktree_changes(root, plan.allowlist)
            if changed_files != plan.patched_files:
                raise PatchValidationError("applied changes do not match planned patched files")
            actual_diff = ws.patch(root)
            if _parse_patch(actual_diff, plan.allowlist) != plan.patched_files:
                raise PatchValidationError("actual diff files do not match planned patched files")
            actual_diff_sha256 = _sha256_bytes(actual_diff.encode("utf-8"))
            applied_files_sha256 = _hash_applied_files(root, changed_files)
            tests_sha256 = _hash_tests_tree(root)

            returncode, tests_run, results_sha256, truncated = _run_unittest(root, plan.timeout)
    except ws.WorkspaceError as error:
        raise AcceptanceError(str(error)) from error

    return AcceptanceReceipt(
        status="passed",
        digest=plan.digest,
        revision=plan.revision,
        patch_sha256=plan.patch_sha256,
        actual_diff_sha256=actual_diff_sha256,
        applied_files_sha256=applied_files_sha256,
        tests_sha256=tests_sha256,
        results_sha256=results_sha256,
        allowlist=plan.allowlist,
        changed_files=changed_files,
        command=plan.command,
        timeout=plan.timeout,
        tests_run=tests_run,
        returncode=returncode,
        output_truncated=truncated,
    )


def _read_patch_file(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise PatchValidationError(f"could not read patch file: {path}") from error
    if len(data) > MAX_PATCH_BYTES:
        raise PatchValidationError("patch file exceeds size limit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PatchValidationError("patch file is not valid UTF-8 text") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m agency.acceptance",
        description="Offline preview and digest-approved verification of unified Git patches.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_preview = sub.add_parser("preview", help="validate patch offline and compute approval digest")
    p_preview.add_argument("--revision", required=True, help="40-character lowercase hex commit id")
    p_preview.add_argument("--patch", type=Path, required=True, help="path to UTF-8 unified Git patch")
    p_preview.add_argument("--allow", action="append", required=True, help="allowed tracked UTF-8 file path")
    p_preview.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="test timeout in seconds")

    p_verify = sub.add_parser("verify", help="apply approved patch in disposable clone and run unittest")
    p_verify.add_argument("--repo", type=Path, required=True, help="local trusted git repository")
    p_verify.add_argument("--revision", required=True, help="40-character lowercase hex commit id")
    p_verify.add_argument("--patch", type=Path, required=True, help="path to UTF-8 unified Git patch")
    p_verify.add_argument("--allow", action="append", required=True, help="allowed tracked UTF-8 file path")
    p_verify.add_argument("--approval-digest", required=True, help="exact 64-hex digest from preview")
    p_verify.add_argument("--approve-tests", action="store_true", help="explicitly authorize unittest execution")
    p_verify.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="test timeout in seconds")

    args = parser.parse_args(argv)
    try:
        patch_text = _read_patch_file(args.patch)
        if args.command == "preview":
            result = preview(args.revision, patch_text, args.allow, timeout=args.timeout)
            print(json.dumps(result.as_dict(), indent=2, sort_keys=True, ensure_ascii=True))
            return 0
        receipt = verify(
            args.repo,
            args.revision,
            patch_text,
            args.allow,
            approval_digest=args.approval_digest,
            approve_tests=args.approve_tests,
            timeout=args.timeout,
        )
        print(json.dumps(receipt.as_dict(), indent=2, sort_keys=True, ensure_ascii=True))
        return 0
    except TestFailureError as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 1
    except AcceptanceError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
