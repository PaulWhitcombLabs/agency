"""Live slot caps and placeholder-host refusal in agency.supervise.

Runners and hosts are synthetic; nothing is contacted.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agency import capacity, supervise

ROLES = ["planner", "builder", "tester", "reviewer"]


def _route(provider: str = "neon", host: str = "local", **changes: object) -> dict[str, object]:
    route: dict[str, object] = {
        "provider": provider,
        "host": host,
        "roles": list(ROLES),
        "slots": 1,
        "used": 0,
        "available": True,
        "cost": 0,
    }
    route.update(changes)
    return route


def _spec(*routes: dict[str, object]) -> dict[str, object]:
    return {
        "request": "Update the title",
        "project": "sample",
        "team": "build",
        "routes": list(routes),
        "entries": [],
    }


def _slots(*routes: dict[str, object]) -> dict[str, int]:
    return supervise.preview(_spec(*routes), run_id="slots-run")["slots"]


class LiveSlotCapTests(unittest.TestCase):
    def test_routes_that_serve_no_planned_role_never_change_the_cap(self) -> None:
        live = _route(slots=2)
        cases = {
            "offline, other provider": _route("claude", slots=9, available=False),
            "offline, same provider": _route(slots=9, available=False),
            "offline, local alias": _route("claude", "localhost", slots=9, available=False),
            "full": _route("claude", slots=9, used=9),
            "quota exhausted": _route(slots=9, remaining=0),
            "expired evidence": _route(
                slots=9, readiness={"observed_at": 0, "expires_at": 1}
            ),
            "unplanned role, higher": _route(slots=9, roles=["researcher"]),
            "unplanned role, lower": _route(slots=1, roles=["researcher"]),
            "unplanned role, other provider": _route("claude", slots=9, roles=["researcher"]),
            "other host": _route("claude", "worker-a", slots=9),
        }
        for name, other in cases.items():
            for routes in ((live, other), (other, live)):
                with self.subTest(case=name, first=routes[0] is live):
                    self.assertEqual(_slots(*routes), {"local": 2})

    def test_used_slots_are_subtracted(self) -> None:
        self.assertEqual(_slots(_route(slots=4, used=3)), {"local": 1})

    def test_each_host_gets_its_own_cap(self) -> None:
        self.assertEqual(
            _slots(
                _route(slots=2, roles=["planner"]),
                _route("claude", "worker-a", slots=5, used=2, roles=ROLES[1:]),
            ),
            {"local": 2, "worker-a": 3},
        )

    def test_planned_routes_sharing_a_host_use_the_smallest_cap(self) -> None:
        self.assertEqual(
            _slots(
                _route(slots=1, roles=["planner"]),
                _route("claude", slots=6, roles=ROLES[1:]),
            ),
            {"local": 1},
        )


class RunCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-live-slots-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / "capacity.db"
        self.hosts: list[str] = []

    def _runner(self, role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
        self.hosts.append(host)
        return f"synthetic {role} output"

    def _run(self, spec: dict[str, object], runner: object) -> dict[str, object]:
        digest = supervise.preview(spec, run_id="live-run")["digest"]
        return supervise.supervise(
            spec,
            run_id="live-run",
            state=self.root / "state.json",
            capacity_db=self.ledger,
            approval=digest,
            runner=runner,  # type: ignore[arg-type]
        )


class LiveSlotDispatchTests(RunCase):
    def _assert_blocked_by_other_claim(self, spec: dict[str, object]) -> None:
        capacity.allocate(self.ledger, "other-run:planner", {"local": 1}, ["local"])
        result = self._run(spec, self._runner)
        self.assertEqual(self.hosts, [])
        self.assertEqual(
            result["roles"]["planner"]["error"],  # type: ignore[index]
            "blocked by no available capacity",
        )

    def test_offline_route_does_not_admit_work_past_the_live_cap(self) -> None:
        self._assert_blocked_by_other_claim(
            _spec(_route(), _route("claude", slots=9, available=False))
        )

    def test_used_and_ledger_claims_both_count_against_the_cap(self) -> None:
        self._assert_blocked_by_other_claim(_spec(_route(slots=2, used=1)))

    def test_partly_used_route_still_runs(self) -> None:
        result = self._run(_spec(_route(slots=2, used=1)), self._runner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.hosts, ["local"] * len(ROLES))


class UsageLedgerTests(RunCase):
    """The build team starts planner and tester together, so two slots can fill at once."""

    def setUp(self) -> None:
        super().setUp()
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def _counting_runner(
        self, role: str, provider: str, host: str, prompt: str, timeout: int
    ) -> str:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        return self._runner(role, provider, host, prompt, timeout)

    def _spec_with_usage(self, usage: Path) -> dict[str, object]:
        capacity.allocate(usage, "other-run:planner", {"local": 2}, ["local"])
        return {**_spec(_route(slots=2)), "usage_db": str(usage)}

    def test_different_usage_ledger_is_refused_before_any_write_or_send(self) -> None:
        usage = self.root / "usage.db"
        spec = self._spec_with_usage(usage)
        with self.assertRaisesRegex(supervise.SuperviseError, "usage_db") as ctx:
            self._run(spec, self._counting_runner)
        self.assertNotIn(str(self.root), str(ctx.exception))
        self.assertEqual(self.hosts, [])
        self.assertEqual(list(self.root.iterdir()), [usage])

    def test_same_ledger_keeps_the_prior_claim_inside_the_cap(self) -> None:
        result = self._run(self._spec_with_usage(self.ledger), self._counting_runner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.hosts), len(ROLES))
        self.assertEqual(self.peak, 1)

    def test_same_ledger_through_a_linked_directory_is_accepted(self) -> None:
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable")
        self.ledger = real / "capacity.db"
        spec = self._spec_with_usage(self.ledger)
        spec["usage_db"] = str(link / "capacity.db")
        self.assertEqual(self._run(spec, self._counting_runner)["status"], "completed")
        self.assertEqual(self.peak, 1)

    def test_preview_with_a_usage_ledger_still_works(self) -> None:
        spec = self._spec_with_usage(self.root / "usage.db")
        result = supervise.supervise(
            spec,
            run_id="live-run",
            state=self.root / "state.json",
            capacity_db=self.ledger,
        )
        self.assertEqual(result["mode"], "preview")


class PlaceholderHostTests(RunCase):
    def test_default_runner_refuses_placeholders_before_any_write_or_ssh(self) -> None:
        for host in ("remote", "cloud", "hosted", " Cloud "):
            with self.subTest(host=host):
                with (
                    patch("agency.supervise.remote.run_remote") as send,
                    patch("agency.remote.subprocess.Popen") as popen,
                ):
                    with self.assertRaisesRegex(supervise.SuperviseError, "placeholder"):
                        self._run(_spec(_route(host=host)), None)
                send.assert_not_called()
                popen.assert_not_called()
                self.assertEqual(list(self.root.iterdir()), [])

    def test_one_placeholder_role_stops_the_whole_run(self) -> None:
        spec = _spec(
            _route(roles=["planner"]), _route("claude", "hosted", roles=ROLES[1:])
        )
        with patch("agency.supervise.providers.run_model") as local:
            with self.assertRaisesRegex(supervise.SuperviseError, "placeholder"):
                self._run(spec, None)
        local.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_default_runner_itself_refuses_placeholders(self) -> None:
        with patch("agency.supervise.remote.run_remote") as send:
            for host in ("remote", "cloud", "hosted"):
                with self.subTest(host=host):
                    with self.assertRaisesRegex(supervise.SuperviseError, "placeholder"):
                        supervise._default_runner("planner", "neon", host, "text", 30)
        send.assert_not_called()

    def test_injected_runner_still_receives_the_normalized_host(self) -> None:
        result = self._run(_spec(_route(host="cloud")), self._runner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.hosts, ["remote"] * len(ROLES))


if __name__ == "__main__":
    unittest.main()
