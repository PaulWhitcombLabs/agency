"""Approved, local-only delivery of one verified change to a bare repository.

``preview_promotion`` re-runs ``agency.change.finalize_change`` on the supplied
records, checks the destination, and returns an approval digest. It writes
nothing. ``promote_change`` needs that exact digest. It rebuilds the reviewed
change in an ``agency.workspace`` clone, commits it as the single child of the
reviewed revision, and creates one new ``agency/`` topic branch in a bare
repository on this machine, confirmed with ``agency.landing.verify_branch``.

Limits:
- The base branch is only read. No existing branch is updated or deleted.
- No network transport, hooks, merge, deployment or activation.
- The review, receipt and signoff records are unsigned trusted local inputs, and
  the source and destination repositories must be trusted. This is not a sandbox.
- For an isolated promotion, ``preview_promotion`` checks record consistency
  without running tests, and ``promote_change`` requires explicit
  ``approve_tests=True`` in addition to the preview ``approval`` digest, then
  runs a fresh ``agency.isolation.verify`` before any write to the destination.
  The destination checks are repeated after that run and right before the write.
  Pass ``require_isolation=True`` to refuse ordinary (non-isolated) records.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import Any

from . import acceptance, change, landing, workspace

__all__ = ["PromotionError", "preview_promotion", "promote_change"]

_TOPIC_PREFIX = "agency/"
_IDENTITY = "Agency <agency@localhost>"
# Settings written by git init/clone --bare, plus plain receive limits. Anything else is refused.
_ALLOWED_CONFIG = frozenset({
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.ignorecase",
    "core.precomposeunicode", "core.symlinks", "core.logallrefupdates", "core.sharedrepository",
    "extensions.objectformat", "extensions.refstorage",
    "gc.auto", "receive.autogc", "receive.denycurrentbranch", "receive.denydeletecurrent",
    "receive.denydeletes", "receive.denynonfastforwards", "receive.fsckobjects",
    "transfer.fsckobjects", "user.name", "user.email",
})
_ALLOWED_REMOTE_CONFIG = (".url", ".fetch", ".mirror")  # recorded by clone; never used here


class PromotionError(Exception):
    """The delivery was refused or could not be confirmed."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise PromotionError(message)


def _destination(destination: str, repo: Path) -> Path:
    """Accept a canonical local bare repository, apart from the source, with no hooks."""
    _require(isinstance(destination, str) and os.path.isabs(destination)
             and landing._classify_remote(destination) == "file",
             "destination must be an absolute path to a local bare repository without whitespace")
    path = Path(destination)
    _require(str(path.resolve()) == destination, "destination path must be canonical, without symlinks")
    source = repo.resolve()
    _require(path != source and source not in path.parents and path not in source.parents,
             "destination must be separate from the source repository")
    hooks = path / "hooks"
    _require(not hooks.is_symlink(), "destination hooks directory must not be a symlink")
    _require(not hooks.is_dir() or all(entry.name.endswith(".sample") for entry in hooks.iterdir()),
             "destination has hooks")
    # Either file would make Git read settings from outside the config checked below.
    for name in ("config.worktree", "commondir"):
        _require(not os.path.lexists(path / name), f"destination has an unsupported file: {name}")
    listing = workspace._git(path, "config", "--file", str(path / "config"), "--no-includes",
                             "-z", "--list", scratch=False)
    for entry in filter(None, listing.decode("utf-8", "replace").split("\0")):
        key, _, value = entry.partition("\n")
        key = key.lower()
        _require(key in _ALLOWED_CONFIG
                 or key.startswith("remote.") and key.endswith(_ALLOWED_REMOTE_CONFIG),
                 f"destination config key is not supported: {key}")
        _require(key != "extensions.refstorage" or value in ("files", "reftable"),
                 "destination ref storage is not supported")
    return path


def _require_direct_branch(destination: Path, branch: str) -> None:
    """Refuse a branch that is a symbolic ref, even a dangling one, or reached by a symlink.

    A readback resolves symbolic refs and omits dangling ones, and a push would
    write through to their target, so the ref itself has to be inspected.
    """
    ref = f"refs/heads/{branch}"
    current = destination
    for part in ref.split("/"):
        current = current / part
        _require(not current.is_symlink(), f"destination branch is reached through a symlink: {branch}")
    program = shutil.which("git")
    _require(program is not None, "git is not available")
    env = dict(workspace._environment(None), GIT_DIR=str(destination))
    try:
        done = subprocess.run([program, *workspace._OPTIONS, "symbolic-ref", "--quiet", ref],
                              cwd=destination, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=workspace.GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise PromotionError("destination branch could not be inspected") from error
    _require(done.returncode != 0, f"destination branch is a symbolic ref: {branch}")
    # Status 1 means "not symbolic", which includes a branch that does not exist.
    _require(done.returncode == 1, f"destination branch could not be inspected: {branch}")


def _ready_destination(
    destination: str, repo: Path, base_branch: str, topic_branch: str, revision: str,
) -> Path:
    """Check the destination's path, hooks, config and branches as they are now."""
    target = _destination(destination, repo)
    for branch in (base_branch, topic_branch):
        _require_direct_branch(target, branch)
    _require(landing.verify_branch(destination, base_branch, revision),
             "stale receipt: destination base branch is not at the reviewed revision")
    return target


def _plan(
    repo: Path,
    patch_path: Path,
    destination: str,
    topic_branch: str,
    base_branch: str,
    evidence: Mapping[str, Any],
    *,
    require_isolation: bool = False,
) -> tuple[dict[str, Any], str, Mapping[str, Any]]:
    """Check everything that can be checked without writing; return plan, patch and receipt."""
    _require(isinstance(repo, Path), "repo must be a pathlib.Path")
    _require(type(require_isolation) is bool, "require_isolation must be a boolean")
    _require(landing._is_valid_branch(base_branch), "base branch name is not accepted")
    _require(landing._is_valid_branch(topic_branch) and topic_branch.startswith(_TOPIC_PREFIX)
             and topic_branch != base_branch, "topic branch must be a separate agency/ branch")

    passed = change.finalize_change(**evidence)
    receipt = passed["receipt"]
    patch_text = change._read_patch_text(patch_path)
    offline = acceptance.preview(passed["revision"], patch_text, receipt.get("allowlist"),
                                 timeout=receipt.get("timeout"))
    _require(hmac.compare_digest(offline.patch_sha256, passed["reviewed_patch_sha256"])
             and hmac.compare_digest(offline.digest, passed["approval_digest"]),
             "patch or allowlist does not match the reviewed and tested change")
    isolated = passed.get("isolation")
    if require_isolation:
        _require(isolated is not None, "isolated verification is required for this promotion")
    if isolated is not None:
        from . import isolation  # imported on use: it needs POSIX-only modules

        bound = isolation.preview(passed["revision"], patch_text, receipt.get("allowlist"),
                                  timeout=receipt.get("timeout"))
        _require(hmac.compare_digest(bound.digest, isolated["digest"]),
                 "isolation digest does not match this patch and the current isolation policy")

    target = _ready_destination(destination, repo, base_branch, topic_branch, passed["revision"])

    plan = {
        "action": "create one local topic branch",
        "repo": str(repo.resolve()),
        "destination": str(target),
        "base_branch": base_branch,
        "topic_branch": topic_branch,
        "revision": passed["revision"],
        "generation": passed["generation"],
        "author": passed["author"],
        "reviewer": passed["reviewer"],
        "files": list(offline.patched_files),
        "reviewed_patch_sha256": passed["reviewed_patch_sha256"],
        "expected_applied_files_sha256": passed["expected_applied_files_sha256"],
        "approval_digest": passed["approval_digest"],
        "results_sha256": receipt["results_sha256"],
    }
    if isolated is not None:  # absent for ordinary runs, whose approvals stay unchanged
        plan["isolation"] = isolated
        plan["isolation_rerun"] = True
    encoded = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    plan["approval"] = hashlib.sha256(encoded.encode("ascii")).hexdigest()
    return plan, patch_text, receipt


def _verify_isolated_rerun(
    repo: Path,
    plan: Mapping[str, Any],
    patch_text: str,
    receipt: Mapping[str, Any],
) -> dict[str, Any]:
    """Run a fresh real ``agency.isolation.verify`` and bind its result to the delivery."""
    from . import isolation  # imported on use: it needs POSIX-only modules

    isolated = plan["isolation"]
    rerun = isolation.verify(
        repo,
        plan["revision"],
        patch_text,
        tuple(receipt["allowlist"]),
        approval_digest=isolated["digest"],
        approve_tests=True,
        timeout=receipt["timeout"],
    )
    _require(hmac.compare_digest(rerun.digest, isolated["digest"]),
             "fresh isolated verification digest does not match the approved isolation digest")
    _require(rerun.checks == isolation.CHECKS and list(rerun.checks) == isolated["checks"],
             "fresh isolated verification checks do not match the current isolation policy")
    fresh = rerun.acceptance
    _require(fresh.status == "passed" and fresh.returncode == 0 and fresh.tests_run > 0,
             "fresh isolated verification did not pass")
    _require(hmac.compare_digest(fresh.digest, plan["approval_digest"])
             and fresh.revision == plan["revision"]
             and hmac.compare_digest(fresh.patch_sha256, plan["reviewed_patch_sha256"])
             and hmac.compare_digest(fresh.actual_diff_sha256, plan["reviewed_patch_sha256"])
             and hmac.compare_digest(fresh.applied_files_sha256, plan["expected_applied_files_sha256"])
             and hmac.compare_digest(fresh.tests_sha256, receipt["tests_sha256"])
             and list(fresh.allowlist) == list(receipt["allowlist"])
             and list(fresh.changed_files) == plan["files"]
             and fresh.timeout == receipt["timeout"],
             "fresh isolated verification result does not match the reviewed change")
    return {
        "digest": rerun.digest,
        "policy": json.loads(json.dumps(isolation.POLICY)),
        "checks": list(rerun.checks),
        "tests_sha256": fresh.tests_sha256,
        "results_sha256": fresh.results_sha256,
        "tests_run": fresh.tests_run,
    }


def _commit(root: Path, plan: Mapping[str, Any], patch_text: str, receipt: Mapping[str, Any]) -> str:
    """Rebuild the reviewed bytes and return a reproducible single-parent commit id."""
    patch_file = root.parent / "candidate.patch"
    patch_file.write_bytes(patch_text.encode("utf-8"))
    workspace._git(root, "apply", "--", str(patch_file))

    allowlist = tuple(receipt["allowlist"])
    changed = acceptance._verify_worktree_changes(root, allowlist)
    _require(list(changed) == plan["files"], "applied files do not match the reviewed patch")
    _require(acceptance._hash_applied_files(root, changed) == plan["expected_applied_files_sha256"],
             "applied file bytes do not match the reviewed bytes")
    diff_sha = hashlib.sha256(workspace.patch(root).encode("utf-8")).hexdigest()
    _require(diff_sha == plan["reviewed_patch_sha256"], "workspace diff does not match the reviewed patch")

    workspace._git(root, "add", "--", *changed)
    tree = workspace._git(root, "write-tree").decode("ascii").strip()

    # The commit is written by hand, dated from its parent, so a retry yields the same id.
    parent = plan["revision"]
    header = workspace._git(root, "cat-file", "commit", parent).split(b"\n\n", 1)[0]
    when = next(line for line in header.split(b"\n") if line.startswith(b"committer "))
    stamp = when.rsplit(b" ", 2)[1].decode("ascii")
    body = (f"tree {tree}\nparent {parent}\n"
            f"author {_IDENTITY} {stamp} +0000\ncommitter {_IDENTITY} {stamp} +0000\n\n"
            f"Promote reviewed change\n\nPatch-SHA256: {plan['reviewed_patch_sha256']}\n")
    commit_file = root.parent / "commit"
    commit_file.write_bytes(body.encode("ascii"))
    commit = workspace._git(root, "hash-object", "-t", "commit", "-w", "--",
                            str(commit_file)).decode("ascii").strip()

    # Check the committed objects themselves: attributes could rewrite bytes on add.
    listed = workspace._git(root, "diff-tree", "-r", "-z", "--no-renames", "--name-only", parent, commit)
    _require(sorted(filter(None, listed.decode("utf-8").split("\0"))) == list(changed),
             "committed files do not match the reviewed patch")
    for name in changed:
        _require(workspace._git(root, "cat-file", "blob", f"{commit}:{name}") == (root / name).read_bytes(),
                 f"committed bytes differ from reviewed bytes: {name}")
    return commit


def _push(root: Path, destination: str, topic: str, commit: str) -> None:
    """Create the topic branch only; the empty lease refuses one that already exists."""
    program = shutil.which("git")
    _require(program is not None, "git is not available")
    # The receiving side is a separate process, so it gets its own no-hook settings.
    receive = f"{shlex.quote(program)} -c core.hooksPath={os.devnull} -c receive.autogc=false receive-pack"
    ref = f"refs/heads/{topic}"
    workspace._git(root, "push", "--quiet", "--no-verify", "--no-follow-tags",
                   f"--receive-pack={receive}", f"--force-with-lease={ref}:",
                   "--", destination, f"{commit}:{ref}")


def preview_promotion(
    *,
    repo: Path,
    patch_path: Path,
    destination: str,
    topic_branch: str,
    evidence: Mapping[str, Any],
    base_branch: str = "main",
    require_isolation: bool = False,
) -> dict[str, Any]:
    """Describe the delivery and derive its approval digest. Writes nothing and runs no tests.

    ``evidence`` holds the keyword arguments of ``agency.change.finalize_change``.
    With ``require_isolation=True``, ordinary (non-isolated) records are refused.
    """
    try:
        plan = _plan(repo, patch_path, destination, topic_branch, base_branch, evidence,
                     require_isolation=require_isolation)[0]
    except (change.ChangeError, acceptance.AcceptanceError, workspace.WorkspaceError,
            OSError, KeyError, TypeError, ValueError) as error:
        raise PromotionError(str(error)) from error
    return {"status": "preview", **plan}


def promote_change(
    *,
    approval: str,
    repo: Path,
    patch_path: Path,
    destination: str,
    topic_branch: str,
    evidence: Mapping[str, Any],
    base_branch: str = "main",
    approve_tests: bool = False,
    require_isolation: bool = False,
) -> dict[str, Any]:
    """Deliver the approved change, or confirm that an earlier attempt already did.

    For an isolated promotion, ``approve_tests=True`` is required in addition to
    ``approval``, and a fresh ``agency.isolation.verify`` runs before any write
    to the destination. With ``require_isolation=True``, ordinary records fail
    closed.
    """
    try:
        _require(type(approve_tests) is bool, "approve_tests must be a boolean")
        plan, patch_text, receipt = _plan(repo, patch_path, destination, topic_branch,
                                          base_branch, evidence,
                                          require_isolation=require_isolation)
        _require(isinstance(approval, str) and approval.isascii()
                 and hmac.compare_digest(approval, plan["approval"]),
                 "approval does not match this exact preview")
        rerun_result: dict[str, Any] | None = None
        if "isolation" in plan:
            _require(approve_tests is True,
                     "explicit approve_tests=True is required to re-verify an isolated promotion")
            rerun_result = _verify_isolated_rerun(repo, plan, patch_text, receipt)
            # The rerun can take minutes, so the checks made in _plan may be out of date.
            _ready_destination(destination, repo, base_branch, topic_branch, plan["revision"])
        else:
            _require(not approve_tests, "approve_tests is only accepted for isolated promotions")
        target = Path(plan["destination"])
        with workspace.workspace(repo, plan["revision"]) as root:
            commit = _commit(root, plan, patch_text, receipt)
            existing = landing._advertised_sha(destination, topic_branch)
            _require(existing in (None, commit), "topic branch already exists with different content")
            if existing is None:
                # Again, right before the write.
                _ready_destination(destination, repo, base_branch, topic_branch, plan["revision"])
                _push(root, destination, topic_branch, commit)
        for branch in (base_branch, topic_branch):
            _require_direct_branch(target, branch)
        _require(landing.verify_branch(destination, topic_branch, commit),
                 "delivery not confirmed: inspect the topic branch before retrying")
        _require(landing.verify_branch(destination, base_branch, plan["revision"]),
                 "base branch moved during delivery: the topic branch exists and needs review")
    except (change.ChangeError, acceptance.AcceptanceError, workspace.WorkspaceError,
            OSError, KeyError, TypeError, ValueError) as error:
        raise PromotionError(str(error)) from error
    result = {**plan, "status": "delivered" if existing is None else "already_delivered", "commit": commit}
    if rerun_result is not None:
        result["isolation_rerun_result"] = rerun_result
    return result
