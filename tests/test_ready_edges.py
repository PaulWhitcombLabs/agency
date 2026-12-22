"""Edge regressions for agency.readiness; every provider and SSH call is a stand-in."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from agency import providers, readiness, remote
from agency.capacity import allocate
from agency.routing import RoutingError, apply_policy, choose_route

NOW = 1_000


def _route(provider: str = "claude", host: str = "local", **overrides: object) -> dict[str, object]:
    route: dict[str, object] = {
        "provider": provider,
        "host": host,
        "roles": ["builder"],
        "slots": 2,
        "used": 0,
        "available": True,
    }
    route.update(overrides)
    return route


def _which(name: str) -> str | None:
    return f"/stand-in/{name}"


class Probes:
    """Records which targets were contacted."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def local(self, provider: str, prompt: str, *, timeout: int) -> str:
        self.calls.append((provider, "local"))
        return readiness.PROBE_REPLY

    def remote(self, **kwargs: object) -> str:
        self.calls.append((str(kwargs["provider"]), str(kwargs["host"])))
        return readiness.PROBE_REPLY


def _verify(routes: list[dict[str, object]], probes: Probes, **options: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "approve": True,
        "which": _which,
        "local_runner": probes.local,
        "remote_runner": probes.remote,
        "clock": lambda: NOW,
    }
    settings.update(options)
    return readiness.verify_routes(routes, **settings)  # type: ignore[arg-type]


class ConsentEdgeTests(unittest.TestCase):
    def test_option_login_and_address_hosts_are_never_contacted(self) -> None:
        for host in ("-oProxyCommand=x", "user@worker-a", "worker-a:22", "::2", "worker a"):
            with self.subTest(host=host):
                probes = Probes()
                report = _verify([_route(host=host)], probes, approved_hosts=[host])
                self.assertEqual(report["results"][0]["status"], readiness.SKIPPED)
                self.assertEqual(probes.calls, [])

    def test_approval_does_not_extend_to_a_differently_cased_alias(self) -> None:
        probes = Probes()
        _verify([_route(host="Worker-A")], probes, approved_hosts=["worker-a"])
        self.assertEqual(probes.calls, [])

    def test_approving_an_unlisted_host_contacts_nothing_extra(self) -> None:
        probes = Probes()
        _verify([_route()], probes, approved_hosts=["worker-a"])
        self.assertEqual(probes.calls, [("claude", "local")])

    def test_generic_alias_is_never_contacted_under_another_name(self) -> None:
        # routing normalizes "cloud" and "hosted" to "remote", so approving "cloud"
        # must not open SSH to the alias "remote", which the caller never named.
        probes = Probes()
        _verify([_route(host="cloud")], probes, approved_hosts=["cloud"])
        self.assertTrue(all(host == "cloud" for _, host in probes.calls), probes.calls)

    def test_generic_placeholders_are_skipped_whatever_was_approved(self) -> None:
        approved = ["remote", "cloud", "hosted", "Cloud", "worker-a"]
        for host in ("remote", "cloud", "hosted", "Cloud", " HOSTED "):
            with self.subTest(host=host):
                probes = Probes()
                report = _verify([_route(host=host)], probes, approved_hosts=approved)
                self.assertEqual(probes.calls, [])
                result = report["results"][0]  # type: ignore[index]
                self.assertEqual(result["status"], readiness.SKIPPED)
                self.assertEqual(result["host"], host.strip().lower())
                self.assertIn("placeholder", result["reason"])

    def test_ready_report_never_enables_a_placeholder_or_invalid_host(self) -> None:
        for host, reported in (
            ("cloud", "remote"), ("remote", "remote"), ("user@worker-a", "user@worker-a"),
        ):
            with self.subTest(host=host):
                report = _verify([_route()], Probes())
                report["results"][0]["host"] = reported  # type: ignore[index]
                checked = readiness.apply_readiness([_route(host=host)], report, now=NOW)
                self.assertFalse(checked[0]["available"])


class RedactionTests(unittest.TestCase):
    def test_invalid_hosts_are_not_repeated_in_reports(self) -> None:
        for host in ("-oProxyCommand=x", "user@worker-a", "worker-a:22", "192.0.2.7", "worker a"):
            for overrides in ({}, {"available": False}, {"provider": "grok"}):
                for approve in (True, False):
                    with self.subTest(host=host, overrides=overrides, approve=approve):
                        route = _route(host=host)
                        route.update(overrides)
                        report = _verify(
                            [route], Probes(), approve=approve, approved_hosts=[host]
                        )
                        result = report["results"][0]  # type: ignore[index]
                        self.assertEqual(result["host"], readiness.INVALID_HOST)
                        self.assertEqual(result["status"], readiness.SKIPPED)
                        self.assertNotIn(host, json.dumps(report))

    def test_several_invalid_hosts_still_give_a_usable_report(self) -> None:
        routes = [_route(host="user@worker-a"), _route(host="192.0.2.7"), _route()]
        report = _verify(routes, Probes())
        checked = readiness.apply_readiness(routes, report, now=NOW)
        self.assertEqual([r["available"] for r in checked], [False, False, True])


class StrictTimeTests(unittest.TestCase):
    def test_now_must_be_a_non_negative_whole_number(self) -> None:
        report = _verify([_route()], Probes())
        for bad in (True, float(NOW), float("nan"), str(NOW), -1):
            with self.subTest(now=bad), self.assertRaises(ValueError):
                readiness.apply_readiness([_route()], report, now=bad)  # type: ignore[arg-type]

    def test_max_age_must_be_a_whole_number(self) -> None:
        report = _verify([_route()], Probes())
        for bad in (True, 60.0, "60", None):
            with self.subTest(max_age=bad), self.assertRaises(ValueError):
                readiness.apply_readiness(
                    [_route()], report, max_age=bad, now=NOW  # type: ignore[arg-type]
                )

    def test_observation_times_are_strict_for_every_status(self) -> None:
        report = _verify([_route()], Probes())
        entry = report["results"][0]  # type: ignore[index]
        for status in (readiness.READY, readiness.FAILED, readiness.SKIPPED):
            for bad in (True, float(NOW), str(NOW), -1):
                changed = {**report, "results": [{**entry, "status": status, "observed_at": bad}]}
                with self.subTest(status=status, bad=bad), self.assertRaises(ValueError):
                    readiness.apply_readiness([_route()], changed, now=NOW)


class InputLimitTests(unittest.TestCase):
    """Limits recorded in an assembly input file apply before any probe."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-readiness-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _main(self, body: dict[str, object], *argv: str) -> tuple[int, str, str, Probes]:
        path = self.dir / "input.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        probes = Probes()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(providers, "run_model", probes.local), \
                patch.object(remote, "run_remote", probes.remote), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = readiness.main([str(path), "--approve", *argv], which=_which)
        return code, out.getvalue(), err.getvalue(), probes

    def test_route_policy_blocks_probes_to_approved_hosts(self) -> None:
        body = {
            "routes": [_route(), _route("neon", "worker-a")],
            "route_policy": {"local_only": True},
        }
        code, _, _, probes = self._main(body, "--approve-host", "worker-a")
        self.assertEqual(code, 0)
        self.assertEqual(probes.calls, [("claude", "local")])

    def test_claimed_slots_block_probes(self) -> None:
        ledger = self.dir / "capacity.db"
        for job in ("job-1", "job-2"):
            allocate(ledger, job, {"local": 2}, ["local"])
        code, _, _, probes = self._main({"routes": [_route()], "usage_db": str(ledger)})
        self.assertEqual(code, 1)
        self.assertEqual(probes.calls, [])

    def test_exhausted_pool_and_unlisted_pool_route_block_probes(self) -> None:
        observed = int(time.time())

        def pool(exhausted: bool) -> dict[str, object]:
            return {
                "models": ["m"], "subscription": True, "exhausted": exhausted,
                "remaining_pct": 50, "observed_at": observed, "reset_at": observed + 500,
                "max_jobs": 2, "active": 0,
            }

        body = {
            "routes": [_route(), _route("neon"), _route("neon", "worker-a")],
            "pools": {
                "policy": {
                    "models": {"claude": ["m"], "neon": ["m"]},
                    "routes": {"claude": ["local"], "neon": ["local"]},
                    "max_observation_age": 300,
                },
                "pools": {"claude": pool(True), "neon": pool(False)},
            },
        }
        code, _, _, probes = self._main(body, "--approve-host", "worker-a")
        self.assertEqual(code, 0)
        self.assertEqual(probes.calls, [("neon", "local")])

    def test_role_preference_from_the_input_is_used(self) -> None:
        body = {
            "routes": [_route(cost=1), _route("neon")],
            "preferred_by_role": {"builder": "claude"},
        }
        code, out, _, probes = self._main(body, "--role", "builder")
        self.assertEqual(code, 0)
        self.assertEqual(probes.calls, [("claude", "local")])
        self.assertEqual(json.loads(out)["choice"]["provider"], "claude")

    def test_limits_that_leave_no_route_do_not_reveal_the_host(self) -> None:
        body = {"routes": [_route(host="user@worker-a")], "route_policy": {"local_only": True}}
        code, out, err, probes = self._main(body)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("route_policy", json.loads(err)["error"])
        self.assertNotIn("worker-a", err)
        self.assertEqual(probes.calls, [])


class FailureEdgeTests(unittest.TestCase):
    def test_interrupt_propagates_and_stops_later_probes(self) -> None:
        started: list[str] = []

        def interrupted(provider: str, prompt: str, *, timeout: int) -> str:
            started.append(provider)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            _verify([_route(), _route("neon")], Probes(), local_runner=interrupted)
        self.assertEqual(started, ["claude"])

    def test_skipped_targets_do_not_use_up_the_probe_limit(self) -> None:
        hosts = [f"worker-{n}" for n in range(readiness.MAX_PROBES)]
        routes = [_route(host="offline-a", available=False), _route(host="unapproved-a")]
        routes += [_route(host=host) for host in hosts]
        probes = Probes()
        _verify(routes, probes, approved_hosts=[*hosts, "offline-a"])
        self.assertEqual([host for _, host in probes.calls], hosts)

    def test_report_that_could_not_come_from_a_live_run_is_rejected(self) -> None:
        report = _verify([_route()], Probes())
        entry = report["results"][0]  # type: ignore[index]
        for bad in (
            {**report, "mode": "preview"},
            {**report, "version": True},
            {**report, "results": [{**entry, "observed_at": float(NOW)}]},
            {**report, "results": [{**entry, "observed_at": str(NOW)}]},
        ):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                readiness.apply_readiness([_route()], bad, now=NOW)


class RoutingIntegrationTests(unittest.TestCase):
    def test_shared_target_is_probed_if_any_of_its_routes_is_eligible(self) -> None:
        pair = [_route(available=False), _route(host="LocalHost")]
        for routes in (pair, pair[::-1]):
            with self.subTest(first=routes[0]["host"]):
                probes = Probes()
                report = _verify(routes, probes)
                checked = readiness.apply_readiness(routes, report, now=NOW)
                self.assertEqual(probes.calls, [("claude", "local")])
                self.assertEqual(
                    [r["available"] for r in checked], [r["available"] for r in routes]
                )

    def test_unready_preferred_provider_does_not_fall_back(self) -> None:
        routes = [_route("claude"), _route("neon")]

        def local(provider: str, prompt: str, *, timeout: int) -> str:
            return "no" if provider == "claude" else readiness.PROBE_REPLY

        report = _verify(routes, Probes(), local_runner=local)
        checked = readiness.apply_readiness(routes, report, now=NOW)
        self.assertEqual(choose_route("builder", checked, now=NOW)["provider"], "neon")
        with self.assertRaises(RoutingError):
            choose_route("builder", checked, preferred="claude", now=NOW)

    def test_ready_paid_route_still_needs_explicit_preference(self) -> None:
        routes = [_route(cost=1)]
        report = _verify(routes, Probes(), preferred="claude")
        checked = readiness.apply_readiness(routes, report, now=NOW)
        with self.assertRaises(RoutingError):
            choose_route("builder", checked, now=NOW)
        self.assertEqual(
            choose_route("builder", checked, preferred="claude", now=NOW)["provider"], "claude"
        )

    def test_choose_route_enforces_readiness_expiry_directly(self) -> None:
        routes = [_route("claude"), _route("neon", "worker-a")]
        report = _verify(routes, Probes(), approved_hosts=["worker-a"])
        checked = readiness.apply_readiness(routes, report, max_age=60, now=NOW)
        self.assertEqual(choose_route("builder", checked, now=NOW + 60)["provider"], "claude")
        with self.assertRaisesRegex(RoutingError, "readiness expired"):
            choose_route("builder", checked, now=NOW + 61)
        with self.assertRaisesRegex(RoutingError, "readiness expired"):
            choose_route("builder", checked, now=NOW - 1)

    def test_ready_remote_route_does_not_bypass_local_only_policy(self) -> None:
        routes = [_route(), _route("neon", "worker-a")]
        report = _verify(routes, Probes(), approved_hosts=["worker-a"])
        checked = readiness.apply_readiness(routes, report, now=NOW)
        kept = apply_policy(checked, local_only=True)
        self.assertEqual([r["host"] for r in kept], ["local"])


if __name__ == "__main__":
    unittest.main()
