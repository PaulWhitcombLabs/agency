"""Optional delivery of one local revision as a new branch and one pull request.

    python -m agency.pull --repo /path/to/trusted/repo --target owner/repo --base main \\
        --base-sha HEX --branch agency/name --revision FULL_LOCAL_SHA --title TEXT [--approve DIGEST]

Without --approve this only prints a preview and contacts nothing. The preview carries an
approval digest bound to every field shown; delivery needs that exact digest.

WARNING. Use this only with a repository and a machine you trust. Git still reads the
source repository's own configuration while copying from it, and the signed-in gh account
decides what the push may reach. This command never merges, never retries, runs no
repository scripts or hooks, and does not read or rewrite user or system Git configuration.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Callable, Mapping, Optional, Sequence


HOST = "github.com"
TIMEOUT = 120
NOTHING, PUSHING, BRANCH, REQUESTED = "nothing sent", "push attempted", "branch delivered", "pull requested"
GIT = ("git", "-c", f"core.hooksPath={os.devnull}",
       "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
       "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
       "-c", "protocol.https.allow=always", "-c", "http.followRedirects=false")
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/([A-Za-z0-9._-]{1,100})")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_DROPPED = ("GH_HOST", "GH_REPO", "GH_DEBUG")


@dataclass(frozen=True)
class Request:
    repo: str
    target: str
    base: str
    base_sha: str
    branch: str
    revision: str
    title: str


@dataclass(frozen=True)
class Outcome:
    """Exit code (None when the tool could not run) and standard output only."""
    code: Optional[int]
    out: str


Run = Callable[[Sequence[str], str], Outcome]


class PullError(Exception):
    """A refusal. The message is fixed text and never carries tool output."""

    def __init__(self, message: str, stage: str = NOTHING):
        super().__init__(message)
        self.stage = stage


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PullError(message)


def _is_branch_name(name: object) -> bool:
    if not isinstance(name, str) or len(name) > 200 or not _NAME.fullmatch(name):
        return False
    return ".." not in name and not any(part.endswith((".", ".lock")) for part in name.split("/"))


def _is_target(target: object) -> bool:
    found = _TARGET.fullmatch(target) if isinstance(target, str) else None
    return bool(found) and found.group(1) not in (".", "..") and not found.group(1).endswith(".git")


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _is_title(title: object) -> bool:
    return (isinstance(title, str) and 0 < len(title) <= 200 and title == title.strip()
            and title.isprintable())


def validate(request: Request) -> None:
    """Refuse anything that is not an exact, plainly named request. Local checks only."""
    repo = request.repo
    _require(isinstance(repo, str) and os.path.isabs(repo) and os.path.isdir(repo),
             "The repository must be an existing absolute directory.")
    _require(_is_target(request.target), f"The target must be owner/repo on {HOST}.")
    _require(_is_branch_name(request.base), "The base branch name is not accepted.")
    _require(_is_branch_name(request.branch) and request.branch.startswith("agency/")
             and request.branch != request.base, "The head branch must be a new agency/ branch.")
    _require(_is_sha(request.base_sha), "The base commit must be a full lowercase hexadecimal id.")
    _require(_is_sha(request.revision), "The revision must be a full lowercase hexadecimal id.")
    _require(_is_title(request.title), "The title must be one printable line of at most 200 characters.")


def preview(request: Request) -> dict:
    """Describe the delivery and derive its approval digest. Contacts nothing."""
    validate(request)
    plan = dict(asdict(request), action="push one new branch and open one pull request",
                host=HOST, remote=f"https://{HOST}/{request.target}.git", merge="never")
    text = json.dumps(plan, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    plan["approval"] = hashlib.sha256(text.encode("ascii")).hexdigest()
    return plan


def _approved(given: object, wanted: str) -> bool:
    return isinstance(given, str) and bool(_DIGEST.fullmatch(given)) and hmac.compare_digest(given, wanted)


def clean_environment(source: Mapping[str, str]) -> dict:
    """Drop inherited Git and host overrides and ignore user and system Git configuration."""
    env = {key: value for key, value in source.items()
           if not key.startswith("GIT_") and key not in _DROPPED}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GH_PROMPT_DISABLED="1")
    return env


def execute(argv: Sequence[str], cwd: str) -> Outcome:
    """Run one fixed tool once, without a shell, keeping only its exit code and output."""
    try:
        done = subprocess.run(list(argv), cwd=cwd, env=clean_environment(os.environ),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=TIMEOUT, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return Outcome(None, "")
    return Outcome(done.returncode, done.stdout)


def _api(run: Run, cwd: str, method: str, path: str, fields: Mapping[str, str] | None = None) -> object:
    """Make one GitHub API request through gh and return the decoded answer."""
    argv = ["gh", "api", "--hostname", HOST, "--method", method,
            "-H", "Accept: application/vnd.github+json", path]
    for key, value in (fields or {}).items():
        argv += ["-f", f"{key}={value}"]
    outcome = run(argv, cwd)
    _require(outcome.code == 0, "A GitHub request did not succeed.")
    try:
        return json.loads(outcome.out)
    except (ValueError, RecursionError):
        raise PullError("A GitHub answer could not be read.") from None


def _ref_sha(run: Run, cwd: str, target: str, name: str) -> Optional[str]:
    """Return the commit a remote branch points at, or None when the branch is absent."""
    listed = _api(run, cwd, "GET", f"repos/{target}/git/matching-refs/heads/{name}?per_page=100")
    unknown = "The remote branch state is unknown."
    _require(isinstance(listed, list) and len(listed) < 100, unknown)
    found = None
    for entry in listed:
        _require(isinstance(entry, dict) and isinstance(entry.get("ref"), str), unknown)
        if entry["ref"] == f"refs/heads/{name}":
            item = entry.get("object")
            _require(found is None and isinstance(item, dict) and item.get("type") == "commit"
                     and _is_sha(item.get("sha")), unknown)
            found = item["sha"]
    return found


def _clean_clone(run: Run, scratch: str, request: Request) -> str:
    """Copy the trusted repository into a bare temporary clone and pin the revision."""
    clone = os.path.join(scratch, "clone.git")
    copied = run([*GIT, "clone", "--quiet", "--bare", "--no-local", "--template=", "--",
                  request.repo, clone], scratch)
    _require(copied.code == 0, "The repository could not be copied into a clean clone.")
    seen = run([*GIT, f"--git-dir={clone}", "rev-parse", "--verify", "--quiet",
                f"{request.revision}^{{commit}}"], scratch)
    _require(seen.code == 0 and seen.out.strip() == request.revision,
             "The revision is not a commit reachable from a branch or tag of the repository.")
    return clone


def _push(run: Run, scratch: str, clone: str, request: Request) -> None:
    """Create the head branch at the exact revision; the lease refuses an existing branch."""
    ref = f"refs/heads/{request.branch}"
    pushed = run([*GIT, f"--git-dir={clone}", "push", "--quiet", "--no-verify",
                  f"--force-with-lease={ref}:", f"https://{HOST}/{request.target}.git",
                  f"{request.revision}:{ref}"], scratch)
    _require(pushed.code == 0, "The push did not succeed.")


def _open_pull(run: Run, cwd: str, request: Request) -> int:
    made = _api(run, cwd, "POST", f"repos/{request.target}/pulls",
                dict(title=request.title, head=request.branch, base=request.base))
    number = made.get("number") if isinstance(made, dict) else None
    _require(type(number) is int and number > 0, "The pull request answer was not understood.")
    return number


def _side(value: object) -> Optional[tuple]:
    """Reduce one end of a pull request to (repository, branch, commit)."""
    repo = value.get("repo") if isinstance(value, dict) else None
    name = repo.get("full_name") if isinstance(repo, dict) else None
    return (name.lower(), value.get("ref"), value.get("sha")) if isinstance(name, str) else None


def _matches(pull: object, request: Request) -> bool:
    """Accept only an open, unmerged pull request joining exactly the approved ends."""
    if not isinstance(pull, dict):
        return False
    target = request.target.lower()
    return (pull.get("state") == "open" and pull.get("merged") is False
            and pull.get("title") == request.title
            and _side(pull.get("head")) == (target, request.branch, request.revision)
            and _side(pull.get("base")) == (target, request.base, request.base_sha))


def deliver(request: Request, approval: str, run: Run = execute) -> dict:
    """Push the approved revision as a new branch and open one verified pull request."""
    _require(_approved(approval, preview(request)["approval"]),
             "The approval does not match this exact preview.")
    stage = NOTHING
    try:
        with tempfile.TemporaryDirectory(prefix="agency-pull-") as scratch:
            clone = _clean_clone(run, scratch, request)
            _require(_ref_sha(run, scratch, request.target, request.base) == request.base_sha,
                     "The base branch is not at the approved commit.")
            _require(_ref_sha(run, scratch, request.target, request.branch) is None,
                     "The head branch already exists.")
            stage = PUSHING
            _push(run, scratch, clone, request)
            _require(_ref_sha(run, scratch, request.target, request.branch) == request.revision,
                     "The pushed branch was not confirmed at the approved revision.")
            stage = BRANCH
            _require(_ref_sha(run, scratch, request.target, request.base) == request.base_sha,
                     "The base branch moved during delivery.")
            stage = REQUESTED
            number = _open_pull(run, scratch, request)
            _require(_matches(_api(run, scratch, "GET", f"repos/{request.target}/pulls/{number}"), request),
                     "The pull request was not confirmed as approved.")
    except PullError as stopped:
        stopped.stage = stage
        raise
    except OSError:
        raise PullError("The temporary workspace failed.", stage) from None
    return dict(status="delivered", pull=number, merged=False,
                url=f"https://{HOST}/{request.target}/pull/{number}")


def recovery(request: Request, stage: str) -> list:
    """Fixed next steps for a person. Built from validated fields, never from tool output."""
    if stage == NOTHING:
        return ["Nothing was sent. Correct the cause and request a fresh preview."]
    where = f"branch {request.branch} in {request.target}"
    close = ["Nothing was merged. Review by hand; delete the branch yourself if it is unwanted.",
             "Do not run this delivery again while that branch exists."]
    if stage == PUSHING:
        return [f"The push outcome is unknown. Check whether {where} exists.",
                f"If it exists it should point at {request.revision}.", *close]
    if stage == BRANCH:
        return [f"The {where} points at {request.revision}. No pull request was requested.", *close]
    return [f"A pull request from {where} may exist but was not confirmed.",
            f"Check that it joins {request.revision} to {request.base} at {request.base_sha}.", *close]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m agency.pull",
        description="Preview, or with --approve deliver, one new branch and one pull request.",
        epilog="Use only with a trusted repository, machine and gh sign-in. Never merges or retries.")
    parser.add_argument("--repo", required=True, help="absolute path to a trusted local repository")
    parser.add_argument("--target", required=True, help=f"owner/repo on {HOST}")
    parser.add_argument("--base", required=True, help="existing base branch")
    parser.add_argument("--base-sha", required=True, help="full commit id the base branch must be at")
    parser.add_argument("--branch", required=True, help="new head branch, agency/name")
    parser.add_argument("--revision", required=True, help="full local commit id to deliver")
    parser.add_argument("--title", required=True, help="pull request title")
    parser.add_argument("--approve", metavar="DIGEST", help="approval digest printed by the preview")
    return parser


def _request(args: argparse.Namespace) -> Request:
    try:
        repo = str(Path(args.repo).resolve())
    except (OSError, ValueError, RuntimeError):
        raise PullError("The repository path could not be resolved.") from None
    return Request(repo=repo, target=args.target, base=args.base, base_sha=args.base_sha,
                   branch=args.branch, revision=args.revision, title=args.title)


def main(argv: Optional[Sequence[str]] = None, run: Run = execute) -> int:
    """Return 0 for a preview or verified delivery, 2 for a refusal, 3 for partial work."""
    args = _parser().parse_args(argv)
    request = None
    try:
        request = _request(args)
        plan = preview(request)
        if args.approve is None:
            plan["next"] = "Preview only; nothing was contacted. Deliver with --approve and this approval."
            print(json.dumps(plan, indent=2, ensure_ascii=True, sort_keys=True))
            return 0
        result = deliver(request, args.approve, run)
    except PullError as stopped:
        print(f"Stopped. {stopped}", file=sys.stderr)
        for step in recovery(request, stopped.stage):
            print(f"  {step}", file=sys.stderr)
        return 2 if stopped.stage == NOTHING else 3
    print(json.dumps(result, indent=2, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
