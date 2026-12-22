"""Offline tests for agency.readiness: every provider and SSH call is a scripted stand-in."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agency import assemble, providers, readiness, remote
from agency.routing import RoutingError, choose_route

NOW = 1_000
MARKER = "synthetic-private-marker"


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
    return f"/{MARKER}/{name}" if name in ("agy", "claude") else None


class Probes:
    """Records probe calls and answers each one with a scripted reply or error."""

    def __init__(self, reply: object = readiness.PROBE_REPLY) -> None:
        self.reply = reply
        self.local: list[tuple[str, str, int]] = []
        self.remote: list[dict[str, object]] = []

    def _answer(self) -> object:
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def run_local(self, provider: str, prompt: str, *, timeout: int) -> object:
        self.local.append((provider, prompt, timeout))
        return self._answer()

    def run_remote(self, **kwargs: object) -> object:
        self.remote.append(kwargs)
        return self._answer()


def _verify(routes: list[dict[str, object]], probes: Probes, **options: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "approve": True,
        "which": _which,
        "local_runner": probes.run_local,
        "remote_runner": probes.run_remote,
        "clock": lambda: NOW,
    }
    settings.update(options)
    return readiness.verify_routes(routes, **settings)  # type: ignore[arg-type]


def _statuses(report: dict[str, object]) -> dict[tuple[str, str], str]:
    return {(r["provider"], r["host"]): r["status"] for r in report["results"]}  # type: ignore


class ConsentTests(unittest.TestCase):
    def test_default_is_a_preview_that_starts_nothing(self) -> None:
        refuse = AssertionError("a preview must not start any process")
        with patch.object(subprocess, "Popen", side_effect=refuse):
            report = readiness.verify_routes([_route()], which=_which)
        self.assertEqual(report["mode"], "preview")
        self.assertEqual(_statuses(report), {("claude", "local"): readiness.PLANNED})
        self.assertIsNone(report["results"][0]["observed_at"])

    def test_only_the_literal_true_is_consent(self) -> None:
        for value in (False, None, 1, "yes"):
            with self.subTest(approve=value):
                probes = Probes()
                report = _verify([_route()], probes, approve=value)
                self.assertEqual(report["mode"], "preview")
                self.assertEqual(probes.local, [])

    def test_remote_host_needs_its_own_named_consent(self) -> None:
        routes = [_route(host="worker-a"), _route(host="worker-b")]
        probes = Probes()
        report = _verify(routes, probes, approved_hosts=["worker-a"])
        self.assertEqual(
            _statuses(report),
            {("claude", "worker-a"): readiness.READY, ("claude", "worker-b"): readiness.SKIPPED},
        )
        self.assertEqual([call["host"] for call in probes.remote], ["worker-a"])

    def test_naming_a_host_without_approval_probes_nothing(self) -> None:
        probes = Probes()
        report = _verify(
            [_route(host="worker-a")], probes, approve=False, approved_hosts=["worker-a"]
        )
        self.assertEqual(_statuses(report), {("claude", "worker-a"): readiness.PLANNED})
        self.assertEqual(probes.remote, [])

    def test_approved_hosts_must_be_a_collection_of_names(self) -> None:
        for bad in ("worker-a", [""], [7]):
            with self.subTest(approved_hosts=bad), self.assertRaises(ValueError):
                _verify([_route()], Probes(), approved_hosts=bad)


class ProbeTests(unittest.TestCase):
    def test_both_providers_get_the_fixed_probe_locally_and_remotely(self) -> None:
        routes = [
            _route("neon"), _route("claude"),
            _route("neon", "worker-a"), _route("claude", "worker-a"),
        ]
        probes = Probes()
        report = _verify(routes, probes, approved_hosts=["worker-a"], timeout=20)
        self.assertEqual(set(_statuses(report).values()), {readiness.READY})
        self.assertEqual(
            probes.local,
            [("neon", readiness.PROBE_PROMPT, 20), ("claude", readiness.PROBE_PROMPT, 20)],
        )
        self.assertEqual(
            probes.remote,
            [
                {"host": "worker-a", "provider": name, "request": readiness.PROBE_PROMPT,
                 "timeout": 20, "approve": True}
                for name in ("neon", "claude")
            ],
        )

    def test_default_runners_are_the_existing_transports(self) -> None:
        routes = [_route(), _route(host="worker-a")]
        with patch.object(providers, "run_model", return_value=readiness.PROBE_REPLY) as local, \
                patch.object(remote, "run_remote", return_value=readiness.PROBE_REPLY) as ssh:
            report = readiness.verify_routes(
                routes, approve=True, approved_hosts=["worker-a"], which=_which
            )
        self.assertEqual(set(_statuses(report).values()), {readiness.READY})
        local.assert_called_once()
        ssh.assert_called_once()

    def test_routes_sharing_a_target_are_probed_once(self) -> None:
        probes = Probes()
        report = _verify([_route(host="local"), _route(host="localhost")], probes)
        self.assertEqual(len(probes.local), 1)
        self.assertEqual(len(report["results"]), 1)

    def test_wrong_reply_fails_and_is_never_reported(self) -> None:
        for reply in (MARKER, "", None, f"{readiness.PROBE_REPLY} {MARKER}"):
            with self.subTest(reply=reply):
                report = _verify([_route()], Probes(reply))
                self.assertEqual(_statuses(report), {("claude", "local"): readiness.FAILED})
                self.assertNotIn(MARKER, json.dumps(report))

    def test_timeouts_and_transport_errors_fail_closed(self) -> None:
        cases = (
            ("local", providers.ProviderError("claude timed out after 20 seconds")),
            ("worker-a", remote.RemoteError("remote worker timed out after 20 seconds")),
        )
        for host, error in cases:
            with self.subTest(host=host):
                report = _verify([_route(host=host)], Probes(error), approved_hosts=["worker-a"])
                self.assertEqual(report["results"][0]["status"], readiness.FAILED)
                self.assertIn("timed out", report["results"][0]["reason"])

    def test_unexpected_errors_are_reported_without_their_text(self) -> None:
        report = _verify([_route()], Probes(RuntimeError(MARKER)))
        self.assertEqual(_statuses(report), {("claude", "local"): readiness.FAILED})
        self.assertNotIn(MARKER, json.dumps(report))

    def test_one_failure_does_not_stop_the_next_probe(self) -> None:
        def local(provider: str, prompt: str, *, timeout: int) -> str:
            if provider == "neon":
                raise providers.ProviderError("neon exited with status 1")
            return readiness.PROBE_REPLY

        report = _verify([_route("neon"), _route("claude")], Probes(), local_runner=local)
        self.assertEqual(
            _statuses(report),
            {("neon", "local"): readiness.FAILED, ("claude", "local"): readiness.READY},
        )


class EligibilityTests(unittest.TestCase):
    def test_routes_the_router_would_refuse_are_not_probed(self) -> None:
        for overrides in (
            {"available": False}, {"used": 2}, {"remaining": 0}, {"cost": 1},
        ):
            with self.subTest(overrides=overrides):
                probes = Probes()
                report = _verify([_route(**overrides)], probes)
                self.assertEqual(_statuses(report), {("claude", "local"): readiness.SKIPPED})
                self.assertEqual(probes.local, [])

    def test_role_limits_probes_to_routes_that_can_serve_it(self) -> None:
        probes = Probes()
        report = _verify([_route()], probes, role="reviewer")
        self.assertEqual(_statuses(report), {("claude", "local"): readiness.SKIPPED})
        self.assertEqual(probes.local, [])

    def test_paid_route_is_probed_only_when_its_provider_is_preferred(self) -> None:
        probes = Probes()
        report = _verify([_route(cost=1), _route("neon")], probes, preferred="claude")
        self.assertEqual(
            _statuses(report),
            {("claude", "local"): readiness.READY, ("neon", "local"): readiness.SKIPPED},
        )

    def test_unsupported_provider_missing_cli_and_bad_alias_are_not_probed(self) -> None:
        cases = (
            (_route("grok"), _which),
            (_route("claude"), lambda name: None),
            (_route("claude", "10.0.0.5"), _which),
        )
        for route, which in cases:
            with self.subTest(route=route):
                probes = Probes()
                report = _verify([route], probes, which=which, approved_hosts=["10.0.0.5"])
                self.assertEqual(report["results"][0]["status"], readiness.SKIPPED)
                self.assertEqual((probes.local, probes.remote), ([], []))

    def test_invalid_routes_and_limits_are_rejected_before_any_probe(self) -> None:
        probes = Probes()
        for routes in ([], None, [_route(extra=1)], [_route(), _route(slots=-1)]):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                _verify(routes, probes)  # type: ignore[arg-type]
        for options in (
            {"timeout": 0}, {"timeout": True}, {"timeout": readiness.MAX_PROBE_SECONDS + 1},
            {"total_timeout": 0}, {"total_timeout": readiness.MAX_TOTAL_SECONDS + 1},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                _verify([_route()], probes, **options)
        self.assertEqual(probes.local, [])


class BoundTests(unittest.TestCase):
    def test_total_budget_shortens_then_stops_probes(self) -> None:
        elapsed = [0.0]
        seen: list[int] = []

        def slow(**kwargs: object) -> str:
            seen.append(kwargs["timeout"])  # type: ignore[arg-type]
            elapsed[0] += 20
            return readiness.PROBE_REPLY

        hosts = ["worker-a", "worker-b", "worker-c"]
        report = _verify(
            [_route(host=host) for host in hosts], Probes(), approved_hosts=hosts,
            timeout=30, total_timeout=40, remote_runner=slow, monotonic=lambda: elapsed[0],
        )
        self.assertEqual(seen, [30, 20])
        self.assertEqual(
            [r["status"] for r in report["results"]],
            [readiness.READY, readiness.READY, readiness.SKIPPED],
        )

    def test_probe_count_is_capped(self) -> None:
        hosts = [f"worker-{n}" for n in range(readiness.MAX_PROBES + 2)]
        probes = Probes()
        report = _verify([_route(host=h) for h in hosts], probes, approved_hosts=hosts)
        self.assertEqual(len(probes.remote), readiness.MAX_PROBES)
        self.assertEqual(
            [r["status"] for r in report["results"]][-2:], [readiness.SKIPPED] * 2
        )


class RouteFeedTests(unittest.TestCase):
    def _report(self, routes: list[dict[str, object]], **options: object) -> dict[str, object]:
        return _verify(routes, Probes(), **options)

    def test_actual_results_change_the_existing_route_choice(self) -> None:
        routes = [_route("claude"), _route("neon", "worker-a")]
        self.assertEqual(choose_route("builder", routes)["provider"], "claude")

        def local(provider: str, prompt: str, *, timeout: int) -> str:
            raise providers.ProviderError("claude exited with status 1")

        report = _verify(routes, Probes(), local_runner=local, approved_hosts=["worker-a"])
        checked = readiness.apply_readiness(routes, report, now=NOW)
        chosen = choose_route("builder", checked, now=NOW)
        self.assertEqual((chosen["provider"], chosen["host"]), ("neon", "worker-a"))
        self.assertTrue(routes[0]["available"], "caller routes must not be modified")

    def test_freshness_boundary_and_future_observation(self) -> None:
        routes = [_route()]
        report = self._report(routes)
        for now, usable in ((NOW, True), (NOW + 60, True), (NOW + 61, False), (NOW - 1, False)):
            with self.subTest(now=now):
                checked = readiness.apply_readiness(routes, report, max_age=60, now=now)
                self.assertEqual(checked[0]["available"], usable)
        with self.assertRaises(RoutingError):
            choose_route(
                "builder",
                readiness.apply_readiness(routes, report, max_age=60, now=NOW + 61),
                now=NOW + 61,
            )

    def test_observation_is_dated_from_before_the_probe(self) -> None:
        ticks = iter((NOW, NOW + 50))
        report = _verify([_route()], Probes(), clock=lambda: next(ticks))
        self.assertEqual(report["results"][0]["observed_at"], NOW)

    def test_preview_and_unlisted_targets_are_unavailable(self) -> None:
        routes = [_route()]
        preview = self._report(routes, approve=False)
        self.assertFalse(readiness.apply_readiness(routes, preview, now=NOW)[0]["available"])
        live = self._report(routes)
        other = [_route(host="worker-a")]
        self.assertFalse(readiness.apply_readiness(other, live, now=NOW)[0]["available"])

    def test_ready_result_never_reopens_an_offline_route(self) -> None:
        report = self._report([_route()])
        checked = readiness.apply_readiness([_route(available=False)], report, now=NOW)
        self.assertFalse(checked[0]["available"])

    def test_saved_report_round_trips_and_malformed_reports_are_rejected(self) -> None:
        routes = [_route()]
        report = json.loads(json.dumps(self._report(routes)))
        self.assertTrue(readiness.apply_readiness(routes, report, now=NOW)[0]["available"])
        entry = report["results"][0]
        for bad in (
            None,
            {},
            {**report, "version": 2},
            {**report, "mode": "other"},
            {**report, "results": [entry, entry]},
            {**report, "results": [{**entry, "observed_at": None}]},
            {**report, "results": [{**entry, "observed_at": True}]},
            {**report, "results": [{**entry, "status": "fine"}]},
            {**report, "results": [{**entry, "extra": 1}]},
        ):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                readiness.apply_readiness(routes, bad, now=NOW)  # type: ignore[arg-type]

    def test_max_age_is_bounded(self) -> None:
        report = self._report([_route()])
        for bad in (-1, True, readiness.MAX_REPORT_AGE + 1):
            with self.subTest(max_age=bad), self.assertRaises(ValueError):
                readiness.apply_readiness([_route()], report, max_age=bad, now=NOW)

    def test_checked_routes_combine_with_assembly_and_pools(self) -> None:
        roles = ["planner", "builder", "tester", "reviewer"]
        routes = [_route("claude", roles=roles), _route("neon", "worker-a", roles=roles)]
        with patch("agency.assemble.time.time", return_value=NOW):
            pools = {
                "policy": {
                    "models": {"claude": ["m"], "neon": ["m"]},
                    "routes": {"claude": ["local"], "neon": ["worker-a"]},
                    "max_observation_age": 60,
                },
                "pools": {
                    name: {
                        "models": ["m"], "subscription": True, "exhausted": False,
                        "remaining_pct": 50, "observed_at": NOW, "reset_at": NOW + 500,
                        "max_jobs": 4, "active": 0,
                    }
                    for name in ("claude", "neon")
                },
            }
            report = self._report(routes)  # worker-a has no consent, so only claude is ready
            checked = readiness.apply_readiness(routes, report, now=NOW)
            preview = assemble.assemble(
                "Update the title", project="sample", team="build",
                routes=checked, entries=[], pools=pools,
            )
        self.assertEqual({w["route"]["provider"] for w in preview["workers"]}, {"claude"})


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-readiness-")
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "routes.json"
        self.path.write_text(json.dumps({"routes": [_route()]}), encoding="utf-8")

    def _main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = readiness.main([str(self.path), *argv], which=_which)
        return code, out.getvalue(), err.getvalue()

    def test_preview_exits_zero_without_probing(self) -> None:
        with patch.object(providers, "run_model") as run:
            code, out, err = self._main("--role", "builder")
        self.assertEqual((code, err), (0, ""))
        body = json.loads(out)
        self.assertEqual(body["report"]["mode"], "preview")
        self.assertIsNone(body["choice"])
        run.assert_not_called()

    def test_approved_run_prints_the_choice(self) -> None:
        with patch.object(providers, "run_model", return_value=readiness.PROBE_REPLY):
            code, out, _ = self._main("--approve", "--role", "builder")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["choice"]["provider"], "claude")
        self.assertNotIn(MARKER, out)

    def test_no_ready_route_exits_one(self) -> None:
        error = providers.ProviderError("claude exited with status 1")
        for argv in (("--approve",), ("--approve", "--role", "builder")):
            with self.subTest(argv=argv), \
                    patch.object(providers, "run_model", side_effect=error):
                code, out, _ = self._main(*argv)
                self.assertEqual(code, 1)
                self.assertIsNone(json.loads(out)["choice"])

    def test_invalid_input_exits_two(self) -> None:
        self.path.write_text("[]", encoding="utf-8")
        code, out, err = self._main()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error", json.loads(err))


if __name__ == "__main__":
    unittest.main()
