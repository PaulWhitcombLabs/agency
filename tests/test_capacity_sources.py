"""Host limits when agency.supervise reads usage and claims slots in SQLite ledgers.

Runners and hosts are synthetic; nothing is contacted.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from agency import capacity, supervise

HOST_SLOTS = 2
# The build team starts with two ready roles: planner and tester.
ROLES = ["planner", "builder", "tester", "reviewer"]


class CapacitySourceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agency-capacity-sources-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.usage = self.root / "usage.db"
        self.separate = self.root / "capacity.db"
        self.calls: list[str] = []
        self.loads: list[int] = []

    def _external_claim(self, job: str) -> None:
        capacity.allocate(self.usage, job, {"local": HOST_SLOTS}, ["local"])

    def _active(self, *ledgers: Path) -> int:
        total = 0
        for ledger in set(ledgers):
            if ledger.exists():
                with closing(sqlite3.connect(ledger)) as conn:
                    total += conn.execute(
                        "SELECT COUNT(*) FROM claims WHERE status = 'active'"
                    ).fetchone()[0]
        return total

    def _run(
        self, capacity_db: Path, *, late_claim: bool = False
    ) -> dict[str, object]:
        def runner(role: str, provider: str, host: str, prompt: str, timeout: int) -> str:
            self.calls.append(role)
            if late_claim and len(self.calls) == 1:
                # Another dispatcher asks the usage ledger for a slot mid-run.
                try:
                    self._external_claim("external-late")
                except capacity.NoCapacityError:
                    pass
            self.loads.append(self._active(self.usage, capacity_db))
            return f"synthetic {role} output"

        spec = {
            "request": "Update the title",
            "project": "sample",
            "team": "build",
            "routes": [
                {
                    "provider": "neon",
                    "host": "local",
                    "roles": list(ROLES),
                    "slots": HOST_SLOTS,
                    "used": 0,
                    "available": True,
                    "cost": 0,
                }
            ],
            "entries": [],
            "usage_db": str(self.usage),
        }
        digest = supervise.preview(spec, run_id="sources-run")["digest"]
        return supervise.supervise(
            spec,
            run_id="sources-run",
            state=self.root / "state.json",
            capacity_db=capacity_db,
            approval=digest,
            parallel=2,
            runner=runner,
        )

    def _assert_safe_or_rejected(self, *, late_claim: bool) -> None:
        """Separate ledgers may be refused outright, or must stay within the host."""
        self._external_claim("external-first")
        try:
            self._run(self.separate, late_claim=late_claim)
        except supervise.SuperviseError:
            self.assertEqual(self.calls, [], "rejection must precede any dispatch")
            return
        self.assertLessEqual(max(self.loads, default=0), HOST_SLOTS)

    def test_separate_ledgers_with_one_external_claim_stay_within_host(self) -> None:
        self._assert_safe_or_rejected(late_claim=False)

    def test_separate_ledgers_do_not_overbook_on_a_mid_run_claim(self) -> None:
        self._assert_safe_or_rejected(late_claim=True)

    def test_same_ledger_without_external_claims_completes(self) -> None:
        self._external_claim("external-done")
        capacity.release(self.usage, "external-done", "local", verified=True)
        result = self._run(self.usage)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sorted(self.calls), sorted(ROLES))
        self.assertLessEqual(max(self.loads), HOST_SLOTS)
        self.assertEqual(self._active(self.usage), 0)

    def test_same_ledger_uses_the_slot_left_by_one_external_claim(self) -> None:
        self._external_claim("external-first")
        result = self._run(self.usage, late_claim=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sorted(self.calls), sorted(ROLES))
        self.assertLessEqual(max(self.loads), HOST_SLOTS)
        # The external claim is untouched and every supervised claim is released.
        self.assertEqual(self._active(self.usage), 1)


if __name__ == "__main__":
    unittest.main()
