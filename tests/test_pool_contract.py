"""Independent adversarial contract tests for agency.pools and agency.routing."""

from __future__ import annotations

import math
import unittest

from agency.pools import (
    PoolPolicy,
    parse_pools,
    remaining_available,
    route_availability,
)
from agency.routing import RoutingError, apply_policy, choose_route


def _policy(
    *,
    models: dict[str, list[str]] | None = None,
    routes: dict[str, list[str]] | None = None,
    group_budgets: dict[str, int] | None = None,
    max_observation_age: int = 300,
    provider_max_observation_age: dict[str, int] | None = None,
) -> PoolPolicy:
    return PoolPolicy(
        models=(
            models
            if models is not None
            else {
                "vendor_x": ["tier-1", "tier-2"],
                "vendor_y": ["tier-1"],
            }
        ),
        routes=(
            routes
            if routes is not None
            else {
                "vendor_x": ["lane-fast", "lane-bulk"],
                "vendor_y": ["lane-fast"],
            }
        ),
        group_budgets=group_budgets if group_budgets is not None else {},
        max_observation_age=max_observation_age,
        provider_max_observation_age=(
            provider_max_observation_age
            if provider_max_observation_age is not None
            else {}
        ),
    )


def _entry(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "models": ["tier-1"],
        "routes": ["lane-fast"],
        "subscription": True,
        "exhausted": False,
        "remaining_pct": 60,
        "observed_at": 900,
        "reset_at": 1600,
        "max_jobs": 4,
        "active": 1,
    }
    base.update(overrides)
    return base


def _routes_from_availability(
    pools_avail: dict[str, object],
    *,
    role: str = "worker",
    host_by_provider: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    hosts = host_by_provider or {}
    routes: list[dict[str, object]] = []
    for provider, info in pools_avail.items():
        available_count = getattr(info, "available")
        routes.append(
            {
                "provider": provider,
                "host": hosts.get(provider, "remote"),
                "roles": [role],
                "slots": max(available_count, 1),
                "used": 0,
                "available": True,
                "remaining": available_count,
                "cost": 0,
            }
        )
    return routes


class TestOperatorPolicyWithoutBakedInPreferences(unittest.TestCase):
    def test_arbitrary_operator_policy_controls_availability_without_defaults(
        self,
    ) -> None:
        raw = {
            "custom-east": _entry(
                group="bucket-alpha",
                models=["m-small"],
                routes=["lane-a"],
                max_jobs=5,
                active=2,
            ),
            "custom-west": _entry(
                group="bucket-beta",
                models=["m-large"],
                routes=["lane-a", "lane-b"],
                max_jobs=5,
                active=1,
            ),
        }

        policy_open = _policy(
            models={"custom-east": ["m-small"], "custom-west": ["m-large"]},
            routes={"custom-east": ["lane-a"], "custom-west": ["lane-a", "lane-b"]},
            group_budgets={"bucket-alpha": 5, "bucket-beta": 5},
        )
        pools_open = parse_pools(raw, 1000, policy_open)
        self.assertEqual(
            route_availability(pools_open, policy_open),
            {
                "lane-a": {"custom-east": 3, "custom-west": 4},
                "lane-b": {"custom-west": 4},
            },
        )

        # Changing operator policy budgets immediately changes allocation counts.
        policy_tight = _policy(
            models={"custom-east": ["m-small"], "custom-west": ["m-large"]},
            routes={"custom-east": ["lane-a"], "custom-west": ["lane-a", "lane-b"]},
            group_budgets={"bucket-alpha": 2, "bucket-beta": 3},
        )
        pools_tight = parse_pools(raw, 1000, policy_tight)
        self.assertEqual(
            route_availability(pools_tight, policy_tight),
            {
                "lane-a": {"custom-west": 2},
                "lane-b": {"custom-west": 2},
            },
        )

    def test_routing_policy_flips_winner_without_baked_in_provider_bias(self) -> None:
        routes = [
            {
                "provider": "provider-one",
                "host": "remote",
                "roles": ["worker"],
                "slots": 4,
                "used": 1,
                "available": True,
                "remaining": 3,
                "cost": 0,
            },
            {
                "provider": "provider-two",
                "host": "remote",
                "roles": ["worker"],
                "slots": 4,
                "used": 1,
                "available": True,
                "remaining": 3,
                "cost": 0,
            },
        ]

        # Symmetric routes: caller policy decides which provider is permitted.
        only_two = apply_policy(routes, allowed_providers={"provider-two"})
        self.assertEqual(choose_route("worker", only_two)["provider"], "provider-two")

        only_one = apply_policy(routes, blocked_providers={"provider-two"})
        self.assertEqual(choose_route("worker", only_one)["provider"], "provider-one")

    def test_parse_pools_age_override_and_provider_cap_interaction(self) -> None:
        policy = _policy(
            max_observation_age=600,
            provider_max_observation_age={"vendor_x": 120},
        )
        raw = {
            "vendor_x": _entry(observed_at=850),
            "vendor_y": _entry(observed_at=850),
        }

        # age=200 overrides policy.max_observation_age=600 for vendor_y (150 <= 200),
        # while vendor_x is still capped by min(200, 120) = 120 (150 > 120).
        pools = parse_pools(raw, 1000, policy, age=200)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(avail["vendor_y"].available, 3)

        # Tightening age=100 expires both providers.
        pools_tight = parse_pools(raw, 1000, policy, age=100)
        self.assertEqual(route_availability(pools_tight, policy), {})


class TestStaleAndMissingFactsNeverAllocate(unittest.TestCase):
    def test_observation_age_exact_boundary_fresh_vs_stale_blocks_routing(self) -> None:
        policy = _policy(max_observation_age=100)
        raw = {"vendor_x": _entry(observed_at=900, max_jobs=3, active=1)}

        # Exactly at limit (1000 - 900 == 100): fresh and routable.
        fresh_pools = parse_pools(raw, 1000, policy)
        fresh_avail = remaining_available(fresh_pools, policy)
        self.assertEqual(fresh_avail["vendor_x"].available, 2)
        chosen = choose_route("worker", _routes_from_availability(fresh_avail))
        self.assertEqual(chosen["provider"], "vendor_x")

        # One second past limit (1001 - 900 == 101): stale -> zero -> RoutingError.
        stale_pools = parse_pools(raw, 1001, policy)
        stale_avail = remaining_available(stale_pools, policy)
        self.assertEqual(stale_avail["vendor_x"].available, 0)
        self.assertIn("expired_observation", stale_avail["vendor_x"].warnings)
        self.assertEqual(route_availability(stale_pools, policy), {})
        with self.assertRaises(RoutingError):
            choose_route("worker", _routes_from_availability(stale_avail))

    def test_stale_observation_cannot_allocate_even_with_allow_unknown_true(
        self,
    ) -> None:
        policy = _policy(max_observation_age=50)
        raw = {
            "vendor_x": _entry(
                observed_at=900,
                remaining_pct=85,
                allow_unknown=True,
                max_jobs=4,
                active=0,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})
        with self.assertRaises(RoutingError):
            choose_route("worker", _routes_from_availability(avail))

    def test_missing_or_inconsistent_facts_rejected_or_fail_closed(self) -> None:
        policy = _policy()

        # Missing remaining_pct key is rejected.
        missing_remaining = _entry()
        del missing_remaining["remaining_pct"]
        with self.assertRaisesRegex(ValueError, "Invalid allowance"):
            parse_pools({"vendor_x": missing_remaining}, 1000, policy)

        # Missing observed_at when remaining_pct or reset_at is present is rejected.
        with self.assertRaisesRegex(ValueError, "Invalid observation or reset time"):
            parse_pools(
                {"vendor_x": _entry(observed_at=None, remaining_pct=50, reset_at=None)},
                1000,
                policy,
            )
        with self.assertRaisesRegex(ValueError, "Invalid observation or reset time"):
            parse_pools(
                {
                    "vendor_x": _entry(
                        observed_at=None, remaining_pct=None, reset_at=1500
                    )
                },
                1000,
                policy,
            )

        # Future observed_at and reset_at earlier than observed_at are rejected.
        with self.assertRaisesRegex(ValueError, "Invalid observation or reset time"):
            parse_pools({"vendor_x": _entry(observed_at=1001)}, 1000, policy)
        with self.assertRaisesRegex(ValueError, "Invalid observation or reset time"):
            parse_pools(
                {"vendor_x": _entry(observed_at=950, reset_at=949)}, 1000, policy
            )

        # Non-empty raw pools without a policy are rejected.
        with self.assertRaisesRegex(ValueError, "Pool policy is required"):
            parse_pools({"vendor_x": _entry()}, 1000, None)

        # Missing remaining quota in routing fails closed when min_remaining is set.
        route_without_remaining = [
            {
                "provider": "vendor_x",
                "host": "local",
                "roles": ["worker"],
                "slots": 4,
                "used": 0,
                "available": True,
            }
        ]
        with self.assertRaises(RoutingError):
            apply_policy(route_without_remaining, min_remaining=0)

    def test_invalid_remaining_pct_values_rejected(self) -> None:
        policy = _policy()
        for bad_pct in (
            True,
            False,
            -1,
            -0.01,
            100.01,
            101,
            math.nan,
            math.inf,
            -math.inf,
            "50",
        ):
            with self.subTest(remaining_pct=bad_pct):
                with self.assertRaisesRegex(ValueError, "Invalid allowance"):
                    parse_pools(
                        {"vendor_x": _entry(remaining_pct=bad_pct)}, 1000, policy
                    )

    def test_float_zero_remaining_pct_marks_exhausted_and_blocks_routing(self) -> None:
        policy = _policy()
        raw = {
            "vendor_x": _entry(
                remaining_pct=0.0,
                exhausted=False,
                max_jobs=4,
                active=0,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertTrue(pools["vendor_x"]["exhausted"])
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})
        with self.assertRaises(RoutingError):
            choose_route("worker", _routes_from_availability(avail))


class TestSharedGroupExhaustion(unittest.TestCase):
    def test_shared_group_exhausted_when_active_meets_group_budget(self) -> None:
        policy = _policy(group_budgets={"shared_bucket": 3})
        shared_meter = {
            "group": "shared_bucket",
            "subscription": True,
            "exhausted": False,
            "remaining_pct": 40,
            "observed_at": 950,
            "reset_at": 1500,
            "max_jobs": 10,
            "active": 3,
        }
        raw = {
            "vendor_x": {
                **shared_meter,
                "models": ["tier-1"],
                "routes": ["lane-fast", "lane-bulk"],
            },
            "vendor_y": {
                **shared_meter,
                "models": ["tier-1"],
                "routes": ["lane-fast"],
            },
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(avail["vendor_y"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})
        with self.assertRaises(RoutingError):
            choose_route("worker", _routes_from_availability(avail))

    def test_shared_group_zero_budget_blocks_all_group_members(self) -> None:
        policy = _policy(group_budgets={"shared_bucket": 0})
        shared_meter = {
            "group": "shared_bucket",
            "subscription": True,
            "exhausted": False,
            "remaining_pct": 90,
            "observed_at": 950,
            "reset_at": 1500,
            "max_jobs": None,
            "active": 0,
        }
        raw = {
            "vendor_x": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
            "vendor_y": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(avail["vendor_y"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})

    def test_shared_group_zero_remaining_pct_exhausts_all_members(self) -> None:
        policy = _policy(group_budgets={"shared_bucket": 5})
        shared_meter = {
            "group": "shared_bucket",
            "subscription": True,
            "exhausted": False,
            "remaining_pct": 0,
            "observed_at": 950,
            "reset_at": 1500,
            "max_jobs": 5,
            "active": 0,
        }
        raw = {
            "vendor_x": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
            "vendor_y": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertTrue(pools["vendor_x"]["exhausted"])
        self.assertTrue(pools["vendor_y"]["exhausted"])
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(avail["vendor_y"].available, 0)
        with self.assertRaises(RoutingError):
            choose_route("worker", _routes_from_availability(avail))

    def test_shared_group_per_provider_freshness_isolates_stale_member(self) -> None:
        policy = _policy(
            group_budgets={"shared_bucket": 4},
            max_observation_age=300,
            provider_max_observation_age={"vendor_x": 20},
        )
        shared_meter = {
            "group": "shared_bucket",
            "subscription": True,
            "exhausted": False,
            "remaining_pct": 70,
            "observed_at": 950,
            "reset_at": 1500,
            "max_jobs": 4,
            "active": 1,
        }
        raw = {
            "vendor_x": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
            "vendor_y": {**shared_meter, "models": ["tier-1"], "routes": ["lane-fast"]},
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["vendor_x"].available, 0)
        self.assertEqual(avail["vendor_y"].available, 3)
        self.assertEqual(
            route_availability(pools, policy),
            {"lane-fast": {"vendor_y": 3}},
        )
        chosen = choose_route("worker", _routes_from_availability(avail))
        self.assertEqual(chosen["provider"], "vendor_y")


if __name__ == "__main__":
    unittest.main()
