"""Effective readiness decisions carried through the real assemble and supervise.

Probes and role runners are synthetic stand-ins; nothing is contacted. The wall
clock is a stand-in too, so expiry can be tested without waiting.
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agency import assemble, providers, readiness, routing, supervise

try:
    from .test_readiness import NOW, Probes, _route, _statuses, _verify, _which
except ImportError:
    from test_readiness import NOW, Probes, _route, _statuses, _verify, _which

ROLES = ["planner", "builder", "tester", "reviewer"]
MAX_AGE = 150
LOCAL = ("claude", "local")
REMOTE = ("neon", "worker-a")


def _routes() -> list[dict[str, object]]:
    return [_route(*LOCAL, roles=ROLES), _route(*REMOTE, roles=ROLES)]


def _plan_spec(routes: list[dict[str, object]]) -> dict[str, object]:
    return {
        "request": "Update the title",
        "project": "sample",
        "team": "build",
        "routes": routes,
        "entries": [],
    }


def _spec(
    report: dict[str, object],
    *,
    now: int = NOW,
    routes: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return _plan_spec(
        readiness.apply_readiness(
            _routes() if routes is None else routes, report, max_age=MAX_AGE, now=now
        )
    )


def _planned_targets(preview: dict[str, object]) -> set[tuple[str, str]]:
    return {
        (w["route"]["provider"], w["route"]["host"])
        for w in preview["assembled"]["workers"]  # type: ignore[index]
    }


class Runner:
    """Records the target of every dispatched role."""

    def __init__(self) -> None:
        self.targets: list[tuple[str, str]] = []

    def __call__(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.targets.append((provider, host))
        return f"synthetic {role} output"


class FlowCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-readiness-flow-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runner = Runner()
        self.now = NOW
        clock = patch("agency.assemble.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _supervise(
        self, spec: dict[str, object], approval: str | None, runner: object = None
    ) -> dict[str, object]:
        return supervise.supervise(
            spec,
            run_id="readiness-run",
            state=self.root / "state.json",
            capacity_db=self.root / "capacity.db",
            approval=approval,
            parallel=1,
            runner=self.runner if runner is None else runner,  # type: ignore[arg-type]
        )

    def _approve_and_run(self, spec: dict[str, object]) -> None:
        result = self._supervise(spec, self._supervise(spec, None)["digest"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.runner.targets), len(ROLES))

    def _assert_nothing_written_or_sent(self) -> None:
        self.assertEqual(self.runner.targets, [])
        self.assertEqual(list(self.root.iterdir()), [])


class ReadinessFlowTests(FlowCase):
    def test_failed_probe_route_is_never_dispatched(self) -> None:
        def local(provider: str, prompt: str, *, timeout: int) -> str:
            raise providers.ProviderError("claude exited with status 1")

        report = _verify(_routes(), Probes(), local_runner=local, approved_hosts=["worker-a"])
        self._approve_and_run(_spec(report))
        self.assertEqual(set(self.runner.targets), {REMOTE})

    def test_unconsented_host_is_never_dispatched(self) -> None:
        report = _verify(_routes(), Probes())
        self._approve_and_run(_spec(report))
        self.assertEqual(set(self.runner.targets), {LOCAL})

    def test_no_usable_evidence_refuses_the_plan(self) -> None:
        live = _verify(_routes(), Probes(), approved_hosts=["worker-a"])
        offline = [{**route, "available": False} for route in _routes()]
        cases = {
            "stale": _spec(live, now=NOW + MAX_AGE + 1),
            "future observation": _spec(live, now=NOW - 1),
            "preview only": _spec(_verify(_routes(), Probes(), approve=False)),
            "failed probes": _spec(
                _verify(_routes(), Probes("wrong"), approved_hosts=["worker-a"])
            ),
            "marked offline": _spec(live, routes=offline),
        }
        for name, spec in cases.items():
            for approval in (None, "0" * 64):
                with self.subTest(case=name, approval=approval):
                    with self.assertRaisesRegex(
                        supervise.SuperviseError, "failed to assemble plan"
                    ):
                        self._supervise(spec, approval)
                    self._assert_nothing_written_or_sent()

    def test_reapplying_after_partial_expiry_voids_the_earlier_approval(self) -> None:
        observed = iter((NOW, NOW + 100))  # local is probed first, then the remote host
        report = _verify(
            _routes(), Probes(), approved_hosts=["worker-a"], clock=lambda: next(observed)
        )
        self.now = NOW + 100
        approved = self._supervise(_spec(report, now=self.now), None)
        self.assertIn(LOCAL, _planned_targets(approved))

        self.now = NOW + 200  # only the remote observation is still fresh
        later = _spec(report, now=self.now)
        with self.assertRaisesRegex(supervise.SuperviseError, "approval digest mismatch"):
            self._supervise(later, approved["digest"])
        self._assert_nothing_written_or_sent()

        self._approve_and_run(later)
        self.assertEqual(set(self.runner.targets), {REMOTE})


class FrozenRouteExpiryTests(FlowCase):
    """Routes saved from ``apply_readiness`` stop working when their evidence expires."""

    def _frozen(self) -> dict[str, object]:
        report = _verify(_routes(), Probes(), approved_hosts=["worker-a"])
        return json.loads(json.dumps(_spec(report)))  # as saved to a spec file

    def test_expired_frozen_spec_is_refused_despite_its_approval(self) -> None:
        frozen = self._frozen()
        digest = self._supervise(frozen, None)["digest"]
        self.now = NOW + MAX_AGE + 1
        for approval in (None, digest):
            with self.subTest(approval=approval):
                with self.assertRaisesRegex(supervise.SuperviseError, "failed to assemble plan"):
                    self._supervise(frozen, approval)
                self._assert_nothing_written_or_sent()

    def test_approval_holds_until_the_last_fresh_second(self) -> None:
        frozen = self._frozen()
        digest = self._supervise(frozen, None)["digest"]
        self.now = NOW + MAX_AGE
        self.assertEqual(self._supervise(frozen, digest)["status"], "completed")

    def test_clock_before_the_observation_is_refused(self) -> None:
        frozen = self._frozen()
        self.now = NOW - 1
        with self.assertRaises(routing.RoutingError):
            assemble.assemble(**frozen)  # type: ignore[arg-type]

    def test_reassembly_drops_only_the_expired_route(self) -> None:
        observed = iter((NOW, NOW + 100))
        report = _verify(
            _routes(), Probes(), approved_hosts=["worker-a"], clock=lambda: next(observed)
        )
        self.now = NOW + 100
        frozen = _spec(report, now=self.now)
        approved = self._supervise(frozen, None)
        self.assertEqual(_planned_targets(approved), {LOCAL})

        self.now = NOW + 200
        self.assertEqual(_planned_targets(self._supervise(frozen, None)), {REMOTE})
        with self.assertRaisesRegex(supervise.SuperviseError, "approval digest mismatch"):
            self._supervise(frozen, approved["digest"])
        self._assert_nothing_written_or_sent()

    def test_expiry_survives_policy_copies(self) -> None:
        frozen = self._frozen()
        frozen["routes"] = routing.apply_policy(frozen["routes"], max_cost=0)  # type: ignore
        frozen["route_policy"] = {"local_only": True}
        assemble.assemble(**frozen)  # type: ignore[arg-type]
        self.now = NOW + MAX_AGE + 1
        with self.assertRaises(routing.RoutingError):
            assemble.assemble(**frozen)  # type: ignore[arg-type]

    def test_expiry_during_a_run_stops_later_roles(self) -> None:
        frozen = self._frozen()

        def slow(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
            reply = self.runner(role, provider, host, prompt, timeout)
            self.now = NOW + MAX_AGE + 1
            return reply

        result = self._supervise(frozen, self._supervise(frozen, None)["digest"], slow)
        roles = result["roles"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self.runner.targets), 1)
        self.assertEqual(roles["planner"]["status"], "done")  # type: ignore[index]
        for role in ("tester", "builder"):
            self.assertEqual(roles[role]["status"], "blocked")  # type: ignore[index]
            self.assertIn("readiness", roles[role]["error"])  # type: ignore[index]
        self.assertFalse(any(r["claim_held"] for r in roles.values()))  # type: ignore

    def test_approval_binds_the_readiness_window(self) -> None:
        frozen = self._frozen()
        digest = self._supervise(frozen, None)["digest"]
        self.now = NOW + 10
        renewed = _verify(
            _routes(), Probes(), approved_hosts=["worker-a"], clock=lambda: self.now
        )
        for name, spec in (
            ("marker removed", _plan_spec(_routes())),
            ("evidence renewed", _spec(renewed, now=self.now)),
        ):
            with self.subTest(case=name):
                with self.assertRaisesRegex(supervise.SuperviseError, "approval digest mismatch"):
                    self._supervise(spec, digest)
                self._assert_nothing_written_or_sent()

    def test_reapplying_replaces_the_old_window(self) -> None:
        frozen = self._frozen()
        self.now = NOW + MAX_AGE + 1
        report = _verify(
            _routes(), Probes(), approved_hosts=["worker-a"], clock=lambda: self.now
        )
        renewed = _spec(report, now=self.now, routes=frozen["routes"])  # type: ignore[arg-type]
        self.assertEqual(renewed, _spec(report, now=self.now))
        self._approve_and_run(renewed)

    def test_malformed_window_is_refused(self) -> None:
        bad_windows = (
            None,
            "1000-1150",
            {},
            {"observed_at": NOW},
            {"observed_at": NOW, "expires_at": NOW + 10, "extra": 1},
            {"observed_at": True, "expires_at": NOW + 10},
            {"observed_at": NOW, "expires_at": float(NOW + 10)},
            {"observed_at": -1, "expires_at": NOW + 10},
            {"observed_at": NOW + 10, "expires_at": NOW},
        )
        for bad in bad_windows:
            with self.subTest(readiness=bad):
                route = _route(*LOCAL, roles=ROLES, readiness=bad)
                with self.assertRaisesRegex(ValueError, "readiness"):
                    routing.choose_route("builder", [route], now=NOW)
                spec = _plan_spec([route])
                with self.assertRaisesRegex(ValueError, "readiness"):
                    assemble.assemble(**spec)  # type: ignore[arg-type]

    def test_readiness_metadata_leaves_roles_unchanged_and_enforces_in_choose_route(self) -> None:
        frozen = self._frozen()
        routes = frozen["routes"]  # type: ignore[assignment]
        for route in routes:  # type: ignore[union-attr]
            self.assertEqual(route["roles"], ROLES)
            self.assertEqual(
                route["readiness"], {"observed_at": NOW, "expires_at": NOW + MAX_AGE}
            )
        chosen = routing.choose_route("builder", routes, now=NOW + MAX_AGE)  # type: ignore[arg-type]
        self.assertEqual((chosen["provider"], chosen["host"]), LOCAL)
        with self.assertRaisesRegex(routing.RoutingError, "readiness expired"):
            routing.choose_route("builder", routes, now=NOW + MAX_AGE + 1)  # type: ignore[arg-type]
        with self.assertRaisesRegex(routing.RoutingError, "readiness expired"):
            routing.choose_route("builder", routes, now=NOW - 1)  # type: ignore[arg-type]

    def test_ordinary_routes_do_not_expire(self) -> None:
        spec = _plan_spec(_routes())
        first = self._supervise(spec, None)
        for worker in first["assembled"]["workers"]:  # type: ignore[index]
            self.assertEqual(set(worker["route"]), {"provider", "host", "reason"})
        self.now = NOW + 10 * readiness.MAX_REPORT_AGE
        self.assertEqual(self._supervise(spec, None)["digest"], first["digest"])
        self.assertEqual(self._supervise(spec, first["digest"])["status"], "completed")


class SavedRouteRenewalTests(FlowCase):
    """Expired routes read back from a file can be checked again, but not dispatched."""

    def setUp(self) -> None:
        super().setUp()
        report = _verify(_routes(), Probes(), approved_hosts=["worker-a"])
        saved = tempfile.TemporaryDirectory(prefix="agency-readiness-saved-")
        self.addCleanup(saved.cleanup)
        self.path = Path(saved.name) / "routes.json"
        self.path.write_text(json.dumps(_spec(report)), encoding="utf-8")
        self.now = NOW + MAX_AGE + 1

    def _saved(self) -> dict[str, object]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _reprobe(self, probes: Probes, **options: object) -> dict[str, object]:
        options.setdefault("approved_hosts", ["worker-a"])
        return _verify(
            self._saved()["routes"], probes, clock=lambda: self.now, **options  # type: ignore
        )

    def test_approved_check_renews_expired_saved_routes(self) -> None:
        saved = self._saved()
        for role in (None, "builder"):
            with self.subTest(role=role):
                probes = Probes()
                report = self._reprobe(probes, role=role)
                self.assertEqual(
                    _statuses(report), {LOCAL: readiness.READY, REMOTE: readiness.READY}
                )
                self.assertEqual((len(probes.local), len(probes.remote)), (1, 1))

        renewed = _spec(report, now=self.now, routes=saved["routes"])  # type: ignore[arg-type]
        for route in renewed["routes"]:  # type: ignore[union-attr]
            self.assertEqual(
                route["readiness"], {"observed_at": self.now, "expires_at": self.now + MAX_AGE}
            )
        self._approve_and_run(renewed)

    def test_expired_saved_routes_are_not_probed_without_approval(self) -> None:
        probes = Probes()
        report = self._reprobe(probes, approve=False)
        self.assertEqual(_statuses(report), {LOCAL: readiness.PLANNED, REMOTE: readiness.PLANNED})
        self.assertEqual((probes.local, probes.remote), ([], []))

        report = self._reprobe(probes, approved_hosts=[])
        self.assertEqual(_statuses(report), {LOCAL: readiness.READY, REMOTE: readiness.SKIPPED})
        self.assertEqual(probes.remote, [])

    def test_command_preview_plans_expired_saved_routes(self) -> None:
        for flags, remote_status in (
            (["--approve-host", "worker-a"], readiness.PLANNED),
            ([], readiness.SKIPPED),  # expiry does not waive host consent
        ):
            with self.subTest(flags=flags):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = readiness.main([str(self.path), *flags], which=_which)
                self.assertEqual(code, 0)
                self.assertEqual(
                    _statuses(json.loads(output.getvalue())["report"]),
                    {LOCAL: readiness.PLANNED, REMOTE: remote_status},
                )

    def test_checking_again_does_not_renew_the_saved_routes(self) -> None:
        saved = self._saved()
        routes = saved["routes"]
        _verify(routes, Probes(), approved_hosts=["worker-a"], clock=lambda: self.now)  # type: ignore
        self.assertEqual(saved, self._saved())
        with self.assertRaisesRegex(routing.RoutingError, "readiness expired"):
            routing.choose_route("builder", routes, now=self.now)  # type: ignore[arg-type]
        with self.assertRaisesRegex(supervise.SuperviseError, "failed to assemble plan"):
            self._supervise(saved, None)
        self._assert_nothing_written_or_sent()

    def test_failed_recheck_leaves_saved_routes_unavailable(self) -> None:
        report = self._reprobe(Probes("wrong"))
        self.assertEqual(_statuses(report), {LOCAL: readiness.FAILED, REMOTE: readiness.FAILED})
        renewed = _spec(report, now=self.now, routes=self._saved()["routes"])  # type: ignore
        for route in renewed["routes"]:  # type: ignore[union-attr]
            self.assertFalse(route["available"])
            self.assertNotIn("readiness", route)

    def test_malformed_saved_window_is_still_rejected(self) -> None:
        routes = self._saved()["routes"]
        routes[0]["readiness"] = {"observed_at": NOW}  # type: ignore[index]
        probes = Probes()
        with self.assertRaisesRegex(ValueError, "readiness"):
            _verify(routes, probes, approved_hosts=["worker-a"])  # type: ignore[arg-type]
        self.assertEqual((probes.local, probes.remote), ([], []))


if __name__ == "__main__":
    unittest.main()
