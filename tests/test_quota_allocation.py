"""Tests that agency.assemble reserves route quota and shared pool capacity per role."""

from __future__ import annotations

import copy
import time
import unittest

from agency import assemble as assemble_mod
from agency import supervise
from agency.routing import RoutingError

ROLES = ["planner", "tester", "builder", "reviewer"]
HOSTS = {"alpha": "local", "beta": "remote"}


def _route(provider: str = "alpha", **overrides: object) -> dict[str, object]:
    route: dict[str, object] = {
        "provider": provider,
        "host": HOSTS[provider],
        "roles": list(ROLES),
        "slots": 4,
        "used": 0,
        "available": True,
    }
    route.update(overrides)
    return route


def _pools(
    groups: dict[str, str],
    *,
    max_jobs: int | None = 1,
    active: int = 0,
    group_budgets: dict[str, int] | None = None,
) -> dict[str, object]:
    return {
        "policy": {
            "models": {name: ["model"] for name in groups},
            "routes": {name: [HOSTS[name]] for name in groups},
            "max_observation_age": 300,
            "group_budgets": group_budgets or {},
        },
        "pools": {
            name: {
                "group": group,
                "models": ["model"],
                "routes": [HOSTS[name]],
                "subscription": True,
                "exhausted": False,
                "max_jobs": max_jobs,
                "active": active,
                "observed_at": int(time.time()) - 1,
                "reset_at": None,
                "remaining_pct": 50,
            }
            for name, group in groups.items()
        },
    }


def _spec(routes: list[dict[str, object]], **options: object) -> dict[str, object]:
    return {
        "request": "Update the title",
        "project": "sample",
        "team": "build",
        "routes": routes,
        "entries": [],
        **options,
    }


def _providers(routes: list[dict[str, object]], **options: object) -> dict[str, str]:
    result = assemble_mod.assemble(**_spec(routes, **options))  # type: ignore[arg-type]
    return {w["role"]: w["route"]["provider"] for w in result["workers"]}


class RouteQuotaTests(unittest.TestCase):
    def test_too_little_quota_refuses_the_plan(self) -> None:
        for remaining in (1, 2, 3):
            with self.subTest(remaining=remaining):
                with self.assertRaisesRegex(RoutingError, "quota"):
                    _providers([_route(remaining=remaining)])

    def test_exact_quota_is_enough_and_reported_as_supplied(self) -> None:
        result = assemble_mod.assemble(**_spec([_route(remaining=4)]))  # type: ignore[arg-type]
        self.assertEqual(len(result["workers"]), 4)
        for worker in result["workers"]:
            self.assertIn("remaining=4", worker["route"]["reason"])

    def test_route_without_a_quota_is_unlimited(self) -> None:
        self.assertEqual(set(_providers([_route()]).values()), {"alpha"})

    def test_later_roles_move_to_the_next_route(self) -> None:
        self.assertEqual(
            _providers([_route(remaining=1), _route("beta", remaining=3)]),
            {"planner": "alpha", "tester": "beta", "builder": "beta", "reviewer": "beta"},
        )

    def test_flexible_role_yields_quota_that_later_roles_need(self) -> None:
        self.assertEqual(
            _providers([_route(remaining=3), _route("beta", roles=["planner"])]),
            {"planner": "beta", "tester": "alpha", "builder": "alpha", "reviewer": "alpha"},
        )

    def test_quota_is_kept_for_a_later_required_provider(self) -> None:
        self.assertEqual(
            _providers(
                [_route(remaining=1), _route("beta")],
                preferred_by_role={"reviewer": "alpha"},
            ),
            {"planner": "beta", "tester": "beta", "builder": "beta", "reviewer": "alpha"},
        )

    def test_same_target_records_keep_their_own_quota(self) -> None:
        first = _route(roles=["planner", "tester"], remaining=2)
        self.assertEqual(
            set(_providers([first, _route(roles=["builder", "reviewer"], remaining=2)]).values()),
            {"alpha"},
        )
        with self.assertRaises(RoutingError):
            _providers([first, _route(roles=["builder", "reviewer"], remaining=1)])

    def test_spent_quota_never_falls_back_to_a_paid_route(self) -> None:
        with self.assertRaises(RoutingError):
            _providers([_route(remaining=1), _route("beta", cost=1)])

    def test_invalid_quota_is_still_rejected(self) -> None:
        for bad in (-1, True, "4"):
            with self.subTest(remaining=bad), self.assertRaisesRegex(ValueError, "remaining"):
                _providers([_route(remaining=bad)])


class SharedPoolTests(unittest.TestCase):
    def test_single_job_pool_refuses_parallel_roles(self) -> None:
        with self.assertRaisesRegex(RoutingError, "pool"):
            _providers([_route()], pools=_pools({"alpha": "shared"}))

    def test_providers_in_one_group_share_one_reservation(self) -> None:
        routes = [_route(), _route("beta")]
        groups = {"alpha": "shared", "beta": "shared"}
        for pools in (
            _pools(groups),
            _pools(groups, max_jobs=2, active=1),
            _pools(groups, max_jobs=None, group_budgets={"shared": 1}),
        ):
            with self.subTest(pools=pools), self.assertRaises(RoutingError):
                _providers(routes, pools=pools)

    def test_separate_groups_split_parallel_roles(self) -> None:
        self.assertEqual(
            _providers(
                [_route(), _route("beta")],
                pools=_pools({"alpha": "group-a", "beta": "group-b"}),
            ),
            {"planner": "alpha", "tester": "beta", "builder": "alpha", "reviewer": "alpha"},
        )

    def test_capacity_for_the_parallel_peak_is_enough(self) -> None:
        # Planner/tester, then builder/tester: never more than two jobs at once.
        self.assertEqual(
            set(_providers([_route()], pools=_pools({"alpha": "shared"}, max_jobs=2)).values()),
            {"alpha"},
        )

    def test_dependent_roles_reuse_a_single_job_pool(self) -> None:
        # The prototype team is a chain, so each job ends before the next starts.
        self.assertEqual(
            _providers([_route()], team="prototype", pools=_pools({"alpha": "shared"})),
            {"planner": "alpha", "builder": "alpha", "tester": "alpha"},
        )

    def test_route_quota_still_applies_inside_a_larger_pool(self) -> None:
        pools = _pools({"alpha": "shared"}, max_jobs=8)
        with self.assertRaises(RoutingError):
            _providers([_route(remaining=1)], pools=pools)
        self.assertEqual(len(_providers([_route(remaining=4)], pools=pools)), 4)

    def test_very_large_capacity_is_accepted(self) -> None:
        pools = _pools({"alpha": "shared"}, max_jobs=10**30)
        self.assertEqual(len(_providers([_route()], pools=pools)), 4)


class PlanContractTests(unittest.TestCase):
    def test_inputs_are_unchanged_and_the_digest_is_stable(self) -> None:
        spec = _spec(
            [_route(remaining=1), _route("beta", remaining=3)],
            pools=_pools({"alpha": "group-a", "beta": "group-b"}, max_jobs=4),
        )
        before = copy.deepcopy(spec)
        first = assemble_mod.assemble(**spec)  # type: ignore[arg-type]
        second = assemble_mod.assemble(**spec)  # type: ignore[arg-type]
        self.assertEqual(spec, before)
        self.assertEqual(first["digest"], second["digest"])

    def test_supervisor_refuses_before_dispatch(self) -> None:
        for spec in (
            _spec([_route(remaining=1)]),
            _spec([_route()], pools=_pools({"alpha": "shared"})),
        ):
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(supervise.SuperviseError, "failed to assemble plan"):
                    supervise.preview(spec, run_id="quota-run")


if __name__ == "__main__":
    unittest.main()
