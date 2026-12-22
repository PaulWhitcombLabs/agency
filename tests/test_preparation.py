import dataclasses
import unittest

from agency import PlanError, run, sample
from agency.preparation import Guide, HINT, replay


class PreparationTests(unittest.TestCase):
    def test_access_separate(self):
        p = sample()
        p["inputs"]["fields"] = "Message"
        self.assertEqual(run(p, grants=set())["summary"]["status"], "denied")
        self.assertEqual(run(p)["summary"]["status"], "complete")
        for missing in (True, False):
            p = sample()
            p["inputs"]["fields"] = "Message"
            if missing:
                p["guides"].pop("layout@1")
            trace = run(p, revoked=[] if missing else ["layout@1"])
            self.assertEqual(trace["tasks"][0]["status"], "paused")
            self.assertIn("sign-in", trace["outputs"])
            self.assertNotIn("layout", trace["outputs"])

    def test_fresh_guidance(self):
        seen = []

        def lookup(version):
            seen.append(version)
            return Guide(version, "above form" if version == 1 else "beside Message")
        record = replay(lookup)
        self.assertEqual(seen, [1, 2])
        self.assertEqual([a["placement"] for a in record["attempts"]],
                         ["above form", "beside Message"])
        self.assertEqual([d["accepted"] for d in record["decisions"]], [False, True])
        self.assertEqual(record["active"]["version"], 2)
        record["active"]["version"] = 3
        self.assertEqual(record["attempts"][1]["version"], 2)
        self.assertEqual(record["decisions"][1]["version"], 2)

    def test_changed_controls(self):
        for changes, why in (({"version": 1}, "stale"), ({"hint": HINT + "!"}, "wording"),
                             ({"sign_in_required": False}, "sign-in"),
                             ({"placement": "above form"}, "placement")):
            def lookup(version):
                if version == 1:
                    return Guide(1, "above form")
                return dataclasses.replace(Guide(2, "beside Message"), **changes)

            with self.subTest(changes=changes), self.assertRaisesRegex(PlanError, why):
                replay(lookup)
