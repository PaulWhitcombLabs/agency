"""Synthetic, offline tests. Every tool call is answered by a scripted stand-in."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agency.pull import (BRANCH, NOTHING, PUSHING, REQUESTED, Outcome, PullError, Request,
                         clean_environment, deliver, execute, main, preview, recovery)


REV, BASE, OTHER = "a" * 40, "b" * 40, "c" * 40
KINDS = ["clone", "parse", "refs", "refs", "push", "refs", "refs", "create", "read"]


class Remote:
    """A scripted stand-in for git and gh that keeps a tiny picture of the remote."""

    def __init__(self, **odd):
        self.refs, self.pulls, self.calls, self.odd = {"main": BASE}, {}, [], odd

    def __call__(self, argv, cwd):
        argv = list(argv)
        self.calls.append(argv)
        kind = self.kind(argv)
        if kind in self.odd:
            return self.odd[kind](self, argv)
        handlers = {
            "clone": self.clone,
            "parse": self.parse,
            "push": self.push,
            "refs": self.list_refs,
            "create": self.create,
            "read": self.read,
        }
        return handlers[kind](argv)

    @staticmethod
    def kind(argv):
        if argv[0] == "git":
            return next(name for word, name in (("clone", "clone"), ("rev-parse", "parse"),
                                                ("push", "push")) if word in argv)
        path = next(word for word in argv if word.startswith("repos/"))
        if "/matching-refs/" in path:
            return "refs"
        return "create" if argv[argv.index("--method") + 1] == "POST" else "read"

    def kinds(self):
        return [self.kind(argv) for argv in self.calls]

    def clone(self, argv):
        return Outcome(0, "")

    def parse(self, argv):
        return Outcome(0, REV + "\n")

    def push(self, argv):
        revision, ref = argv[-1].split(":")
        self.refs[ref.removeprefix("refs/heads/")] = revision
        return Outcome(0, "")

    def list_refs(self, argv):
        path = next(word for word in argv if word.startswith("repos/"))
        name = path.split("/heads/", 1)[1].split("?")[0]
        return Outcome(0, json.dumps([
            {"ref": f"refs/heads/{found}", "object": {"sha": sha, "type": "commit"}}
            for found, sha in self.refs.items() if found.startswith(name)]))

    def create(self, argv):
        fields = dict(argv[i + 1].split("=", 1) for i, word in enumerate(argv) if word == "-f")
        side = lambda name: {"ref": name, "sha": self.refs.get(name),  # noqa: E731
                             "repo": {"full_name": "octo/demo"}}
        self.pulls[7] = {"number": 7, "state": "open", "merged": False, "title": fields["title"],
                         "head": side(fields["head"]), "base": side(fields["base"])}
        return Outcome(0, json.dumps({"number": 7}))

    def read(self, argv):
        return Outcome(0, json.dumps(self.pulls[7]))


class PullTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.request = Request(repo=os.path.realpath(scratch.name), target="octo/demo", base="main",
                               base_sha=BASE, branch="agency/demo", revision=REV, title="Add delivery")
        self.digest = preview(self.request)["approval"]

    def argv(self, *extra):
        r = self.request
        return ["--repo", r.repo, "--target", r.target, "--base", r.base, "--base-sha", r.base_sha,
                "--branch", r.branch, "--revision", r.revision, "--title", r.title, *extra]

    def command(self, remote, *extra):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(self.argv(*extra), run=remote)
        return code, out.getvalue(), err.getvalue()

    def stopped(self, remote, request=None, approval=None):
        with self.assertRaises(PullError) as caught:
            deliver(request or self.request, approval or self.digest, run=remote)
        return caught.exception

    def test_preview_is_default_and_contacts_nothing(self):
        remote = Remote()
        with patch.object(subprocess, "run", side_effect=AssertionError("command")), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("command")), \
                patch.object(socket, "socket", side_effect=AssertionError("network")):
            code, out, _ = self.command(remote)
        shown = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(remote.calls, [])
        self.assertEqual(shown["approval"], self.digest)
        self.assertEqual(shown["remote"], "https://github.com/octo/demo.git")
        self.assertEqual((shown["revision"], shown["target"], shown["base_sha"]), (REV, "octo/demo", BASE))

    def test_approval_is_bound_to_every_previewed_field(self):
        changes = dict(target="octo/other", base="trunk", base_sha=OTHER, branch="agency/other",
                       revision=OTHER, title="Another title", repo=os.path.dirname(self.request.repo))
        for field, value in changes.items():
            with self.subTest(field=field):
                changed = replace(self.request, **{field: value})
                self.assertNotEqual(preview(changed)["approval"], self.digest)
                remote = Remote()
                self.assertEqual(self.stopped(remote, request=changed).stage, NOTHING)
                self.assertEqual(remote.calls, [])

    def test_wrong_approval_is_refused_before_any_call(self):
        for approval in ("", "yes", "0" * 64, self.digest.upper(), self.digest[:-1], "\u00e9" * 64):
            with self.subTest(approval=approval):
                remote = Remote()
                with self.assertRaises(PullError):
                    deliver(self.request, approval, run=remote)
                self.assertEqual(remote.calls, [])
        remote = Remote()
        self.assertEqual(self.command(remote, "--approve", "0" * 64)[0], 2)
        self.assertEqual(remote.calls, [])

    def test_unsafe_requests_are_refused(self):
        bad = dict(
            target=("https://github.com/octo/demo", "git@example:octo/demo", "octo/demo.git",
                    "gitlab.com/octo/demo", "octo", "octo/..", "-x/demo", "octo/demo/extra", "octo/de mo"),
            base_sha=("b" * 39, "B" * 40, "main", ""),
            revision=("HEAD", "a" * 7, "A" * 40, "a" * 41),
            branch=("main", "agency/", "agency/../x", "agency/x.lock", "agency/-x", "agency/a b",
                    "agency/x\n", "refs/heads/agency/x"),
            base=("ma in", "-main", "a/../b", "agency/demo", ""),
            title=("", " lead", "two\nlines", "x" * 201, "tab\there"),
            repo=("relative/path", os.path.join(self.request.repo, "missing")))
        for field, values in bad.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(PullError):
                        preview(replace(self.request, **{field: value}))

    def test_delivery_runs_each_step_once_in_order(self):
        remote = Remote()
        result = deliver(self.request, self.digest, run=remote)
        self.assertEqual(remote.kinds(), KINDS)
        self.assertEqual(result, dict(status="delivered", pull=7, merged=False,
                                      url="https://github.com/octo/demo/pull/7"))
        self.assertEqual(remote.refs, {"main": BASE, "agency/demo": REV})

    def test_git_calls_are_pinned_and_hooks_are_disabled(self):
        remote = Remote()
        deliver(self.request, self.digest, run=remote)
        git = [argv for argv in remote.calls if argv[0] == "git"]
        for argv in git:
            self.assertIn(f"core.hooksPath={os.devnull}", argv)
            self.assertIn("credential.helper=!gh auth git-credential", argv)
            self.assertLess(argv.index("credential.helper="), argv.index("credential.helper=!gh auth git-credential"))
            self.assertIn("http.followRedirects=false", argv)
        clone, _, push = git
        self.assertIn("--bare", clone)
        self.assertIn("--no-local", clone)
        self.assertIn("--template=", clone)
        self.assertIn(self.request.repo, clone)
        self.assertIn("--no-verify", push)
        self.assertIn("--force-with-lease=refs/heads/agency/demo:", push)
        self.assertEqual(push[-2:], ["https://github.com/octo/demo.git", f"{REV}:refs/heads/agency/demo"])
        self.assertNotIn("--force", push)

    def test_api_calls_name_the_host_and_never_merge(self):
        remote = Remote()
        deliver(self.request, self.digest, run=remote)
        for argv in remote.calls:
            self.assertFalse(any("merge" in word.lower() and "matching-refs" not in word for word in argv))
            if argv[0] == "gh":
                self.assertEqual(argv[:4], ["gh", "api", "--hostname", "github.com"])
        create = remote.calls[KINDS.index("create")]
        self.assertIn("repos/octo/demo/pulls", create)
        for field in ("title=Add delivery", "head=agency/demo", "base=main"):
            self.assertEqual(create[create.index(field) - 1], "-f")

    def test_local_revision_must_match_before_any_network_call(self):
        answers = (Outcome(0, OTHER + "\n"), Outcome(0, REV[:12] + "\n"), Outcome(1, ""), Outcome(None, ""))
        for answer in answers:
            with self.subTest(answer=answer):
                remote = Remote(parse=lambda r, a, answer=answer: answer)
                self.assertEqual(self.stopped(remote).stage, NOTHING)
                self.assertEqual(remote.kinds(), ["clone", "parse"])
        remote = Remote(clone=lambda r, a: Outcome(128, "fatal"))
        self.assertEqual(self.stopped(remote).stage, NOTHING)
        self.assertEqual(remote.kinds(), ["clone"])

    def test_moved_base_or_existing_branch_stops_before_push(self):
        moved, taken, same = Remote(), Remote(), Remote()
        moved.refs["main"] = OTHER
        taken.refs["agency/demo"] = OTHER
        same.refs["agency/demo"] = REV
        absent = Remote()
        del absent.refs["main"]
        for remote in (moved, taken, same, absent):
            self.assertEqual(self.stopped(remote).stage, NOTHING)
            self.assertNotIn("push", remote.kinds())
            self.assertNotIn("create", remote.kinds())

    def test_longer_branch_names_do_not_count_as_the_branch(self):
        remote = Remote()
        remote.refs.update({"main-old": OTHER, "agency/demo-2": OTHER})
        self.assertEqual(deliver(self.request, self.digest, run=remote)["pull"], 7)

    def test_unknown_remote_answers_stop_before_push(self):
        entry = {"ref": "refs/heads/main", "object": {"sha": BASE, "type": "commit"}}
        answers = ("", "not json", "{}", "null", json.dumps([7]), json.dumps([{"ref": 3}]),
                   json.dumps([{**entry, "object": {"sha": BASE, "type": "tag"}}]),
                   json.dumps([{**entry, "object": {"sha": BASE.upper(), "type": "commit"}}]),
                   json.dumps([{**entry, "object": None}]), json.dumps([entry] * 100))
        for text in answers:
            with self.subTest(text=text[:40]):
                remote = Remote(refs=lambda r, a, text=text: Outcome(0, text))
                self.assertEqual(self.stopped(remote).stage, NOTHING)
                self.assertEqual(remote.kinds(), ["clone", "parse", "refs"])
        remote = Remote(refs=lambda r, a: Outcome(1, json.dumps([entry])))
        self.assertEqual(self.stopped(remote).stage, NOTHING)
        self.assertEqual(remote.kinds(), ["clone", "parse", "refs"])

    def test_failed_push_is_not_retried_and_opens_nothing(self):
        remote = Remote(push=lambda r, a: Outcome(1, "rejected"))
        self.assertEqual(self.stopped(remote).stage, PUSHING)
        self.assertEqual(remote.kinds(), KINDS[:5])

    def test_pushed_branch_must_show_the_exact_revision(self):
        def elsewhere(remote, argv):
            remote.refs["agency/demo"] = OTHER
            return Outcome(0, "")

        for push in (elsewhere, lambda r, a: Outcome(0, "")):
            remote = Remote(push=push)
            self.assertEqual(self.stopped(remote).stage, PUSHING)
            self.assertEqual(remote.kinds(), KINDS[:6])

    def test_base_moving_during_delivery_opens_nothing(self):
        def push(remote, argv):
            remote.refs["main"] = OTHER
            return remote.push(argv)

        remote = Remote(push=push)
        self.assertEqual(self.stopped(remote).stage, BRANCH)
        self.assertEqual(remote.kinds(), KINDS[:7])

    def test_unconfirmed_pull_request_is_reported_partial(self):
        def altered(**change):
            def read(remote, argv):
                pull = json.loads(json.dumps(remote.pulls[7]))
                for path, value in change.items():
                    spot, *rest = path.split("__")
                    target = pull
                    for key in [spot, *rest][:-1]:
                        target = target[key]
                    target[[spot, *rest][-1]] = value
                return Outcome(0, json.dumps(pull))
            return read

        odd = [dict(read=altered(**change)) for change in (
            dict(state="closed"), dict(state="draft?"), dict(merged=True), dict(merged=None),
            dict(head__sha=OTHER), dict(head__ref="agency/else"), dict(base__sha=OTHER),
            dict(base__ref="trunk"), dict(head__repo={"full_name": "fork/demo"}),
            dict(base__repo=None), dict(head=None), dict(title="Different"))]
        odd += [dict(read=lambda r, a: Outcome(1, "")), dict(read=lambda r, a: Outcome(0, "[]")),
                dict(create=lambda r, a: Outcome(1, "")), dict(create=lambda r, a: Outcome(0, "{}")),
                dict(create=lambda r, a: Outcome(0, json.dumps({"number": True}))),
                dict(create=lambda r, a: Outcome(0, json.dumps({"number": "7"})))]
        for index, hooks in enumerate(odd):
            with self.subTest(case=index):
                remote = Remote(**hooks)
                self.assertEqual(self.stopped(remote).stage, REQUESTED)
                self.assertEqual(remote.kinds().count("create"), 1)
                self.assertLessEqual(remote.kinds().count("read"), 1)

    def test_repository_name_case_is_not_a_mismatch(self):
        def read(remote, argv):
            pull = remote.pulls[7]
            pull["head"]["repo"]["full_name"] = pull["base"]["repo"]["full_name"] = "Octo/Demo"
            return Outcome(0, json.dumps(pull))

        self.assertEqual(deliver(self.request, self.digest, run=Remote(read=read))["pull"], 7)

    def test_command_reports_partial_work_without_tool_output(self):
        secret = "ghp_synthetic_value_never_shown"
        remote = Remote(create=lambda r, a: Outcome(1, f"token {secret}"))
        code, out, err = self.command(remote, "--approve", self.digest)
        self.assertEqual(code, 3)
        self.assertNotIn(secret, out + err)
        self.assertIn("Stopped.", err)
        self.assertIn("agency/demo", err)
        self.assertEqual(remote.kinds(), KINDS[:8])
        remote = Remote(push=lambda r, a: Outcome(1, f"remote: {secret}"))
        code, out, err = self.command(remote, "--approve", self.digest)
        self.assertEqual(code, 3)
        self.assertNotIn(secret, out + err)

    def test_command_delivers_with_matching_approval(self):
        remote = Remote()
        code, out, _ = self.command(remote, "--approve", self.digest)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["url"], "https://github.com/octo/demo/pull/7")
        self.assertEqual(remote.kinds(), KINDS)

    def test_recovery_steps_exist_for_every_stage(self):
        for stage in (NOTHING, PUSHING, BRANCH, REQUESTED):
            steps = recovery(self.request, stage)
            self.assertTrue(steps and all(isinstance(step, str) and step for step in steps))
            self.assertFalse(any("retry" in step.lower() and "do not" not in step.lower() for step in steps))
        self.assertIn("Nothing was sent", recovery(self.request, NOTHING)[0])

    def test_environment_ignores_user_git_configuration(self):
        env = clean_environment({"PATH": "/bin", "HOME": "/fixture", "GIT_DIR": "/elsewhere",
                                 "GIT_CONFIG_COUNT": "1", "GIT_SSH_COMMAND": "x", "GH_HOST": "example.test",
                                 "GH_REPO": "a/b", "GH_DEBUG": "api"})
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        for dropped in ("GIT_DIR", "GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "GH_HOST", "GH_REPO", "GH_DEBUG"):
            self.assertNotIn(dropped, env)

    def test_execute_uses_no_shell_and_contains_failures(self):
        done = subprocess.CompletedProcess(["git"], 0, stdout="ok\n", stderr="noise")
        with patch.object(subprocess, "run", return_value=done) as ran:
            self.assertEqual(execute(["git", "version"], self.request.repo), Outcome(0, "ok\n"))
        args, kwargs = ran.call_args
        self.assertEqual(args[0], ["git", "version"])
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["cwd"], self.request.repo)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["GIT_CONFIG_GLOBAL"], os.devnull)
        for failure in (FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 1)):
            with patch.object(subprocess, "run", side_effect=failure):
                self.assertEqual(execute(["gh", "api"], self.request.repo), Outcome(None, ""))


if __name__ == "__main__":
    unittest.main()
