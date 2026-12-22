import socket
import unittest
from dataclasses import replace
from unittest.mock import patch

from agency.messages import Message, reconcile, walkthrough


POST = Message("assignment", "a", "checks", "lead", "Check form")
REPLY = Message("reply", "b", "checks", "checker", "Acknowledged", "a")
RESULT = Message("result", "c", "checks", "checker", "Checked", "a")


def read(history, **kwargs):
    return reconcile(POST, "checks", "checker", history, **kwargs)


class MessageTests(unittest.TestCase):
    def test_lost_response(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")):
            trace = walkthrough()
            self.assertTrue(trace["confirmed"]["dispatch"])
            self.assertFalse(trace["confirmed"]["accepted"])
            self.assertTrue(trace["recovered"]["accepted"])
            self.assertEqual([m["kind"] for m in trace["history"]],
                             ["assignment", "reply", "result"])
            self.assertEqual(len({m["id"] for m in trace["history"]}), 3)
            self.assertEqual(trace["recovered"]["original"], "a")
            self.assertEqual(trace["recovered"]["retries"], 0)

    def test_missing_requires_both_signals(self):
        for missing, complete, failed in [(None, True, True), ((), False, True),
                                          ((), True, False), ((), False, False)]:
            out = read(missing, complete=complete, confirmed_failed=failed)
            self.assertEqual(out["post"], "unresolved")
            self.assertFalse(out["dispatch"])
            self.assertEqual((out["original"], out["retries"]), ("a", 0))
        self.assertEqual(read((), complete=True, confirmed_failed=True)["post"], "not delivered")

    def test_reply_and_result_are_distinct(self):
        self.assertFalse(read((POST, REPLY))["accepted"])
        self.assertFalse(read((POST, RESULT))["accepted"])
        self.assertTrue(read((POST, RESULT), require_reply=False)["accepted"])
        self.assertTrue(read((POST, RESULT, REPLY))["accepted"])
        for bad in (replace(RESULT, author="other"), replace(REPLY, destination="other"),
                    replace(RESULT, ref="wrong"), replace(RESULT, id="b")):
            self.assertFalse(read((POST, REPLY, bad))["accepted"])

    def test_invalid_post(self):
        for history in ((POST, POST), (replace(POST, payload="tampered"),),
                        (REPLY, POST), (replace(POST, kind="reply"),), ("bad",)):
            self.assertFalse(read(history)["dispatch"])
