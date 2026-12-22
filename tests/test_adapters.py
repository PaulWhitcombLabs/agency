import json
import socket
import unittest
from dataclasses import replace
from unittest.mock import patch

from agency import run, sample
from agency.adapters import Adapter, Consent, Registry
from agency.engine import Scope


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.wire = []
        self.a = Adapter("git", "trial", ("read",), ("preview",), self.wire.append)
        self.gate = Registry([self.a])
        self.approval = Consent.for_bytes("permit", "git", "trial", "read", "preview", b"fixture")

    def send(self, data=b"fixture", op="read"):
        return self.gate.call("git", "trial", op, "preview", data, "permit")

    def test_discover_optional(self):
        self.assertEqual(len(Registry().discover()), 6)
        self.assertEqual(self.gate.discover()["git"], {"trial": ("read",)})
        self.assertEqual(self.gate.discover()["model"], "unavailable")
        self.assertEqual(run(sample())["summary"]["status"], "paused")

    def test_scoped_consent(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")):
            self.gate.record(self.approval)
            self.assertEqual(self.send(b"altered")["status"], "denied")
            self.assertEqual(self.send(op="write")["status"], "unsupported")
            self.assertEqual(self.wire, [])
            receipt = self.send()
            self.assertEqual(receipt["mode"], "simulation")
            self.assertFalse(receipt["live_verified"])
            self.assertEqual(self.send()["status"], "denied")
            self.assertEqual(self.wire, [b"fixture"])
            self.assertNotIn("fixture", json.dumps(self.gate.evidence))

    def test_wrong_consent(self):
        self.assertEqual(self.send()["status"], "denied")
        for change in (dict(destination="private"), dict(operation="write"),
                       dict(adapter_id="other"), dict(category="model")):
            self.gate = Registry([self.a])
            self.gate.record(replace(self.approval, **change))
            self.assertEqual(self.send()["status"], "denied")
        self.assertEqual(self.wire, [])

    def test_uncertain_does_not_retry(self):
        def broken(data):
            self.wire.append(data)
            raise RuntimeError("untrusted")
        self.gate = Registry([replace(self.a, fn=broken)])
        self.gate.record(self.approval)
        self.assertEqual(self.send()["status"], "unresolved")
        self.assertEqual(self.send()["status"], "denied")
        self.assertEqual(len(self.wire), 1)

    def test_task_scope_prevents_context_rebinding(self):
        p = sample()
        scopes = {t["id"]: Scope.for_task(t) for t in p["tasks"]}
        p["inputs"]["unused"] = "other"
        self.assertEqual(run(p, scopes=scopes)["outputs"]["sign-in"], p["inputs"]["account"])
        p["tasks"][1]["context"].append("unused")
        trace = run(p, scopes=scopes)
        self.assertNotIn("sign-in", trace["outputs"])
        self.assertEqual(trace["tasks"][1]["status"], "denied")
        self.assertEqual(trace["tasks"][2]["status"], "complete")
