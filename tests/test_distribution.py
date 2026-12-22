"""Offline release regression checks for package metadata, docs, license, and bundled data."""
from importlib import resources
from pathlib import Path
import re
import unittest
from urllib.parse import unquote

import agency

REPO_ROOT = Path(__file__).resolve().parent.parent

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
LEVEL1_OR_2_HEADING_RE = re.compile(r"^\s{0,3}(#{1,2})(?!#)\s+(.+?)\s*#*\s*$")
LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
EXTERNAL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
VERSION_RE = re.compile(r'^version\s*=\s*["\']([^"\']+)["\']\s*(?:#.*)?$')
DIAGRAM_MENTION_RE = re.compile(r"diagrams/[\w%./-]*\.\w+")
HEADING_NUMBER_RE = re.compile(r"^\d+\.?\s+")

# Reading order: the first seven are core, the last three optional. All ten ship.
EXPECTED_DIAGRAMS = (
    ("docs/diagrams/01.png", "How Agency works"),
    ("docs/diagrams/02.png", "Ten specialist roles"),
    ("docs/diagrams/03.png", "Building a worker"),
    ("docs/diagrams/04.png", "Parallel work and dependencies"),
    ("docs/diagrams/05.png", "Handoffs and recovery"),
    ("docs/diagrams/06.png", "Learning from a correction"),
    ("docs/diagrams/07.png", "Verifying the change"),
    ("docs/diagrams/08.png", "Choosing a worker host"),
    ("docs/diagrams/09.png", "Slack requests and recovery"),
    ("docs/diagrams/10.png", "Delivering a reviewed change"),
)
EXPECTED_DIAGRAM_PATHS = [path for path, _title in EXPECTED_DIAGRAMS]
CORE_DIAGRAM_COUNT = 7

ARCHITECTURE_ROW_RE = re.compile(r"^\|\s*(\d+)\s*\|\s*\[([^\]]+)\]\(([^)]+)\)")
STALE_COUNT_RE = re.compile(r"\b(?:nine|9)[ -](?:\w+ )?diagrams?\b", re.IGNORECASE)

# Demonstration content belongs in its own README sections, not in these guides.
FICTION_RE = re.compile(
    r"fictional|synthetic|support[ -]form|please enter a message", re.IGNORECASE
)
DEMONSTRATION_RE = re.compile(
    r"browser[ -]walkthrough|scripted|\bhint\b|signed-out|field list|message field|example used",
    re.IGNORECASE,
)
DEMONSTRATION_COMMANDS = ("python3 -m agency showcase", "python3 -m agency demo")


def _read_pyproject_version(pyproject_path: Path) -> str:
    """Extract [project].version from pyproject.toml using stdlib only (Python 3.10+)."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        tomllib = None

    text = pyproject_path.read_text(encoding="utf-8")
    if tomllib is not None:
        data = tomllib.loads(text)
        return str(data["project"]["version"])

    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_project = line == "[project]"
            continue
        if in_project:
            match = VERSION_RE.match(line)
            if match:
                return match.group(1)
    raise AssertionError(f"Could not find [project].version in {pyproject_path}")


def _iter_non_code_lines(markdown_text: str):
    """Yield lines outside fenced code blocks."""
    fence_char = None
    fence_len = 0
    for line in markdown_text.splitlines():
        match = FENCE_RE.match(line)
        if match:
            marker = match.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = None
                fence_len = 0
                continue
        if fence_char is None:
            yield line


def _slugify_heading(text: str) -> str:
    """Convert a Markdown heading to a GitHub-compatible anchor slug."""
    cleaned = LINK_RE.sub(r"\2", text)
    cleaned = cleaned.replace("`", "").replace("*", "").replace("_", "")
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    cleaned = re.sub(r"\s+", "-", cleaned)
    return cleaned


def _extract_heading_anchors(markdown_text: str) -> set[str]:
    """Collect valid anchor slugs from ATX headings in a Markdown document."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in _iter_non_code_lines(markdown_text):
        match = HEADING_RE.match(line)
        if not match:
            continue
        base = _slugify_heading(match.group(1))
        if not base:
            continue
        count = counts.get(base, 0)
        slug = base if count == 0 else f"{base}-{count}"
        counts[base] = count + 1
        anchors.add(slug)
    return anchors


def _extract_links(markdown_text: str) -> list[tuple[bool, str]]:
    """Return (is_image, target) pairs from Markdown links outside code blocks/spans."""
    found: list[tuple[bool, str]] = []
    for line in _iter_non_code_lines(markdown_text):
        stripped = INLINE_CODE_RE.sub("", line)
        for bang, _label, raw_target in LINK_RE.findall(stripped):
            target = raw_target.strip()
            if not target:
                continue
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1].strip()
            else:
                target = target.split()[0]
            found.append((bang == "!", target))
    return found


def _extract_level2_sections(markdown_text: str, heading: str) -> list[list[str]]:
    """Return lists of non-code lines for each matching level-2 section."""
    sections: list[list[str]] = []
    current: list[str] | None = None
    for line in _iter_non_code_lines(markdown_text):
        match = LEVEL1_OR_2_HEADING_RE.match(line)
        if match:
            if current is not None:
                sections.append(current)
                current = None
            hashes, title = match.group(1), match.group(2).strip()
            if hashes == "##" and title == heading:
                current = []
            continue
        if current is not None:
            current.append(line)
    if current is not None:
        sections.append(current)
    return sections


def _extract_architecture_diagram_order(arch_path: Path) -> list[str]:
    """Return ordered unique docs/diagrams/* paths referenced in docs/architecture.md."""
    arch_text = arch_path.read_text(encoding="utf-8")
    arch_dir = arch_path.parent
    repo_root_resolved = REPO_ROOT.resolve()
    ordered: list[str] = []
    seen: set[str] = set()
    for _is_image, target in _extract_links(arch_text):
        if EXTERNAL_SCHEME_RE.match(target) or target.startswith("#"):
            continue
        path_part = unquote(target.split("#", 1)[0].split("?", 1)[0])
        resolved = (arch_dir / path_part).resolve()
        try:
            rel = resolved.relative_to(repo_root_resolved).as_posix()
        except ValueError:
            continue
        if rel.startswith("docs/diagrams/") and rel not in seen:
            seen.add(rel)
            ordered.append(rel)
    return ordered


def _has_source_tree(*rel_paths: str) -> bool:
    return all((REPO_ROOT / rel).exists() for rel in rel_paths)


class DistributionPackageTests(unittest.TestCase):
    """Checks that apply to both source checkouts and installed package-only environments."""

    def test_version_is_nonempty_string(self):
        self.assertIsInstance(agency.__version__, str)
        self.assertTrue(agency.__version__.strip())

    def test_packaged_sample_is_available_and_fresh(self):
        sample_resource = resources.files("agency").joinpath("support-form.json")
        self.assertTrue(sample_resource.is_file(), "support-form.json missing from agency package")

        first = agency.sample()
        second = agency.sample()
        self.assertIsInstance(first, dict)
        for key in ("scenario", "inputs", "guides", "tasks"):
            self.assertIn(key, first)
        self.assertTrue(first["tasks"])

        first["scenario"] = "mutated"
        self.assertNotEqual(second["scenario"], "mutated")


class SourceTreeReleaseTests(unittest.TestCase):
    """Offline release checks that inspect source-tree metadata, license, and docs."""

    def _require_source(self, *rel_paths: str) -> None:
        if not _has_source_tree(*rel_paths):
            self.skipTest(f"source tree files not present: {', '.join(rel_paths)}")

    def test_version_matches_pyproject(self):
        self._require_source("pyproject.toml")
        pyproject_version = _read_pyproject_version(REPO_ROOT / "pyproject.toml")
        self.assertEqual(agency.__version__, pyproject_version)

    def test_apache_2_0_license_present(self):
        self._require_source("LICENSE")
        license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", license_text)
        self.assertIn("Version 2.0", license_text)

    def test_diagram_directory_contains_exactly_the_expected_files(self):
        self._require_source("README.md", "docs/architecture.md")
        diagram_dir = REPO_ROOT / "docs/diagrams"
        found = sorted(path.relative_to(REPO_ROOT).as_posix() for path in diagram_dir.rglob("*"))
        self.assertEqual(found, EXPECTED_DIAGRAM_PATHS, "docs/diagrams has missing or extra entries")

    def test_docs_mention_only_expected_diagram_paths(self):
        self._require_source("README.md", "docs")
        doc_files = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]
        showcase = REPO_ROOT / "SHOWCASE.md"
        if showcase.is_file():
            doc_files.append(showcase)

        # A raw text scan also catches HTML tags and reference-style links.
        expected_names = {path.removeprefix("docs/") for path in EXPECTED_DIAGRAM_PATHS}
        unexpected = [
            f"{doc.relative_to(REPO_ROOT).as_posix()}: {mention}"
            for doc in doc_files
            for mention in DIAGRAM_MENTION_RE.findall(doc.read_text(encoding="utf-8"))
            if mention not in expected_names
        ]
        self.assertEqual(unexpected, [], "Unexpected diagram references: " + ", ".join(unexpected))

    def test_readme_diagrams_match_architecture_map(self):
        self._require_source("README.md", "docs/architecture.md")
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        arch_text = (REPO_ROOT / "docs/architecture.md").read_text(encoding="utf-8")

        readme_inline_diagrams = [
            target
            for is_image, target in _extract_links(readme_text)
            if is_image and not EXTERNAL_SCHEME_RE.match(target)
        ]
        unique_readme_diagrams = set(readme_inline_diagrams)
        self.assertEqual(
            sorted(unique_readme_diagrams),
            EXPECTED_DIAGRAM_PATHS,
            "README.md must show exactly the expected inline diagrams",
        )
        self.assertEqual(
            len(readme_inline_diagrams),
            len(unique_readme_diagrams),
            "README.md contains duplicate inline diagram references",
        )

        for rel_path in sorted(unique_readme_diagrams):
            diagram_file = REPO_ROOT / rel_path
            self.assertTrue(diagram_file.is_file(), f"Missing diagram file: {rel_path}")
            self.assertGreater(diagram_file.stat().st_size, 0, f"Empty diagram file: {rel_path}")

        arch_dir = (REPO_ROOT / "docs/architecture.md").parent
        arch_diagrams = set()
        for _is_image, target in _extract_links(arch_text):
            if EXTERNAL_SCHEME_RE.match(target) or target.startswith("#"):
                continue
            path_part = unquote(target.split("#", 1)[0].split("?", 1)[0])
            resolved = (arch_dir / path_part).resolve()
            try:
                rel = resolved.relative_to(REPO_ROOT.resolve()).as_posix()
            except ValueError:
                continue
            if rel.startswith("docs/diagrams/"):
                arch_diagrams.add(rel)

        missing_from_arch = sorted(unique_readme_diagrams - arch_diagrams)
        self.assertEqual(
            missing_from_arch,
            [],
            f"README diagrams missing from docs/architecture.md: {missing_from_arch}",
        )

    def test_readme_illustrated_walkthrough_contains_all_10_diagrams_in_order(self):
        self._require_source("README.md", "docs/architecture.md")
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        arch_order = _extract_architecture_diagram_order(REPO_ROOT / "docs/architecture.md")
        self.assertEqual(
            arch_order,
            EXPECTED_DIAGRAM_PATHS,
            "docs/architecture.md must link exactly the expected diagrams in order",
        )

        sections = _extract_level2_sections(readme_text, "Illustrated walkthrough")
        self.assertEqual(
            len(sections),
            1,
            f"Expected exactly one '## Illustrated walkthrough' section in README.md, found {len(sections)}",
        )

        walkthrough_diagrams = [
            target
            for is_image, target in _extract_links("\n".join(sections[0]))
            if is_image and target.startswith("docs/diagrams/")
        ]
        all_readme_diagrams = [
            target
            for is_image, target in _extract_links(readme_text)
            if is_image and target.startswith("docs/diagrams/")
        ]

        self.assertEqual(
            walkthrough_diagrams,
            arch_order,
            "All 10 README inline diagrams must appear in one contiguous "
            "'## Illustrated walkthrough' section (no intervening level-2 sections) "
            "in the same order as docs/architecture.md (01 through 10).",
        )
        self.assertEqual(
            all_readme_diagrams,
            walkthrough_diagrams,
            "README.md must not place inline diagrams outside '## Illustrated walkthrough'.",
        )

        # Each diagram sits under its own "###" heading; a leading number is allowed.
        titled: list[tuple[str, str]] = []
        title = ""
        for line in sections[0]:
            heading = HEADING_RE.match(line)
            if heading:
                title = HEADING_NUMBER_RE.sub("", heading.group(1))
                continue
            titled.extend((target, title) for is_image, target in _extract_links(line) if is_image)
        self.assertEqual(titled, list(EXPECTED_DIAGRAMS), "Diagram titles do not match their files")

    def _walkthrough_lines(self) -> list[str]:
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        sections = _extract_level2_sections(readme_text, "Illustrated walkthrough")
        self.assertEqual(len(sections), 1, "Expected one '## Illustrated walkthrough' section")
        return sections[0]

    def test_walkthrough_numbering_and_index_match_diagrams(self):
        self._require_source("README.md", "docs/architecture.md")
        lines = self._walkthrough_lines()
        numbered = [f"{n} {title}" for n, (_path, title) in enumerate(EXPECTED_DIAGRAMS, 1)]

        headings = [
            re.sub(r"^(\d+)\.\s+", r"\1 ", match.group(1))
            for match in map(HEADING_RE.match, lines)
            if match
        ]
        self.assertEqual(headings, numbered)

        alt_texts = [
            label for line in lines for bang, label, _target in LINK_RE.findall(line) if bang
        ]
        self.assertEqual(
            alt_texts,
            [f"Diagram {n}: {title}" for n, (_path, title) in enumerate(EXPECTED_DIAGRAMS, 1)],
        )

        for label, expected in (
            ("Core", numbered[:CORE_DIAGRAM_COUNT]),
            ("Optional", numbered[CORE_DIAGRAM_COUNT:]),
        ):
            with self.subTest(index=label):
                index_lines = [line for line in lines if line.startswith(f"- **{label}:**")]
                self.assertEqual(len(index_lines), 1, f"Expected one {label} index line")
                index_links = [
                    (text, target) for _bang, text, target in LINK_RE.findall(index_lines[0])
                ]
                self.assertEqual(
                    index_links, [(text, f"#{_slugify_heading(text)}") for text in expected]
                )

    def test_architecture_map_groups_seven_core_and_three_optional_diagrams(self):
        self._require_source("README.md", "docs/architecture.md")
        arch_text = (REPO_ROOT / "docs/architecture.md").read_text(encoding="utf-8")
        groups: dict[str, list[tuple[int, str, str]]] = {}
        heading = ""
        for line in _iter_non_code_lines(arch_text):
            heading_match = HEADING_RE.match(line)
            if heading_match:
                heading = heading_match.group(1)
                continue
            row = ARCHITECTURE_ROW_RE.match(line)
            if row:
                groups.setdefault(heading, []).append(
                    (int(row.group(1)), row.group(2), f"docs/{row.group(3)}")
                )

        rows = [(n, title, path) for n, (path, title) in enumerate(EXPECTED_DIAGRAMS, 1)]
        self.assertEqual(
            groups,
            {
                "Core workflow": rows[:CORE_DIAGRAM_COUNT],
                "Optional features": rows[CORE_DIAGRAM_COUNT:],
            },
        )

    def test_guides_do_not_state_the_previous_diagram_count(self):
        self._require_source("README.md", "docs/architecture.md")
        for rel_path in ("README.md", "docs/architecture.md"):
            with self.subTest(document=rel_path):
                text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
                self.assertEqual(STALE_COUNT_RE.findall(text), [])

    def test_handoffs_panel_covers_outputs_ledger_and_recovery(self):
        self._require_source("README.md", "docs/architecture.md")
        title = ""
        panel: list[str] = []
        for line in self._walkthrough_lines():
            heading = HEADING_RE.match(line)
            if heading:
                title = HEADING_NUMBER_RE.sub("", heading.group(1))
            elif title == "Handoffs and recovery" and not line.startswith("!["):
                panel.append(line)
        text = "\n".join(panel).lower()
        for term in ("coordinator", "output", "downstream", "input", "ledger", "unknown", "recover"):
            with self.subTest(term=term):
                self.assertIn(term, text)

    def test_walkthrough_and_architecture_exclude_demonstration_content(self):
        self._require_source("README.md", "docs/architecture.md")
        walkthrough = "\n".join(self._walkthrough_lines())
        arch_text = (REPO_ROOT / "docs/architecture.md").read_text(encoding="utf-8")
        self.assertEqual(FICTION_RE.findall(walkthrough), [], "Fictional text in the walkthrough")
        self.assertEqual(
            DEMONSTRATION_RE.findall(walkthrough), [], "Demonstration text in the walkthrough"
        )
        self.assertEqual(FICTION_RE.findall(arch_text), [], "Fictional text in the architecture guide")

    def test_readme_keeps_runnable_demonstrations_outside_walkthrough(self):
        self._require_source("README.md", "docs/architecture.md")
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        walkthrough = "\n".join(self._walkthrough_lines())
        for command in DEMONSTRATION_COMMANDS:
            with self.subTest(command=command):
                self.assertIn(command, readme_text)
                self.assertNotIn(command, walkthrough)

    def test_local_docs_relative_links_and_anchors_valid(self):
        self._require_source("README.md", "docs")
        doc_files = [REPO_ROOT / "README.md"]
        showcase = REPO_ROOT / "SHOWCASE.md"
        if showcase.is_file():
            doc_files.append(showcase)
        doc_files.extend(sorted((REPO_ROOT / "docs").rglob("*.md")))

        anchors_cache: dict[Path, set[str]] = {}
        repo_root_resolved = REPO_ROOT.resolve()
        failures: list[str] = []

        for doc_path in doc_files:
            text = doc_path.read_text(encoding="utf-8")
            doc_resolved = doc_path.resolve()
            anchors_cache[doc_resolved] = _extract_heading_anchors(text)

        for doc_path in doc_files:
            text = doc_path.read_text(encoding="utf-8")
            rel_doc = doc_path.relative_to(REPO_ROOT).as_posix()
            for _is_image, target in _extract_links(text):
                if EXTERNAL_SCHEME_RE.match(target):
                    continue
                path_part, _, anchor = target.partition("#")
                path_part = unquote(path_part.split("?", 1)[0])

                if not path_part:
                    target_path = doc_path.resolve()
                else:
                    target_path = (doc_path.parent / path_part).resolve()
                    try:
                        target_path.relative_to(repo_root_resolved)
                    except ValueError:
                        failures.append(f"{rel_doc}: link escapes repository root: {target}")
                        continue
                    if not target_path.exists():
                        failures.append(f"{rel_doc}: broken relative link: {target}")
                        continue

                if anchor and target_path.is_file() and target_path.suffix.lower() == ".md":
                    target_anchors = anchors_cache.get(target_path)
                    if target_anchors is None:
                        target_anchors = _extract_heading_anchors(
                            target_path.read_text(encoding="utf-8")
                        )
                        anchors_cache[target_path] = target_anchors
                    if anchor.lower() not in target_anchors:
                        failures.append(f"{rel_doc}: missing anchor '#{anchor}' in {target}")

        self.assertEqual(failures, [], "Invalid local documentation links:\n" + "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
