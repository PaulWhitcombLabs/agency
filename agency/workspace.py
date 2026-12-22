"""Scratch git workspaces for approved, trusted local repositories.

A workspace is a temporary detached clone of one exact commit. Edits and diffs
are confined to that clone by path checks and a restricted git invocation.

This narrows what git is asked to do. It is not a sandbox: nothing here
contains a hostile process, and the source repository must already be trusted.
Nothing is pushed, fetched from a network, or executed from the checkout.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Iterator

__all__ = ["MAX_FILE_BYTES", "StaleChange", "WorkspaceError", "apply_change", "patch", "workspace"]

MAX_FILE_BYTES = 1_000_000
GIT_TIMEOUT_SECONDS = 120

_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MARKER = "agency-workspace"
_DENIED_PARTS = frozenset({".git", ".github"})
_DENIED_CHARACTERS = ("\0", "\\", ":")
_REGULAR_MODES = frozenset({b"100644", b"100755"})
_SYMLINK_MODE, _GITLINK_MODE = b"120000", b"160000"
_SETTINGS = (
    f"core.hooksPath={os.devnull}",  # no hook directory, so no hook can run
    "core.fsmonitor=false",
    f"core.attributesFile={os.devnull}",
    f"core.excludesFile={os.devnull}",
    "credential.helper=",
    "gc.auto=0",
    "maintenance.auto=false",
    "submodule.recurse=false",
    "transfer.fsckObjects=true",
    "advice.detachedHead=false",
    "protocol.allow=never",
    "protocol.file.allow=always",
)
_OPTIONS = tuple(part for setting in _SETTINGS for part in ("-c", setting))


class WorkspaceError(Exception):
    """A workspace request was refused or a git command failed."""


class StaleChange(WorkspaceError):
    """The file no longer has the content the change was prepared against."""


def _environment(root: Path | None) -> dict[str, str]:
    """Build a minimal environment: no user or system config, prompts, or credentials."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "file",  # local transport only
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
    }
    if root is not None:  # pin the repository so git never discovers another one
        env["GIT_DIR"] = str(root / ".git")
        env["GIT_WORK_TREE"] = str(root)
    return env


def _git(cwd: Path, *args: str, scratch: bool = True) -> bytes:
    """Run one git command without a shell and return its output, or raise on any failure."""
    program = shutil.which("git")
    if program is None:
        raise WorkspaceError("git is not available")
    command = [program, *_OPTIONS, *args]
    try:
        done = subprocess.run(command, cwd=cwd, env=_environment(cwd if scratch else None),
                              stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git {args[0]} could not complete") from error
    if done.returncode != 0:
        detail = (done.stderr or b"").decode("utf-8", "replace").strip()[-500:]
        raise WorkspaceError(f"git {args[0]} failed with status {done.returncode}: {detail}")
    return done.stdout or b""


def _commit_id(revision: str) -> str:
    """Accept only a full lowercase 40-hex commit id."""
    if not isinstance(revision, str) or not _COMMIT.fullmatch(revision):
        raise WorkspaceError("revision must be a full 40-character lowercase hex commit id")
    return revision


def _is_real_directory(path: Path) -> bool:
    return not path.is_symlink() and path.is_dir()


def _trusted_source(repo: Path) -> Path:
    """Accept only a local directory holding its own real .git directory."""
    if not isinstance(repo, Path):
        raise WorkspaceError("repository must be a pathlib.Path")
    try:
        if not _is_real_directory(repo) or not _is_real_directory(repo / ".git"):
            raise WorkspaceError("repository must be a local directory with its own .git directory")
        return repo.resolve(strict=True)
    except (OSError, ValueError) as error:
        raise WorkspaceError("repository could not be inspected") from error


def _clone(source: Path, root: Path) -> None:
    """Copy the source objects into a new repository that keeps no remote."""
    _git(root.parent, "clone", "--quiet", "--no-local", "--no-checkout", "--template=",
         "--", str(source), str(root), scratch=False)
    _git(root, "remote", "remove", "origin")


def _reject_special_entries(root: Path, commit: str) -> None:
    """Refuse a commit whose tree holds symlinks or submodules, before any checkout."""
    listing = _git(root, "ls-tree", "-r", "-z", "--full-tree", commit)
    for entry in filter(None, listing.split(b"\0")):
        meta, _, path = entry.partition(b"\t")
        mode = meta.split(b" ", 1)[0]
        if mode == _SYMLINK_MODE:
            raise WorkspaceError("revision contains a symlink")
        if mode == _GITLINK_MODE or path.rsplit(b"/", 1)[-1] == b".gitmodules":
            raise WorkspaceError("revision contains a submodule")


def _checkout(root: Path, commit: str) -> None:
    """Detach the clone at exactly the requested commit and confirm it."""
    if _git(root, "cat-file", "-t", commit).strip() != b"commit":
        raise WorkspaceError("revision is not a commit")
    _reject_special_entries(root, commit)
    _git(root, "checkout", "--quiet", "--detach", commit)
    if _git(root, "rev-parse", "HEAD").strip() != commit.encode("ascii"):
        raise WorkspaceError("checkout did not reach the requested commit")


def _config_digest(root: Path) -> str:
    return hashlib.sha256((root / ".git" / "config").read_bytes()).hexdigest()


def _seal(root: Path) -> None:
    """Mark the clone as scratch and record its configuration for later comparison."""
    (root / ".git" / _MARKER).write_text(_config_digest(root), encoding="ascii")


def _scratch(root: Path) -> Path:
    """Accept only a workspace made here whose git configuration is unchanged."""
    if not isinstance(root, Path):
        raise WorkspaceError("root must be a pathlib.Path")
    try:
        marker = root / ".git" / _MARKER
        sealed = (_is_real_directory(root) and _is_real_directory(root / ".git")
                  and stat.S_ISREG(os.lstat(marker).st_mode)
                  and stat.S_ISREG(os.lstat(root / ".git" / "config").st_mode)
                  and marker.read_text(encoding="ascii") == _config_digest(root))
    except (OSError, ValueError):
        sealed = False
    if not sealed:
        raise WorkspaceError("root is not an unmodified scratch workspace")
    return root


@contextmanager
def workspace(repo: Path, revision: str) -> Iterator[Path]:
    """Yield a temporary detached clone of one commit; the source is only read."""
    commit = _commit_id(revision)
    source = _trusted_source(repo)
    with tempfile.TemporaryDirectory(prefix="agency-workspace-", ignore_cleanup_errors=True) as base:
        root = Path(base).resolve() / "checkout"
        _clone(source, root)
        _checkout(root, commit)
        _seal(root)
        yield root


def _safe_relative(relative: str) -> str:
    """Accept a plain forward-slash path with no traversal and no protected directory."""
    if not isinstance(relative, str) or not relative or any(c in relative for c in _DENIED_CHARACTERS):
        raise WorkspaceError("path must be a plain relative path")
    for part in relative.split("/"):  # an absolute path yields an empty first part
        if part in ("", ".", ".."):
            raise WorkspaceError("path must not be absolute or traverse directories")
        if part.casefold().rstrip(". ") in _DENIED_PARTS:
            raise WorkspaceError("path is inside a protected directory")
    return relative


def _replacement_bytes(replacement: str) -> bytes:
    """Encode the replacement as bounded UTF-8."""
    if not isinstance(replacement, str):
        raise WorkspaceError("replacement must be text")
    try:
        data = replacement.encode("utf-8")
    except UnicodeEncodeError as error:
        raise WorkspaceError("replacement is not valid UTF-8 text") from error
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceError("replacement is too long")
    return data


def _plain_target(root: Path, relative: str) -> Path:
    """Walk to the file, refusing symlinks anywhere and anything but a regular file."""
    current, parts = root, relative.split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except OSError as error:
            raise WorkspaceError("path does not exist") from error
        wanted = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
        if stat.S_ISLNK(mode) or not wanted(mode):
            raise WorkspaceError("path must be a regular file reached without symlinks")
    return current


def _require_tracked(root: Path, relative: str) -> None:
    """Confirm the index holds exactly this path as a regular file."""
    entries = [e for e in _git(root, "ls-files", "-s", "-z", "--", relative).split(b"\0") if e]
    if len(entries) != 1:
        raise WorkspaceError("path is not a tracked file")
    meta, _, path = entries[0].partition(b"\t")
    if path != relative.encode("utf-8") or meta.split(b" ", 1)[0] not in _REGULAR_MODES:
        raise WorkspaceError("path is not a tracked regular file")


def _swap(target: Path, original_sha256: str, data: bytes) -> None:
    """Replace the content through one descriptor, only if the current content matches."""
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(target, flags)
    except OSError as error:
        raise WorkspaceError("path could not be opened") from error
    with os.fdopen(descriptor, "r+b") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise WorkspaceError("path must be a regular file within the size limit")
        current = handle.read(MAX_FILE_BYTES + 1)
        try:
            current.decode("utf-8")
        except UnicodeDecodeError as error:
            raise WorkspaceError("existing file is not UTF-8 text") from error
        if len(current) > MAX_FILE_BYTES:
            raise WorkspaceError("existing file is too long")
        if hashlib.sha256(current).hexdigest() != original_sha256:
            raise StaleChange("file content does not match the expected digest")
        handle.seek(0)
        handle.truncate()
        handle.write(data)


def apply_change(root: Path, relative: str, original_sha256: str, replacement: str) -> str:
    """Replace one tracked UTF-8 file in a scratch workspace; return the new SHA-256."""
    scratch = _scratch(root)
    name = _safe_relative(relative)
    data = _replacement_bytes(replacement)
    if not isinstance(original_sha256, str) or not _SHA256.fullmatch(original_sha256):
        raise WorkspaceError("original digest must be 64 lowercase hex characters")
    target = _plain_target(scratch, name)
    _require_tracked(scratch, name)
    _swap(target, original_sha256, data)
    return hashlib.sha256(data).hexdigest()


def patch(root: Path) -> str:
    """Return the unified diff of tracked changes against the checked-out commit."""
    scratch = _scratch(root)
    output = _git(scratch, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                  "HEAD", "--")
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError as error:
        raise WorkspaceError("diff is not UTF-8 text") from error
