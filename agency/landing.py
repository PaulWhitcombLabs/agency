"""Read-only Git delivery readback verification for Agency.

This module verifies that a remote Git repository advertises an exact expected
commit SHA on a literal ``refs/heads/<branch>`` reference using
``git ls-remote --refs``.

Important boundary:
    Verifying a remote branch SHA proves only that the remote currently
    advertises that object at that ref. Never conflate a verified remote
    commit with deployment, checkout, installation, or runtime activation.

Security and operational constraints:
    - Read-only: executes only ``git ls-remote --refs`` with ``--`` separator.
    - Remote allowlist: accepts only (1) an existing local absolute path to a
      bare Git repository, or (2) an ``https://`` URL with a hostname and no
      embedded credentials, query string, or fragment.
    - Option injection defense: rejects leading ``-`` on all arguments and
      terminates option parsing with ``--``.
    - Transport and config hardening: disables system/global Git config
      (preventing ``url.*.insteadOf`` rewrites), disables interactive prompts,
      disallows HTTP redirects (``http.followRedirects=false``), disallows
      ``ext::`` and all other transports via ``GIT_ALLOW_PROTOCOL`` and
      ``protocol.allow=never``. Git runs in an empty temporary directory, so the
      config of a repository around the caller's directory is not read. A local
      remote's own config still applies to the serving side.
    - Exact ref: other refs that merely end in ``refs/heads/<branch>`` are ignored.
    - Strict object and ref validation: requires a full lowercase hex SHA
      (40-char SHA-1 or 64-char SHA-256) and a valid branch name.
    - Fail-closed: any invalid input, subprocess error, timeout, or unexpected
      output returns ``False``.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def _has_control_or_whitespace(value: str) -> bool:
    return any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value)


def _is_valid_sha(expected: str) -> bool:
    return isinstance(expected, str) and bool(_SHA_RE.fullmatch(expected))


def _is_valid_branch(branch: str) -> bool:
    if not isinstance(branch, str) or not branch:
        return False
    if branch.startswith("-") or branch.startswith("/") or branch.endswith("/"):
        return False
    if "//" in branch or ".." in branch or "@{" in branch:
        return False
    if _BRANCH_FORBIDDEN_RE.search(branch):
        return False
    for part in branch.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            return False
    return True


def _is_bare_git_dir(path: Path) -> bool:
    return (
        path.is_dir()
        and (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and (path / "refs").is_dir()
        and not (path / ".git").exists()
    )


def _classify_remote(remote: str) -> str | None:
    """Validate remote and return allowed transport ('file' or 'https'), or None."""
    if not isinstance(remote, str) or not remote:
        return None
    if remote.startswith("-") or _has_control_or_whitespace(remote):
        return None

    if os.path.isabs(remote):
        return "file" if _is_bare_git_dir(Path(remote)) else None

    parsed = urlsplit(remote)
    if parsed.scheme != "https":
        return None
    if not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if parsed.query or parsed.fragment:
        return None
    return "https"


def _build_git_command(remote: str, ref: str, transport: str) -> list[str]:
    return [
        "git",
        "-c",
        "http.followRedirects=false",
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        f"protocol.{transport}.allow=always",
        "-c",
        "core.askPass=",
        "-c",
        "credential.helper=",
        "ls-remote",
        "--refs",
        "--",
        remote,
        ref,
    ]


def _build_git_env(transport: str) -> dict[str, str]:
    env: dict[str, str] = {}
    if "PATH" in os.environ:
        env["PATH"] = os.environ["PATH"]
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = transport
    return env


def verify_branch(
    remote: str,
    branch: str,
    expected: str,
    *,
    timeout: float = 30,
) -> bool:
    """Verify via read-only ``git ls-remote --refs`` that remote branch matches expected SHA.

    Returns ``True`` only when the remote advertises the exact ``expected`` full SHA
    at ``refs/heads/<branch>``. Fails closed (returns ``False``) on any validation
    failure, subprocess error, timeout, or mismatch.

    Note:
        A ``True`` result confirms only remote ref visibility; it never implies
        that the commit is checked out, deployed, or activated.
    """
    if not _is_valid_sha(expected):
        return False
    try:
        return _advertised_sha(remote, branch, timeout=timeout) == expected
    except ValueError:
        return False


def _advertised_sha(remote: str, branch: str, *, timeout: float = 30) -> str | None:
    """Return the SHA advertised at exactly ``refs/heads/<branch>``, or None if absent.

    Raises ``ValueError`` when the input is refused or the readback cannot complete,
    so a failure is never mistaken for an absent branch.
    """
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise ValueError("timeout must be a positive number")
    if not _is_valid_branch(branch):
        raise ValueError("branch name is not accepted")
    transport = _classify_remote(remote)
    if transport is None:
        raise ValueError("remote is not accepted")

    ref = f"refs/heads/{branch}"
    cmd = _build_git_command(remote, ref, transport)
    env = _build_git_env(transport)

    try:
        # Git reads the config of any repository around its working directory, and
        # url.*.insteadOf there could redirect the readback. Run in an empty
        # directory and stop repository discovery at its parent.
        with tempfile.TemporaryDirectory(prefix="agency-landing-", ignore_cleanup_errors=True) as base:
            neutral = os.path.realpath(base)
            parent = os.path.dirname(neutral)
            if os.pathsep in parent:  # would be split into several ceilings
                raise ValueError("temporary directory path is not supported")
            env["GIT_CEILING_DIRECTORIES"] = parent
            proc = subprocess.run(
                cmd,
                cwd=neutral,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=timeout,
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("branch readback could not complete") from error

    if proc.returncode != 0:
        raise ValueError("branch readback failed")

    # ls-remote patterns match trailing path components, so "x/refs/heads/main" is
    # listed as well. Keep the exact ref only. Split on "\n" alone: ref names may
    # hold other Unicode line separators.
    found = []
    for line in proc.stdout.split("\n"):
        sha, _, name = line.partition("\t")
        if name == ref:
            found.append(sha)
    if not found:
        return None
    if len(found) != 1 or not _is_valid_sha(found[0]):
        raise ValueError("branch readback was not understood")
    return found[0]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.landing",
        description=(
            "Read-only Git delivery verification via ls-remote --refs. "
            "Verifying a remote ref never implies deployment or activation."
        ),
    )
    parser.add_argument(
        "--remote",
        required=True,
        help="Absolute path to a local bare Git repo, or an https:// URL without credentials/query/fragment.",
    )
    parser.add_argument(
        "--branch",
        required=True,
        help="Branch name to verify under literal refs/heads/<branch>.",
    )
    parser.add_argument(
        "--expected",
        required=True,
        help="Expected full lowercase hexadecimal commit SHA (40 or 64 hex chars).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30,
        help="Subprocess timeout in seconds (default: 30).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m agency.landing``."""
    args = _build_parser().parse_args(argv)
    verified = verify_branch(
        args.remote,
        args.branch,
        args.expected,
        timeout=args.timeout,
    )
    return 0 if verified else 1


if __name__ == "__main__":
    sys.exit(main())
