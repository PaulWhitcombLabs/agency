"""Synthetic unit tests for the independent patch review gate."""
import hashlib
import json
import unittest
from unittest.mock import patch

from agency import review as review_mod
from agency.providers import ProviderError
from agency.review import review

SAMPLE_PATCH = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1 +1 @@\n"
    "-x = 1\n"
    "+x = 2\n"
)
SAMPLE_BRIEF = "Change x from 1 to 2 in app.py."
PATCH_SHA = hashlib.sha256(SAMPLE_PATCH.encode("utf-8")).hexdigest()
BRIEF_SHA = hashlib.sha256(SAMPLE_BRIEF.encode("utf-8")).hexdigest()


class ReviewGateTests(unittest.TestCase):
    def test_requires_literal_approved_true(self) -> None:
        called = False

        def fake_model(_prompt: str) -> str:
            nonlocal called
            called = True
            return json.dumps({"decision": "accept", "sha256": PATCH_SHA, "reason": "ok"})

        for bad_approved in (False, 1, "true", None):
            with self.assertRaises(ValueError):
                review(
                    SAMPLE_PATCH,
                    SAMPLE_BRIEF,
                    provider="fake",
                    approved=bad_approved,  # type: ignore[arg-type]
                    model=fake_model,
                )
        self.assertFalse(called)

    def test_requires_explicit_provider(self) -> None:
        called = False

        def fake_model(_prompt: str) -> str:
            nonlocal called
            called = True
            return json.dumps({"decision": "accept", "sha256": PATCH_SHA, "reason": "ok"})

        for bad_provider in ("", "   ", None, 123):
            with self.assertRaises(ValueError):
                review(
                    SAMPLE_PATCH,
                    SAMPLE_BRIEF,
                    provider=bad_provider,  # type: ignore[arg-type]
                    approved=True,
                    model=fake_model,
                )
        self.assertFalse(called)

    def test_validates_inputs(self) -> None:
        with self.assertRaises(ValueError):
            review("", SAMPLE_BRIEF, provider="fake", approved=True, model=lambda _: "")
        with self.assertRaises(ValueError):
            review(SAMPLE_PATCH, "   ", provider="fake", approved=True, model=lambda _: "")
        with self.assertRaises(ValueError):
            review(SAMPLE_PATCH, SAMPLE_BRIEF, provider="fake", approved=True, model="bad")  # type: ignore[arg-type]
        for bad_timeout in (0, -5, True, "150"):
            with self.assertRaises(ValueError):
                review(
                    SAMPLE_PATCH,
                    SAMPLE_BRIEF,
                    provider="fake",
                    approved=True,
                    model=lambda _: "",
                    timeout=bad_timeout,  # type: ignore[arg-type]
                )

    def test_successful_accept_and_prompt_contents(self) -> None:
        seen_prompts: list[str] = []

        def fake_model(prompt: str) -> str:
            seen_prompts.append(prompt)
            return json.dumps({
                "decision": "accept",
                "sha256": PATCH_SHA,
                "reason": "Patch matches brief.",
            })

        result = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=fake_model,
        )

        self.assertEqual(len(seen_prompts), 1)
        self.assertIn(SAMPLE_PATCH, seen_prompts[0])
        self.assertIn(SAMPLE_BRIEF, seen_prompts[0])
        self.assertIn(PATCH_SHA, seen_prompts[0])

        self.assertEqual(result["decision"], "accept")
        self.assertEqual(result["reason"], "Patch matches brief.")
        self.assertEqual(result["provider"], "fake")
        self.assertEqual(result["sha256"], PATCH_SHA)
        self.assertEqual(result["patch_sha256"], PATCH_SHA)
        self.assertEqual(result["brief_sha256"], BRIEF_SHA)
        # Must be JSON-serializable.
        roundtrip = json.loads(json.dumps(result))
        self.assertEqual(roundtrip, result)

    def test_successful_reject(self) -> None:
        def fake_model(_prompt: str) -> str:
            return json.dumps({
                "decision": "reject",
                "sha256": PATCH_SHA,
                "reason": "Introduces regression.",
            })

        result = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=fake_model,
        )
        self.assertEqual(result["decision"], "reject")
        self.assertEqual(result["reason"], "Introduces regression.")
        self.assertEqual(result["patch_sha256"], PATCH_SHA)
        self.assertEqual(result["brief_sha256"], BRIEF_SHA)

    def test_duplicate_keys_fail_closed(self) -> None:
        raw = (
            '{"decision":"reject","decision":"accept",'
            f'"sha256":"{PATCH_SHA}","reason":"ok"}}'
        )
        result = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=lambda _p: raw,
        )
        self.assertEqual(result["decision"], "reject")
        self.assertTrue(result["reason"])

    def test_malformed_and_fenced_json_fail_closed(self) -> None:
        valid = json.dumps({"decision": "accept", "sha256": PATCH_SHA, "reason": "ok"})
        bad_replies = [
            "",
            "not json at all",
            f"```json\n{valid}\n```",
            f"{valid}\nextra",
            "[]",
            '"accept"',
            "null",
        ]
        for reply in bad_replies:
            result = review(
                SAMPLE_PATCH,
                SAMPLE_BRIEF,
                provider="fake",
                approved=True,
                model=lambda _p, r=reply: r,
            )
            self.assertEqual(result["decision"], "reject", msg=f"failed for {reply!r}")
            self.assertEqual(result["patch_sha256"], PATCH_SHA)
            self.assertEqual(result["brief_sha256"], BRIEF_SHA)

    def test_wrong_digest_fails_closed(self) -> None:
        wrong_sha = "0" * 64
        raw = json.dumps({"decision": "accept", "sha256": wrong_sha, "reason": "ok"})
        result = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=lambda _p: raw,
        )
        self.assertEqual(result["decision"], "reject")
        self.assertEqual(result["sha256"], PATCH_SHA)

    def test_schema_violations_fail_closed(self) -> None:
        bad_payloads = [
            {"decision": "accept", "sha256": PATCH_SHA},  # missing reason
            {"decision": "accept", "sha256": PATCH_SHA, "reason": "   "},  # blank reason
            {"decision": "accept", "sha256": PATCH_SHA, "reason": 42},  # non-str reason
            {"decision": "ACCEPT", "sha256": PATCH_SHA, "reason": "ok"},  # wrong case
            {"decision": True, "sha256": PATCH_SHA, "reason": "ok"},  # non-str decision
            {
                "decision": "accept",
                "sha256": PATCH_SHA,
                "reason": "ok",
                "extra": "nope",
            },  # extra key
        ]
        for payload in bad_payloads:
            raw = json.dumps(payload)
            result = review(
                SAMPLE_PATCH,
                SAMPLE_BRIEF,
                provider="fake",
                approved=True,
                model=lambda _p, r=raw: r,
            )
            self.assertEqual(result["decision"], "reject", msg=f"failed for {payload!r}")

    def test_model_exception_and_non_str_fail_closed(self) -> None:
        def raising_model(_prompt: str) -> str:
            raise ProviderError("provider failed")

        result = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=raising_model,
        )
        self.assertEqual(result["decision"], "reject")
        self.assertNotIn(SAMPLE_PATCH, result["reason"])
        self.assertNotIn(SAMPLE_BRIEF, result["reason"])

        result_non_str = review(
            SAMPLE_PATCH,
            SAMPLE_BRIEF,
            provider="fake",
            approved=True,
            model=lambda _p: None,  # type: ignore[arg-type,return-value]
        )
        self.assertEqual(result_non_str["decision"], "reject")

    def test_delegates_to_providers_run_model_when_model_is_none(self) -> None:
        reply = json.dumps({"decision": "accept", "sha256": PATCH_SHA, "reason": "Looks good."})
        with patch.object(review_mod.providers, "run_model", return_value=reply) as mock_run:
            result = review(
                SAMPLE_PATCH,
                SAMPLE_BRIEF,
                provider="neon",
                approved=True,
                timeout=120,
            )
        self.assertEqual(result["decision"], "accept")
        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0], "neon")
        self.assertIn(PATCH_SHA, args[1])
        self.assertEqual(kwargs, {"timeout": 120})


if __name__ == "__main__":
    unittest.main()
