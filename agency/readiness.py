"""Opt-in live readiness checks that feed ``agency.routing``.

``agency.doctor`` looks tools up on PATH, and a route's ``available`` flag is the
caller's claim. This module sends one fixed synthetic prompt through the same
transports real work uses (``providers.run_model`` and ``remote.run_remote``)
and turns the results into ``available`` values for ``choose_route``.

Nothing is contacted without ``approve=True``, and each remote host must also be
named in ``approved_hosts``. The generic hosts ``remote``, ``cloud`` and
``hosted`` name no machine and are never contacted. A route that was not checked,
failed, timed out or was checked too long ago becomes unavailable. Replies are
compared and dropped, and invalid hosts are left out of reports.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Sequence
import json
import sys
import time
from typing import Any

from . import doctor, pools, providers, remote, routing
from .assemble import (
    _apply_pools,
    _load_input_file,
    _readiness_current,
    _validate_list_of_dicts,
    _validate_preferred_by_role,
    _validate_route_policy,
)

PROBE_REPLY = "AGENCY-READY"
PROBE_PROMPT = f"Reply with exactly this text and nothing else: {PROBE_REPLY}"

READY = "ready"
FAILED = "failed"
SKIPPED = "skipped"
PLANNED = "planned"

INVALID_HOST = "<invalid-host>"  # reported in place of a host that is not a plain SSH alias

REPORT_VERSION = 1
MAX_PROBES = 8
DEFAULT_PROBE_SECONDS = 60
MAX_PROBE_SECONDS = 120
DEFAULT_TOTAL_SECONDS = 180
MAX_TOTAL_SECONDS = 300
DEFAULT_REPORT_AGE = 300
MAX_REPORT_AGE = 3600

_REPORT_KEYS = frozenset({"version", "mode", "results"})
_RESULT_KEYS = frozenset({"provider", "host", "status", "reason", "observed_at"})

Target = tuple[str, str]


def _bounded(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return value


def _is_time(value: Any) -> bool:
    return type(value) is int and value >= 0


def _host_refusal(raw_host: str) -> tuple[str, str] | None:
    """Return (host to report, reason) if the host as written can never be contacted.

    This reads the caller's own text, because routing rewrites every generic
    placeholder to ``remote``, which could be a real alias nobody approved.
    """
    host = raw_host.strip()
    if host.lower() in routing.REMOTE_HOST_ALIASES:
        return host.lower(), "generic host placeholder; name a specific SSH alias"
    if routing._normalize_host(host)[1]:
        return None
    try:
        remote.validate_host(host)
    except remote.RemoteError as exc:
        return INVALID_HOST, str(exc)
    return None


def _route_refusal(
    route: dict[str, Any], parsed: dict[str, Any], role: str | None, preferred: str | None
) -> str | None:
    """Return why ``choose_route`` could never pick this route, or None if it could."""
    if parsed["provider"] not in remote.ALLOWED_PROVIDERS:
        return "no live check for this provider"
    # An old window must not block a new check. Only this copy drops it, after
    # ``_validate_route`` has accepted it; dispatch still enforces the original.
    candidate = {key: value for key, value in route.items() if key != "readiness"}
    reason = None
    for name in parsed["roles"] if role is None else [role]:
        try:
            routing.choose_route(name, [candidate], preferred=preferred)
            return None
        except routing.RoutingError as exc:
            reason = str(exc)
    return reason


def _targets(
    routes: list[dict[str, Any]], role: str | None, preferred: str | None
) -> dict[Target, str | None]:
    """Map each distinct (provider, host) to None when eligible, else to a reason."""
    if not isinstance(routes, list) or not routes:
        raise ValueError("routes must be a non-empty list of route dicts")
    targets: dict[Target, str | None] = {}
    for index, route in enumerate(routes):
        parsed = routing._validate_route(route, index)
        refusal: str | None
        bad_host = _host_refusal(route["host"])
        if bad_host is not None:  # checked first: router refusals quote the host
            host, refusal = bad_host
        else:
            host = parsed["host"]
            refusal = _route_refusal(route, parsed, role, preferred)
        key = (parsed["provider"], host)
        if refusal is None or key not in targets:
            targets[key] = refusal
    return targets


def _target_refusal(
    provider: str, host: str, approved_hosts: set[str], diagnosis: dict[str, Any]
) -> str | None:
    """Check local prerequisites, or the consent for a remote host."""
    if host == "local":
        if not diagnosis["posix"]:
            return "live providers need a POSIX system"
        if not diagnosis["providers"][provider]:
            return f"{doctor.PROVIDER_CLIS[provider]} not found on PATH"
        return None
    if host not in approved_hosts:
        return "remote host not named in approved hosts"
    return None


def _probe(
    provider: str,
    host: str,
    timeout: int,
    local_runner: Callable[..., Any],
    remote_runner: Callable[..., Any],
) -> tuple[str, str]:
    try:
        if host == "local":
            reply = local_runner(provider, PROBE_PROMPT, timeout=timeout)
        else:
            reply = remote_runner(
                host=host, provider=provider, request=PROBE_PROMPT,
                timeout=timeout, approve=True,
            )
    except (providers.ProviderError, remote.RemoteError) as exc:
        return FAILED, str(exc)  # both types already omit stderr and model output
    except Exception:
        return FAILED, "probe failed unexpectedly"
    if type(reply) is not str or reply.strip() != PROBE_REPLY:
        return FAILED, "reply did not match the fixed probe"
    return READY, "fixed probe answered"


def verify_routes(
    routes: list[dict[str, Any]],
    *,
    role: str | None = None,
    preferred: str | None = None,
    approve: bool = False,
    approved_hosts: Collection[str] = (),
    timeout: int = DEFAULT_PROBE_SECONDS,
    total_timeout: int = DEFAULT_TOTAL_SECONDS,
    which: Callable[[str], str | None] | None = None,
    local_runner: Callable[..., Any] | None = None,
    remote_runner: Callable[..., Any] | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Probe each distinct eligible target once, in route order, and report.

    Without ``approve=True`` this is a preview: eligible targets are listed as
    ``planned`` and nothing is started. ``role`` and ``preferred`` have the
    meaning they have in ``choose_route``, so paid routes are probed only when
    their provider is preferred.
    """
    _bounded(timeout, "timeout", 1, MAX_PROBE_SECONDS)
    _bounded(total_timeout, "total_timeout", 1, MAX_TOTAL_SECONDS)
    # Compared exactly as written: normalizing could approve a host nobody named.
    allowed = routing._validate_provider_collection(
        approved_hosts, "approved_hosts", allow_empty=True
    )
    targets = _targets(routes, role, preferred)
    diagnosis = doctor.diagnose(which=which)
    run_local = providers.run_model if local_runner is None else local_runner
    run_remote = remote.run_remote if remote_runner is None else remote_runner

    live = approve is True
    deadline = monotonic() + total_timeout
    probes = 0
    results: list[dict[str, Any]] = []
    for (provider, host), refusal in targets.items():
        observed_at = None
        reason = refusal or _target_refusal(provider, host, allowed, diagnosis)
        if reason is not None:
            status = SKIPPED
        elif probes >= MAX_PROBES:
            status, reason = SKIPPED, f"probe limit of {MAX_PROBES} reached"
        elif not live:
            probes += 1
            status, reason = PLANNED, "needs approval to run"
        else:
            seconds = min(timeout, int(deadline - monotonic()))
            if seconds < 1:
                status, reason = SKIPPED, "total time limit reached"
            else:
                probes += 1
                observed_at = int(clock())  # dated before the call, so age is never understated
                status, reason = _probe(provider, host, seconds, run_local, run_remote)
        results.append({
            "provider": provider,
            "host": host,
            "status": status,
            "reason": reason,
            "observed_at": observed_at,
        })
    return {
        "version": REPORT_VERSION,
        "mode": "live" if live else "preview",
        "results": results,
    }


def _ready_times(report: Any) -> dict[Target, int]:
    """Validate a report, which may come from a file, and return ready observations."""
    if (
        not isinstance(report, dict)
        or set(report) != _REPORT_KEYS
        or type(report["version"]) is not int
        or report["version"] != REPORT_VERSION
        or report["mode"] not in ("live", "preview")
        or not isinstance(report["results"], list)
    ):
        raise ValueError("invalid readiness report")
    seen: set[Target] = set()
    ready: dict[Target, int] = {}
    for item in report["results"]:
        if (
            not isinstance(item, dict)
            or set(item) != _RESULT_KEYS
            or type(item["provider"]) is not str
            or type(item["host"]) is not str
            or item["status"] not in (READY, FAILED, SKIPPED, PLANNED)
            or not (item["observed_at"] is None or _is_time(item["observed_at"]))
        ):
            raise ValueError("invalid readiness result")
        key = (item["provider"], item["host"])
        if key in seen:
            raise ValueError("duplicate readiness result")
        seen.add(key)
        if item["status"] == READY:
            if report["mode"] != "live" or item["observed_at"] is None:
                raise ValueError("ready result without a live observation")
            ready[key] = item["observed_at"]
    return ready


def apply_readiness(
    routes: list[dict[str, Any]],
    report: dict[str, Any],
    *,
    max_age: int = DEFAULT_REPORT_AGE,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Return copies of ``routes`` that stay available only with a fresh ready result.

    A result never makes a route available when the caller marked it offline or
    its host is a generic placeholder or invalid. ``now`` is whole Unix seconds.
    Pass the copies to ``choose_route``, ``apply_policy`` or ``assemble``. Each
    usable copy carries its evidence window in the optional ``readiness`` field
    (``{"observed_at": ..., "expires_at": ...}``), which ``choose_route``,
    ``assemble`` and ``supervise`` enforce.
    """
    if not isinstance(routes, list) or not routes:
        raise ValueError("routes must be a non-empty list of route dicts")
    _bounded(max_age, "max_age", 0, MAX_REPORT_AGE)
    if now is not None and not _is_time(now):
        raise ValueError("now must be a non-negative whole number of seconds")
    current = int(time.time()) if now is None else now
    ready = _ready_times(report)
    checked: list[dict[str, Any]] = []
    for index, route in enumerate(routes):
        parsed = routing._validate_route(route, index)
        observed = ready.get((parsed["provider"], parsed["host"]))
        base = {key: value for key, value in route.items() if key != "readiness"}
        usable = False
        window: dict[str, int] | None = None
        if observed is not None and _host_refusal(route["host"]) is None:
            window = {"observed_at": observed, "expires_at": observed + max_age}
            usable = parsed["available"] and _readiness_current(window, current)
        if usable and window is not None:
            base["readiness"] = window
        base["available"] = usable
        checked.append(base)
    return checked


def _limited_routes(data: dict[str, Any]) -> Any:
    """Apply the limits an assembly input file records, in the order ``assemble`` does."""
    routes = data.get("routes")
    step = "usage_db"
    try:
        if data.get("usage_db") is not None:
            routes = routing.routes_with_usage(routes, data["usage_db"])  # type: ignore[arg-type]
        step = "route_policy"
        if data.get("route_policy") is not None:
            policy = _validate_route_policy(data["route_policy"])
            routes = routing.apply_policy(routes, **policy)  # type: ignore[arg-type]
        step = "pools"
        if data.get("pools") is not None:
            checked = _validate_list_of_dicts(routes, "routes")
            routes, _ = _apply_pools(checked, data["pools"], routing, pools)
    except routing.RoutingError:  # its text quotes hosts and paths
        raise ValueError(f"{step} could not be applied or leaves no usable route") from None
    return routes


def main(
    argv: Sequence[str] | None = None,
    *,
    which: Callable[[str], str | None] | None = None,
) -> int:
    """Preview or run checks; exit 0 on success, 1 when nothing is ready, 2 on bad input."""
    parser = argparse.ArgumentParser(
        prog="python -m agency.readiness",
        description="Preview or run a fixed live probe for the routes in a JSON file.",
        allow_abbrev=False,
    )
    parser.add_argument("input_file", help="UTF-8 JSON object with a 'routes' list.")
    parser.add_argument("--role", help="Check routes for this role and print the chosen one.")
    parser.add_argument("--preferred", help="Provider to require, as in choose_route.")
    parser.add_argument(
        "--approve", action="store_true", help="Send the fixed probe to eligible providers."
    )
    parser.add_argument(
        "--approve-host", action="append", default=[], metavar="ALIAS",
        help="Also allow this SSH alias to be probed (repeatable; needs --approve).",
    )
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_PROBE_SECONDS,
        help=f"Seconds per probe (1..{MAX_PROBE_SECONDS}).",
    )
    parser.add_argument(
        "--total-timeout", type=int, default=DEFAULT_TOTAL_SECONDS,
        help=f"Seconds for all probes (1..{MAX_TOTAL_SECONDS}).",
    )
    args = parser.parse_args(argv)

    choice = None
    try:
        data = _load_input_file(args.input_file)
        routes = _limited_routes(data)
        preferred = args.preferred
        if data.get("preferred_by_role") is not None:
            by_role = _validate_preferred_by_role(data["preferred_by_role"])
            if preferred is None and args.role is not None:
                preferred = by_role.get(args.role)
        report = verify_routes(
            routes,  # validated by verify_routes
            role=args.role,
            preferred=preferred,
            approve=args.approve,
            approved_hosts=args.approve_host,
            timeout=args.timeout,
            total_timeout=args.total_timeout,
            which=which,
        )
        if args.approve and args.role is not None:
            try:
                choice = routing.choose_route(
                    args.role, apply_readiness(routes, report), preferred=preferred
                )
            except routing.RoutingError:
                pass  # each result already carries its reason
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps({"report": report, "choice": choice}, indent=2))
    if not args.approve:
        return 0
    if args.role is not None:
        return 0 if choice is not None else 1
    return 0 if any(item["status"] == READY for item in report["results"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
