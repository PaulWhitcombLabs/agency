"""Offline edge regressions for intake privacy, tampering and concurrent approval.

Complements test_intake.py and reuses its builders.
"""

from __future__ import annotations

import dataclasses
import os
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from agency import intake, steering
from agency.journal import Journal

try:
    from . import test_intake as base
except ImportError:
    import test_intake as base


class StoredPrivacyTests(base.IntakeTestBase):
    def test_reply_text_and_identity_are_not_persisted(self) -> None:
        self.apply(self.preview()["digest"])
        stored = b"".join(p.read_bytes() for p in self.tmp.iterdir())
        # Positive control: the approved rule itself is readable in the store.
        self.assertIn(base.correction().instruction.encode(), stored)
        for private in (base.TEXT, base.SENDER, base.CHANNEL, base.MESSAGE_TS):
            self.assertNotIn(private.encode(), stored)


class StoreFailureTests(base.IntakeTestBase):
    def test_corrupt_store_is_refused_and_left_untouched(self) -> None:
        garbage = b"not a database\n" * 300
        self.db.write_bytes(garbage)
        self.db.chmod(0o600)
        with self.assertRaises(intake.IntakeError):
            self.preview()
        with self.assertRaises(intake.IntakeError):
            self.apply("a" * 64)
        self.assertEqual(self.db.read_bytes(), garbage)

    def test_failed_write_is_sanitized_and_same_approval_can_retry(self) -> None:
        digest = self.preview()["digest"]
        failure = sqlite3.OperationalError("synthetic storage detail")
        with mock.patch.object(steering, "record", side_effect=failure):
            with self.assertRaises(intake.IntakeError) as ctx:
                self.apply(digest)
        self.assertNotIn("synthetic storage detail", str(ctx.exception))
        self.assertEqual(self.history(), [])
        self.assertEqual(self.apply(digest)["status"], "applied")
        self.assertEqual(len(self.history()), 1)

    def test_truncated_history_is_refused(self) -> None:
        for number in range(2):
            steering.record(
                self.db, base.PROJECT, base.ROLE, "field hint", f"Rule {number}.",
                ["hint"], [], "Direct record", approve=True,
            )
        with mock.patch.object(steering, "MAX_HISTORY_LIMIT", 2):
            with self.assertRaises(intake.IntakeError):
                self.preview()


@unittest.skipUnless(os.name == "posix", "POSIX links and permissions required")
class LockTamperTests(base.IntakeTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.lock = Path(f"{self.db}.intake-lock")
        self.digest = self.preview()["digest"]

    def assert_refused(self) -> None:
        with self.assertRaises(intake.IntakeError):
            self.apply(self.digest)
        self.assertFalse(self.db.exists())

    def test_symlinked_lock_is_refused_without_touching_target(self) -> None:
        target = self.tmp / "unrelated.txt"
        target.write_text("keep me", encoding="utf-8")
        target.chmod(0o600)
        self.lock.symlink_to(target)
        self.assert_refused()
        self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    def test_lock_with_open_permissions_is_refused(self) -> None:
        self.lock.touch()
        self.lock.chmod(0o644)
        self.assert_refused()


class ConcurrentApplyTests(base.IntakeTestBase):
    def setUp(self) -> None:
        super().setUp()
        steering.record(
            self.db, base.PROJECT, base.ROLE, "release", "Mention the version.",
            ["version"], [], "Existing rule", approve=True,
        )

    def race(self, fixes: list[intake.Correction]) -> list[str]:
        """Apply separately approved corrections together; return sorted outcomes."""
        approved = [(fix, self.preview(fix=fix)["digest"]) for fix in fixes]
        barrier = threading.Barrier(len(approved))

        def attempt(item: tuple[intake.Correction, str]) -> str:
            fix, digest = item
            barrier.wait(timeout=10)
            try:
                return str(self.apply(digest, fix=fix)["status"])
            except intake.IntakeError:
                return "refused"

        with ThreadPoolExecutor(max_workers=len(approved)) as pool:
            return sorted(pool.map(attempt, approved))

    def test_same_approval_is_stored_once(self) -> None:
        fix = base.correction()
        self.assertEqual(self.race([fix, fix]), ["already_applied", "applied"])
        self.assertEqual(len(self.history()), 2)

    def test_competing_approvals_cannot_silently_replace_each_other(self) -> None:
        other = base.correction(instruction="Keep the hint beside the field label.")
        self.assertEqual(self.race([base.correction(), other]), ["applied", "refused"])
        self.assertEqual(len(self.history()), 2)


class StoredRuleTests(base.IntakeTestBase):
    """Replay compares the stored rule, not only the reason marker."""

    def setUp(self) -> None:
        super().setUp()
        self.digest = self.preview()["digest"]
        self.apply(self.digest)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            changed = conn.execute(
                "UPDATE steering_revisions SET instruction = ?, required_json = ?",
                ("Place the hint anywhere.", '["anywhere"]'),
            ).rowcount
        self.assertEqual(changed, 1)

    def test_replay_refuses_a_stored_rule_that_differs_from_approval(self) -> None:
        with self.assertRaises(intake.IntakeError):
            self.apply(self.digest)


class StoredFieldTests(base.IntakeTestBase):
    def swap(self, column: str, value: object) -> object:
        """Replace one stored field and return its previous value."""
        with closing(sqlite3.connect(self.db)) as conn, conn:
            (old,) = conn.execute(f"SELECT {column} FROM steering_revisions").fetchone()
            conn.execute(f"UPDATE steering_revisions SET {column} = ?", (value,))
        return old

    def test_replay_compares_every_stored_rule_field(self) -> None:
        digest = self.preview()["digest"]
        self.apply(digest)
        reason = self.history()[0]["reason"]
        for column, value in (
            ("trigger", "Field Hint"),
            ("instruction", "Place the hint anywhere."),
            ("required_json", '["anywhere"]'),
            ("forbidden_json", "[]"),
            ("forbidden_json", "not json"),
            ("reason", f"{reason} Altered."),
            ("supersedes", b"not text"),
        ):
            with self.subTest(column=column, value=value):
                old = self.swap(column, value)
                with self.assertRaises(intake.IntakeError):
                    self.preview()
                with self.assertRaises(intake.IntakeError):
                    self.apply(digest)
                self.swap(column, old)
        self.assertEqual(self.apply(digest)["status"], "already_applied")
        self.assertEqual(len(self.history()), 1)


class PreviewReadOnlyTests(base.IntakeTestBase):
    """Reading history never creates the steering schema."""

    def tables(self) -> set[str]:
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            return {str(row[0]) for row in rows}

    def setUp(self) -> None:
        super().setUp()
        Journal(self.db, base.PROJECT).remember("tone", "brief")
        self.before = self.tables()
        self.assertNotIn("steering_revisions", self.before)

    def test_preview_does_not_modify_an_existing_database(self) -> None:
        try:
            self.preview()
        except ValueError:
            pass  # Refusing a database without a steering store is also acceptable.
        self.assertEqual(self.tables(), self.before)

    def test_reads_leave_database_bytes_unchanged(self) -> None:
        for prepared in ("other tables only", "steering store"):
            with self.subTest(prepared):
                content = self.db.read_bytes()
                files = sorted(self.tmp.iterdir())
                self.assertEqual(self.preview()["status"], "new")
                self.select()
                self.assertEqual(self.db.read_bytes(), content)
                self.assertEqual(sorted(self.tmp.iterdir()), files)
            steering.record(
                self.db, base.PROJECT, base.ROLE, "release", "Mention the version.",
                ["version"], [], "Existing rule", approve=True,
            )

    def test_apply_still_creates_the_store_after_preview(self) -> None:
        self.assertEqual(self.apply(self.preview()["digest"])["status"], "applied")
        self.assertEqual(len(self.select()), 1)


class SourceMetadataTests(base.IntakeTestBase):
    """Local ids and refs are screened like reply text before they are shown."""

    def test_terminal_control_in_event_id_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.preview(source=base.local_event(id="event-1\x1b[2K"))

    def test_credential_shaped_thread_reference_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.preview(source=base.local_event(ref="password=synthetic-value"))

    def test_unsafe_ids_are_refused_without_echo(self) -> None:
        for field in ("id", "ref"):
            for value in (
                "event\x9b2K", "event\u202e1", "event\nforged line", "event\ud800",
                "secret=synthetic-value",
            ):
                with self.subTest(field=field, value=ascii(value)):
                    with self.assertRaises(intake.IntakeError) as ctx:
                        self.preview(source=base.local_event(**{field: value}))
                    self.assertNotIn(value, str(ctx.exception))


class SanitizedErrorTests(base.IntakeTestBase):
    def test_malformed_input_raises_only_intake_errors(self) -> None:
        cases = (
            {"source": base.local_event(payload="synthetic \ud800 text")},
            {"source": dataclasses.replace(base.slack_reply(), scope=None)},
            {"source": base.local_event(payload="secret=synthetic-value")},
            {"fix": base.correction(instruction="synthetic \ud800 text")},
            {"fix": base.correction(required=None)},
        )
        for case in cases:
            with self.subTest(field=next(iter(case))):
                with self.assertRaises(intake.IntakeError) as ctx:
                    self.preview(**case)
                self.assertNotIn("synthetic", str(ctx.exception))
                self.assertTrue(ctx.exception.__suppress_context__)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_store_failures_raise_only_intake_errors(self) -> None:
        digest = self.preview()["digest"]
        for failure in (OSError, ValueError, TypeError, sqlite3.DatabaseError):
            for name, call in (
                ("history", self.preview),
                ("record", lambda: self.apply(digest)),
            ):
                with self.subTest(name=name, failure=failure.__name__):
                    with mock.patch.object(steering, name, side_effect=failure("detail-7")):
                        with self.assertRaises(intake.IntakeError) as ctx:
                            call()
                    self.assertNotIn("detail-7", str(ctx.exception))

    def test_invalid_storage_path_raises_only_intake_errors(self) -> None:
        blocker = self.tmp / "plain-file"
        blocker.touch()
        for name, bad in (
            ("none", None), ("empty", ""), ("file as parent", blocker / "steering.db")
        ):
            with self.subTest(name):
                with self.assertRaises(intake.IntakeError):
                    shown = intake.preview(
                        bad, base.slack_reply(), base.correction(), scope=base.SCOPE
                    )
                    intake.apply(
                        bad, base.slack_reply(), base.correction(),
                        scope=base.SCOPE, approval=shown["digest"],
                    )


if __name__ == "__main__":
    unittest.main()
