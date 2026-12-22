"""Curated role guides and explicit versioned JSON skill catalog import.

A schema 1 catalog holds short inline guides. A schema 2 catalog names guides to
read from an approved directory of ``<id>/SKILL.md`` files.

All data is local, static, and advisory: guides never execute commands,
autoload files, or grant runtime capabilities.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from .context import check_safe_text
from .roster import (
    ROLES,
    SKILLS,
    _ROLE_DEFAULT_SKILL,
    _ROLE_SKILL_RULES,
    _pick_skill,
    _tokens,
)

__all__ = [
    "CURATED_SKILLS", "CatalogError", "MAX_CATALOG_BYTES", "MAX_CUSTOM_SKILLS",
    "MAX_GUIDE_CHARS", "MAX_LIMIT", "MAX_REQUEST_CHARS", "MAX_SKILL_FILE_BYTES",
    "MAX_TERMS_PER_SKILL", "MAX_TERM_LEN", "PUBLIC_ROLES", "SCHEMA_VERSION",
    "SKILLS_DIR_SCHEMA_VERSION", "load_catalog", "load_skills_directory", "select_skills",
]

SCHEMA_VERSION = 1
SKILLS_DIR_SCHEMA_VERSION = 2
MAX_CATALOG_BYTES = 131_072
MAX_SKILL_FILE_BYTES = 16_384
MAX_CUSTOM_SKILLS = 64
MAX_TERMS_PER_SKILL = 16
MAX_TERM_LEN = 32
MAX_GUIDE_CHARS = 2000
MAX_REQUEST_CHARS = 4096
MAX_LIMIT = 8

PUBLIC_ROLES: tuple[str, ...] = tuple(ROLES.keys())
_PUBLIC_ROLE_SET = frozenset(PUBLIC_ROLES)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){0,2}$")
_TERM_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FRONT_MATTER_RE = re.compile(r"(name|description):[ \t]+(\S.*)")
_SURROGATE_RE =re.compile(r"[\ud800-\udfff]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{16,})"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,})"),
    re.compile(r"\b(?:AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|password|passwd|private[_-]?key)"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9/+_.-]{8,}"
    ),
)


def _build_curated_skills() -> tuple[dict[str, Any], ...]:
    roles_by_skill: dict[str, list[str]] = {skill_id: [] for skill_id in SKILLS}
    terms_by_skill: dict[str, list[str]] = {skill_id: [] for skill_id in SKILLS}
    for role in PUBLIC_ROLES:
        default_skill = _ROLE_DEFAULT_SKILL[role]
        if role not in roles_by_skill[default_skill]:
            roles_by_skill[default_skill].append(role)
        for skill_id, keywords in _ROLE_SKILL_RULES.get(role, ()):
            if role not in roles_by_skill[skill_id]:
                roles_by_skill[skill_id].append(role)
            for kw in keywords:
                if kw not in terms_by_skill[skill_id]:
                    terms_by_skill[skill_id].append(kw)
    return tuple(
        {
            "id": skill_id,
            "version": "1.0.0",
            "roles": tuple(roles_by_skill[skill_id]),
            "terms": tuple(terms_by_skill[skill_id]),
            "guide": guide,
        }
        for skill_id, guide in SKILLS.items()
    )


CURATED_SKILLS: tuple[dict[str, Any], ...] = _build_curated_skills()
_CURATED_IDS = frozenset(SKILLS.keys())


class CatalogError(ValueError):
    """Raised when a skill catalog or selection request fails validation."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CatalogError(message)


def _check_safe_text(value: Any, label: str, *, max_len: int) -> str:
    _require(type(value) is str, f"{label} must be a string")
    _require(bool(value.strip()), f"{label} must be non-empty")
    _require(len(value) <= max_len, f"{label} exceeds {max_len} characters")
    _require(_SURROGATE_RE.search(value) is None, f"{label} contains invalid Unicode")
    _require(_CTRL_RE.search(value) is None, f"{label} contains disallowed control characters")
    for pattern in _SECRET_PATTERNS:
        _require(pattern.search(value) is None, f"{label} rejected: secret-like pattern detected")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        _require(key not in obj, f"duplicate JSON key: {key!r}")
        obj[key] = val
    return obj


def _reject_constant(token: str) -> Any:
    raise CatalogError(f"unsupported JSON constant: {token!r}")


def _exact_keys(obj: Any, required: tuple[str, ...], label: str) -> dict[str, Any]:
    _require(type(obj) is dict, f"{label} must be a JSON object")
    keys, expected = set(obj.keys()), set(required)
    _require(not (expected - keys), f"{label} missing fields: {sorted(expected - keys)}")
    _require(not (keys - expected), f"{label} has unknown fields: {sorted(keys - expected)}")
    return obj


def _validate_skill_entry(
    entry: Any, index: int, seen_ids: set[str], *, max_guide_chars: int = MAX_GUIDE_CHARS
) -> dict[str, Any]:
    label = f"skills[{index}]"
    obj = _exact_keys(entry, ("id", "version", "roles", "terms", "guide"), label)

    skill_id = _check_safe_text(obj["id"], f"{label}.id", max_len=64)
    _require(bool(_ID_RE.fullmatch(skill_id)), f"{label}.id must be a short lowercase slug")
    _require(skill_id not in seen_ids, f"duplicate skill id: {skill_id!r}")
    _require(skill_id not in _CURATED_IDS, f"custom skill id collides with curated id: {skill_id!r}")
    seen_ids.add(skill_id)

    version = _check_safe_text(obj["version"], f"{label}.version", max_len=32)
    _require(bool(_VERSION_RE.fullmatch(version)), f"{label}.version must be numeric (e.g. '1.0.0')")

    raw_roles = obj["roles"]
    _require(type(raw_roles) is list and 1 <= len(raw_roles) <= len(PUBLIC_ROLES),
             f"{label}.roles must be a non-empty list")
    roles: list[str] = []
    for role in raw_roles:
        _require(type(role) is str and role in _PUBLIC_ROLE_SET,
                 f"{label}.roles contains unknown role: {role!r}")
        _require(role not in roles, f"{label}.roles contains duplicate role: {role!r}")
        roles.append(role)

    raw_terms = obj["terms"]
    _require(type(raw_terms) is list and 1 <= len(raw_terms) <= MAX_TERMS_PER_SKILL,
             f"{label}.terms must contain 1..{MAX_TERMS_PER_SKILL} items")
    terms: list[str] = []
    for term in raw_terms:
        checked = _check_safe_text(term, f"{label}.terms", max_len=MAX_TERM_LEN)
        _require(bool(_TERM_RE.fullmatch(checked)), f"{label}.terms item invalid: {checked!r}")
        _require(checked not in terms, f"{label}.terms contains duplicate term: {checked!r}")
        terms.append(checked)

    guide = _check_safe_text(obj["guide"], f"{label}.guide", max_len=max_guide_chars).strip()
    return {"id": skill_id, "version": version, "roles": tuple(roles), "terms": tuple(terms), "guide": guide}


def _parse_skill_markdown(text: str, skill_id: str, label: str) -> str:
    """Check the name/description front matter and return the guide body."""
    lines = text.replace("\r\n", "\n").split("\n")
    _require(lines[0] == "---", f"{label} must start with '---' front matter")
    _require("---" in lines[1:], f"{label} front matter is not closed")
    end = lines.index("---", 1)

    fields: dict[str, str] = {}
    key = ""
    for line in lines[1:end]:
        if key and line[:1] in (" ", "\t") and line.strip():
            fields[key] += f" {line.strip()}"
            continue
        match = _FRONT_MATTER_RE.fullmatch(line)
        if match is None:
            raise CatalogError(f"{label} has an unsupported front matter line")
        key = match.group(1)
        _require(key not in fields, f"{label} has duplicate front matter field: {key!r}")
        fields[key] = match.group(2).strip()

    _require(len(fields) == 2, f"{label} front matter must contain name and description")
    _require(fields["name"] == skill_id, f"{label} name does not match its directory")
    description = re.sub(r"^[>|][+-]?(?=\s|$)", "", fields["description"]).strip(" \t\"'")
    _require(bool(description), f"{label} description must be non-empty")
    return "\n".join(lines[end + 1:]).strip()


def _read_skill_guide(root: Path, skill_id: str, label: str) -> str:
    folder = root / skill_id
    path = folder / "SKILL.md"
    try:
        _require(not folder.is_symlink() and not path.is_symlink(), f"{label} must not be a symlink")
        _require(path.is_file(), f"{label} must be an existing regular file")
        with path.open("rb") as handle:
            raw_bytes = handle.read(MAX_SKILL_FILE_BYTES + 1)
    except OSError as exc:
        raise CatalogError(f"unable to read {label}") from exc
    _require(len(raw_bytes) <= MAX_SKILL_FILE_BYTES, f"{label} exceeds {MAX_SKILL_FILE_BYTES} bytes")
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CatalogError(f"{label} must be valid strict UTF-8") from exc
    try:
        check_safe_text(text, label)
    except ValueError as exc:
        raise CatalogError(str(exc)) from exc
    return _parse_skill_markdown(text, skill_id, label)


def load_skills_directory(
    skills_dir: str | Path, selections: list[dict[str, Any]] | tuple[dict[str, Any], ...]
) -> tuple[dict[str, Any], ...]:
    """Load only the named ``<id>/SKILL.md`` guides from an approved directory.

    Each selection has exactly ``id``, ``version``, ``roles`` and ``terms``. Files are
    read afresh on every call, are never executed, and are never shortened to fit.
    """
    _require(isinstance(skills_dir, (str, Path)), "skills_dir must be a str or Path")
    root = Path(_check_safe_text(str(skills_dir), "skills_dir", max_len=4096))
    _require(isinstance(selections, (list, tuple)), "skill selections must be a list")
    _require(1 <= len(selections) <= MAX_CUSTOM_SKILLS,
             f"skill selections must contain 1..{MAX_CUSTOM_SKILLS} items")
    try:
        _require(not root.is_symlink(), "skills_dir must not be a symlink")
        _require(root.is_dir(), "skills_dir must be an existing directory")
    except OSError as exc:
        raise CatalogError("unable to read skills_dir") from exc

    seen_ids: set[str] = set()
    loaded: list[dict[str, Any]] = []
    for index, selection in enumerate(selections):
        label = f"skills[{index}]"
        obj = _exact_keys(selection, ("id", "version", "roles", "terms"), label)
        # The id becomes a path component, so it must be a plain slug before any read.
        skill_id = _check_safe_text(obj["id"], f"{label}.id", max_len=64)
        _require(bool(_ID_RE.fullmatch(skill_id)), f"{label}.id must be a short lowercase slug")
        guide = _read_skill_guide(root, skill_id, f"skill file {skill_id!r}")
        loaded.append(_validate_skill_entry(
            {**obj, "guide": guide}, index, seen_ids, max_guide_chars=MAX_SKILL_FILE_BYTES
        ))
    return tuple(loaded)


def load_catalog(catalog_path: str | Path) -> tuple[dict[str, Any], ...]:
    """Explicitly import and validate a versioned local JSON skill catalog."""
    return _load_versioned_catalog(catalog_path)[1]


def _load_versioned_catalog(catalog_path: str | Path) -> tuple[int, tuple[dict[str, Any], ...]]:
    """Return the schema version and validated skills from a single read of the catalog."""
    _require(isinstance(catalog_path, (str, Path)), "catalog_path must be a str or Path")
    path = Path(catalog_path)
    try:
        _require(not path.is_symlink(), "catalog_path must not be a symlink")
        _require(path.is_file(), "catalog_path must point to an existing regular file")
        _require(path.stat().st_size <= MAX_CATALOG_BYTES, f"catalog exceeds {MAX_CATALOG_BYTES} bytes")
        raw_bytes = path.read_bytes()
    except CatalogError:
        raise
    except OSError as exc:
        # str(exc) includes the filename; strerror gives the cause without it.
        raise CatalogError(f"unable to read catalog file: {exc.strerror or type(exc).__name__}") from exc

    _require(len(raw_bytes) <= MAX_CATALOG_BYTES, f"catalog exceeds {MAX_CATALOG_BYTES} bytes")
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CatalogError("catalog must be valid strict UTF-8") from exc

    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except CatalogError:
        raise
    except json.JSONDecodeError as exc:
        raise CatalogError(f"invalid catalog JSON: {exc.msg}") from exc

    schema_version = data.get("schema_version") if type(data) is dict else None
    if type(schema_version) is int and schema_version == SKILLS_DIR_SCHEMA_VERSION:
        manifest = _exact_keys(data, ("schema_version", "skills_dir", "skills"), "catalog")
        skills_dir = _check_safe_text(manifest["skills_dir"], "catalog.skills_dir", max_len=4096)
        return schema_version, load_skills_directory(path.parent / skills_dir, manifest["skills"])

    root = _exact_keys(data, ("schema_version", "skills"), "catalog")
    _require(type(root["schema_version"]) is int and root["schema_version"] == SCHEMA_VERSION,
             f"catalog schema_version must be {SCHEMA_VERSION} or {SKILLS_DIR_SCHEMA_VERSION}")
    raw_skills = root["skills"]
    _require(type(raw_skills) is list, "catalog.skills must be a list")
    _require(len(raw_skills) <= MAX_CUSTOM_SKILLS,
             f"catalog.skills exceeds maximum of {MAX_CUSTOM_SKILLS} entries")

    seen_ids: set[str] = set()
    return SCHEMA_VERSION, tuple(
        _validate_skill_entry(item, idx, seen_ids) for idx, item in enumerate(raw_skills)
    )


def _builtin_entries(
    role: str,
    cleaned_request: str,
    tokens: set[str],
    selected: dict[str, Any] | None,
) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    if selected is not None:
        _require(isinstance(selected, dict), "selected must be a mapping")
        if "role" in selected:
            _require(selected["role"] == role, f"selected role {selected['role']!r} does not match {role!r}")
        skill_id = selected.get("skill")
        _require(type(skill_id) is str and skill_id in SKILLS, f"unknown selected skill: {skill_id!r}")
        guide = _check_safe_text(selected.get("guide", SKILLS[skill_id]), "selected.guide", max_len=MAX_GUIDE_CHARS).strip()
        entries.append({
            "id": skill_id,
            "version": "1.0.0",
            "guide": guide,
            "reason": f"roster selection for role '{role}' (curated)",
        })
        seen.add(skill_id)
    else:
        primary = _pick_skill(role, cleaned_request)
        matched = [
            kw
            for sid, keywords in _ROLE_SKILL_RULES.get(role, ())
            if sid == primary
            for kw in keywords
            if kw in tokens
        ]
        reason = (
            f"matched role '{role}' and terms: {', '.join(matched)} (curated)"
            if matched
            else f"default curated guide for role '{role}'"
        )
        entries.append({"id": primary, "version": "1.0.0", "guide": SKILLS[primary], "reason": reason})
        seen.add(primary)

    for skill_id, keywords in _ROLE_SKILL_RULES.get(role, ()):
        if skill_id in seen:
            continue
        matched = [kw for kw in keywords if kw in tokens]
        if matched:
            entries.append({
                "id": skill_id,
                "version": "1.0.0",
                "guide": SKILLS[skill_id],
                "reason": f"matched role '{role}' and terms: {', '.join(matched)} (curated)",
            })
            seen.add(skill_id)

    default_skill = _ROLE_DEFAULT_SKILL[role]
    if default_skill not in seen:
        entries.append({
            "id": default_skill,
            "version": "1.0.0",
            "guide": SKILLS[default_skill],
            "reason": f"default curated guide for role '{role}'",
        })
    return entries


def select_skills(
    role: str,
    request: str,
    *,
    catalog_path: str | Path | None = None,
    limit: int = 2,
    selected: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Select up to `limit` curated and optional custom skills for a role and request.

    Schema 1 guides that match no term may fill places left after the curated guides.
    Schema 2 guides are returned only when at least one of their terms matches.
    """
    _require(type(role) is str and role in _PUBLIC_ROLE_SET, f"unknown public role: {role!r}")
    cleaned_request = _check_safe_text(request, "request", max_len=MAX_REQUEST_CHARS)
    _require(type(limit) is int and 1 <= limit <= MAX_LIMIT,
             f"limit must be an integer from 1 to {MAX_LIMIT}")

    schema_version, custom_skills = (
        _load_versioned_catalog(catalog_path) if catalog_path is not None else (SCHEMA_VERSION, ())
    )
    tokens = _tokens(cleaned_request)
    builtins = _builtin_entries(role, cleaned_request, tokens, selected)

    matched_custom: list[tuple[int, int, str, dict[str, str]]] = []
    unmatched_custom: list[dict[str, str]] = []
    for order, skill in enumerate(custom_skills):
        if role not in skill["roles"]:
            continue
        matched = [
            term for term in skill["terms"]
            if term in tokens or (("-" in term or "_" in term) and _tokens(term) <= tokens)
        ]
        entry = {
            "id": str(skill["id"]),
            "version": str(skill["version"]),
            "guide": str(skill["guide"]),
            "reason": (
                f"matched role '{role}' and terms: {', '.join(matched)} (custom)"
                if matched
                else f"default custom guide for role '{role}'"
            ),
        }
        if matched:
            matched_custom.append((-len(matched), order, str(skill["id"]), entry))
        elif schema_version == SCHEMA_VERSION:
            unmatched_custom.append(entry)

    matched_custom.sort(key=lambda item: (item[0], item[1], item[2]))
    ordered = [item[3] for item in matched_custom] + builtins + unmatched_custom
    return ordered[:limit]
