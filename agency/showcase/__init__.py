"""Measure the support form and build a local replay using only verified results."""

import base64
import hashlib
import http.client
import json
import secrets
import subprocess
from pathlib import Path

from ._browser import chromium, guard
from ._fixture import healthy, receiver


ATTEMPTS = (
    ("blank", True, "", 0, 0),
    ("signed-out", False, "I need help with a delivery.", 0, 0),
    ("first", True, "I need help with a delivery.", 1, 1),
    ("second", True, "I need to change a delivery date.", 1, 2),
)


def verify(case):
    """Reject bad evidence. The misplaced baseline is an expected comparison."""
    name, _, _, expected, total = ATTEMPTS[case["attempt"]]
    if (case["complete"] is not True or case["version"] != case["revision"]
            or case["count"] != expected or case["posts"] != expected or case["total"] != total):
        raise RuntimeError(f"Processing or submission count failed for {name}.")
    blank = name == "blank"
    if case["hints"] != int(blank) or case["exact_hints"] != int(blank):
        raise RuntimeError("Missing, unexpected or duplicate validation hint.")
    if not blank:
        expected_text = "Request received." if expected else "Please sign in to send a request."
        if case["text"] != expected_text:
            raise RuntimeError("Unexpected form response.")
        return
    if case["text"] != "Please enter a message." or not case["associated"]:
        raise RuntimeError("Missing or unassociated required-message hint.")
    hint, label, field = case["hint_box"], case["label_box"], case["field_box"]
    visible = (0 <= hint["left"] < hint["right"] <= 500
               and 0 <= hint["top"] < hint["bottom"] <= 350)
    above = hint["bottom"] < case["form_box"]["top"]
    beside = (label["right"] < hint["left"] < hint["right"] <= field["right"]
              and label["top"] < hint["bottom"] and hint["top"] < label["bottom"]
              and 0 <= field["top"] - hint["bottom"] <= 16)
    if not visible or not (above if case["version"] == 1 else beside):
        raise RuntimeError("Measured hint location does not match the form version.")
    case["placement_pass"] = beside


def _check(page, version, screens):
    cases = []
    expected = []
    with receiver(version) as (url, snapshot):
        if snapshot():
            raise RuntimeError("Receiver was not empty at startup.")
        for number, (name, auth, message, count, _) in enumerate(ATTEMPTS):
            marker = secrets.token_hex(8)
            page.visit(url)
            args = json.dumps([marker, auth, message])
            data = page.evaluate("window.attempt(..." + args + ")")
            image = page.call("Page.captureScreenshot", format="png")["data"]
            records = snapshot()
            payloads = [{"marker": marker, "message": message}] if count else []
            expected.extend(payloads)
            if page.posts != payloads or records != expected:
                raise RuntimeError(f"Browser and receiver evidence failed for {name}.")
            filename = f"v{version}-{name}.png"
            screen = base64.b64decode(image, validate=True)
            if not screen.startswith(b"\x89PNG\r\n\x1a\n"):
                raise RuntimeError("Missing browser screenshot.")
            screens[filename] = screen
            case = dict(data, marker=marker, version=version, name=name, attempt=number,
                        screen=filename, sha256=hashlib.sha256(screen).hexdigest(),
                        signed_in=auth, message=message, posts=len(page.posts),
                        payloads=payloads, count=sum(r["marker"] == marker for r in records),
                        total=len(records), health=True)
            verify(case)
            cases.append(case)
        if snapshot() != expected:
            raise RuntimeError("Receiver changed after processing.")
    return cases


def run(*, output_dir: Path, trace: dict, browser: str | None = None) -> dict:
    """Use a new or empty output folder. No report is created on measurement failure."""
    try:
        if output_dir.is_symlink() or output_dir.exists() and any(output_dir.iterdir()):
            raise RuntimeError("Choose a new or empty showcase directory.")
        screens = {}
        with chromium(browser) as page:
            cases = _check(page, 1, screens) + _check(page, 2, screens)
        if len({c["marker"] for c in cases}) != 8 or page.requests != 12:
            raise RuntimeError("Unexpected browser traffic or repeated attempt marker.")
        result = {"schema": 1, "index": "index.html", "browser_exit": 0, "cases": cases,
                  "network": {"scope": "fixture", "loopback_requests": page.requests,
                              "form_loads": page.requests - sum(c["posts"] for c in cases),
                              "submissions": sum(c["count"] for c in cases),
                              "external_requests": 0}, "receiver_closed": True}
        from ._report import render
        report = render(trace, result, screens)
        output_dir.mkdir(parents=True, exist_ok=True)
        for name, content in {**screens, "index.html": report.encode()}.items():
            with (output_dir / name).open("xb") as handle:
                handle.write(content)
        return result
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
            http.client.HTTPException) as exc:
        raise RuntimeError(f"Could not complete the local browser check ({type(exc).__name__}).") from exc
