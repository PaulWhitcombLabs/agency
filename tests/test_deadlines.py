"""Tests for monotonic deadline helpers in agency.deadlines."""

from __future__ import annotations

import math
import unittest
from unittest.mock import patch

from agency import deadlines


class TestDeadlines(unittest.TestCase):
    def test_start_uses_monotonic_clock(self) -> None:
        with patch.object(deadlines.time, "monotonic", return_value=100.25):
            cutoff = deadlines.start(30)
        self.assertEqual(cutoff, 130.25)

    def test_start_refuses_invalid_values(self) -> None:
        invalid = [0, -1, -100, 1.5, True, False, None, "10", 2**63]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    deadlines.start(value)  # type: ignore[arg-type]

    def test_remaining_floors_whole_seconds_and_respects_cap(self) -> None:
        with patch.object(deadlines.time, "monotonic", return_value=100.0):
            cutoff = deadlines.start(10)

        with patch.object(deadlines.time, "monotonic", return_value=103.4):
            self.assertEqual(deadlines.remaining(cutoff), 6)
            self.assertEqual(deadlines.remaining(cutoff, 4), 4)
            self.assertEqual(deadlines.remaining(cutoff, 20), 6)

        with patch.object(deadlines.time, "monotonic", return_value=109.0):
            self.assertEqual(deadlines.remaining(cutoff), 1)

    def test_remaining_raises_lapsed_on_expiry(self) -> None:
        with patch.object(deadlines.time, "monotonic", return_value=50.0):
            cutoff = deadlines.start(5)

        for now in (54.01, 55.0, 60.0):
            with self.subTest(now=now):
                with patch.object(deadlines.time, "monotonic", return_value=now):
                    with self.assertRaises(deadlines.Lapsed):
                        deadlines.remaining(cutoff)

        self.assertTrue(issubclass(deadlines.Lapsed, TimeoutError))

    def test_remaining_refuses_invalid_deadline_and_cap(self) -> None:
        invalid_deadlines = [
            None,
            True,
            False,
            "100",
            math.nan,
            math.inf,
            -math.inf,
        ]
        for bad in invalid_deadlines:
            with self.subTest(deadline=bad):
                with self.assertRaises(ValueError):
                    deadlines.remaining(bad)  # type: ignore[arg-type]

        with patch.object(deadlines.time, "monotonic", return_value=10.0):
            cutoff = deadlines.start(10)
            for bad_cap in (0, -2, 1.5, True, False, "3", 2**63):
                with self.subTest(cap=bad_cap):
                    with self.assertRaises(ValueError):
                        deadlines.remaining(cutoff, bad_cap)  # type: ignore[arg-type]

    def test_cutoff_for_with_clock_control(self) -> None:
        self.assertIsNone(deadlines.cutoff_for({}))
        self.assertEqual(deadlines.within(None, 7), 7)

        spec = {"deadline_at": 1000, "verification_s": 10}
        with (
            patch.object(deadlines.time, "time", return_value=950.5),
            patch.object(deadlines.time, "monotonic", return_value=200.0),
        ):
            cutoff = deadlines.cutoff_for(spec)
        self.assertEqual(cutoff, 239.5)

        with patch.object(deadlines.time, "monotonic", return_value=230.2):
            self.assertEqual(deadlines.within(cutoff, 5), 5)
            self.assertEqual(deadlines.within(cutoff, 20), 9)

        with patch.object(deadlines.time, "monotonic", return_value=238.6):
            with self.assertRaises(deadlines.Lapsed):
                deadlines.within(cutoff, 5)

    def test_cutoff_for_refuses_invalid_specs(self) -> None:
        invalid_specs = [
            None,
            "not-a-dict",
            {"verification_s": 5},
            {"deadline_at": 0},
            {"deadline_at": -5},
            {"deadline_at": True},
            {"deadline_at": 1000.5},
            {"deadline_at": 2**63},
            {"deadline_at": 1000, "verification_s": -1},
            {"deadline_at": 1000, "verification_s": 1000},
            {"deadline_at": 1000, "verification_s": True},
            {"deadline_at": 1000, "verification_s": 1.5},
        ]
        for spec in invalid_specs:
            with self.subTest(spec=spec):
                with patch.object(deadlines.time, "time", return_value=500.0):
                    with self.assertRaises(ValueError):
                        deadlines.cutoff_for(spec)

        with patch.object(deadlines.time, "time", return_value=999.5):
            with self.assertRaises(ValueError):
                deadlines.cutoff_for({"deadline_at": 1000})

        with patch.object(deadlines.time, "time", return_value=990.5):
            with self.assertRaises(ValueError):
                deadlines.cutoff_for({"deadline_at": 1000, "verification_s": 10})


if __name__ == "__main__":
    unittest.main()
