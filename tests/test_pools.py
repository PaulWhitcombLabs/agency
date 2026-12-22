"""Unit tests for agency.pools policy-driven pool parsing and availability."""

from __future__ import annotations

import math
from types import MappingProxyType
import unittest

from agency.pools import (
    PoolAvailability,
    PoolPolicy,
    parse_pools,
    remaining_available,
    route_availability,
)


def make_policy(
    *,
    models: dict[str, list[str]] | None = None,
    routes: dict[str, list[str]] | None = None,
    group_budgets: dict[str, int] | None = None,
    max_observation_age: int = 300,
    provider_max_observation_age: dict[str, int] | None = None,
) -> PoolPolicy:
    return PoolPolicy(
        models=models
        if models is not None
        else {
            "provider_a": ["model_a1", "model_a2"],
            "provider_b": ["model_b1"],
        },
        routes=routes
        if routes is not None
        else {
            "provider_a": ["brief", "batch"],
            "provider_b": ["brief"],
        },
        group_budgets=group_budgets if group_budgets is not None else {},
        max_observation_age=max_observation_age,
        provider_max_observation_age=(
            provider_max_observation_age
            if provider_max_observation_age is not None
            else {}
        ),
    )


def make_pool_entry(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "models": ["model_a1"],
        "routes": ["brief"],
        "subscription": True,
        "exhausted": False,
        "remaining_pct": 80,
        "observed_at": 950,
        "reset_at": 1500,
        "max_jobs": 5,
        "active": 2,
    }
    base.update(overrides)
    return base


class TestPoolConfigurationAndPooling(unittest.TestCase):
    def test_no_configuration_means_no_allocations(self) -> None:
        policy = make_policy()
        self.assertEqual(parse_pools(None, 1000, policy), {})
        self.assertEqual(parse_pools({}, 1000, policy), {})
        self.assertEqual(remaining_available({}, policy), {})
        self.assertEqual(route_availability({}, policy), {})

    def test_no_budget_configured_means_zero_allocations(self) -> None:
        policy = make_policy()
        raw = {"provider_a": make_pool_entry(max_jobs=None, active=0)}
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})

    def test_positive_single_provider_pooling(self) -> None:
        policy = make_policy()
        raw = {
            "provider_a": make_pool_entry(
                models=["model_a1", "model_a2"],
                routes=["brief", "batch"],
                max_jobs=6,
                active=2,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertEqual(pools["provider_a"]["warnings"], [])

        avail = remaining_available(pools, policy)
        self.assertEqual(
            avail["provider_a"],
            PoolAvailability(
                provider="provider_a",
                group="provider_a",
                available=4,
                routes=("brief", "batch"),
                models=("model_a1", "model_a2"),
                warnings=(),
            ),
        )
        self.assertEqual(
            route_availability(pools, policy),
            {
                "brief": {"provider_a": 4},
                "batch": {"provider_a": 4},
            },
        )

    def test_positive_shared_group_pooling_and_budget_cap(self) -> None:
        policy = make_policy(group_budgets={"shared_group": 4})
        shared_meter = {
            "group": "shared_group",
            "subscription": True,
            "exhausted": False,
            "remaining_pct": 75.5,
            "observed_at": 900,
            "reset_at": 1400,
            "max_jobs": 6,
            "active": 1,
        }
        raw = {
            "provider_a": {
                **shared_meter,
                "models": ["model_a1"],
                "routes": ["brief", "batch"],
            },
            "provider_b": {
                **shared_meter,
                "models": ["model_b1"],
                "routes": ["brief"],
            },
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        # Effective shared budget is min(max_jobs=6, group_budget=4) = 4; active=1 -> 3
        self.assertEqual(avail["provider_a"].available, 3)
        self.assertEqual(avail["provider_b"].available, 3)
        self.assertEqual(
            route_availability(pools, policy),
            {
                "brief": {"provider_a": 3, "provider_b": 3},
                "batch": {"provider_a": 3},
            },
        )

    def test_positive_group_budget_used_when_max_jobs_is_none(self) -> None:
        policy = make_policy(group_budgets={"shared_group": 5})
        raw = {
            "provider_a": make_pool_entry(
                group="shared_group",
                max_jobs=None,
                active=2,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 3)

    def test_allow_unknown_without_observation_permits_allocation(self) -> None:
        policy = make_policy()
        raw = {
            "provider_a": make_pool_entry(
                remaining_pct=None,
                observed_at=None,
                reset_at=None,
                allow_unknown=True,
                max_jobs=3,
                active=1,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertEqual(
            pools["provider_a"]["warnings"],
            ["unknown_allowance", "unknown_reset"],
        )
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 2)


class TestPoolNegativeCases(unittest.TestCase):
    def test_stale_observation_returns_zero_available(self) -> None:
        policy = make_policy(max_observation_age=120)
        raw = {
            "provider_a": make_pool_entry(
                observed_at=800,
                remaining_pct=90,
                allow_unknown=True,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertIsNone(pools["provider_a"]["remaining_pct"])
        self.assertIn("expired_observation", pools["provider_a"]["warnings"])
        self.assertIn("unknown_allowance", pools["provider_a"]["warnings"])

        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})

    def test_provider_specific_freshness_limit(self) -> None:
        policy = make_policy(
            max_observation_age=600,
            provider_max_observation_age={"provider_a": 60},
        )
        raw = {
            "provider_a": make_pool_entry(observed_at=900, remaining_pct=80),
            "provider_b": make_pool_entry(
                models=["model_b1"],
                routes=["brief"],
                observed_at=900,
                remaining_pct=80,
            ),
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertIn("expired_observation", pools["provider_a"]["warnings"])
        self.assertEqual(pools["provider_b"]["warnings"], [])

        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 0)
        self.assertEqual(avail["provider_b"].available, 3)

    def test_expired_at_reset_time_returns_zero_available(self) -> None:
        policy = make_policy(max_observation_age=600)
        raw = {
            "provider_a": make_pool_entry(
                observed_at=950,
                reset_at=1000,
                remaining_pct=50,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertIn("expired_observation", pools["provider_a"]["warnings"])
        self.assertEqual(remaining_available(pools, policy)["provider_a"].available, 0)

    def test_unknown_allowance_disallowed_returns_zero_available(self) -> None:
        policy = make_policy()
        raw = {
            "provider_a": make_pool_entry(
                remaining_pct=None,
                observed_at=None,
                reset_at=None,
                allow_unknown=False,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertIn("unknown_allowance", pools["provider_a"]["warnings"])
        self.assertEqual(remaining_available(pools, policy)["provider_a"].available, 0)

    def test_overcommitted_pool_returns_zero_available(self) -> None:
        policy = make_policy(group_budgets={"provider_a": 3})
        raw = {
            "provider_a": make_pool_entry(
                max_jobs=5,
                active=4,
            )
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertEqual(remaining_available(pools, policy)["provider_a"].available, 0)
        self.assertEqual(route_availability(pools, policy), {})

    def test_exhausted_or_zero_remaining_pct_returns_zero_available(self) -> None:
        policy = make_policy()
        raw = {
            "provider_a": make_pool_entry(remaining_pct=0, exhausted=False),
            "provider_b": make_pool_entry(
                models=["model_b1"],
                routes=["brief"],
                remaining_pct=50,
                exhausted=True,
            ),
        }
        pools = parse_pools(raw, 1000, policy)
        self.assertTrue(pools["provider_a"]["exhausted"])
        avail = remaining_available(pools, policy)
        self.assertEqual(avail["provider_a"].available, 0)
        self.assertEqual(avail["provider_b"].available, 0)


class TestParsePoolsValidation(unittest.TestCase):
    def test_unpermitted_provider_rejected(self) -> None:
        policy = make_policy()
        with self.assertRaisesRegex(ValueError, "Invalid subscription pools"):
            parse_pools({"unknown_provider": make_pool_entry()}, 1000, policy)

    def test_unknown_field_rejected(self) -> None:
        policy = make_policy()
        with self.assertRaisesRegex(ValueError, "Unknown pool field"):
            parse_pools({"provider_a": make_pool_entry(extra=1)}, 1000, policy)

    def test_unrecognized_model_or_route_rejected(self) -> None:
        policy = make_policy()
        with self.assertRaisesRegex(ValueError, "Unrecognized subscription model or route"):
            parse_pools({"provider_a": make_pool_entry(models=["bad_model"])}, 1000, policy)
        with self.assertRaisesRegex(ValueError, "Unrecognized subscription model or route"):
            parse_pools({"provider_a": make_pool_entry(routes=["bad_route"])}, 1000, policy)

    def test_non_boolean_flags_rejected(self) -> None:
        policy = make_policy()
        with self.assertRaisesRegex(ValueError, "explicit booleans"):
            parse_pools({"provider_a": make_pool_entry(subscription=1)}, 1000, policy)

    def test_conflicting_shared_meter_rejected(self) -> None:
        policy = make_policy()
        raw = {
            "provider_a": make_pool_entry(group="shared_group", active=1),
            "provider_b": make_pool_entry(
                group="shared_group",
                models=["model_b1"],
                routes=["brief"],
                active=2,
            ),
        }
        with self.assertRaisesRegex(ValueError, "Conflicting shared meter data"):
            parse_pools(raw, 1000, policy)

    def test_policy_rejects_str_and_bytes_for_model_and_route_labels(self) -> None:
        for bad_labels in ("abc", b"abc", bytearray(b"abc"), 123, None):
            with self.subTest(models=bad_labels):
                with self.assertRaisesRegex(ValueError, "Invalid policy model labels"):
                    PoolPolicy(models={"provider_a": bad_labels})  # type: ignore[dict-item]
            with self.subTest(routes=bad_labels):
                with self.assertRaisesRegex(ValueError, "Invalid policy route labels"):
                    PoolPolicy(
                        models={"provider_a": ["model_a1"]},
                        routes={"provider_a": bad_labels},  # type: ignore[dict-item]
                    )

    def test_mapping_proxy_type_inputs_supported(self) -> None:
        policy = PoolPolicy(
            models=MappingProxyType({"provider_a": ("model_a1", "model_a2")}),
            routes=MappingProxyType({"provider_a": ("brief", "batch")}),
            max_observation_age=300,
            group_budgets=MappingProxyType({"shared_group": 4}),
            provider_max_observation_age=MappingProxyType({"provider_a": 200}),
        )
        self.assertEqual(parse_pools(MappingProxyType({}), 1000, policy), {})
        raw = MappingProxyType(
            {
                "provider_a": MappingProxyType(
                    make_pool_entry(
                        group="shared_group",
                        models=["model_a1"],
                        routes=["brief"],
                        max_jobs=6,
                        active=1,
                    )
                )
            }
        )
        pools = parse_pools(raw, 1000, policy)
        proxied_pools = MappingProxyType(
            {k: MappingProxyType(v) for k, v in pools.items()}
        )
        avail = remaining_available(proxied_pools, policy)
        self.assertEqual(avail["provider_a"].available, 3)
        self.assertEqual(
            route_availability(proxied_pools, policy),
            {"brief": {"provider_a": 3}},
        )

    def test_non_mapping_raw_and_entry_rejected(self) -> None:
        policy = make_policy()
        with self.assertRaisesRegex(ValueError, "Invalid subscription pools"):
            parse_pools([], 1000, policy)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "Unknown pool field"):
            parse_pools({"provider_a": []}, 1000, policy)  # type: ignore[dict-item]

    def test_invalid_and_nonfinite_remaining_pct_rejected(self) -> None:
        policy = make_policy()
        missing = make_pool_entry()
        del missing["remaining_pct"]
        with self.assertRaisesRegex(ValueError, "Invalid allowance"):
            parse_pools({"provider_a": missing}, 1000, policy)

        for bad_pct in (
            math.nan,
            math.inf,
            -math.inf,
            -1,
            -0.01,
            100.01,
            101,
            True,
            False,
            "50",
        ):
            with self.subTest(remaining_pct=bad_pct):
                with self.assertRaisesRegex(ValueError, "Invalid allowance"):
                    parse_pools(
                        {"provider_a": make_pool_entry(remaining_pct=bad_pct)},
                        1000,
                        policy,
                    )


if __name__ == "__main__":
    unittest.main()
