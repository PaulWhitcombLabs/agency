from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import re
from typing import Any

from .journal import Journal, JournalError

_REQUIRED_KEYS = frozenset({"id", "project", "roles", "text"})
_ALLOWED_KEYS = frozenset({"id", "project", "roles", "text", "priority"})
_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_RISKY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ignore|disregard)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\boverride\s+(?:system|safety|prior)\s+instructions\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\bbypass\s+(?:safety|security|policy|guardrails)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(r"\b(?:jailbreak|exfiltrate)\b", flags=re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
    ),
    re.compile(
        r"\b(?:xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"
    ),
    re.compile(
        r"\b(?:api[_-]?key|secret|password|passwd|access[_-]?token|auth[_-]?token|private[_-]?key)\s*[:=]\s*\S+",
        flags=re.IGNORECASE,
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", flags=re.IGNORECASE),
)


def _validate_non_empty_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty str")
    return value


def _validate_entry(entry: object, index: int) -> tuple[str, str, list[str], str, int]:
    if not isinstance(entry, dict):
        raise TypeError(f"entries[{index}] must be a dict")

    keys = set(entry.keys())
    missing = _REQUIRED_KEYS - keys
    if missing:
        raise ValueError(f"entries[{index}] missing required keys: {sorted(missing)}")
    extra = keys - _ALLOWED_KEYS
    if extra:
        raise ValueError(f"entries[{index}] has unknown keys: {sorted(extra)}")

    entry_id = _validate_non_empty_str(entry["id"], f"entries[{index}]['id']")
    entry_project = _validate_non_empty_str(
        entry["project"], f"entries[{index}]['project']"
    )

    roles = entry["roles"]
    if not isinstance(roles, list):
        raise TypeError(f"entries[{index}]['roles'] must be a list of str")
    validated_roles: list[str] = []
    for role_idx, role_val in enumerate(roles):
        validated_roles.append(
            _validate_non_empty_str(
                role_val, f"entries[{index}]['roles'][{role_idx}]"
            )
        )

    text = entry["text"]
    if not isinstance(text, str):
        raise TypeError(f"entries[{index}]['text'] must be a str")

    priority = 0
    if "priority" in entry:
        raw_priority = entry["priority"]
        if isinstance(raw_priority, bool) or not isinstance(raw_priority, int):
            raise TypeError(f"entries[{index}]['priority'] must be an int")
        priority = raw_priority

    return entry_id, entry_project, validated_roles, text, priority


def is_risky_text(text: str) -> bool:
    """Return True if text contains disallowed control chars, prompt injection, or credentials."""
    if _CONTROL_CHAR_RE.search(text):
        return True
    return any(pattern.search(text) for pattern in _RISKY_PATTERNS)


def check_safe_text(text: str, label: str = "input") -> str:
    """Validate text against shared risk rules without echoing rejected content."""
    if _CONTROL_CHAR_RE.search(text):
        raise ValueError(f"invalid control character in {label}")
    for pattern in _RISKY_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"sensitive or risky {label} detected")
    return text


_is_risky = is_risky_text


def _validate_non_empty_str_seq(values: object, name: str) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValueError(f"{name} must be a non-empty list or tuple of strings")
    if not values:
        raise ValueError(f"{name} must be non-empty")
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(values):
        if type(item) is not str or not item.strip():
            raise ValueError(f"{name}[{idx}] must be a non-empty string")
        check_safe_text(item, f"{name}[{idx}]")
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def load_journal_entries(
    project: str,
    journal_path: str | Path,
    keys: Sequence[str],
    *,
    roles: Sequence[str],
    priority: int = 0,
) -> list[dict[str, Any]]:
    """Load approved project memory entries by explicit journal keys for scoped roles."""
    _validate_non_empty_str(project, "project")
    check_safe_text(project, "project")
    if not isinstance(journal_path, (str, Path)) or (
        isinstance(journal_path, str) and not journal_path.strip()
    ):
        raise ValueError("journal_path must be an explicit non-empty file path")
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise TypeError("priority must be an int")

    validated_keys = _validate_non_empty_str_seq(keys, "journal_keys")
    validated_roles = _validate_non_empty_str_seq(roles, "journal_roles")

    path = Path(journal_path)
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("journal file does not exist or is not a regular file")
        journal = Journal(path, project)
        values = journal.context(validated_keys)
    except (JournalError, OSError):
        raise ValueError("failed to retrieve approved journal context") from None

    return [
        {
            "id": f"journal:{key}",
            "project": project,
            "roles": list(validated_roles),
            "text": values[key],
            "priority": priority,
        }
        for key in validated_keys
    ]


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.casefold()))


def select_context(
    project: str,
    role: str,
    request: str,
    entries: list[dict],
    *,
    budget: int = 4096,
    journal_path: str | Path | None = None,
    journal_keys: Sequence[str] | None = None,
    journal_roles: Sequence[str] | None = None,
) -> list[dict]:
    """Select relevant, safe context entries for a project and role within a UTF-8 byte budget."""
    _validate_non_empty_str(project, "project")
    check_safe_text(project, "project")
    _validate_non_empty_str(role, "role")
    _validate_non_empty_str(request, "request")
    check_safe_text(request, "request")

    if not isinstance(entries, list):
        raise TypeError("entries must be a list")
    if isinstance(budget, bool) or not isinstance(budget, int):
        raise TypeError("budget must be an int")
    if budget < 0:
        raise ValueError("budget must be non-negative")

    journal_args = (journal_path, journal_keys, journal_roles)
    if any(arg is not None for arg in journal_args):
        if any(arg is None for arg in journal_args):
            raise ValueError(
                "journal_path, journal_keys, and journal_roles must all be provided together"
            )
        combined_entries = list(entries)
        combined_entries.extend(
            load_journal_entries(
                project,
                journal_path,  # type: ignore[arg-type]
                journal_keys,  # type: ignore[arg-type]
                roles=journal_roles,  # type: ignore[arg-type]
            )
        )
    else:
        combined_entries = entries

    validated = [_validate_entry(entry, idx) for idx, entry in enumerate(combined_entries)]
    if budget == 0:
        return []

    request_tokens = _tokenize(request)
    if not request_tokens:
        return []

    candidates: list[tuple[int, int, str, int, str]] = []
    for idx, (entry_id, entry_project, roles, text, priority) in enumerate(validated):
        if entry_project != project or role not in roles:
            continue
        if _is_risky(text):
            continue
        matched_terms = len(request_tokens & _tokenize(text))
        if matched_terms == 0:
            continue
        candidates.append((matched_terms, priority, entry_id, idx, text))

    candidates.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))

    selected: list[dict] = []
    used_bytes = 0
    for matched_terms, priority, entry_id, _idx, text in candidates:
        size = len(text.encode("utf-8"))
        if used_bytes + size > budget:
            continue
        used_bytes += size
        selected.append(
            {
                "id": entry_id,
                "text": text,
                "reason": f"matched {matched_terms} term(s); priority={priority}",
            }
        )

    return selected
