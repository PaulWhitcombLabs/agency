"""Offline team assembly preview combining roster, catalog, context, and routing."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import re
import sys
import time
from collections.abc import Sequence
from itertools import combinations
from pathlib import Path
from typing import Any, NamedTuple

from . import roster, team as team_mod
from .context import check_safe_text, load_journal_entries

try:
    from . import catalog, context, pools as pools_mod, routing
except ImportError:
    catalog = None  # type: ignore[assignment]
    context = None  # type: ignore[assignment]
    pools_mod = None  # type: ignore[assignment]
    routing = None  # type: ignore[assignment]

MAX_REQUEST_CHARS = catalog.MAX_REQUEST_CHARS if catalog is not None else 4096
MAX_PROJECT_CHARS = 128
MAX_INPUT_BYTES = 1_048_576
DEFAULT_SKILL_LIMIT = 2
DEFAULT_CONTEXT_BUDGET = 4096

_ALLOWED_ROUTE_POLICY_KEYS = frozenset(
    {
        "local_only",
        "max_cost",
        "allowed_providers",
        "blocked_providers",
        "min_free_slots",
        "min_remaining",
    }
)
_ALLOWED_POOLS_TOP_KEYS = frozenset({"policy", "pools"})
_ALLOWED_POOL_POLICY_KEYS = frozenset(
    {
        "models",
        "routes",
        "max_observation_age",
        "group_budgets",
        "provider_max_observation_age",
    }
)

_TEAM_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("security", ("security", "vulnerability", "cve", "auth", "hardening", "exploit")),
    ("bugfix", ("bug", "bugfix", "fix", "broken", "crash", "error", "regression", "defect", "failure")),
    ("performance", ("performance", "latency", "memory", "benchmark", "optimize", "throughput", "slow", "profile")),
    ("migration", ("migrate", "migration", "upgrade", "port", "cutover")),
    ("refactor", ("refactor", "cleanup", "restructure", "simplify", "modernize")),
    ("release", ("release", "changelog", "version", "publish", "packaging", "ship")),
    ("docs", ("docs", "doc", "documentation", "readme", "guide", "tutorial", "manual")),
    ("review", ("review", "audit", "inspect", "compliance")),
    ("design", ("design", "architecture", "architect", "rfc", "spec", "contract", "schema")),
    ("investigation", ("investigate", "investigation", "root", "diagnose", "triage", "incident")),
    ("research", ("research", "compare", "evaluate", "survey", "explore", "study")),
    ("prototype", ("prototype", "poc", "spike", "experiment", "mvp")),
    ("feature", ("feature", "capability")),
)

def _require_sibling(mod: Any, name: str) -> Any:
    if mod is not None:
        return mod
    return importlib.import_module(f"agency.{name}")


def _check_sensitive(text: str) -> None:
    check_safe_text(text, "input")


def _validate_request(request: Any) -> str:
    if type(request) is not str:
        raise ValueError("request must be a non-empty string")
    cleaned = request.strip()
    if not cleaned:
        raise ValueError("request must be a non-empty string")
    if len(cleaned) > MAX_REQUEST_CHARS:
        raise ValueError(f"request exceeds maximum length of {MAX_REQUEST_CHARS} characters")
    _check_sensitive(cleaned)
    return cleaned


def _validate_project(project: Any) -> str:
    if type(project) is not str:
        raise ValueError("project must be a non-empty string")
    cleaned = project.strip()
    if not cleaned:
        raise ValueError("project must be a non-empty string")
    if len(cleaned) > MAX_PROJECT_CHARS:
        raise ValueError(f"project exceeds maximum length of {MAX_PROJECT_CHARS} characters")
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError("project name contains disallowed path characters")
    _check_sensitive(cleaned)
    return cleaned


def _validate_list_of_dicts(value: Any, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(f"each item in {name} must be a dict")
    return value


def _check_entries_sensitive(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        text = entry.get("text")
        if isinstance(text, str):
            _check_sensitive(text)


def _choose_team(request: str, team: str | None) -> str:
    if team is not None:
        if type(team) is not str or team not in roster.TEAMS:
            raise ValueError("unknown team")
        return team
    words = set(re.findall(r"[a-z0-9]+", request.lower()))
    for candidate, keywords in _TEAM_RULES:
        if any(keyword in words for keyword in keywords):
            return candidate
    return "build"


def _compute_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_provider_name(value: Any, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"{label} contains disallowed path characters")
    _check_sensitive(cleaned)
    return cleaned


def _validate_route_policy(route_policy: Any) -> dict[str, Any]:
    if not isinstance(route_policy, dict):
        raise ValueError("route_policy must be a dict")
    extra = sorted(set(route_policy.keys()) - _ALLOWED_ROUTE_POLICY_KEYS)
    if extra:
        raise ValueError(f"route_policy contains unknown keys: {', '.join(extra)}")
    normalized: dict[str, Any] = {}
    for key in sorted(route_policy.keys()):
        val = route_policy[key]
        if key in ("allowed_providers", "blocked_providers") and val is not None:
            if isinstance(val, (str, bytes)) or not isinstance(val, Sequence):
                raise ValueError(f"route_policy.{key} must be a sequence of provider names")
            cleaned = [_validate_provider_name(item, f"route_policy.{key}") for item in val]
            normalized[key] = sorted(set(cleaned))
        else:
            normalized[key] = val
    return normalized


def _validate_preferred_by_role(preferred_by_role: Any) -> dict[str, str]:
    if not isinstance(preferred_by_role, dict):
        raise ValueError("preferred_by_role must be a dict")
    normalized: dict[str, str] = {}
    for role_key, provider_val in sorted(preferred_by_role.items()):
        if type(role_key) is not str or role_key not in roster.ROLES:
            raise ValueError(f"unknown role in preferred_by_role: {role_key!r}")
        normalized[role_key] = _validate_provider_name(
            provider_val, f"preferred_by_role[{role_key!r}]"
        )
    return normalized


def _narrowest(windows: list[dict[str, int]]) -> dict[str, int] | None:
    if not windows:
        return None
    return {
        "observed_at": max(window["observed_at"] for window in windows),
        "expires_at": min(window["expires_at"] for window in windows),
    }


def _readiness_window(route: dict[str, Any]) -> dict[str, int] | None:
    """Read and validate a route's optional readiness window; ordinary routes have none."""
    if "readiness" not in route:
        return None
    routing_mod = _require_sibling(routing, "routing")
    return routing_mod._validate_readiness_window(route["readiness"], "route.readiness")


def _readiness_current(window: dict[str, int] | None, now: int | None = None) -> bool:
    """Return whether a window covers ``now`` (default: the wall clock); no window never expires."""
    if window is None:
        return True
    current = int(time.time()) if now is None else now
    return window["observed_at"] <= current <= window["expires_at"]


def _expire_readiness(
    routes: list[dict[str, Any]], now: int | None = None
) -> list[dict[str, Any]]:
    """Mark routes with lapsed readiness evidence unavailable, leaving others as given."""
    current = int(time.time()) if now is None else now
    return [
        route if _readiness_current(_readiness_window(route), current) else {**route, "available": False}
        for route in routes
    ]


def _chosen_window(
    role: str, chosen: dict[str, Any], routes: list[dict[str, Any]], routing_mod: Any
) -> dict[str, int] | None:
    """Return the narrowest window among available routes matching a ``choose_route`` result."""
    windows: list[dict[str, int]] = []
    for index, route in enumerate(routes):
        window = _readiness_window(route)
        if window is None:
            continue
        parsed = routing_mod._validate_route(route, index)
        if (
            parsed["available"]
            and role in parsed["roles"]
            and (parsed["provider"], parsed["host"]) == (chosen["provider"], chosen["host"])
        ):
            windows.append(window)
    return _narrowest(windows)


class _Limit(NamedTuple):
    """What a plan may reserve on one route."""

    quota: int | None  # total assignments; None is unlimited
    group: str | None = None  # shared pool group, if any
    capacity: int = 0  # jobs the group can run at once


def _route_quota(route: dict[str, Any]) -> int | None:
    remaining = route.get("remaining")
    return remaining if type(remaining) is int else None  # choose_route rejects bad types


def _reserve_routes(
    plan: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    limits: list[_Limit],
    preferred_by_role: dict[str, str],
    routing_mod: Any,
    clock_args: dict[str, int],
) -> list[dict[str, Any]]:
    """Choose a route per role without exceeding route quota or shared pool capacity.

    Every assignment spends one unit of its route's quota. Pool capacity counts
    concurrent jobs, so a role can reuse the place of a role it depends on.
    ``choose_route`` ranks the options; a choice that strands a later role is
    revisited, and the plan is refused only when no full assignment exists.
    """
    roles = [str(step["role"]) for step in plan]
    upstream: dict[str, set[str]] = {}
    for role, step in zip(roles, plan):
        needs = {str(need) for need in step["needs"]}
        upstream[role] = needs.union(*(upstream.get(need, set()) for need in needs))
    dead_ends: set[tuple[Any, ...]] = set()
    failures: list[str] = []

    def parallel(first: str, second: str) -> bool:
        return first not in upstream[second] and second not in upstream[first]

    def is_spent(index: int, role: str, picks: list[int | None]) -> bool:
        limit = limits[index]
        if limit.quota is not None and 0 < limit.quota <= picks.count(index):
            return True
        if limit.group is None:
            return False
        holders = [
            held
            for held, pick in zip(roles, picks)
            if pick is not None and limits[pick].group == limit.group and parallel(held, role)
        ]
        return limit.capacity <= len(holders) and any(
            all(parallel(a, b) for a, b in combinations(held, 2))
            for held in combinations(holders, limit.capacity)
        )

    def find_index(
        role: str, chosen: dict[str, Any], offered: list[dict[str, Any]], options: dict[str, Any]
    ) -> int | None:
        """Return which offered route ``choose_route`` picked; it reports no index."""
        for index, route in enumerate(offered):
            if str(route["provider"]).strip() != chosen["provider"]:
                continue
            try:
                if routing_mod.choose_route(role, [route], **options) == chosen:
                    return index
            except ValueError:
                continue
        return None

    def assign(picks: list[int | None]) -> list[dict[str, Any]] | None:
        if len(picks) == len(roles):
            return []
        # Only picks that hold a reservation can affect the roles still to place.
        state = (
            len(picks),
            tuple(sorted(p for p in picks if p is not None and limits[p].quota is not None)),
            tuple(None if p is None else limits[p].group for p in picks),
        )
        if state in dead_ends:
            return None
        role = roles[len(picks)]
        options: dict[str, Any] = dict(clock_args)
        if role in preferred_by_role:
            options["preferred"] = preferred_by_role[role]
        tried: set[int] = set()
        while True:
            offered = [
                {**route, "remaining": 0}
                if index in tried or is_spent(index, role, picks)
                else route
                for index, route in enumerate(routes)
            ]
            try:
                chosen = routing_mod.choose_route(role, offered, **options)
            except ValueError as exc:
                # Raises the ordinary error if the role has no route even with nothing reserved.
                routing_mod.choose_route(role, routes, **options)
                failures.append(str(exc))
                break
            if not isinstance(chosen, dict) or not chosen.get("provider") or not chosen.get("host"):
                raise ValueError(f"no matching route for role {role!r}")
            index = find_index(role, chosen, offered, options)
            rest = assign([*picks, index])
            if rest is not None:
                return [chosen, *rest]
            if index is None:
                break
            tried.add(index)
        dead_ends.add(state)
        return None

    assigned = assign([])
    if assigned is None:
        raise routing_mod.RoutingError(
            f"plan exceeds route quota or shared pool capacity: {failures[0]}"
        )
    return assigned


def _apply_pools(
    effective_routes: list[dict[str, Any]],
    pools_cfg: Any,
    routing_mod: Any,
    pools_module: Any,
    limits: list[_Limit] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep routes their pool permits; ``limits``, if given, gains one entry per kept route."""
    if not isinstance(pools_cfg, dict):
        raise ValueError("pools must be a dict")
    keys = set(pools_cfg.keys())
    extra = sorted(keys - _ALLOWED_POOLS_TOP_KEYS)
    if extra:
        raise ValueError(f"pools contains unknown keys: {', '.join(extra)}")
    missing = sorted(_ALLOWED_POOLS_TOP_KEYS - keys)
    if missing:
        raise ValueError(f"pools missing required keys: {', '.join(missing)}")

    raw_policy = pools_cfg["policy"]
    if not isinstance(raw_policy, dict):
        raise ValueError("pools.policy must be a dict")
    extra_policy = sorted(set(raw_policy.keys()) - _ALLOWED_POOL_POLICY_KEYS)
    if extra_policy:
        raise ValueError(f"pools.policy contains unknown keys: {', '.join(extra_policy)}")
    pool_policy = pools_module.PoolPolicy(**raw_policy)

    raw_pools = pools_cfg["pools"]
    if not isinstance(raw_pools, dict):
        raise ValueError("pools.pools must be a dict")
    for prov_name, record in raw_pools.items():
        if isinstance(record, dict) and record.get("allow_unknown") is True:
            raise ValueError(
                f"permissive allow_unknown override is not permitted for pool {prov_name!r}"
            )

    now = int(time.time())
    parsed_pools = pools_module.parse_pools(raw_pools, now, pool_policy)
    avail_by_route = pools_module.route_availability(parsed_pools, pool_policy)

    kept: list[dict[str, Any]] = []
    refusals: list[str] = []
    for route in effective_routes:
        provider = str(route.get("provider", "")).strip()
        raw_host = str(route.get("host", "")).strip()
        norm_host, _ = routing_mod._normalize_host(raw_host)

        pool_avail = avail_by_route.get(norm_host, {}).get(provider)
        if pool_avail is None and raw_host != norm_host:
            pool_avail = avail_by_route.get(raw_host, {}).get(provider)

        if pool_avail is not None and pool_avail > 0:
            route_copy = dict(route)
            if "remaining" in route_copy and isinstance(route_copy["remaining"], int):
                route_copy["remaining"] = min(route_copy["remaining"], pool_avail)
            else:
                route_copy["remaining"] = pool_avail
            kept.append(route_copy)
            if limits is not None:
                limits.append(
                    _Limit(_route_quota(route), parsed_pools[provider]["group"], pool_avail)
                )
            continue

        pool_info = parsed_pools.get(provider)
        if pool_info is None:
            reason = "no configured pool for provider"
        elif pool_info.get("exhausted"):
            reason = f"pool group '{pool_info['group']}' exhausted"
        elif "expired_observation" in pool_info.get("warnings", ()):
            reason = "pool observation expired"
        elif pool_info.get("remaining_pct") is None:
            reason = "pool allowance unknown"
        elif norm_host not in pool_info.get("routes", ()) and raw_host not in pool_info.get("routes", ()):
            reason = f"route '{norm_host}' not permitted by pool"
        else:
            reason = f"pool group '{pool_info['group']}' has no remaining capacity"
        refusals.append(f"{provider}({norm_host}): {reason}")

    if not kept:
        raise routing_mod.RoutingError(
            f"no routes permitted by pool allowance: {'; '.join(refusals)}"
        )

    summary = {
        "group_budgets": dict(sorted(pool_policy.group_budgets.items())),
        "max_observation_age": pool_policy.max_observation_age,
        "route_availability": {
            route_key: dict(sorted(provs.items()))
            for route_key, provs in sorted(avail_by_route.items())
        },
    }
    return kept, summary


def assemble(
    request: str,
    *,
    project: str,
    routes: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    team: str | None = None,
    catalog_path: str | Path | None = None,
    journal_path: str | Path | None = None,
    journal_keys: Sequence[str] | None = None,
    journal_roles: Sequence[str] | None = None,
    route_policy: dict[str, Any] | None = None,
    preferred_by_role: dict[str, str] | None = None,
    usage_db: str | Path | None = None,
    pools: dict[str, Any] | None = None,
    _exclude_jobs: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build an offline team assembly preview with canonical SHA-256 digest."""
    cleaned_request = _validate_request(request)
    cleaned_project = _validate_project(project)
    validated_routes = _validate_list_of_dicts(routes, "routes")
    validated_entries = _validate_list_of_dicts(entries, "entries")
    _check_entries_sensitive(validated_entries)

    normalized_route_policy = (
        _validate_route_policy(route_policy) if route_policy is not None else None
    )
    normalized_preferred = (
        _validate_preferred_by_role(preferred_by_role)
        if preferred_by_role is not None
        else None
    )

    journal_args = (journal_path, journal_keys, journal_roles)
    if any(arg is not None for arg in journal_args):
        if any(arg is None for arg in journal_args):
            raise ValueError(
                "journal_path, journal_keys, and journal_roles must all be provided together"
            )
        journal_entries = load_journal_entries(
            cleaned_project,
            journal_path,  # type: ignore[arg-type]
            journal_keys,  # type: ignore[arg-type]
            roles=journal_roles,  # type: ignore[arg-type]
        )
        _check_entries_sensitive(journal_entries)
        effective_entries = [*validated_entries, *journal_entries]
    else:
        effective_entries = validated_entries

    selected_team = _choose_team(cleaned_request, team)
    plan = roster.select(selected_team, cleaned_request)
    team_mod._validate_plan(plan)

    catalog_mod = _require_sibling(catalog, "catalog")
    context_mod = _require_sibling(context, "context")
    routing_mod = _require_sibling(routing, "routing")

    current_now = int(time.time())
    effective_routes = _expire_readiness(validated_routes, current_now)
    if usage_db is not None:
        effective_routes = routing_mod.routes_with_usage(
            effective_routes, usage_db, _exclude_jobs=_exclude_jobs
        )
    if normalized_route_policy is not None:
        effective_routes = routing_mod.apply_policy(
            effective_routes, **normalized_route_policy
        )
    normalized_pool_summary: dict[str, Any] | None = None
    limits: list[_Limit] = []
    if pools is not None:
        pools_module = _require_sibling(pools_mod, "pools")
        effective_routes, normalized_pool_summary = _apply_pools(
            effective_routes, pools, routing_mod, pools_module, limits
        )
    else:
        limits = [_Limit(_route_quota(route)) for route in effective_routes]

    # Only dated evidence needs the shared clock; undated routes keep the plain call.
    clock_args: dict[str, int] = (
        {"now": current_now} if any("readiness" in route for route in effective_routes) else {}
    )

    assigned = _reserve_routes(
        plan, effective_routes, limits, normalized_preferred or {}, routing_mod, clock_args
    )

    workers: list[dict[str, Any]] = []
    for step, route in zip(plan, assigned):
        role = str(step["role"])
        depends = [str(dep) for dep in step["needs"]]
        skills = catalog_mod.select_skills(
            role,
            cleaned_request,
            catalog_path=catalog_path,
            limit=DEFAULT_SKILL_LIMIT,
            selected=step,
        )
        ctx = context_mod.select_context(
            cleaned_project,
            role,
            cleaned_request,
            effective_entries,
            budget=DEFAULT_CONTEXT_BUDGET,
        )
        window = _chosen_window(role, route, effective_routes, routing_mod)
        if window is not None:  # part of the digest, and rechecked before dispatch
            route = {**route, "readiness": window}
        workers.append(
            {
                "role": role,
                "depends": depends,
                "skills": skills,
                "context": ctx,
                "route": route,
            }
        )

    preview: dict[str, Any] = {
        "project": cleaned_project,
        "request": cleaned_request,
        "team": selected_team,
        "workers": workers,
    }
    if (
        normalized_route_policy is not None
        or normalized_preferred is not None
        or normalized_pool_summary is not None
    ):
        policy_summary: dict[str, Any] = {}
        if normalized_route_policy is not None:
            policy_summary["route_policy"] = normalized_route_policy
        if normalized_preferred is not None:
            policy_summary["preferred_by_role"] = normalized_preferred
        if normalized_pool_summary is not None:
            policy_summary["pools"] = normalized_pool_summary
        preview["routing_policy"] = policy_summary
    preview["digest"] = _compute_digest(preview)
    return preview


def _load_input_file(path_str: str) -> dict[str, Any]:
    path = Path(path_str)
    if not path.is_file():
        raise ValueError("input file not found")
    size = path.stat().st_size
    if size > MAX_INPUT_BYTES:
        raise ValueError("input file exceeds size limit")
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("failed to read valid UTF-8 JSON input") from exc
    if not isinstance(data, dict):
        raise ValueError("input JSON must be an object")
    return data


def _public_error(exc: BaseException) -> str:
    """Return CLI error text, withholding any message that stems from an OS error.

    OS error text can embed local paths, including when another module wraps it,
    so the whole cause and context chain is checked.
    """
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        if isinstance(link, OSError):
            return "operating system error while reading local input"
        seen.add(id(link))
        link = link.__cause__ or link.__context__
    return str(exc)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.assemble",
        description="Generate an offline team assembly preview from a JSON input file.",
    )
    parser.add_argument("input_file", help="Path to a single UTF-8 JSON input file.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        data = _load_input_file(args.input_file)
        result = assemble(
            data.get("request"),  # type: ignore[arg-type]
            project=data.get("project"),  # type: ignore[arg-type]
            routes=data.get("routes"),  # type: ignore[arg-type]
            entries=data.get("entries", []),
            team=data.get("team"),
            catalog_path=data.get("catalog_path"),
            journal_path=data.get("journal_path"),
            journal_keys=data.get("journal_keys"),
            journal_roles=data.get("journal_roles"),
            route_policy=data.get("route_policy"),
            preferred_by_role=data.get("preferred_by_role"),
            usage_db=data.get("usage_db"),
            pools=data.get("pools"),
        )
    except (OSError, ValueError, KeyError, ModuleNotFoundError) as exc:
        print(json.dumps({"error": _public_error(exc)}, indent=2), file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
