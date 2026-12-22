"""Offline exercise in review scope. Nothing here performs an external action."""
from dataclasses import asdict, dataclass
import re

from .preparation import expected, fingerprint


BRANCH_VERSION = 2


@dataclass(frozen=True)
class Decision:
    action: str
    revision: str
    destination: str
    approved: bool


def assess(*, revision, action, destination, tested, reviewed, observed, decision):
    """Compare the requested operation with simulated independent records."""
    if not all((revision, action, destination, tested, reviewed, observed, decision)):
        return "unresolved"
    if (not isinstance(decision, Decision) or decision.approved is not True
            or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
            or action not in ("deliver", "activate")
            or not isinstance(destination, str) or not destination.strip()
            or decision != Decision(action, revision, destination, True)
            or not revision == tested == reviewed == observed):
        return "rejected"
    return "confirmed"


def _digest_of(form):
    """Recompute a content digest, or None when the content is missing or unusable."""
    try:  # a stored digest alone is never trusted
        return fingerprint(form)
    except (KeyError, RecursionError, TypeError, ValueError):
        return None


def _text(value):
    """Keep a string, keep None as missing, and mark anything else as malformed."""
    return value if isinstance(value, str) or value is None else "malformed"


def _active_evidence(previous, earlier, current_revision):
    """Judge the active version 1 evidence: verified, unresolved (missing) or rejected."""
    version, revision = previous.get("version"), previous.get("revision")
    if not previous or version is None or revision is None or revision == "":
        return "unresolved"
    if not (type(version) is int and version == 1):
        return "rejected"
    if not (isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision)):
        return "rejected"
    observed = _digest_of(previous)
    if observed is None:
        return "unresolved"
    if observed != revision or revision != expected(1) or revision == current_revision:
        return "rejected"  # altered, rehashed, substituted, stale or identical to the branch
    if not earlier:
        return "unresolved"
    if any(earlier.get(key) is None for key in ("version", "revision", "accepted")):
        return "unresolved"
    if type(earlier["version"]) is not int or earlier["version"] != 1 \
            or earlier["revision"] != revision or earlier["accepted"] is not False:
        return "rejected"  # the v1 review must name this revision and record the failed outcome
    return "verified"


def simulate(correction):
    """Demonstrate one scoped branch decision with a distinct active version."""
    correction = correction if isinstance(correction, dict) else {}
    attempts, decisions = correction.get("attempts"), correction.get("decisions")
    attempts = attempts if isinstance(attempts, (list, tuple)) and len(attempts) == 2 else (None, None)
    previous, current = (a if isinstance(a, dict) else {} for a in attempts)
    listed = decisions if isinstance(decisions, (list, tuple)) else ()
    review = listed[-1] if listed else None
    review = review if isinstance(review, dict) else {}
    earlier = listed[0] if len(listed) >= 2 else None
    earlier = earlier if isinstance(earlier, dict) else {}
    revision = _text(current.get("revision"))
    observed = _digest_of(current)
    accepted = review.get("accepted")
    tested = _text(review.get("revision"))
    reviewed = tested if accepted is True else None if accepted in (None, False) else "malformed"
    approval = Decision("deliver", revision, "preview", True)
    decided, built = review.get("version"), current.get("version")
    if decided is None or built is None:  # missing version evidence is never success
        status = "unresolved"
    elif not (type(decided) is int and type(built) is int and decided == built == BRANCH_VERSION):
        status = "rejected"  # only the exact integer branch version may be confirmed
    else:
        status = assess(revision=revision, action="deliver", destination="preview",
                        tested=tested, reviewed=reviewed,
                        observed=observed, decision=approval)
        if status == "confirmed" and revision != expected(BRANCH_VERSION):
            status = "rejected"  # records cannot certify themselves; bind to the source
    held = _active_evidence(previous, earlier, revision)
    if held != "verified":  # branch evidence alone never confirms without the active version
        status = "rejected" if "rejected" in (held, status) else "unresolved"
    # Only a confirmed simulation carries an affirmative decision; an untrusted attempt is shown unapproved.
    shown = asdict(approval) if status == "confirmed" else dict(
        action="deliver", revision=None, destination="preview", approved=False)
    result = dict(mode="offline simulation", decision=shown, status=status,
                  branch=dict(version=BRANCH_VERSION, revision=revision) if status == "confirmed" else {},
                  active=dict(version=1, revision=previous["revision"]) if held == "verified" else {},
                  activation="pending")
    if held != "verified":  # the original replay output keeps its exact shape
        result["active_evidence"] = held
    return result
