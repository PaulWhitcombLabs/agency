#!/usr/bin/env python3
"""Install this repository as a plugin with a real Claude Code or Codex program.

    python3 scripts/check_plugin_install.py {claude|codex} [--program PATH]
        [--git] [--working-tree] [--source DIR] [--base DIR] [--log FILE]

In a new, empty home and with an environment built from scratch (no sign-in, no
inherited keys): add the marketplace, install, list, check that the five skills
load, run the toolkit from the installed folder, publish a new version, update,
uninstall and remove. Every command, exit status and output is printed, with
temporary paths replaced by <home>, <repo> and <work>.

The marketplace is a copy of the committed tree (git archive HEAD), added by
local path, or with --git served over HTTP on 127.0.0.1 by "git http-backend".

Exit status: 0 everything passed; 1 a step gave a wrong result; 3 not tested
(the program or git is missing). Not for Windows.
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading

SKILLS = ("agent-spec-writer", "delivery-verification", "project-kickoff",
          "prove-checks-both-ways", "run-agency")
TIMEOUT = 120


class Failed(Exception):
    pass


class Run:
    """Runs commands in the isolated environment and keeps a path-free log."""

    def __init__(self):
        self.lines = []
        self.replacements = {}
        self.env = {}
        self.cwd = None

    def hide(self, path, name):
        for text in (str(path), os.path.realpath(str(path))):
            self.replacements[text] = name

    def clean(self, text):
        for old in sorted(self.replacements, key=len, reverse=True):
            text = text.replace(old, self.replacements[old])
        return text

    def say(self, text):
        text = self.clean(text)
        print(text, flush=True)
        self.lines.append(text)

    def __call__(self, *command, show=None, cwd=None, ok=True):
        """Run a command; show(output) may shorten what is logged."""
        command = [str(part) for part in command]
        self.say("$ " + " ".join(
            '"%s"' % part if " " in part else part for part in command))
        try:
            done = subprocess.run(
                command, cwd=cwd or self.cwd, env=self.env, capture_output=True,
                encoding="utf-8", errors="replace", timeout=TIMEOUT,
                stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Failed("command did not finish: %s" % error)
        output = done.stdout + done.stderr
        shown = show(output) if show and done.returncode == 0 else output
        if shown.strip():
            self.say(shown.rstrip())
        self.say("[exit %d]" % done.returncode)
        if ok and done.returncode != 0:
            raise Failed("command exited with status %d" % done.returncode)
        return done.stdout


def expect(condition, reason):
    if not condition:
        raise Failed(reason)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Failed("cannot read %s: %s" % (path, error))


def parse_json(text):
    try:
        return json.loads(text)
    except ValueError:
        raise Failed("expected JSON output")


# Source tree -----------------------------------------------------------------

def copy_tree(run, source, target, working_tree):
    """Copy the committed tree, or the plain files of a folder outside Git."""
    if (source / ".git").exists() and not working_tree:
        archive = target.parent / "tree.tar"
        run("git", "-C", source, "archive", "--format=tar", "-o", archive, "HEAD")
        with tarfile.open(archive) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(target, filter="data")
            else:
                tar.extractall(target)  # our own repository's archive
        archive.unlink()
    else:
        shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", ".venv", "node_modules"))
        run.say("(copied the files in <source> to <repo>)")


def commit(run, repo, message):
    run("git", "-C", repo, "add", "-A")
    run("git", "-C", repo, "commit", "-q", "-m", message)


def serve(run, folder):
    """Serve the bare repositories under folder by HTTP on 127.0.0.1."""
    environment = dict(run.env, GIT_PROJECT_ROOT=str(folder), GIT_HTTP_EXPORT_ALL="1")

    class Handler(BaseHTTPRequestHandler):
        def handle_git(self):
            path, _, query = self.path.partition("?")
            length = int(self.headers.get("Content-Length") or 0)
            protocol = self.headers.get("Git-Protocol", "")
            env = dict(environment, PATH_INFO=path, QUERY_STRING=query,
                       REQUEST_METHOD=self.command, CONTENT_LENGTH=str(length),
                       CONTENT_TYPE=self.headers.get("Content-Type", ""),
                       HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
                       HTTP_GIT_PROTOCOL=protocol, GIT_PROTOCOL=protocol)
            output = subprocess.run(["git", "http-backend"], input=self.rfile.read(length),
                                    env=env, capture_output=True).stdout
            head, _, body = output.partition(b"\r\n\r\n")
            headers = [line.split(": ", 1) for line in head.decode().split("\r\n") if ": " in line]
            status = next((v for k, v in headers if k == "Status"), "200")
            self.send_response(int(status.split()[0]))
            for key, value in headers:
                if key != "Status":
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = handle_git

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def bump(repo, manifests):
    """Raise the patch version in the plugin manifest the program reads."""
    old = read_json(repo / manifests[1])["version"]
    parts = old.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    new = ".".join(parts)
    for relative in manifests:
        value = read_json(repo / relative)
        for holder in [value] + value.get("plugins", []):
            if holder.get("version") == old:
                holder["version"] = new
        (repo / relative).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return old, new


# The two programs ------------------------------------------------------------

class Claude:
    name = "claude"
    manifests = (".claude-plugin/marketplace.json", ".claude-plugin/plugin.json")

    def __init__(self, run, program, plugin, market):
        self.run, self.program = run, program
        self.plugin, self.market = plugin, market
        self.id = "%s@%s" % (plugin, market)

    def call(self, *arguments, **options):
        return self.run(self.program, "plugin", *arguments, **options)

    def add(self, source):
        self.call("marketplace", "add", source)

    def install(self):
        self.call("install", self.id)

    def installed(self):
        """Plugins installed by the user, without the program's built-in ones."""
        items = parse_json(self.call("list", "--json", show=lambda text: json.dumps(
            [i for i in json.loads(text) if not i["id"].endswith("@builtin")], indent=2)))
        return [i for i in items if not i["id"].endswith("@builtin")]

    def locate(self, version):
        items = self.installed()
        expect([i["id"] for i in items] == [self.id], "list does not show exactly " + self.id)
        expect(items[0].get("enabled"), "the plugin is not enabled")
        expect(items[0]["version"] == version, "installed version is %s, expected %s"
               % (items[0]["version"], version))
        return Path(items[0]["installPath"])

    def skills(self):
        output = self.call("details", self.id)
        found = re.search(r"Skills \((\d+)\)[ \t]+(.*)", output)
        expect(found, "details does not list skills")
        for kind in ("Agents", "Hooks", "MCP servers", "LSP servers"):
            expect("%s (0)" % kind in output, "the plugin brings %s" % kind)
        return [s.strip() for s in found.group(2).split(",")]

    def update(self, from_git):
        self.call("marketplace", "update", self.market)
        self.call("update", self.id)

    def uninstall(self):
        self.call("uninstall", self.id)
        self.call("marketplace", "remove", self.market)

    def nothing_left(self):
        expect(not self.installed(), "a plugin is still installed")
        listed = parse_json(self.call("marketplace", "list", "--json"))
        expect(not listed, "a marketplace is still configured")


class Codex:
    name = "codex"
    manifests = (".agents/plugins/marketplace.json", ".codex-plugin/plugin.json")

    def __init__(self, run, program, plugin, market):
        self.run, self.program = run, program
        self.plugin, self.market = plugin, market
        self.id = "%s@%s" % (plugin, market)

    def call(self, *arguments, **options):
        return self.run(self.program, "plugin", *arguments, **options)

    def add(self, source):
        self.call("marketplace", "add", source)

    def install(self):
        self.call("add", self.id)

    def installed(self):
        return parse_json(self.call("list", "--json"))["installed"]

    def locate(self, version):
        items = self.installed()
        expect([i["pluginId"] for i in items] == [self.id], "list does not show exactly " + self.id)
        expect(items[0].get("enabled"), "the plugin is not enabled")
        expect(items[0]["version"] == version, "installed version is %s, expected %s"
               % (items[0]["version"], version))
        home = Path(self.run.env["CODEX_HOME"])
        return home / "plugins" / "cache" / self.market / self.plugin / version

    def skills(self):
        """What a new session would be told about, without calling a model."""
        pattern = re.compile(re.escape(self.plugin) + r":([\w.-]+): \(file[^)]*\)")
        output = self.run(self.program, "debug", "prompt-input", "hi",
                          show=lambda text: "\n".join(m.group(0) for m in pattern.finditer(text)))
        return [m.group(1) for m in pattern.finditer(output)]

    def update(self, from_git):
        if from_git:
            self.call("marketplace", "upgrade", self.market)
        else:  # "upgrade" is for Git marketplaces only
            self.call("add", self.id)

    def uninstall(self):
        # This order: removing the marketplace first leaves the skills active.
        self.call("remove", self.id)
        self.call("marketplace", "remove", self.market)

    def nothing_left(self):
        expect(not self.installed(), "a plugin is still installed")
        config = Path(self.run.env["CODEX_HOME"]) / "config.toml"
        text = config.read_text(encoding="utf-8") if config.exists() else ""
        expect(self.id not in text and "[marketplaces." not in text,
               "config.toml still names the plugin or a marketplace")
        expect(not self.skills(), "skills are still loaded")


# The check -------------------------------------------------------------------

def snapshot(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


def use(run, client, version, work):
    """The installed copy is complete, has five skills and runs from elsewhere."""
    root = client.locate(version)
    run.say("installed folder: %s" % root)
    expect(root.is_dir(), "the installed folder does not exist")
    manifest = read_json(root / client.manifests[1])
    expect(manifest.get("version") == version, "the installed files are not version " + version)

    found = client.skills()
    expect(sorted(found) == sorted(SKILLS), "skills that load: %s; expected: %s"
           % (", ".join(sorted(found)) or "none", ", ".join(SKILLS)))
    for skill in SKILLS:
        files = [p for p in root.glob("*/%s/SKILL.md" % skill)]
        expect(len(files) == 1, "installed copy has no single SKILL.md for " + skill)
        launcher = files[0].parent / ".." / ".." / "scripts" / "agency_cli.py"
        expect(launcher.is_file(), "no launcher two folders above the %s skill folder" % skill)

    launcher = root / "scripts" / "agency_cli.py"
    before = snapshot(root)
    elsewhere = work / "unrelated folder"
    for arguments in (("doctor",), ("tutorial",), ("team", "Fix the parser")):
        output = run(sys.executable, "-I", launcher, *arguments, cwd=elsewhere)
        expect(arguments[0] != "team" or '"preview"' in output, "team gave no preview")
    expect(snapshot(root) == before, "running the toolkit changed the installed folder")


def check(run, args, program, work):
    home, repo = work / "home", work / "repo"
    for folder in (home / ".codex", home / ".claude", work / "tmp", work / "unrelated folder"):
        folder.mkdir(parents=True)
    run.hide(work, "<work>")
    run.hide(home, "<home>")
    run.hide(repo, "<repo>")

    # Only what the programs need. Nothing is copied from the caller's environment.
    paths = [os.path.dirname(program)]
    paths += [os.path.dirname(p) for p in (shutil.which("node"), shutil.which("git")) if p]
    paths += [os.path.dirname(sys.executable), "/usr/local/bin", "/usr/bin", "/bin"]
    run.env = {
        "PATH": os.pathsep.join(dict.fromkeys(paths)), "HOME": str(home), "LANG": "C.UTF-8",
        "TMPDIR": str(work / "tmp"), "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "plugin check", "GIT_AUTHOR_EMAIL": "check@example.invalid",
        "GIT_COMMITTER_NAME": "plugin check", "GIT_COMMITTER_EMAIL": "check@example.invalid",
    }
    run.cwd = work
    run.say("# %s, marketplace %s" % (args.client, "over Git (HTTP)" if args.git else "by local path"))
    run(program, "--version")

    copy_tree(run, args.source, repo, args.working_tree)
    cls = {"claude": Claude, "codex": Codex}[args.client]
    plugin = read_json(repo / cls.manifests[1]).get("name")
    market = read_json(repo / cls.manifests[0]).get("name")
    version = read_json(repo / cls.manifests[1]).get("version")
    expect(plugin and market and version, "the manifests give no plugin name, marketplace or version")
    client = cls(run, program, plugin, market)

    server = None
    try:
        if args.git:
            run("git", "init", "-q", "-b", "main", repo)
            commit(run, repo, "first")
            bare = work / "served" / "repo.git"
            run("git", "clone", "-q", "--bare", repo, bare)
            server = serve(run, bare.parent)
            client.add("http://127.0.0.1:%d/repo.git" % server.server_address[1])
        else:
            client.add(repo)
        client.install()
        use(run, client, version, work)

        old, new = bump(repo, cls.manifests)
        run.say("# publish version %s in place of %s" % (new, old))
        if args.git:
            commit(run, repo, "version " + new)
            run("git", "-C", repo, "push", "-q", work / "served" / "repo.git", "main")
        client.update(args.git)
        use(run, client, new, work)

        client.uninstall()
        client.nothing_left()
        leftover = sorted((home / ("." + args.client)).glob("plugins/cache/*/*/*"))
        run.say("note: cached folders left on disk after removal: %s"
                % (", ".join(p.name for p in leftover) or "none"))
    finally:
        if server:
            server.shutdown()
            server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("client", choices=("claude", "codex"))
    parser.add_argument("--program", help="path of the claude or codex program")
    parser.add_argument("--git", action="store_true", help="add the marketplace by Git URL")
    parser.add_argument("--working-tree", action="store_true",
                        help="test the current files instead of the last commit")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="repository to test (default: the one holding this script)")
    parser.add_argument("--base", type=Path, help="folder for the temporary home (default: the "
                        "system temporary folder; your home for codex, which objects to /tmp)")
    parser.add_argument("--log", type=Path, help="also write the output to this file")
    args = parser.parse_args(argv)
    args.source = args.source.resolve()

    run = Run()
    program = shutil.which(args.program or args.client)
    missing = args.program or args.client if not program else None
    if not missing and not shutil.which("git"):
        missing = "git"
    status = 0
    if missing:
        run.say("NOT TESTED: program not found: %s" % Path(missing).name)
        status = 3
    else:
        program = os.path.abspath(program)
        run.hide(Path.home(), "<user-home>")
        run.hide(args.source, "<source>")
        run.hide(program, args.client)
        run.hide(sys.executable, "python3")
        base = args.base or (Path.home() if args.client == "codex" else Path(tempfile.gettempdir()))
        try:
            with tempfile.TemporaryDirectory(prefix="plugin-check-", dir=base.resolve()) as work:
                check(run, args, program, Path(work))
            run.say("PASS: %s install cycle" % args.client)
        except (Failed, OSError, KeyError, tarfile.TarError) as error:
            run.say("FAIL: %s: %s" % (type(error).__name__ if not isinstance(error, Failed)
                                      else args.client, error))
            status = 1
    if args.log:
        args.log.write_text("\n".join(run.lines) + "\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main())
