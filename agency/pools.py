"""Policy-driven operator pool parsing and remaining availability accounting.

Permitted providers, models, routes and budgets come from an explicit
caller-supplied :class:`PoolPolicy`, not from fixed provider constants.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
import re
from typing import Any

METER: tuple[str, ...] = (
    "max_jobs",
    "active",
    "observed_at",
    "reset_at",
    "exhausted",
    "remaining_pct",
)

_ALLOWED_POOL_FIELDS: frozenset[str] = frozenset(METER) | {
    "group",
    "models",
    "routes",
    "subscription",
    "allow_unknown",
}

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def require(condition: bool, message: str) -> None:
    """Raise ``ValueError(message)`` when ``condition`` is falsy."""
    if not condition:
        raise ValueError(message)


def integer(value: Any, minimum: int = 0) -> bool:
    """Return True if ``value`` is a non-boolean int >= ``minimum``."""
    return type(value) is int and value >= minimum


def identifier(value: Any) -> bool:
    """Return True if ``value`` is a valid pool/group/provider identifier."""
    return isinstance(value, str) and bool(_IDENTIFIER_RE.fullmatch(value))


def subset(values: Any, allowed: Sequence[str] | set[str]) -> bool:
    """Return True if ``values`` is a non-empty list of unique strings in ``allowed``."""
    return (
        isinstance(values, list)
        and bool(values)
        and all(isinstance(v, str) and v in allowed for v in values)
        and len(values) == len(set(values))
    )


@dataclass(frozen=True)
class PoolPolicy:
    """Explicit caller policy governing permitted providers, models, routes,
    shared group budgets, and observation freshness.
    """

    models: Mapping[str, Sequence[str] | set[str]] = field(default_factory=dict)
    routes: Mapping[str, Sequence[str] | set[str]] = field(default_factory=dict)
    max_observation_age: int = 0
    group_budgets: Mapping[str, int] = field(default_factory=dict)
    provider_max_observation_age: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require(integer(self.max_observation_age), "Invalid policy observation age")
        require(isinstance(self.models, Mapping), "Invalid policy models")
        require(isinstance(self.routes, Mapping), "Invalid policy routes")
        require(isinstance(self.group_budgets, Mapping), "Invalid policy group budgets")
        require(
            isinstance(self.provider_max_observation_age, Mapping),
            "Invalid policy provider observation ages",
        )
        for provider, model_labels in self.models.items():
            require(identifier(provider), "Invalid policy provider identifier")
            require(
                isinstance(model_labels, Iterable)
                and not isinstance(model_labels, (str, bytes, bytearray, Mapping)),
                "Invalid policy model labels",
            )
            labels = list(model_labels)
            require(
                bool(labels)
                and all(isinstance(m, str) and bool(m) for m in labels)
                and len(labels) == len(set(labels)),
                "Invalid policy model labels",
            )
        for provider, route_labels in self.routes.items():
            require(identifier(provider), "Invalid policy route provider identifier")
            require(
                isinstance(route_labels, Iterable)
                and not isinstance(route_labels, (str, bytes, bytearray, Mapping)),
                "Invalid policy route labels",
            )
            labels = list(route_labels)
            require(
                bool(labels)
                and all(isinstance(r, str) and bool(r) for r in labels)
                and len(labels) == len(set(labels)),
                "Invalid policy route labels",
            )
        for group, budget in self.group_budgets.items():
            require(
                identifier(group) and integer(budget),
                "Invalid policy group budget",
            )
        for provider, limit in self.provider_max_observation_age.items():
            require(
                identifier(provider) and integer(limit),
                "Invalid policy provider observation age",
            )


@dataclass(frozen=True)
class PoolAvailability:
    """Remaining available allocation count and routing metadata for a provider."""

    provider: str
    group: str
    available: int
    routes: tuple[str, ...]
    models: tuple[str, ...]
    warnings: tuple[str, ...]


def parse_pools(
    raw: Mapping[str, Mapping[str, Any]] | None,
    now: int,
    policy: PoolPolicy | None,
    age: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Validate and normalize operator-supplied pool records against ``policy``.

    Returns an empty dict when ``raw`` is ``None`` or empty (no configuration
    means no allocations).
    """
    if raw is None or (isinstance(raw, Mapping) and len(raw) == 0):
        return {}
    require(policy is not None, "Pool policy is required")
    assert policy is not None
    require(integer(now), "Invalid current time")
    effective_age = policy.max_observation_age if age is None else age
    require(integer(effective_age), "Invalid observation age")
    require(
        isinstance(raw, Mapping) and raw.keys() <= policy.models.keys(),
        "Invalid subscription pools",
    )

    groups: dict[str, tuple[Any, ...]] = {}
    pools: dict[str, dict[str, Any]] = {}
    for provider, data in raw.items():
        allowed_routes = list(policy.routes.get(provider, ()))
        require(
            isinstance(data, Mapping) and data.keys() <= _ALLOWED_POOL_FIELDS,
            "Unknown pool field",
        )
        pool: dict[str, Any] = {
            "group": provider,
            "max_jobs": None,
            "active": 0,
            "routes": allowed_routes,
            "observed_at": None,
            "reset_at": None,
            "allow_unknown": False,
        }
        pool.update(data)
        require(
            subset(pool.get("models"), policy.models[provider])
            and subset(pool["routes"], allowed_routes),
            "Unrecognized subscription model or route",
        )
        require(
            all(
                type(pool.get(k)) is bool
                for k in ("subscription", "exhausted", "allow_unknown")
            ),
            "Subscription, exhaustion and allowance flags must be explicit booleans",
        )
        require(
            identifier(pool["group"])
            and integer(pool["active"])
            and (pool["max_jobs"] is None or integer(pool["max_jobs"])),
            "Invalid shared capacity",
        )
        observed, reset = (pool["observed_at"], pool["reset_at"])
        remaining = pool.get("remaining_pct")
        require(
            "remaining_pct" in pool
            and (
                remaining is None
                or (
                    type(remaining) in (int, float)
                    and math.isfinite(remaining)
                    and 0 <= remaining <= 100
                )
            ),
            "Invalid allowance",
        )
        require(
            (observed is None and remaining is None and reset is None)
            or (
                integer(observed)
                and observed <= now
                and (reset is None or (integer(reset) and reset >= observed))
            ),
            "Invalid observation or reset time",
        )
        meter = tuple(pool[k] for k in METER)
        require(
            groups.setdefault(pool["group"], meter) == meter,
            "Conflicting shared meter data",
        )
        pool["exhausted"] |= remaining == 0
        pool["warnings"] = []
        provider_limit = policy.provider_max_observation_age.get(provider)
        limit = (
            min(effective_age, provider_limit)
            if provider_limit is not None
            else effective_age
        )
        if observed is not None and (
            now - observed > limit or (reset is not None and now >= reset)
        ):
            pool["remaining_pct"] = None
            pool["warnings"].append("expired_observation")
        if pool["remaining_pct"] is None:
            pool["warnings"].append("unknown_allowance")
        if reset is None:
            pool["warnings"].append("unknown_reset")
        pools[provider] = pool
    return pools


def _effective_budget(
    pool: Mapping[str, Any],
    policy: PoolPolicy | None,
) -> int | None:
    """Resolve the effective shared job cap for a pool from pool and policy."""
    pool_max = pool.get("max_jobs")
    group_budget = (
        policy.group_budgets.get(pool["group"]) if policy is not None else None
    )
    if pool_max is not None and group_budget is not None:
        return min(pool_max, group_budget)
    if pool_max is not None:
        return pool_max
    return group_budget


def remaining_available(
    pools: Mapping[str, Mapping[str, Any]] | None,
    policy: PoolPolicy | None = None,
) -> dict[str, PoolAvailability]:
    """Compute remaining available allocation counts per provider.

    Returns an empty dict when ``pools`` is ``None`` or empty.
    A provider has ``available == 0`` when:
    - no job budget is configured (neither ``max_jobs`` nor policy ``group_budgets``),
    - the pool is exhausted,
    - the observation is expired/stale,
    - the allowance is unknown and ``allow_unknown`` is False, or
    - active jobs meet or exceed the effective shared budget (overcommitted).
    """
    if not pools:
        return {}

    result: dict[str, PoolAvailability] = {}
    for provider, pool in pools.items():
        warnings = tuple(pool.get("warnings", ()))
        budget = _effective_budget(pool, policy)
        if (
            budget is None
            or pool.get("exhausted", True)
            or "expired_observation" in warnings
            or (pool.get("remaining_pct") is None and not pool.get("allow_unknown", False))
        ):
            available = 0
        else:
            available = max(0, budget - pool["active"])
        result[provider] = PoolAvailability(
            provider=provider,
            group=pool["group"],
            available=available,
            routes=tuple(pool["routes"]),
            models=tuple(pool["models"]),
            warnings=warnings,
        )
    return result


def route_availability(
    pools: Mapping[str, Mapping[str, Any]] | None,
    policy: PoolPolicy | None = None,
) -> dict[str, dict[str, int]]:
    """Return ``{route: {provider: available_count}}`` for providers with
    remaining capacity (> 0), suitable for feeding route selection.
    """
    availability = remaining_available(pools, policy)
    by_route: dict[str, dict[str, int]] = {}
    for provider, info in availability.items():
        if info.available <= 0:
            continue
        for route in info.routes:
            by_route.setdefault(route, {})[provider] = info.available
    return by_route
