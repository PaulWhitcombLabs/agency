from copy import deepcopy
from dataclasses import replace
import socket
import subprocess
import unittest
from unittest.mock import patch

from agency.delivery import Decision, assess, simulate
from agency.preparation import fingerprint, replay


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.rev = replay()["attempts"][-1]["revision"]
        self.request = dict(revision=self.rev, action="deliver", destination="preview",
                            tested=self.rev, reviewed=self.rev, observed=self.rev,
                            decision=Decision("deliver", self.rev, "preview", True))

    def test_exact(self):
        self.assertEqual(assess(**self.request), "confirmed")
        for field in self.request:
            self.assertEqual(assess(**{**self.request, field: None}), "unresolved")

    def test_scope_and_edit(self):
        for change in (dict(approved=False), dict(approved=1), dict(action="activate"),
                       dict(destination="elsewhere"), dict(revision="a"*64)):
            wrong = replace(self.request["decision"], **change)
            self.assertEqual(assess(**{**self.request, "decision": wrong}), "rejected")
        for field in ("tested", "reviewed", "observed", "revision"):
            self.assertEqual(assess(**{**self.request, field: "b"*64}), "rejected")

    def test_separate_and_offline(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError("delivery")), \
                patch.object(socket, "socket", side_effect=AssertionError("network")), \
                patch("builtins.open", side_effect=AssertionError("filesystem")):
            evidence = simulate(replay())
        self.assertEqual(evidence["branch"]["version"], 2)
        self.assertEqual(evidence["active"]["version"], 1)
        self.assertEqual(evidence["activation"], "pending")
        self.assertIn("simulation", evidence["mode"])

    def run_simulation(self, change):
        replayed = replay()
        change(replayed)
        evidence = simulate(replayed)
        # Whatever the verdict, the three states stay separate and activation is never active.
        self.assertEqual(evidence["active"]["version"], 1)
        self.assertEqual(evidence["activation"], "pending")
        self.assertIn("simulation", evidence["mode"])
        return evidence

    def test_simulate_exact_match(self):
        replayed = replay()
        evidence = simulate(replayed)
        self.assertEqual(evidence["status"], "confirmed")
        self.assertEqual(evidence["branch"], dict(version=2, revision=self.rev))
        self.assertEqual(evidence["active"]["revision"], replayed["attempts"][0]["revision"])
        self.assertEqual(evidence["decision"]["revision"], self.rev)

    def test_simulate_edited_content_with_stale_digest(self):
        for field, value in (("field", "Subject"), ("hint", "Enter something."),
                             ("placement", "above form"), ("sign_in_required", False)):
            with self.subTest(field=field):
                def edit(replayed):
                    replayed["attempts"][-1][field] = value
                evidence = self.run_simulation(edit)
                self.assertEqual(evidence["status"], "rejected")
                self.assertEqual(evidence["branch"], {})

    def test_simulate_missing_or_malformed_proof(self):
        def drop(key):
            return lambda replayed: replayed["decisions"][-1].pop(key)

        def put(key, value):
            return lambda replayed: replayed["decisions"][-1].__setitem__(key, value)

        for name, edit in (("no revision", drop("revision")), ("no accepted", drop("accepted"))):
            with self.subTest(case=name):
                evidence = self.run_simulation(edit)
                self.assertEqual(evidence["status"], "unresolved")
                self.assertEqual(evidence["branch"], {})
        malformed = [("revision", value) for value in ("", "zz", "A" * 64, self.rev[:-1], 7, None)]
        malformed += [("accepted", value) for value in ("yes", 1, None)]
        for key, value in malformed:
            with self.subTest(key=key, value=value):
                evidence = self.run_simulation(put(key, value))
                self.assertIn(evidence["status"], ("unresolved", "rejected"))
                self.assertEqual(evidence["branch"], {})
        with self.subTest(case="attempt revision removed"):
            evidence = self.run_simulation(lambda replayed: replayed["attempts"][-1].pop("revision"))
            self.assertIn(evidence["status"], ("unresolved", "rejected"))
            self.assertEqual(evidence["branch"], {})

    def test_simulate_empty_or_missing_decisions(self):
        def empty(replayed):
            replayed["decisions"] = []

        def missing(replayed):
            del replayed["decisions"]

        def nothing(replayed):
            replayed["decisions"] = None

        for edit in (empty, missing, nothing):
            with self.subTest(case=edit.__name__):
                evidence = simulate(self.edited(edit))
                self.assertEqual(evidence["status"], "unresolved")
                self.assertEqual(evidence["branch"], {})
                self.assertEqual(evidence["active"], {})  # no review, so no fabricated v1
                self.assertEqual(evidence["active_evidence"], "unresolved")
                self.assertEqual(evidence["activation"], "pending")
                self.assertIn("simulation", evidence["mode"])

    def test_simulate_requires_exactly_version_two(self):
        def decision(value):
            return lambda replayed: replayed["decisions"][-1].__setitem__("version", value)

        def attempt(value):
            return lambda replayed: replayed["attempts"][-1].__setitem__("version", value)

        def both(value):
            return lambda replayed: (decision(value)(replayed), attempt(value)(replayed))

        wrong = (1, 3, 0, -2, True, 2.0, "2", [2], {"v": 2})
        cases = []
        for value in wrong:
            cases += [("decision", value, decision(value)), ("attempt", value, attempt(value)),
                      ("both", value, both(value))]
        cases.append(("decision 1 attempt 3", 0,
                      lambda replayed: (decision(1)(replayed), attempt(3)(replayed))))
        for name, value, edit in cases:
            with self.subTest(case=name, value=value):
                evidence = self.run_simulation(edit)
                self.assertEqual(evidence["status"], "rejected")
                self.assertEqual(evidence["branch"], {})
        removals = (lambda r: r["decisions"][-1].pop("version"),
                    lambda r: r["attempts"][-1].pop("version"),
                    lambda r: (r["decisions"][-1].pop("version"), r["attempts"][-1].pop("version")),
                    decision(None), attempt(None))
        for index, edit in enumerate(removals):
            with self.subTest(removed=index):
                evidence = self.run_simulation(edit)
                self.assertEqual(evidence["status"], "unresolved")
                self.assertEqual(evidence["branch"], {})

    def check_active_not_confirmed(self, edit, expected=None):
        replayed = replay()
        edit(replayed)
        evidence = simulate(replayed)
        self.assertNotEqual(evidence["status"], "confirmed")
        if expected:
            self.assertEqual(evidence["status"], expected)
        self.assertEqual(evidence["branch"], {})
        self.assertEqual(evidence["active"], {})  # a bad active revision is never labelled v1
        self.assertIn(evidence["active_evidence"], ("unresolved", "rejected"))
        self.assertEqual(evidence["activation"], "pending")
        self.assertIn("simulation", evidence["mode"])
        return evidence

    def test_simulate_valid_active_evidence_is_reported_separately(self):
        replayed = replay()
        evidence = simulate(replayed)
        self.assertEqual(evidence["status"], "confirmed")
        self.assertNotIn("active_evidence", evidence)  # valid output keeps its exact shape
        self.assertEqual(set(evidence), {"mode", "decision", "status", "branch", "active", "activation"})
        self.assertEqual(evidence["active"], dict(version=1, revision=replayed["attempts"][0]["revision"]))
        self.assertNotEqual(evidence["active"]["revision"], evidence["branch"]["revision"])
        self.assertEqual(evidence["branch"]["version"], 2)
        self.assertEqual(evidence["activation"], "pending")
        self.assertFalse(replayed["decisions"][0]["accepted"])  # the v1 review stays failed

    def test_simulate_missing_active_evidence_is_unresolved(self):
        def drop_first(replayed):
            replayed["attempts"][0] = None

        def empty_first(replayed):
            replayed["attempts"][0] = {}

        def drop_pair(replayed):
            replayed["attempts"] = [replayed["attempts"][1]]

        def drop_v1_decision(replayed):
            replayed["decisions"] = replayed["decisions"][-1:]

        def no_version(replayed):
            replayed["attempts"][0].pop("version")

        def no_revision(replayed):
            replayed["attempts"][0].pop("revision")

        def empty_revision(replayed):
            replayed["attempts"][0]["revision"] = ""

        def no_field(replayed):
            replayed["attempts"][0].pop("hint")

        for edit in (drop_first, empty_first, drop_pair, no_version, no_revision, empty_revision, no_field):
            with self.subTest(case=edit.__name__):
                self.check_active_not_confirmed(edit, "unresolved")
        with self.subTest(case="v1 decision missing"):
            evidence = simulate(self.edited(drop_v1_decision))
            self.assertNotEqual(evidence["status"], "confirmed")
            self.assertEqual(evidence["active"], {})

    def edited(self, edit):
        replayed = replay()
        edit(replayed)
        return replayed

    def test_simulate_contradictory_active_evidence_is_rejected(self):
        def copy_current(replayed):
            replayed["attempts"][0] = deepcopy(replayed["attempts"][1])

        def version(value):
            return lambda replayed: replayed["attempts"][0].__setitem__("version", value)

        def digest(value):
            return lambda replayed: replayed["attempts"][0].__setitem__("revision", value)

        def stale_content(field, value):
            return lambda replayed: replayed["attempts"][0].__setitem__(field, value)

        def same_revision(replayed):
            replayed["attempts"][0]["revision"] = replayed["attempts"][1]["revision"]

        def v2_digest_only(replayed):
            replayed["attempts"][0]["revision"] = replayed["attempts"][1]["revision"]
            replayed["decisions"][0]["revision"] = replayed["attempts"][1]["revision"]

        def other_review(replayed):
            replayed["decisions"][0]["revision"] = "c" * 64

        def wrong_review_version(replayed):
            replayed["decisions"][0]["version"] = 2

        cases = [("copy of v2", copy_current), ("v3 first", version(3)), ("v2 first", version(2)),
                 ("bool version", version(True)), ("float version", version(1.0)),
                 ("string version", version("1")), ("zero version", version(0)),
                 ("substituted digest", digest("d" * 64)), ("uppercase digest", digest("A" * 64)),
                 ("short digest", digest("abc")), ("numeric digest", digest(7)),
                 ("stale placement", stale_content("placement", "beside Message")),
                 ("stale hint", stale_content("hint", "Other.")),
                 ("stale sign-in", stale_content("sign_in_required", False)),
                 ("stale field", stale_content("field", "Subject")),
                 ("digest equals branch", same_revision), ("v2 digest throughout", v2_digest_only),
                 ("review names other revision", other_review),
                 ("review names other version", wrong_review_version)]
        for name, edit in cases:
            with self.subTest(case=name):
                self.check_active_not_confirmed(edit, "rejected")

    def test_simulate_tampered_active_with_matching_digest_is_rejected(self):
        # Recomputed digest agrees, but the content is not what version 1 defined.
        def forge(replayed):
            previous = replayed["attempts"][0]
            previous["placement"] = "beside Message"
            previous["revision"] = fingerprint(previous)
            replayed["decisions"][0]["revision"] = previous["revision"]

        self.check_active_not_confirmed(forge, "rejected")

    def test_simulate_rehashed_edits_to_matching_records_are_rejected(self):
        edits = (("field", "Subject"), ("field", None), ("hint", "Other"),
                 ("sign_in_required", False), ("placement", "elsewhere"))

        def rehash(index, field, value):
            def edit(replayed):
                form = replayed["attempts"][index]
                form[field] = value
                form["revision"] = fingerprint(form)
                replayed["decisions"][index]["revision"] = form["revision"]
            return edit

        for index in (0, 1):
            for field, value in edits:
                with self.subTest(version=index + 1, field=field, value=value):
                    replayed = self.edited(rehash(index, field, value))
                    evidence = simulate(replayed)
                    self.assertNotEqual(evidence["status"], "confirmed")
                    self.assertEqual(evidence["branch"], {})
                    if index == 0:
                        self.assertEqual(evidence["active"], {})
                    self.assertEqual(evidence["activation"], "pending")

        def both(replayed):
            rehash(0, "field", "Subject")(replayed)
            rehash(1, "field", "Subject")(replayed)

        with self.subTest(case="both versions"):
            evidence = simulate(self.edited(both))
            self.assertNotEqual(evidence["status"], "confirmed")
            self.assertEqual(evidence["branch"], {})
            self.assertEqual(evidence["active"], {})

    def test_simulate_v1_review_must_record_the_failed_outcome(self):
        def accepted(value):
            return lambda replayed: replayed["decisions"][0].__setitem__("accepted", value)

        for value in (True, 1, "no", 0, [], {"a": 1}):
            with self.subTest(accepted=value):
                evidence = self.check_active_not_confirmed(accepted(value), "rejected")
                self.assertEqual(evidence["active_evidence"], "rejected")
        for name, edit in (("accepted missing", lambda r: r["decisions"][0].pop("accepted")),
                           ("accepted none", accepted(None)),
                           ("review revision missing", lambda r: r["decisions"][0].pop("revision")),
                           ("review version missing", lambda r: r["decisions"][0].pop("version"))):
            with self.subTest(case=name):
                evidence = self.check_active_not_confirmed(edit, "unresolved")
                self.assertEqual(evidence["active_evidence"], "unresolved")

    def test_v1_digest_cannot_back_v2_authorization(self):
        replayed = replay()
        v1 = replayed["attempts"][0]["revision"]
        self.assertNotEqual(v1, self.rev)
        wrong = Decision("deliver", self.rev, "preview", True)
        self.assertEqual(assess(**{**self.request, "revision": v1, "decision": wrong}), "rejected")
        self.assertEqual(assess(**{**self.request, "revision": v1, "tested": v1, "reviewed": v1,
                                   "observed": v1}), "rejected")
        replayed["attempts"][1]["revision"] = v1
        replayed["decisions"][1]["revision"] = v1
        evidence = simulate(replayed)
        self.assertNotEqual(evidence["status"], "confirmed")
        self.assertEqual(evidence["branch"], {})

    def test_simulate_deep_nesting_is_contained(self):
        def nested():
            value = []
            for _ in range(2000):  # beyond the interpreter recursion limit, still cheap
                value = [value]
            return value

        def put(index, key):
            return lambda replayed: replayed["attempts"][index].__setitem__(key, nested())

        def put_decision(index, key):
            return lambda replayed: replayed["decisions"][index].__setitem__(key, nested())

        cases = [("v1 hint", put(0, "hint")), ("v1 field", put(0, "field")),
                 ("v1 revision", put(0, "revision")), ("v1 version", put(0, "version")),
                 ("v1 review revision", put_decision(0, "revision")),
                 ("v1 review version", put_decision(0, "version"))]
        for name, edit in cases:
            with self.subTest(case=name):
                evidence = self.check_active_not_confirmed(edit)
                self.assertIn(evidence["status"], ("unresolved", "rejected"))
        branch_cases = [("v2 hint", put(1, "hint")), ("v2 revision", put(1, "revision")),
                        ("v2 version", put(1, "version")),
                        ("review revision", put_decision(1, "revision")),
                        ("review accepted", put_decision(1, "accepted")),
                        ("review version", put_decision(1, "version"))]
        for name, edit in branch_cases:
            with self.subTest(case=name):
                replayed = self.edited(edit)
                evidence = simulate(replayed)
                self.assertIn(evidence["status"], ("unresolved", "rejected"))
                self.assertEqual(evidence["branch"], {})
                self.assertEqual(evidence["activation"], "pending")

    def test_simulate_active_checks_do_not_deliver_or_write(self):
        replayed = replay()
        replayed["attempts"][0] = None
        with patch.object(subprocess, "Popen", side_effect=AssertionError("delivery")), \
                patch.object(socket, "socket", side_effect=AssertionError("network")), \
                patch("builtins.open", side_effect=AssertionError("filesystem")):
            evidence = simulate(replayed)
        self.assertEqual(evidence["status"], "unresolved")
        self.assertIsNone(replayed["attempts"][0])

    def test_simulate_never_emits_affirmative_decision_without_confirmation(self):
        def put(index, key, value):
            return lambda r: r["decisions" if key == "accepted" else "attempts"][index].__setitem__(key, value)

        cases = [("empty input", None), ("empty dict", {}), ("non-dict", "x")]
        for name, bad in cases:
            with self.subTest(case=name):
                evidence = simulate({} if bad is None else bad)
                self.assertNotEqual(evidence["status"], "confirmed")
                self.assertIsNot(evidence["decision"].get("approved"), True)
                self.assertIsNone(evidence["decision"].get("revision"))
        edits = (("edited content", lambda r: r["attempts"][-1].__setitem__("hint", "Other.")),
                 ("review dropped", lambda r: r["decisions"][-1].pop("accepted")),
                 ("review rejected", put(-1, "accepted", False)),
                 ("revision missing", lambda r: r["decisions"][-1].pop("revision")),
                 ("version altered", lambda r: r["attempts"][-1].__setitem__("version", 3)),
                 ("active missing", lambda r: r["attempts"].__setitem__(0, None)),
                 ("no decisions", lambda r: r.__setitem__("decisions", [])))
        for name, edit in edits:
            with self.subTest(case=name):
                evidence = simulate(self.edited(edit))
                self.assertNotEqual(evidence["status"], "confirmed")
                self.assertIsNot(evidence["decision"].get("approved"), True)
                self.assertIsNone(evidence["decision"].get("revision"))
                self.assertEqual(evidence["activation"], "pending")
        evidence = simulate(replay())  # the valid demo approval is unchanged
        self.assertEqual(evidence["decision"], dict(action="deliver", revision=self.rev,
                                                    destination="preview", approved=True))

    def test_simulate_edited_input_is_offline_and_unchanged(self):
        replayed = replay()
        replayed["attempts"][-1]["sign_in_required"] = False
        replayed["decisions"][-1].pop("accepted")
        before = deepcopy(replayed)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("delivery")), \
                patch.object(socket, "socket", side_effect=AssertionError("network")), \
                patch("builtins.open", side_effect=AssertionError("filesystem")):
            evidence = simulate(replayed)
        self.assertEqual(replayed, before)
        self.assertNotEqual(evidence["status"], "confirmed")
        self.assertEqual(evidence["activation"], "pending")
