"""Explainable provider routing with strict schema validation.

Route Schema
------------
Each item in ``routes`` must be a ``dict`` containing exact required keys and
optional keys only (unknown keys are rejected):

Required keys:
    - ``provider`` (``str``): Non-empty provider identifier.
    - ``host`` (``str``): Non-empty host identifier or alias.
      Local aliases (``"local"``, ``"localhost"``, ``"127.0.0.1"``, ``"::1"``)
      normalize to ``"local"``.
      Remote aliases (``"remote"``, ``"cloud"``, ``"hosted"``) normalize to
      ``"remote"``. Other non-empty hostnames are preserved and treated as
      remote.
    - ``roles`` (``list[str]``): Non-empty list of non-empty role names allowed
      on this route.
    - ``slots`` (``int``): Total capacity slots (``>= 0``, ``bool`` rejected).
    - ``used`` (``int``): Currently used slots (``0 <= used <= slots``,
      ``bool`` rejected).
    - ``available`` (``bool``): Whether the route is online and accepting work.

Optional keys:
    - ``remaining`` (``int``): Remaining quota units (``>= 0``, ``bool``
      rejected). When present, ``remaining > 0`` is required for eligibility.
    - ``cost`` (``int``): Relative route cost (``>= 0``, ``bool`` rejected).
      Defaults to ``0`` (free) when omitted. Routes with ``cost > 0`` are
      never selected automatically when ``preferred`` is ``None``.
    - ``readiness`` (``dict``): Optional readiness evidence window with exact
      keys ``"observed_at"`` and ``"expires_at"`` (both non-negative ``int``,
      ``bool`` rejected, ``expires_at >= observed_at``). When present,
      ``choose_route`` requires ``observed_at <= now <= expires_at``.
"""

from __future__ import annotations

from fractions import Fraction
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Collection

from agency.capacity import CapacityError, _open_ledger

REQUIRED_KEYS = frozenset({"provider", "host", "roles", "slots", "used", "available"})
OPTIONAL_KEYS = frozenset({"remaining", "cost", "readiness"})
ALLOWED_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS
_READINESS_KEYS = frozenset({"observed_at", "expires_at"})

LOCAL_HOST_ALIASES = frozenset({"local", "localhost", "127.0.0.1", "::1"})
REMOTE_HOST_ALIASES = frozenset({"remote", "cloud", "hosted"})


class RoutingError(ValueError):
    """Raised when no eligible route satisfies the routing constraints."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _normalize_host(raw_host: str) -> tuple[str, bool]:
    lowered = raw_host.lower()
    if lowered in LOCAL_HOST_ALIASES:
        return "local", True
    if lowered in REMOTE_HOST_ALIASES:
        return "remote", False
    return raw_host, False


def _validate_readiness_window(value: Any, field_name: str) -> dict[str, int]:
    if not isinstance(value, dict) or set(value.keys()) != _READINESS_KEYS:
        raise ValueError(
            f"{field_name} must be a dict with exact keys 'observed_at' and 'expires_at'"
        )
    observed_at = value["observed_at"]
    expires_at = value["expires_at"]
    if not _is_strict_int(observed_at) or observed_at < 0:
        raise ValueError(f"{field_name}.observed_at must be a non-negative int")
    if not _is_strict_int(expires_at) or expires_at < 0:
        raise ValueError(f"{field_name}.expires_at must be a non-negative int")
    if expires_at < observed_at:
        raise ValueError(f"{field_name}.expires_at cannot be earlier than observed_at")
    return {"observed_at": observed_at, "expires_at": expires_at}


def _readiness_current(window: dict[str, int] | None, now: int | None = None) -> bool:
    """Return whether a readiness window covers ``now``; no window never expires."""
    if window is None:
        return True
    current = int(time.time()) if now is None else now
    return window["observed_at"] <= current <= window["expires_at"]


def _validate_route(route: Any, index: int) -> dict[str, Any]:
    if not isinstance(route, dict):
        raise ValueError(f"routes[{index}] must be a dict")

    keys = set(route.keys())
    missing = sorted(REQUIRED_KEYS - keys)
    if missing:
        raise ValueError(f"routes[{index}] missing required keys: {', '.join(missing)}")

    extra = sorted(keys - ALLOWED_KEYS)
    if extra:
        raise ValueError(f"routes[{index}] contains unknown keys: {', '.join(extra)}")

    provider = _require_non_empty_str(route["provider"], f"routes[{index}].provider")
    host_raw = _require_non_empty_str(route["host"], f"routes[{index}].host")
    host, is_local = _normalize_host(host_raw)

    roles_raw = route["roles"]
    if not isinstance(roles_raw, list) or not roles_raw:
        raise ValueError(f"routes[{index}].roles must be a non-empty list of strings")
    roles: list[str] = []
    for role_idx, item in enumerate(roles_raw):
        roles.append(
            _require_non_empty_str(item, f"routes[{index}].roles[{role_idx}]")
        )

    slots = route["slots"]
    if not _is_strict_int(slots) or slots < 0:
        raise ValueError(f"routes[{index}].slots must be a non-negative int")

    used = route["used"]
    if not _is_strict_int(used) or used < 0:
        raise ValueError(f"routes[{index}].used must be a non-negative int")
    if used > slots:
        raise ValueError(f"routes[{index}].used cannot exceed slots")

    available = route["available"]
    if not isinstance(available, bool):
        raise ValueError(f"routes[{index}].available must be a bool")

    remaining: int | None = None
    if "remaining" in route:
        remaining = route["remaining"]
        if not _is_strict_int(remaining) or remaining < 0:
            raise ValueError(f"routes[{index}].remaining must be a non-negative int")

    cost = 0
    if "cost" in route:
        cost = route["cost"]
        if not _is_strict_int(cost) or cost < 0:
            raise ValueError(f"routes[{index}].cost must be a non-negative int")

    readiness: dict[str, int] | None = None
    if "readiness" in route:
        readiness = _validate_readiness_window(
            route["readiness"], f"routes[{index}].readiness"
        )

    return {
        "index": index,
        "provider": provider,
        "host": host,
        "is_local": is_local,
        "roles": roles,
        "slots": slots,
        "used": used,
        "free": slots - used,
        "available": available,
        "remaining": remaining,
        "cost": cost,
        "readiness": readiness,
    }


def choose_route(
    role: str,
    routes: list[dict[str, Any]],
    *,
    preferred: str | None = None,
    now: int | None = None,
) -> dict[str, str]:
    """Select an eligible route for ``role`` and explain the decision.

    Args:
        role: Required non-empty role name to route.
        routes: Non-empty list of route dictionaries conforming to the module
            route schema.
        preferred: Optional non-empty provider name. When specified, selection
            fails closed if no route for ``preferred`` is eligible.

    Returns:
        A dictionary with ``"provider"``, ``"host"``, and ``"reason"`` strings.

    Raises:
        ValueError: If ``role``, ``routes``, ``preferred``, or any route dict
            fails strict schema validation.
        RoutingError: If no eligible route is available under the enforced
            constraints (offline, role mismatch, capacity, quota, preferred
            provider fail-closed, or no automatic paid fallback).
    """
    target_role = _require_non_empty_str(role, "role")
    if not isinstance(routes, list) or not routes:
        raise ValueError("routes must be a non-empty list of route dicts")

    target_preferred: str | None = None
    if preferred is not None:
        target_preferred = _require_non_empty_str(preferred, "preferred")
    if now is not None and (not _is_strict_int(now) or now < 0):
        raise ValueError("now must be a non-negative int")
    current = int(time.time()) if now is None else now

    validated = [_validate_route(route, idx) for idx, route in enumerate(routes)]

    candidates = validated
    if target_preferred is not None:
        candidates = [r for r in validated if r["provider"] == target_preferred]
        if not candidates:
            raise RoutingError(
                f"preferred provider '{target_preferred}' not found in routes"
            )

    eligible: list[dict[str, Any]] = []
    rejections: list[str] = []

    for route in candidates:
        reasons: list[str] = []
        if not route["available"]:
            reasons.append("offline")
        if not _readiness_current(route["readiness"], current):
            reasons.append("readiness expired")
        if target_role not in route["roles"]:
            reasons.append(f"role '{target_role}' not allowed")
        if route["free"] <= 0:
            reasons.append("no free capacity")
        if route["remaining"] is not None and route["remaining"] <= 0:
            reasons.append("quota exhausted")
        if target_preferred is None and route["cost"] > 0:
            reasons.append("paid route blocked without explicit preference")

        if reasons:
            rejections.append(f"{route['provider']}({route['host']}): {', '.join(reasons)}")
        else:
            eligible.append(route)

    if not eligible:
        prefix = (
            f"preferred provider '{target_preferred}' unavailable"
            if target_preferred is not None
            else f"no eligible route for role '{target_role}'"
        )
        raise RoutingError(f"{prefix}: {'; '.join(rejections)}")

    eligible.sort(
        key=lambda r: (
            0 if r["is_local"] else 1,
            r["cost"],
            Fraction(r["used"], r["slots"]),
            -r["free"],
            r["index"],
        )
    )
    chosen = eligible[0]

    locality = "local" if chosen["is_local"] else "remote"
    parts = [
        f"selected {chosen['provider']} on {chosen['host']} ({locality})",
        f"role={target_role}",
        f"free_slots={chosen['free']}/{chosen['slots']}",
        f"cost={chosen['cost']}",
    ]
    if chosen["remaining"] is not None:
        parts.append(f"remaining={chosen['remaining']}")
    if target_preferred is not None:
        parts.append("matched preferred provider")

    return {
        "provider": chosen["provider"],
        "host": chosen["host"],
        "reason": "; ".join(parts),
    }


def _validate_provider_collection(
    values: Collection[str], field_name: str, *, allow_empty: bool
) -> set[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Collection):
        raise ValueError(f"{field_name} must be a collection of non-empty strings")
    if not allow_empty and not values:
        raise ValueError(f"{field_name} must not be empty")
    result: set[str] = set()
    for idx, item in enumerate(values):
        result.add(_require_non_empty_str(item, f"{field_name}[{idx}]"))
    return result


def routes_with_usage(
    routes: list[dict[str, Any]],
    db: str | Path,
    *,
    _exclude_jobs: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Return a copy of ``routes`` updated with active slot counts from ``db``.

    Reads active claims from an explicit local SQLite ledger managed by
    ``agency.capacity`` without credential probing or creating a new ledger.
    Fails closed on missing, unsafe, or unreadable databases. Preserves any
    explicit ``used`` value that is greater than the ledger's active count,
    and clamps combined usage to ``slots`` so over-subscribed routes fail
    closed with zero free capacity.
    """
    if not isinstance(routes, list) or not routes:
        raise ValueError("routes must be a non-empty list of route dicts")
    if not isinstance(db, (str, Path)):
        raise ValueError("db must be a non-empty path string or Path")
    db_text = os.fspath(db)
    if not isinstance(db_text, str) or not db_text.strip():
        raise ValueError("db must be a non-empty path string or Path")

    validated = [_validate_route(route, idx) for idx, route in enumerate(routes)]

    abs_path = os.path.abspath(db_text)
    if not os.path.exists(abs_path):
        raise RoutingError("capacity ledger not found")

    try:
        with _open_ledger(abs_path) as conn:
            rows = conn.execute(
                "SELECT host, job FROM claims WHERE status = 'active'"
            ).fetchall()
    except (CapacityError, sqlite3.Error, OSError) as exc:
        # OS error text can embed local paths, so report only its description.
        if isinstance(exc, OSError):
            detail = exc.strerror or "operating system error"
        elif isinstance(exc.__cause__, OSError):
            reason = exc.__cause__.strerror or "operating system error"
            detail = f"unsafe SQLite ledger path: {reason}"
        else:
            detail = str(exc)
        # ``from None`` keeps the original path-bearing error out of tracebacks.
        raise RoutingError(f"failed to read capacity ledger: {detail}") from None

    raw_counts: dict[str, int] = {}
    norm_counts: dict[str, int] = {}
    for host_raw, job in rows:
        if job in _exclude_jobs:
            continue
        host_str = str(host_raw).strip()
        raw_counts[host_str] = raw_counts.get(host_str, 0) + 1
        norm_host, _ = _normalize_host(host_str)
        norm_counts[norm_host] = norm_counts.get(norm_host, 0) + 1

    updated: list[dict[str, Any]] = []
    for raw_route, parsed in zip(routes, validated):
        route_copy = dict(raw_route)
        raw_host = str(raw_route["host"]).strip()
        if raw_host.lower() in LOCAL_HOST_ALIASES | REMOTE_HOST_ALIASES:
            ledger_active = norm_counts.get(parsed["host"], 0)
        else:
            ledger_active = raw_counts.get(raw_host, 0)

        effective_used = max(parsed["used"], ledger_active)
        route_copy["used"] = min(effective_used, parsed["slots"])
        updated.append(route_copy)

    return updated


def apply_policy(
    routes: list[dict[str, Any]],
    *,
    local_only: bool = False,
    max_cost: int | None = None,
    allowed_providers: Collection[str] | None = None,
    blocked_providers: Collection[str] | None = None,
    min_free_slots: int | None = None,
    min_remaining: int | None = None,
) -> list[dict[str, Any]]:
    """Filter ``routes`` by caller-controlled policy constraints.

    Fails closed with ``RoutingError`` when no route satisfies all constraints;
    never falls back automatically to unconstrained routes.
    """
    if not isinstance(routes, list) or not routes:
        raise ValueError("routes must be a non-empty list of route dicts")
    if not isinstance(local_only, bool):
        raise ValueError("local_only must be a bool")
    if max_cost is not None and (not _is_strict_int(max_cost) or max_cost < 0):
        raise ValueError("max_cost must be a non-negative int")
    if min_free_slots is not None and (
        not _is_strict_int(min_free_slots) or min_free_slots < 1
    ):
        raise ValueError("min_free_slots must be a positive int")
    if min_remaining is not None and (
        not _is_strict_int(min_remaining) or min_remaining < 0
    ):
        raise ValueError("min_remaining must be a non-negative int")

    allowed_set = (
        _validate_provider_collection(
            allowed_providers, "allowed_providers", allow_empty=False
        )
        if allowed_providers is not None
        else None
    )
    blocked_set = (
        _validate_provider_collection(
            blocked_providers, "blocked_providers", allow_empty=True
        )
        if blocked_providers is not None
        else set()
    )

    validated = [_validate_route(route, idx) for idx, route in enumerate(routes)]

    kept: list[dict[str, Any]] = []
    rejections: list[str] = []

    for raw_route, parsed in zip(routes, validated):
        reasons: list[str] = []
        if local_only and not parsed["is_local"]:
            reasons.append("remote host blocked by policy")
        if max_cost is not None and parsed["cost"] > max_cost:
            reasons.append(f"cost {parsed['cost']} exceeds max_cost {max_cost}")
        if allowed_set is not None and parsed["provider"] not in allowed_set:
            reasons.append("provider not in allowed_providers")
        if parsed["provider"] in blocked_set:
            reasons.append("provider blocked by policy")
        if min_free_slots is not None and parsed["free"] < min_free_slots:
            reasons.append(
                f"free slots {parsed['free']} below min_free_slots {min_free_slots}"
            )
        if min_remaining is not None:
            if parsed["remaining"] is None:
                reasons.append("remaining quota not specified")
            elif parsed["remaining"] < min_remaining:
                reasons.append(
                    f"remaining {parsed['remaining']} below min_remaining {min_remaining}"
                )

        if reasons:
            rejections.append(
                f"{parsed['provider']}({parsed['host']}): {', '.join(reasons)}"
            )
        else:
            kept.append(dict(raw_route))

    if not kept:
        raise RoutingError(
            f"no routes satisfy policy constraints: {'; '.join(rejections)}"
        )

    return kept
