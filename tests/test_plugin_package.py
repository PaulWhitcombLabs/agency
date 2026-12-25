"""The repository is a well-formed plugin and marketplace for Claude Code and Codex.

``check(root)`` returns a list of problems. The negative controls below seed one
defect into a disposable copy and require the matching problem.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

MANIFESTS = {
    "claude marketplace": ".claude-plugin/marketplace.json",
    "claude plugin": ".claude-plugin/plugin.json",
    "codex marketplace": ".agents/plugins/marketplace.json",
    "codex plugin": ".codex-plugin/plugin.json",
}
LAUNCHER = "scripts/agency_cli.py"
# Agency 1.0 defines skills/ as these four; run-agency is the plugin's helper.
SKILLS = frozenset({
    "agent-spec-writer", "delivery-verification", "project-kickoff",
    "prove-checks-both-ways", "run-agency",
})
# Paths that either program starts, loads or installs from on its own.
FORBIDDEN_PATHS = (
    "hooks", ".mcp.json", ".app.json", ".lsp.json", "commands", "agents",
    "monitors", "bin", "output-styles", "themes", "workflows", "evals",
    "SKILL.md", "plugin.json", "settings.json", "CLAUDE.md", "AGENTS.md",
    ".claude", ".codex", ".gitmodules", "package.json", "package-lock.json",
    "bun.lock", "bun.lockb", ".codex-plugin/migrated-command-skills",
    ".agents/plugins/api_marketplace.json",
)
FORBIDDEN_KEYS = (
    "hooks", "mcpServers", "apps", "lspServers", "commands", "agents",
    "outputStyles", "themes", "workflows", "monitors", "experimental",
    "extensions", "channels", "dependencies", "settings", "userConfig",
)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _entries(marketplace: dict) -> list:
    plugins = marketplace.get("plugins")
    return [_dict(p) for p in plugins] if isinstance(plugins, list) else []


def _shipped(root: Path):
    """Files a Git install would copy, or every file when root is not a checkout."""
    if (root / ".git").exists() and shutil.which("git"):
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "-co", "--exclude-standard"],
            capture_output=True, check=True).stdout.decode("utf-8", "replace")
        for name in filter(None, listed.split("\0")):
            yield root / name
        return
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        for name in files + links:
            yield Path(folder) / name


def _front_matter(text: str) -> dict | None:
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not match:
        return None
    fields = {}
    # A block value ("key: >-" plus indented lines) is joined onto its key line.
    block = re.sub(r"(?m)^([A-Za-z][\w-]*): +[>|][-+]?((?:\n +\S.*)+)",
                   lambda m: m[1] + ": " + json.dumps(" ".join(m[2].split())), match.group(1))
    for line in block.split("\n"):
        item = re.match(r"([A-Za-z][\w-]*): +(\S.*)$", line)
        if not item:
            return None
        value = item.group(2).strip()
        if value[0] in "\"'":
            if len(value) < 2 or value[-1] != value[0]:
                return None
            value = value[1:-1]
        elif value[0] in "[{&*!|>%@`" or ": " in value or " #" in value:
            return None
        fields[item.group(1)] = value
    return fields


def _skill_files(root: Path, program: str, manifest: dict, problems: list) -> list:
    """SKILL.md files a manifest exposes. Claude always also reads skills/."""
    listed = manifest.get("skills")
    if isinstance(listed, str):
        listed = [listed]
    if listed is None:
        listed = []
    if not isinstance(listed, list) or not all(isinstance(p, str) for p in listed):
        problems.append(f"{program} plugin: skills must be a path or a list of paths")
        return []
    if program == "claude" or not listed:
        listed = ["./skills/", *listed]
    found = []
    for item in listed:
        folder = (root / item).resolve()
        if not item.startswith("./") or ".." in Path(item).parts:
            problems.append(f"{program} plugin: skills path {item!r} must start with ./ and stay inside")
        elif not folder.is_dir():
            problems.append(f"{program} plugin: skills path {item!r} is not a folder")
        else:
            found.extend(folder.rglob("SKILL.md"))
    return sorted(set(found))


def check(root) -> list:
    """Return every packaging problem found under ``root``."""
    root = Path(root).resolve()
    problems: list = []
    data = {}
    for label, relative in MANIFESTS.items():
        try:
            data[label] = json.loads((root / relative).read_text(encoding="utf-8"))
        except OSError:
            problems.append(f"{label}: {relative} is missing")
        except ValueError:
            problems.append(f"{label}: {relative} is not valid JSON")
        if not isinstance(data.get(label), dict):
            data[label] = {}

    name = data["claude plugin"].get("name")
    description = data["claude plugin"].get("description")
    package = re.search(r'^__version__\s*=\s*"([^"]+)"', _read(root / "agency/__init__.py"), re.M)
    version = package.group(1) if package else None
    project = re.search(r'^version\s*=\s*"([^"]+)"', _read(root / "pyproject.toml"), re.M)
    if version is None:
        problems.append("agency/__init__.py: no __version__")
    elif project is None or project.group(1) != version:
        problems.append("pyproject.toml: version differs from agency.__version__")

    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) \
            or name.startswith(("claude-", "anthropic")):
        problems.append(f"claude plugin: unusable name {name!r}")

    for label in ("claude plugin", "codex plugin"):
        manifest = data[label]
        for key in ("name", "version", "description"):
            if not isinstance(manifest.get(key), str) or not manifest[key].strip():
                problems.append(f"{label}: missing {key}")
        if manifest.get("name") != name:
            problems.append(f"{label}: name {manifest.get('name')!r} is not {name!r}")
        if manifest.get("version") != version:
            problems.append(f"{label}: version {manifest.get('version')!r} is not {version!r}")
        if manifest.get("description") != description:
            problems.append(f"{label}: description differs between manifests")
    if "skills" not in data["codex plugin"]:
        problems.append("codex plugin: missing skills")

    claude_market, codex_market = data["claude marketplace"], data["codex marketplace"]
    market = claude_market.get("name")
    if not isinstance(market, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", market):
        problems.append(f"claude marketplace: unusable name {market!r}")
    if codex_market.get("name") != market:
        problems.append(f"codex marketplace: marketplace name {codex_market.get('name')!r} is not {market!r}")
    if not _dict(claude_market.get("owner")).get("name"):
        problems.append("claude marketplace: missing owner.name")
    if not (claude_market.get("description") or _dict(claude_market.get("metadata")).get("description")):
        problems.append("claude marketplace: missing description")

    for label, marketplace in (("claude marketplace", claude_market), ("codex marketplace", codex_market)):
        entries = _entries(marketplace)
        if len(entries) != 1:
            problems.append(f"{label}: must list exactly one plugin")
        for holder in (marketplace, _dict(marketplace.get("metadata")), *entries):
            if "description" in holder and holder["description"] != description:
                problems.append(f"{label}: description differs between manifests")
            if "version" in holder and holder["version"] != version:
                problems.append(f"{label}: version {holder['version']!r} is not {version!r}")
        for entry in entries:
            if entry.get("name") != name:
                problems.append(f"{label}: entry name {entry.get('name')!r} is not {name!r}")
            source = entry.get("source")
            if label == "codex marketplace" and isinstance(source, dict):
                source = source.get("path") if source.get("source") == "local" else None
            if source != "./":
                problems.append(f'{label}: plugin source must be "./"')

    for label, manifest in data.items():
        for holder in (manifest, *_entries(manifest)):
            for key in FORBIDDEN_KEYS:
                if key in holder:
                    problems.append(f"{label}: forbidden key {key!r}")

    for relative in FORBIDDEN_PATHS:
        if os.path.lexists(root / relative):
            problems.append(f"forbidden path: {relative}")
    for folder, allowed in ((".claude-plugin", {"marketplace.json", "plugin.json", "icon.png"}),
                            (".codex-plugin", {"plugin.json", "migrated-command-skills"})):
        if (root / folder).is_dir():
            for extra in sorted({p.name for p in (root / folder).iterdir()} - allowed):
                problems.append(f"unexpected file: {folder}/{extra}")

    for path in _shipped(root):
        if path.is_symlink():
            problems.append(f"symlink: {path.relative_to(root).as_posix()}")

    if not (root / LAUNCHER).is_file():
        problems.append(f"launcher missing: {LAUNCHER}")

    every_skill = set()
    for program in ("claude", "codex"):
        files = _skill_files(root, program, data[f"{program} plugin"], problems)
        every_skill.update(files)
        folders = [p.parent.name for p in files]
        for missing in sorted(SKILLS - set(folders)):
            problems.append(f"{program} plugin: skill not exposed: {missing}")
        for extra in sorted(set(folders) - SKILLS):
            problems.append(f"{program} plugin: unexpected skill: {extra}")
        if len(folders) != len(set(folders)):
            problems.append(f"{program} plugin: a skill name is exposed twice")

    for path in sorted(every_skill):
        label = path.relative_to(root).as_posix()
        text = _read(path)
        fields = _front_matter(text)
        if fields is None:
            problems.append(f"{label}: invalid front matter")
        else:
            if fields.get("name") != path.parent.name:
                problems.append(f"{label}: front matter name is not the folder name")
            if not fields.get("description"):
                problems.append(f"{label}: front matter has no description")
        runs_code = re.search(r"python3?( -\S+)* -m agency", text) or "agency_cli" in text
        if path.parent.name == "run-agency" and "agency_cli.py" not in text:
            problems.append(f"{label}: does not name the launcher")
        elif runs_code and "agency_cli.py" not in text:
            problems.append(f"{label}: shows python3 -m agency without naming the launcher")
        if "agency_cli.py" not in text:
            continue
        # The rule skills state: the plugin root is SKILL.md's path without its last three parts.
        if not (path.parent / ".." / ".." / LAUNCHER).is_file():
            problems.append(f"{label}: launcher is not two folders above the skill folder")
        relative_paths = re.findall(r"(?:\.\./)+[\w./-]*agency_cli\.py", text)
        for written in relative_paths:
            if not (path.parent / written).is_file():
                problems.append(f"{label}: launcher path {written} does not resolve")
        if not relative_paths and not re.search(
                r"without\s+its\s+last\s+three\s+parts", text, re.I):
            problems.append(f"{label}: does not say where the launcher is (drop the last three parts)")
    return problems


def copy_package(destination: Path, source: Path = ROOT) -> Path:
    """Copy the parts of the repository that the plugin checks look at."""
    destination.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in (".claude-plugin", ".codex-plugin", ".agents", "skills",
                 "plugin-skills", "scripts", "agency"):
        if (source / name).is_dir():
            shutil.copytree(source / name, destination / name, ignore=ignore, symlinks=True)
    shutil.copy2(source / "pyproject.toml", destination / "pyproject.toml")
    return destination


def _edit_json(root: Path, label: str, change) -> None:
    path = root / MANIFESTS[label]
    value = json.loads(path.read_text(encoding="utf-8"))
    change(value)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def _set(label, key, value):
    return lambda root: _edit_json(root, label, lambda d: d.__setitem__(key, value))


def _set_entry(label, key, value):
    return lambda root: _edit_json(root, label, lambda d: d["plugins"][0].__setitem__(key, value))


def _write(relative, text):
    def apply(root):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return apply


def _replace(relative, old, new):
    def apply(root):
        path = root / relative
        text = path.read_text(encoding="utf-8")
        assert old in text, (relative, old)
        path.write_text(text.replace(old, new), encoding="utf-8")
    return apply


def _symlink_skill(root):
    skill = root / "skills/project-kickoff/SKILL.md"
    skill.rename(root / "moved.md")
    skill.symlink_to(root / "moved.md")


# (defect class, how to seed it, text that must appear among the problems)
DEFECTS = (
    ("wrong version in one file", _set("codex plugin", "version", "9.9.9"),
     "codex plugin: version '9.9.9'"),
    ("entry version drifts", _set_entry("claude marketplace", "version", "9.9.9"),
     "claude marketplace: version '9.9.9'"),
    ("description drifts", _set("codex plugin", "description", "Other."),
     "codex plugin: description differs"),
    ("plugin name mismatch", _set("codex plugin", "name", "other-name"),
     "codex plugin: name 'other-name'"),
    ("entry name mismatch", _set_entry("claude marketplace", "name", "other-name"),
     "claude marketplace: entry name 'other-name'"),
    ("marketplace name mismatch", _set("codex marketplace", "name", "other-market"),
     "codex marketplace: marketplace name 'other-market'"),
    ("source moved", _set_entry("claude marketplace", "source", "./agency"),
     'claude marketplace: plugin source must be "./"'),
    ("edited JSON", _write(MANIFESTS["codex marketplace"], '{"name": '),
     "codex marketplace: .agents/plugins/marketplace.json is not valid JSON"),
    ("manifest deleted", lambda r: (r / MANIFESTS["claude plugin"]).unlink(),
     "claude plugin: .claude-plugin/plugin.json is missing"),
    ("required field removed", lambda r: _edit_json(r, "claude marketplace", lambda d: d.pop("owner")),
     "claude marketplace: missing owner.name"),
    ("hook key", _set("codex plugin", "hooks", "./h.json"),
     "codex plugin: forbidden key 'hooks'"),
    ("entry brings a server", _set_entry("claude marketplace", "mcpServers", {}),
     "claude marketplace: forbidden key 'mcpServers'"),
    ("extra hooks file", _write("hooks/hooks.json", "{}"), "forbidden path: hooks"),
    ("extra server file", _write(".mcp.json", "{}"), "forbidden path: .mcp.json"),
    ("root skill", _write("SKILL.md", "x"), "forbidden path: SKILL.md"),
    ("deleted skill", lambda r: (r / "skills/project-kickoff/SKILL.md").unlink(),
     "codex plugin: skill not exposed: project-kickoff"),
    ("helper not listed", lambda r: _edit_json(r, "codex plugin",
                                               lambda d: d.__setitem__("skills", "./skills/")),
     "codex plugin: skill not exposed: run-agency"),
    ("extra skill", _write("skills/extra/SKILL.md", "---\nname: extra\ndescription: x\n---\n"),
     "claude plugin: unexpected skill: extra"),
    ("bad front matter", _replace("skills/project-kickoff/SKILL.md", "name: project-kickoff",
                                  "name: [unclosed"),
     "skills/project-kickoff/SKILL.md: invalid front matter"),
    ("symlinked skill", _symlink_skill, "symlink: skills/project-kickoff/SKILL.md"),
    ("missing launcher", lambda r: (r / LAUNCHER).unlink(), "launcher missing: scripts/agency_cli.py"),
    ("skill forgets launcher", _replace("skills/project-kickoff/SKILL.md", "agency_cli.py", "x.py"),
     "skills/project-kickoff/SKILL.md: shows python3 -m agency without naming the launcher"),
    ("wrong launcher path", lambda r: (r / "skills/project-kickoff/SKILL.md").write_text(
        (r / "skills/project-kickoff/SKILL.md").read_text(encoding="utf-8")
        + "\npython3 ../scripts/agency_cli.py doctor\n", encoding="utf-8"),
     "launcher path ../scripts/agency_cli.py does not resolve"),
)


class PluginPackageTests(unittest.TestCase):
    def test_package_has_no_problems(self):
        self.assertEqual(check(ROOT), [])

    def test_each_seeded_defect_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            clean = copy_package(Path(temporary) / "clean")
            # Positive control: the copy itself passes, so problems come from the seed.
            self.assertEqual(check(clean), [])
            for number, (label, seed, expected) in enumerate(DEFECTS):
                with self.subTest(defect=label):
                    broken = copy_package(Path(temporary) / str(number), clean)
                    seed(broken)
                    problems = check(broken)
                    self.assertTrue(any(expected in p for p in problems),
                                    f"expected {expected!r} in {problems}")


if __name__ == "__main__":
    unittest.main()
