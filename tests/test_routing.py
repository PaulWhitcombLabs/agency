"""Unit tests for explainable provider routing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from agency.capacity import allocate, release
from agency.routing import RoutingError, apply_policy, choose_route, routes_with_usage


def _route(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "provider": "alpha",
        "host": "local",
        "roles": ["worker", "reviewer"],
        "slots": 4,
        "used": 1,
        "available": True,
    }
    base.update(overrides)
    return base


class ChooseRouteTests(unittest.TestCase):
    def test_selects_eligible_route_with_explainable_result(self) -> None:
        routes = [_route(provider="alpha", host="localhost", slots=4, used=1)]
        result = choose_route("worker", routes)
        self.assertEqual(set(result.keys()), {"provider", "host", "reason"})
        self.assertEqual(result["provider"], "alpha")
        self.assertEqual(result["host"], "local")
        self.assertIsInstance(result["reason"], str)
        self.assertTrue(result["reason"].strip())
        self.assertIn("alpha", result["reason"])
        self.assertIn("local", result["reason"])

    def test_prefers_local_aliases_over_remote_aliases(self) -> None:
        for local_alias in ("local", "localhost", "127.0.0.1", "::1"):
            for remote_alias in ("remote", "cloud", "hosted", "worker.example.net"):
                routes = [
                    _route(provider="remote_p", host=remote_alias, slots=8, used=0),
                    _route(provider="local_p", host=local_alias, slots=2, used=1),
                ]
                result = choose_route("worker", routes)
                self.assertEqual(result["provider"], "local_p")
                self.assertEqual(result["host"], "local")

    def test_normalizes_remote_alias_and_preserves_custom_remote_host(self) -> None:
        remote_result = choose_route("worker", [_route(provider="r1", host="cloud")])
        self.assertEqual(remote_result["host"], "remote")

        custom_result = choose_route(
            "worker", [_route(provider="r2", host="node-1.example.com")]
        )
        self.assertEqual(custom_result["host"], "node-1.example.com")

    def test_enforces_capacity_roles_offline_and_quota(self) -> None:
        routes = [
            _route(provider="full", slots=2, used=2),
            _route(provider="wrong_role", roles=["reviewer"]),
            _route(provider="offline", available=False),
            _route(provider="no_quota", remaining=0),
            _route(provider="eligible", host="remote", remaining=5),
        ]
        result = choose_route("worker", routes)
        self.assertEqual(result["provider"], "eligible")
        self.assertEqual(result["host"], "remote")

    def test_breaks_ties_by_free_capacity_then_order(self) -> None:
        routes = [
            _route(provider="low_cap", slots=4, used=3),
            _route(provider="high_cap_1", slots=4, used=1),
            _route(provider="high_cap_2", slots=5, used=2),
        ]
        result = choose_route("worker", routes)
        self.assertEqual(result["provider"], "high_cap_1")

    def test_no_automatic_paid_fallback(self) -> None:
        routes = [
            _route(provider="free_offline", available=False, cost=0),
            _route(provider="paid_online", available=True, cost=10),
        ]
        with self.assertRaises(RoutingError) as ctx:
            choose_route("worker", routes)
        self.assertIn("paid", str(ctx.exception).lower())

    def test_preferred_provider_selected_even_when_paid(self) -> None:
        routes = [
            _route(provider="free_local", host="local", cost=0),
            _route(provider="paid_remote", host="remote", cost=5),
        ]
        result = choose_route("worker", routes, preferred="paid_remote")
        self.assertEqual(result["provider"], "paid_remote")
        self.assertEqual(result["host"], "remote")
        self.assertIn("preferred", result["reason"].lower())

    def test_preferred_provider_fails_closed_when_unavailable_or_missing(self) -> None:
        routes = [
            _route(provider="healthy", available=True),
            _route(provider="target_offline", available=False),
            _route(provider="target_full", slots=1, used=1),
            _route(provider="target_quota", remaining=0),
            _route(provider="target_role", roles=["reviewer"]),
        ]
        for preferred in (
            "missing",
            "target_offline",
            "target_full",
            "target_quota",
            "target_role",
        ):
            with self.assertRaises(RoutingError):
                choose_route("worker", routes, preferred=preferred)

    def test_invalid_top_level_arguments_raise_value_error(self) -> None:
        valid_routes = [_route()]
        for bad_role in ("", "   ", 123, None):
            with self.assertRaises(ValueError):
                choose_route(bad_role, valid_routes)  # type: ignore[arg-type]

        for bad_routes in (None, {}, "not-a-list", []):
            with self.assertRaises(ValueError):
                choose_route("worker", bad_routes)  # type: ignore[arg-type]

        for bad_preferred in ("", "   ", 42):
            with self.assertRaises(ValueError):
                choose_route("worker", valid_routes, preferred=bad_preferred)  # type: ignore[arg-type]

    def test_strict_schema_validation_rejects_invalid_routes(self) -> None:
        invalid_routes: list[object] = [
            "not-a-dict",
            # Missing required field
            {k: v for k, v in _route().items() if k != "provider"},
            {k: v for k, v in _route().items() if k != "host"},
            {k: v for k, v in _route().items() if k != "roles"},
            {k: v for k, v in _route().items() if k != "slots"},
            {k: v for k, v in _route().items() if k != "used"},
            {k: v for k, v in _route().items() if k != "available"},
            # Extra unknown field
            _route(extra="nope"),
            # Invalid string fields
            _route(provider=""),
            _route(provider=123),
            _route(host=""),
            _route(host=None),
            # Invalid roles
            _route(roles="worker"),
            _route(roles=[]),
            _route(roles=[""]),
            _route(roles=[1]),
            # Invalid int fields (including bools and negative values)
            _route(slots=True),
            _route(slots=-1),
            _route(slots="2"),
            _route(used=False),
            _route(used=-1),
            _route(slots=2, used=3),
            # Invalid available
            _route(available=1),
            _route(available="true"),
            # Invalid optional fields
            _route(remaining=True),
            _route(remaining=-1),
            _route(cost=False),
            _route(cost=-5),
        ]
        for bad_route in invalid_routes:
            with self.subTest(bad_route=bad_route):
                with self.assertRaises(ValueError):
                    choose_route("worker", [bad_route])  # type: ignore[list-item]

    def test_ranks_by_utilization_ratio_matching_capacity_math(self) -> None:
        # alpha: 3/6 = 0.50 (3 free); beta: 1/4 = 0.25 (3 free)
        # Same free count, but beta has lower utilization ratio.
        routes = [
            _route(provider="alpha", host="local", slots=6, used=3),
            _route(provider="beta", host="local", slots=4, used=1),
        ]
        result = choose_route("worker", routes)
        self.assertEqual(result["provider"], "beta")


class RoutesWithUsageTests(unittest.TestCase):
    def test_concurrent_claims_alter_routing_and_release_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "capacity.db"
            hosts = {"node-a": 2, "node-b": 2}

            # Concurrently claim both slots on node-a.
            def _claim(job_id: str) -> str:
                return allocate(db, job_id, hosts, ["node-a"])

            with ThreadPoolExecutor(max_workers=2) as pool:
                claimed_hosts = list(pool.map(_claim, ["job-1", "job-2"]))
            self.assertEqual(claimed_hosts, ["node-a", "node-a"])

            routes = [
                _route(provider="prov_a", host="node-a", slots=2, used=0),
                _route(provider="prov_b", host="node-b", slots=2, used=0),
            ]
            # Without ledger usage, node-a would win by order.
            self.assertEqual(choose_route("worker", routes)["provider"], "prov_a")

            # With ledger usage, node-a is full (2/2), so routing shifts to node-b.
            updated = routes_with_usage(routes, db)
            self.assertEqual(updated[0]["used"], 2)
            self.assertEqual(updated[1]["used"], 0)
            # Caller input must not be mutated.
            self.assertEqual(routes[0]["used"], 0)

            decision = choose_route("worker", updated)
            self.assertEqual(decision["provider"], "prov_b")
            self.assertEqual(decision["host"], "node-b")

            # Release one claim on node-a; node-a is now 1/2 (0.5), node-b is 0/2 (0.0).
            release(db, "job-1", "node-a", verified=True)
            updated_after_release = routes_with_usage(routes, db)
            self.assertEqual(updated_after_release[0]["used"], 1)
            self.assertEqual(
                choose_route("worker", updated_after_release)["provider"], "prov_b"
            )

            # Release second claim on node-a; both are 0/2, so node-a wins by order again.
            release(db, "job-2", "node-a", verified=True)
            updated_empty = routes_with_usage(routes, db)
            self.assertEqual(updated_empty[0]["used"], 0)
            self.assertEqual(
                choose_route("worker", updated_empty)["provider"], "prov_a"
            )

    def test_does_not_overwrite_greater_explicit_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "capacity.db"
            allocate(db, "job-1", {"node-a": 4}, ["node-a"])

            routes = [_route(provider="prov_a", host="node-a", slots=4, used=3)]
            updated = routes_with_usage(routes, db)
            self.assertEqual(updated[0]["used"], 3)

    def test_clamps_ledger_usage_exceeding_route_slots_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "capacity.db"
            hosts = {"node-a": 3}
            allocate(db, "job-1", hosts, ["node-a"])
            allocate(db, "job-2", hosts, ["node-a"])
            allocate(db, "job-3", hosts, ["node-a"])

            routes = [_route(provider="prov_a", host="node-a", slots=2, used=0)]
            updated = routes_with_usage(routes, db)
            self.assertEqual(updated[0]["used"], 2)
            with self.assertRaises(RoutingError):
                choose_route("worker", updated)

    def test_matches_local_host_aliases_against_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "capacity.db"
            allocate(db, "job-1", {"local": 2}, ["local"])

            routes = [_route(provider="local_p", host="localhost", slots=2, used=0)]
            updated = routes_with_usage(routes, db)
            self.assertEqual(updated[0]["used"], 1)

    def test_fails_closed_on_missing_or_corrupt_db(self) -> None:
        routes = [_route()]
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_db = Path(tmpdir) / "does-not-exist.db"
            with self.assertRaises(RoutingError):
                routes_with_usage(routes, missing_db)
            self.assertFalse(missing_db.exists())

            corrupt_db = Path(tmpdir) / "corrupt.db"
            corrupt_db.write_bytes(b"not a valid sqlite database")
            corrupt_db.chmod(0o600)
            with self.assertRaises(RoutingError):
                routes_with_usage(routes, corrupt_db)

    def test_invalid_arguments_raise_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "capacity.db"
            allocate(db, "job-1", {"local": 2}, ["local"])
            with self.assertRaises(ValueError):
                routes_with_usage([], db)
            with self.assertRaises(ValueError):
                routes_with_usage([_route()], "")
            with self.assertRaises(ValueError):
                routes_with_usage([_route()], "   ")


class PolicyConstraintsTests(unittest.TestCase):
    def test_applies_caller_controlled_policy_constraints(self) -> None:
        routes = [
            _route(provider="p_local_paid", host="local", cost=5, slots=4, used=0),
            _route(provider="p_remote_free", host="remote", cost=0, slots=4, used=0),
            _route(
                provider="p_local_free",
                host="localhost",
                cost=0,
                slots=4,
                used=1,
                remaining=10,
            ),
        ]
        constrained = apply_policy(
            routes,
            local_only=True,
            max_cost=0,
            allowed_providers={"p_local_free", "p_remote_free"},
            min_free_slots=2,
            min_remaining=5,
        )
        self.assertEqual(len(constrained), 1)
        result = choose_route("worker", constrained)
        self.assertEqual(result["provider"], "p_local_free")

    def test_blocked_providers_and_fail_closed_no_fallback(self) -> None:
        routes = [
            _route(provider="alpha", host="local", cost=0),
            _route(provider="beta", host="remote", cost=0),
        ]
        # Blocking alpha and requiring local_only leaves no routes -> fail closed.
        with self.assertRaises(RoutingError):
            apply_policy(routes, local_only=True, blocked_providers={"alpha"})

    def test_invalid_policy_arguments_raise_value_error(self) -> None:
        routes = [_route()]
        with self.assertRaises(ValueError):
            apply_policy(routes, local_only="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            apply_policy(routes, max_cost=-1)
        with self.assertRaises(ValueError):
            apply_policy(routes, max_cost=True)
        with self.assertRaises(ValueError):
            apply_policy(routes, min_free_slots=0)
        with self.assertRaises(ValueError):
            apply_policy(routes, min_remaining=-1)
        with self.assertRaises(ValueError):
            apply_policy(routes, allowed_providers=[""])
        with self.assertRaises(ValueError):
            apply_policy(routes, blocked_providers=[""])


if __name__ == "__main__":
    unittest.main()
