"""Optional OS isolation for approved acceptance tests, using installed bubblewrap.

``agency.acceptance.verify`` still does all the work: disposable clone, patch
checks, unittest harness and receipt. This module only changes how its one test
process is started, placing it in unprivileged Linux namespaces with no network
and no writable host path.

CLI usage:
    python3 -m agency.isolation check
    python3 -m agency.isolation preview --revision <40-hex> --patch <file> --allow <path> [...]
    python3 -m agency.isolation verify --repo <dir> --revision <40-hex> --patch <file> --allow <path> [...] --approval-digest <64-hex> --approve-tests

Authority limits:
- Fails closed. If bubblewrap is missing, untrusted or blocked by the host, or a
  probe finds any gap, nothing from the project runs. There is no fallback.
- Never installs anything, uses sudo, or changes host settings.
- The approval digest covers the isolation policy as well as the patch, so an
  ordinary acceptance digest does not authorize an isolated run, or vice versa.
- Reduces exposure; it is not a guarantee against hostile code. The kernel is
  shared, there is no syscall filter, and only time is limited, not CPU, memory
  (including tmpfs scratch space) or processes. Tests share a process with the
  harness that reports on them.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hmac
import json
import os
from pathlib import Path
import pwd
import socket
import stat
import subprocess
import sys
import tempfile
import types
from typing import Any, Callable, Iterable, Sequence

from . import acceptance as acc

__all__ = [
    "CHECKS",
    "IsolatedPreview",
    "IsolatedReceipt",
    "IsolationUnavailable",
    "POLICY",
    "check",
    "main",
    "preview",
    "verify",
]

BWRAP_PATHS = ("/usr/bin/bwrap", "/usr/local/bin/bwrap")
NAMESPACES = ("user", "mnt", "pid", "net", "ipc", "uts")
PROBE_TIMEOUT_SECONDS = 20
CHECKS = (
    "host_write_blocked",
    "host_read_blocked",
    "checkout_read_only",
    "git_history_hidden",
    "network_blocked",
    "namespaces_separate",
)
# Part of the approval digest: change this whenever the sandbox arguments or environment change.
POLICY = {
    "checkout": "read-only, .git hidden",
    "host_files": "read-only system and interpreter directories only",
    "namespaces": list(NAMESPACES),
    "network": "none",
    "path": "generic system default",
    "scratch": "ephemeral HOME and /tmp",
    "tool": "bubblewrap",
    "version": 2,
}

_MARKER = ".agency-isolation-probe"
# The sandbox always covers /tmp, so a canary there cannot reveal other excess mounts.
_OUTER_CANARY_DIR = "/var/tmp"
_PROBE = """
import json, os, socket, sys

canary, checkout, home, port = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
marker = sys.argv[5]
canaries = (canary, sys.argv[6])

def attempt(action):
    try:
        action()
    except OSError:
        return False
    return True

def write(directory):
    with open(os.path.join(directory, marker), "x") as handle:
        handle.write("probe")

def routes():
    with open("/proc/net/route") as handle:
        return len([line for line in handle if line.strip()]) - 1

print(json.dumps({
    "checkout_read": attempt(lambda: os.listdir(checkout)),
    "checkout_write": attempt(lambda: write(checkout)),
    "git_entries": len(os.listdir(os.path.join(checkout, ".git"))),
    "host_read": any([attempt(lambda: open(os.path.join(c, "secret")).close()) for c in canaries]),
    "host_write": any([attempt(lambda: write(c)) for c in canaries]),
    "namespaces": {n: os.readlink("/proc/self/ns/" + n) for n in sys.argv[7:]},
    "network": attempt(lambda: socket.create_connection(("127.0.0.1", port), timeout=2).close()),
    "routes": routes(),
    "scratch_write": attempt(lambda: write(home)),
}))
""".strip()


class IsolationUnavailable(acc.AcceptanceError):
    """Real isolation could not be established, so no project code was run."""


@dataclass(frozen=True)
class IsolatedPreview:
    """An acceptance preview plus a digest that also binds the isolation policy."""

    digest: str
    acceptance: acc.AcceptancePreview

    def as_dict(self) -> dict[str, object]:
        return {"acceptance": self.acceptance.as_dict(), "digest": self.digest, "isolation": POLICY}


@dataclass(frozen=True)
class IsolatedReceipt:
    """The unchanged acceptance receipt plus the checks that passed just before the run."""

    digest: str
    acceptance: acc.AcceptanceReceipt
    checks: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "acceptance": self.acceptance.as_dict(),
            "checks": list(self.checks),
            "digest": self.digest,
            "isolation": POLICY,
        }


def _find_bwrap() -> str:
    """Return a root-owned, non-setuid bubblewrap from a fixed path; PATH is not trusted."""
    if sys.platform != "linux":
        raise IsolationUnavailable("OS isolation requires Linux")
    for candidate in BWRAP_PATHS:
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise IsolationUnavailable(f"{candidate} is not a root-owned, protected program")
        if info.st_mode & (stat.S_ISUID | stat.S_ISGID):
            raise IsolationUnavailable(f"{candidate} is setuid; only unprivileged use is supported")
        return candidate
    raise IsolationUnavailable("bubblewrap (bwrap) is not installed")


def _home_directories() -> list[Path]:
    homes = [os.environ.get("HOME", "")]
    try:
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return [Path(home) for home in homes if home]


def _system_mounts(protected: Iterable[Path]) -> list[str]:
    """Mount /usr and the running interpreter read-only, refusing any that hold protected paths."""
    mounts: list[str] = []
    exposed = [Path("/usr")]
    for name in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            mounts += ["--symlink", os.readlink(path), name]
        elif path.is_dir():
            exposed.append(path)
    for prefix in (Path(sys.base_prefix), Path(sys.prefix)):
        for path in (prefix.resolve(), prefix):
            if not path.is_relative_to("/usr") and path not in exposed:
                exposed.append(path)

    private = [path.resolve() for path in (*protected, *_home_directories())]
    for path in exposed:
        if any(item.is_relative_to(path.resolve()) for item in private):
            raise IsolationUnavailable(
                "a directory Python needs also contains the project, workspace or home directory")
        mounts += ["--ro-bind", str(path), str(path)]
    # Library lookup cache only; the rest of /etc stays hidden.
    return [*mounts, "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache"]


def _sandbox_prefix(bwrap: str, root: Path, home: Path, system_mounts: Sequence[str]) -> list[str]:
    """Build the one sandbox command line used for both the probe and the tests."""
    return [
        bwrap,
        "--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
        "--unshare-cgroup-try",
        "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--hostname", "isolated",
        "--tmpfs", "/tmp",
        *system_mounts,
        "--proc", "/proc", "--dev", "/dev",
        "--ro-bind", str(root), str(root),
        "--tmpfs", str(root / ".git"),
        "--tmpfs", str(home),
        "--remount-ro", "/",
        "--chdir", str(root),
        "--",
    ]


def _launch(command: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, cwd="/", **options)


def _judge(report: object, host_namespaces: dict[str, str]) -> tuple[str, ...]:
    """Accept only a complete report in which every escape attempt failed."""
    if not isinstance(report, dict):
        raise IsolationUnavailable("isolation probe returned no usable report")
    inside = report.get("namespaces")
    inside = inside if isinstance(inside, dict) else {}
    passed = {
        "host_write_blocked": report.get("host_write") is False,
        "host_read_blocked": report.get("host_read") is False,
        "checkout_read_only": (report.get("checkout_read") is True
                               and report.get("checkout_write") is False),
        "git_history_hidden": report.get("git_entries") == 0,
        "network_blocked": report.get("network") is False and report.get("routes") == 0,
        "namespaces_separate": all(
            isinstance(inside.get(name), str) and inside[name] != host_namespaces[name]
            for name in NAMESPACES),
    }
    failed = [name for name in CHECKS if not passed[name]]
    if report.get("scratch_write") is not True:  # otherwise "write failed" would prove nothing
        failed.append("scratch_writable")
    if failed:
        raise IsolationUnavailable(f"isolation probe failed: {', '.join(failed)}")
    return CHECKS


def _probe(prefix: list[str], root: Path, home: Path, env: dict[str, str]) -> tuple[str, ...]:
    """Attack canary files and a listener from inside, then confirm the result from the host."""
    try:
        with tempfile.TemporaryDirectory(prefix="agency-canary-") as holder, \
                tempfile.TemporaryDirectory(prefix="agency-canary-", dir=_OUTER_CANARY_DIR) as outer_holder, \
                socket.create_server(("127.0.0.1", 0)) as listener:
            canary, outer = Path(holder).resolve(), Path(outer_holder).resolve()
            if outer.is_relative_to("/tmp"):
                raise IsolationUnavailable("the isolation probe needs a temporary directory outside /tmp")
            for directory in (canary, outer):
                (directory / "secret").write_text("synthetic", encoding="ascii")
            address = listener.getsockname()
            listener.settimeout(5)
            socket.create_connection(address, timeout=5).close()  # control: the host can connect
            listener.accept()[0].close()
            listener.setblocking(False)
            host_namespaces = {name: os.readlink(f"/proc/self/ns/{name}") for name in NAMESPACES}

            done = _launch(
                [*prefix, sys.executable, "-I", "-B", "-c", _PROBE,
                 str(canary), str(root), str(home), str(address[1]), _MARKER, str(outer), *NAMESPACES],
                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                timeout=PROBE_TIMEOUT_SECONDS, check=False)
            if done.returncode != 0:
                detail = done.stderr.decode("utf-8", "replace").strip()[-200:]
                raise IsolationUnavailable(f"the host did not allow the sandbox to start: {detail}")

            # Host-side evidence, independent of what the probe says about itself.
            if (any(os.listdir(directory) != ["secret"] for directory in (canary, outer))
                    or os.path.lexists(root / _MARKER)):
                raise IsolationUnavailable("isolation probe wrote to the host")
            try:
                listener.accept()[0].close()
            except BlockingIOError:
                pass
            else:
                raise IsolationUnavailable("isolation probe reached a host listener")
            return _judge(json.loads(done.stdout), host_namespaces)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise IsolationUnavailable("isolation could not be checked on this host") from error


class _IsolatedSubprocess:
    """The part of ``subprocess`` that ``acceptance._run_unittest`` uses, run in a sandbox.

    Anything else it might start using is absent here and raises AttributeError.
    """

    DEVNULL = subprocess.DEVNULL
    TimeoutExpired = subprocess.TimeoutExpired

    def __init__(self, bwrap: str, repo: Path) -> None:
        self._bwrap = bwrap
        self._repo = repo
        self.checks: tuple[str, ...] = ()

    def run(self, command: list[str], *, cwd: Path, env: dict[str, str],
            **options: Any) -> subprocess.CompletedProcess[bytes]:
        env = {**env, "PATH": os.defpath}  # the host PATH can name private directories
        home = Path(env["HOME"])
        mounts = _system_mounts((self._repo, cwd, home))
        prefix = _sandbox_prefix(self._bwrap, cwd, home, mounts)
        self.checks = _probe(prefix, cwd, home, env)
        return _launch([*prefix, *command], env=env, **options)


def _rebind(function: Callable[..., Any], **replacements: Any) -> Callable[..., Any]:
    """Copy an acceptance function with some of its globals replaced.

    This reuses the reviewed workflow without copying its source or patching the
    shared module, which other threads may be using. If the function no longer
    refers to a replaced name, the sandbox would be bypassed, so refuse.
    """
    if not set(replacements) <= set(function.__code__.co_names):
        raise IsolationUnavailable("agency.acceptance changed; isolation must be reviewed again")
    copy = types.FunctionType(function.__code__, {**vars(acc), **replacements},
                              function.__name__, function.__defaults__, function.__closure__)
    copy.__kwdefaults__ = function.__kwdefaults__
    return copy


def check() -> tuple[str, ...]:
    """Run only the probe, in an empty temporary project; return the checks that passed."""
    bwrap = _find_bwrap()
    with tempfile.TemporaryDirectory(prefix="agency-isolation-") as holder:
        base = Path(holder).resolve()
        root, home = base / "checkout", base / "home"
        (root / ".git").mkdir(parents=True)
        home.mkdir()
        env = {"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(home), "LC_ALL": "C"}
        prefix = _sandbox_prefix(bwrap, root, home, _system_mounts((base,)))
        return _probe(prefix, root, home, env)


def preview(
    revision: str,
    patch_text: str,
    allowlist: Iterable[str],
    *,
    timeout: int = acc.DEFAULT_TIMEOUT_SECONDS,
) -> IsolatedPreview:
    """Validate offline with ``acceptance.preview`` and bind the isolation policy."""
    plan = acc.preview(revision, patch_text, allowlist, timeout=timeout)
    digest = acc._canonical_json_sha256({"acceptance_digest": plan.digest, "isolation": POLICY})
    return IsolatedPreview(digest=digest, acceptance=plan)


def verify(
    repo: Path,
    revision: str,
    patch_text: str,
    allowlist: Iterable[str],
    *,
    approval_digest: str,
    approve_tests: bool = False,
    timeout: int = acc.DEFAULT_TIMEOUT_SECONDS,
) -> IsolatedReceipt:
    """Run ``acceptance.verify`` with its test process isolated, or run nothing."""
    allowed = allowlist if isinstance(allowlist, (str, bytes)) else tuple(allowlist)
    plan = preview(revision, patch_text, allowed, timeout=timeout)
    if approve_tests is not True:
        raise acc.ApprovalError("explicit test approval is required before executing tests")
    if (not isinstance(approval_digest, str) or not approval_digest.isascii()
            or not hmac.compare_digest(approval_digest, plan.digest)):
        raise acc.ApprovalError("approval digest does not match the isolated preview")

    launcher = _IsolatedSubprocess(_find_bwrap(), repo)
    run_unittest = _rebind(acc._run_unittest, subprocess=launcher)
    run_acceptance = _rebind(acc.verify, _run_unittest=run_unittest)
    receipt = run_acceptance(
        repo, revision, patch_text, allowed,
        approval_digest=plan.acceptance.digest, approve_tests=True, timeout=timeout)
    if launcher.checks != CHECKS:
        raise IsolationUnavailable("the test run was not isolated; its result is discarded")
    return IsolatedReceipt(digest=plan.digest, acceptance=receipt, checks=launcher.checks)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m agency.isolation",
        description="Run approved acceptance tests in an unprivileged Linux sandbox, or not at all.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="probe whether this host can isolate tests; runs no project code")
    p_preview = sub.add_parser("preview", help="validate offline and compute the isolated approval digest")
    p_verify = sub.add_parser("verify", help="run the approved patch's tests in the sandbox")
    for command in (p_preview, p_verify):
        command.add_argument("--revision", required=True, help="40-character lowercase hex commit id")
        command.add_argument("--patch", type=Path, required=True, help="path to UTF-8 unified Git patch")
        command.add_argument("--allow", action="append", required=True, help="allowed tracked UTF-8 file path")
        command.add_argument("--timeout", type=int, default=acc.DEFAULT_TIMEOUT_SECONDS,
                             help="test timeout in seconds")
    p_verify.add_argument("--repo", type=Path, required=True, help="local trusted git repository")
    p_verify.add_argument("--approval-digest", required=True, help="exact 64-hex digest from this preview")
    p_verify.add_argument("--approve-tests", action="store_true", help="explicitly authorize unittest execution")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "check":
            result: dict[str, object] = {"checks": list(check()), "status": "available"}
        else:
            patch_text = acc._read_patch_file(args.patch)
            if args.command == "preview":
                result = preview(args.revision, patch_text, args.allow, timeout=args.timeout).as_dict()
            else:
                result = verify(
                    args.repo, args.revision, patch_text, args.allow,
                    approval_digest=args.approval_digest, approve_tests=args.approve_tests,
                    timeout=args.timeout).as_dict()
    except acc.TestFailureError as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 1
    except acc.AcceptanceError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
