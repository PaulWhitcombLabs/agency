import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from agency import workspace as ws


def git(cwd, *args):
    """Run git for a synthetic fixture, isolated from any user configuration."""
    env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
           "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000"}
    command = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture.invalid",
               "-c", "commit.gpgsign=false", *args]
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, check=True)
    return done.stdout.decode("utf-8").strip()


def commit(repo, files):
    """Write the given files, commit everything and return the commit id."""
    for name, data in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "fixture")
    return git(repo, "rev-parse", "HEAD")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(repo):
    """Everything about the source that a workspace must leave untouched."""
    hooks = repo / ".git" / "hooks"
    return (git(repo, "rev-parse", "HEAD"), git(repo, "symbolic-ref", "HEAD"),
            git(repo, "for-each-ref"), git(repo, "status", "--porcelain"),
            (repo / ".git" / "config").read_bytes(),
            sorted(p.name for p in hooks.iterdir()) if hooks.is_dir() else [],
            sorted(p.name for p in repo.iterdir()))


def write_hook(path, sentinel):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho ran > '{sentinel}'\n", encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(shutil.which("git"), "git is required for workspace fixtures")
class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.repo = self.base / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "--template=")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        self.first = commit(self.repo, {"notes.txt": b"old\n", "docs/guide.txt": b"guide\n",
                                        "blob.bin": b"\xff\xfe\x00"})
        self.second = commit(self.repo, {"notes.txt": b"newer\n"})


class LifecycleTests(WorkspaceCase):
    def test_yields_detached_clone_of_exact_commit_and_cleans_up(self):
        with ws.workspace(self.repo, self.first) as root:
            self.assertIsInstance(root, Path)
            self.assertNotEqual(root, self.repo)
            self.assertNotIn(self.repo, root.parents)
            self.assertEqual((root / "notes.txt").read_bytes(), b"old\n")
            self.assertEqual((root / ".git" / "HEAD").read_text().strip(), self.first)
            self.assertEqual(git(root, "rev-parse", "HEAD"), self.first)
            self.assertEqual(git(root, "remote"), "")
            self.assertNotIn("url", (root / ".git" / "config").read_text())
            self.assertNotIn("credential",(root / ".git" / "config").read_text())
            self.assertEqual(list((root / ".git" / "hooks").glob("*")), [])
        self.assertFalse(root.exists())
        self.assertFalse(root.parent.exists())

    def test_each_workspace_is_fresh(self):
        with ws.workspace(self.repo, self.second) as one, ws.workspace(self.repo, self.second) as two:
            self.assertNotEqual(one, two)
            (one / "notes.txt").write_text("scribble\n")
            self.assertEqual((two / "notes.txt").read_bytes(), b"newer\n")

    def test_source_is_left_untouched(self):
        before = snapshot(self.repo)
        with ws.workspace(self.repo, self.first) as root:
            ws.apply_change(root, "notes.txt", digest(b"old\n"), "changed\n")
            ws.patch(root)
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual((self.repo / "notes.txt").read_bytes(), b"newer\n")

    def test_cleans_up_when_the_body_fails(self):
        with self.assertRaises(RuntimeError):
            with ws.workspace(self.repo, self.first) as root:
                raise RuntimeError("body")
        self.assertFalse(root.exists())

    def test_rejects_anything_but_a_full_lowercase_commit_id(self):
        bad = ("HEAD", "main", "", self.first[:39], self.first + "0", self.first.upper(),
               "-" + self.first[1:], " " + self.first[1:], self.first + "\n", 7, None)
        for revision in bad:
            with self.subTest(revision=revision), self.assertRaises(ws.WorkspaceError):
                with ws.workspace(self.repo, revision):
                    self.fail("workspace opened")

    def test_rejects_unknown_commit_and_non_commit_objects(self):
        blob = git(self.repo, "rev-parse", f"{self.first}:notes.txt")
        tree = git(self.repo, "rev-parse", f"{self.first}^{{tree}}")
        for revision in ("1" * 40, blob, tree):
            with self.subTest(revision=revision), self.assertRaises(ws.WorkspaceError):
                with ws.workspace(self.repo, revision):
                    self.fail("workspace opened")

    def test_rejects_sources_that_are_not_plain_local_repositories(self):
        plain = self.base / "plain"
        plain.mkdir()
        alias = self.base / "alias"
        os.symlink(self.repo, alias)
        pointer = self.base / "pointer"
        pointer.mkdir()
        (pointer / ".git").write_text(f"gitdir: {self.repo / '.git'}\n")
        linked = self.base / "linked"
        linked.mkdir()
        os.symlink(self.repo / ".git", linked / ".git")
        sources = (plain, alias, pointer, linked, self.base / "missing", self.repo / "notes.txt",
                   Path("ext::sh -c true"), Path("https://example.invalid/repo.git"),
                   str(self.repo), None)
        for source in sources:
            with self.subTest(source=source), self.assertRaises(ws.WorkspaceError):
                with ws.workspace(source, self.first):
                    self.fail("workspace opened")

    def test_rejects_tracked_symlinks(self):
        os.symlink("notes.txt", self.repo / "link.txt")
        revision = commit(self.repo, {})
        with self.assertRaises(ws.WorkspaceError):
            with ws.workspace(self.repo, revision):
                self.fail("workspace opened")
        with ws.workspace(self.repo, self.first) as root:  # history before the link is fine
            self.assertFalse((root / "link.txt").exists())

    def test_rejects_submodules(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.first},vendor")
        git(self.repo, "commit", "--quiet", "-m", "gitlink")  # index only; no nested checkout exists
        gitlink = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(ws.WorkspaceError):
            with ws.workspace(self.repo, gitlink):
                self.fail("workspace opened")
        git(self.repo, "rm", "--quiet", "--cached", "vendor")
        declared = commit(self.repo, {"nested/.gitmodules": b"[submodule \"x\"]\n\tpath = x\n"})
        with self.assertRaises(ws.WorkspaceError):
            with ws.workspace(self.repo, declared):
                self.fail("workspace opened")


class IsolationTests(WorkspaceCase):
    @unittest.skipUnless(os.name == "posix", "hook fixtures need a POSIX shell")
    def test_hooks_from_source_and_user_configuration_never_run(self):
        sentinel = self.base / "ran"
        home = self.base / "home"
        write_hook(home / "hooks" / "post-checkout", sentinel)
        write_hook(self.repo / ".git" / "hooks" / "post-checkout", sentinel)
        settings = home / ".gitconfig"
        settings.write_text(f"[core]\n\thooksPath = {home / 'hooks'}\n"
                            "[credential]\n\thelper = store\n", encoding="utf-8")
        leaked = {"HOME": str(home), "XDG_CONFIG_HOME": str(home), "GIT_CONFIG_GLOBAL": str(settings),
                  "GIT_ASKPASS": "ask", "SSH_ASKPASS": "ask", "GIT_SSH_COMMAND": "ssh",
                  "GIT_EXTERNAL_DIFF": "differ"}
        with mock.patch.dict(os.environ, leaked):
            with ws.workspace(self.repo, self.first) as root:
                ws.apply_change(root, "notes.txt", digest(b"old\n"), "changed\n")
                self.assertIn("+changed", ws.patch(root))
        self.assertFalse(sentinel.exists())

    def test_git_runs_without_shell_inherited_environment_or_remote_actions(self):
        real, calls = subprocess.run, []

        def spy(command, **options):
            calls.append((command, options))
            return real(command, **options)

        with mock.patch.dict(os.environ, {"HOME": str(self.base), "GIT_SSH_COMMAND": "ssh"}):
            with mock.patch.object(ws.subprocess, "run", side_effect=spy):
                with ws.workspace(self.repo, self.first) as root:
                    ws.apply_change(root, "notes.txt", digest(b"old\n"), "changed\n")
                    ws.patch(root)
        self.assertTrue(calls)
        for command, options in calls:
            self.assertIsInstance(command, list)
            self.assertFalse(options.get("shell"))
            self.assertEqual(Path(command[0]).name.removesuffix(".exe"), "git")
            self.assertFalse({"push", "fetch", "pull", "submodule"} & set(command))
            env = options["env"]
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertFalse({"HOME", "GIT_SSH_COMMAND", "GIT_ASKPASS", "SSH_AUTH_SOCK"} & set(env))
            self.assertIn(f"core.hooksPath={os.devnull}", command)
            self.assertIn("core.fsmonitor=false", command)
            self.assertIn("credential.helper=", command)

    def test_command_failures_are_reported(self):
        failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"boom")
        with mock.patch.object(ws.subprocess, "run", return_value=failed):
            with self.assertRaises(ws.WorkspaceError) as caught:
                with ws.workspace(self.repo, self.first):
                    self.fail("workspace opened")
        self.assertIn("boom", str(caught.exception))
        for error in (subprocess.TimeoutExpired("git", 1), OSError("spawn")):
            with self.subTest(error=error):
                with mock.patch.object(ws.subprocess, "run", side_effect=error):
                    with self.assertRaises(ws.WorkspaceError):
                        with ws.workspace(self.repo, self.first):
                            self.fail("workspace opened")
        with mock.patch.object(ws.shutil, "which", return_value=None):
            with self.assertRaises(ws.WorkspaceError):
                with ws.workspace(self.repo, self.first):
                    self.fail("workspace opened")

    def test_failure_inside_scratch_commands_is_reported(self):
        failed = subprocess.CompletedProcess([], 128, stdout=b"", stderr=b"fatal")
        with ws.workspace(self.repo, self.first) as root:
            with mock.patch.object(ws.subprocess, "run", return_value=failed):
                with self.assertRaises(ws.WorkspaceError):
                    ws.patch(root)
                with self.assertRaises(ws.WorkspaceError):
                    ws.apply_change(root, "notes.txt", digest(b"old\n"), "changed\n")
            self.assertEqual((root / "notes.txt").read_bytes(), b"old\n")


class ApplyChangeTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        opened = ws.workspace(self.repo, self.first)
        self.root = opened.__enter__()
        self.addCleanup(opened.__exit__, None, None, None)
        self.old = digest(b"old\n")

    def refused(self, relative, original=None, replacement="changed\n", root=None, error=ws.WorkspaceError):
        with self.assertRaises(error):
            ws.apply_change(root or self.root, relative, original or self.old, replacement)
        self.assertEqual((self.root / "notes.txt").read_bytes(), b"old\n")

    def test_replaces_a_tracked_file_and_returns_the_new_digest(self):
        result = ws.apply_change(self.root, "notes.txt", self.old, "changed \u00e9\n")
        self.assertEqual((self.root / "notes.txt").read_bytes(), "changed \u00e9\n".encode("utf-8"))
        self.assertEqual(result, digest("changed \u00e9\n".encode("utf-8")))
        ws.apply_change(self.root, "docs/guide.txt", digest(b"guide\n"), "")
        self.assertEqual((self.root / "docs" / "guide.txt").read_bytes(), b"")
        self.assertEqual(ws.apply_change(self.root, "notes.txt", result, "again\r\n"), digest(b"again\r\n"))
        self.assertEqual((self.root / "notes.txt").read_bytes(), b"again\r\n")

    def test_stale_digest_fails_without_writing(self):
        self.assertTrue(issubclass(ws.StaleChange, ws.WorkspaceError))
        self.refused("notes.txt", original=digest(b"other\n"), error=ws.StaleChange)
        ws.apply_change(self.root, "notes.txt", self.old, "changed\n")
        with self.assertRaises(ws.StaleChange):
            ws.apply_change(self.root, "notes.txt", self.old, "later\n")
        self.assertEqual((self.root / "notes.txt").read_bytes(), b"changed\n")

    def test_malformed_digest_is_refused(self):
        for original in ("", "abc", self.old.upper(), self.old + "0", 7):
            with self.subTest(original=original):
                with self.assertRaises(ws.WorkspaceError):
                    ws.apply_change(self.root, "notes.txt", original, "changed\n")
        self.assertEqual((self.root / "notes.txt").read_bytes(), b"old\n")

    def test_traversal_and_malformed_paths_are_refused(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"old\n")
        paths = ("", ".", "..", "../outside.txt", "docs/../notes.txt", "./notes.txt", "docs//guide.txt",
                 "/notes.txt", str(outside), str(self.root / "notes.txt"), "notes.txt/", "docs\\guide.txt",
                 "notes.txt\0", "C:notes.txt", Path("notes.txt"), None)
        for relative in paths:
            with self.subTest(relative=relative):
                self.refused(relative)
        self.assertEqual(outside.read_bytes(), b"old\n")

    def test_git_and_workflow_directories_are_refused(self):
        workflow = self.root / ".github" / "workflows" / "ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_bytes(b"old\n")
        config = (self.root / ".git" / "config").read_bytes()
        for relative in (".git/config", ".GIT/config", ".git/HEAD", ".git./config", "docs/.git/config",
                         ".github/workflows/ci.yml", ".GitHub/workflows/ci.yml"):
            with self.subTest(relative=relative):
                self.refused(relative, original=digest(config if "config" in relative else b"old\n"))
        self.assertEqual((self.root / ".git" / "config").read_bytes(), config)
        self.assertEqual(workflow.read_bytes(), b"old\n")

    def test_tracked_workflow_files_are_refused(self):
        revision = commit(self.repo, {".github/workflows/ci.yml": b"old\n"})
        with ws.workspace(self.repo, revision) as root:
            with self.assertRaises(ws.WorkspaceError):
                ws.apply_change(root, ".github/workflows/ci.yml", self.old, "changed\n")
            self.assertEqual((root / ".github" / "workflows" / "ci.yml").read_bytes(), b"old\n")

    def test_symlinks_are_refused(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"old\n")
        os.symlink(self.root / "notes.txt", self.root / "alias.txt")
        os.symlink(outside, self.root / "escape.txt")
        os.symlink(self.root / "docs", self.root / "mirror")
        for relative in ("alias.txt", "escape.txt"):
            with self.subTest(relative=relative):
                self.refused(relative)
        self.refused("mirror/guide.txt", original=digest(b"guide\n"))
        (self.root / "notes.txt").unlink()
        os.symlink(outside, self.root / "notes.txt")  # a tracked name swapped for a link
        with self.assertRaises(ws.WorkspaceError):
            ws.apply_change(self.root, "notes.txt", self.old, "changed\n")
        self.assertEqual(outside.read_bytes(), b"old\n")

    def test_untracked_missing_and_directory_targets_are_refused(self):
        (self.root / "fresh.txt").write_bytes(b"old\n")
        for relative in ("fresh.txt", "absent.txt", "docs", "docs/absent.txt", "notes.txt/inner"):
            with self.subTest(relative=relative):
                self.refused(relative)
        self.assertEqual((self.root / "fresh.txt").read_bytes(), b"old\n")
        self.assertFalse((self.root / "absent.txt").exists())

    def test_length_is_bounded(self):
        limit = ws.MAX_FILE_BYTES
        self.refused("notes.txt", replacement="a" * (limit + 1))
        self.refused("notes.txt", replacement="\u00e9" * (limit // 2 + 1))  # bytes, not characters
        huge = b"a" * (limit + 1)
        (self.root / "docs" / "guide.txt").write_bytes(huge)
        with self.assertRaises(ws.WorkspaceError):
            ws.apply_change(self.root, "docs/guide.txt", digest(huge), "small\n")
        self.assertEqual((self.root / "docs" / "guide.txt").stat().st_size, limit + 1)
        ws.apply_change(self.root, "notes.txt", self.old, "a" * limit)

    def test_only_utf8_text_is_handled(self):
        binary = b"\xff\xfe\x00"
        with self.assertRaises(ws.WorkspaceError):
            ws.apply_change(self.root, "blob.bin", digest(binary), "text\n")
        self.assertEqual((self.root / "blob.bin").read_bytes(), binary)
        for replacement in ("bad \ud800", b"bytes", None):
            with self.subTest(replacement=replacement):
                self.refused("notes.txt", replacement=replacement)

    def test_only_scratch_roots_are_editable(self):
        current = digest(b"newer\n")
        fake = self.base / "fake"
        fake.mkdir()
        (fake / "notes.txt").write_bytes(b"old\n")
        alias = self.base / "scratch-alias"
        os.symlink(self.root, alias)
        for root, original in ((self.repo, current), (fake, self.old), (alias, self.old),
                               (self.root / "docs", digest(b"guide\n")), (str(self.root), self.old)):
            with self.subTest(root=root), self.assertRaises(ws.WorkspaceError):
                ws.apply_change(root, "notes.txt", original, "changed\n")
            with self.subTest(root=root, call="patch"), self.assertRaises(ws.WorkspaceError):
                ws.patch(root)
        self.assertEqual((self.repo / "notes.txt").read_bytes(), b"newer\n")
        self.assertEqual((fake / "notes.txt").read_bytes(), b"old\n")
        self.assertEqual((self.root / "notes.txt").read_bytes(), b"old\n")

    def test_altered_scratch_configuration_is_refused(self):
        with (self.root / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write("[diff \"x\"]\n\ttextconv = false\n")
        self.refused("notes.txt")
        with self.assertRaises(ws.WorkspaceError):
            ws.patch(self.root)


class PatchTests(WorkspaceCase):
    def test_empty_when_nothing_changed(self):
        with ws.workspace(self.repo, self.first) as root:
            self.assertEqual(ws.patch(root), "")

    def test_reports_applied_changes_as_a_unified_diff(self):
        with ws.workspace(self.repo, self.first) as root:
            ws.apply_change(root, "notes.txt", digest(b"old\n"), "changed\n")
            ws.apply_change(root, "docs/guide.txt", digest(b"guide\n"), "guide\nmore\n")
            text = ws.patch(root)
            self.assertIsInstance(text, str)
            self.assertIn("diff --git a/notes.txt b/notes.txt", text)
            self.assertIn("-old\n+changed\n", text)
            self.assertIn("diff --git a/docs/guide.txt b/docs/guide.txt", text)
            self.assertIn("+more\n", text)
            self.assertNotIn("\x1b", text)
            self.assertEqual(ws.patch(root), text)
            self.assertEqual(git(root, "rev-parse", "HEAD"), self.first)  # nothing is committed

    def test_attribute_drivers_are_not_run(self):
        revision = commit(self.repo, {".gitattributes": b"*.txt diff=x filter=x\n"})
        with ws.workspace(self.repo, revision) as root:
            ws.apply_change(root, "notes.txt", digest(b"newer\n"), "changed\n")
            self.assertIn("-newer\n+changed\n", ws.patch(root))


if __name__ == "__main__":
    unittest.main()
