"""Read-only reconciliation against a simulated authoritative destination."""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Message:
    kind: str
    id: str
    destination: str
    author: str
    payload: str
    ref: str = ""


def valid(message):
    if not isinstance(message, Message):
        return False
    required = (message.kind, message.id, message.destination, message.author, message.payload)
    return (all(type(x) is str and x.strip() for x in required)
            and message.kind in ("assignment", "reply", "result")
            and type(message.ref) is str
            and (message.ref == "" if message.kind == "assignment" else bool(message.ref.strip())))


def reconcile(original: Message, destination: str, worker: str,
              history: tuple[Message, ...] | None, *, complete=False,
              confirmed_failed=False, require_reply=True) -> dict:
    """Inspect one snapshot. No branch of this function can send or retry."""
    if not valid(original) or original.kind != "assignment":
        raise ValueError("expected a well-formed original assignment")
    evidence = dict(original=original.id, post="unresolved", retries=0,
                    dispatch=False, accepted=False)
    if (destination != original.destination or not isinstance(history, tuple)
            or not isinstance(worker, str) or not worker.strip()
            or any(type(flag) is not bool for flag in (complete, confirmed_failed, require_reply))
            or any(not valid(m) or m.destination != destination for m in history)
            or len({m.id for m in history}) != len(history)):
        return evidence
    related = [m for m in history if m.id == original.id or m.ref == original.id]
    if not related and complete and confirmed_failed:
        evidence["post"] = "not delivered"
    if not related or related[0] != original or confirmed_failed:
        return evidence
    evidence.update(post="delivered", dispatch=True)
    responses = related[1:]
    if any(m.author != worker for m in responses):
        return evidence
    replies = sum(m.kind == "reply" for m in responses)
    results = sum(m.kind == "result" for m in responses)
    evidence["accepted"] = results == 1 and replies <= 1 and (replies == 1 or not require_reply)
    return evidence


def walkthrough():
    """Lose the original acknowledgment and confirm the post before dispatch."""
    assignment = Message("assignment", "a", "checks", "lead", "Check form")
    history = (assignment,)
    confirmed = reconcile(assignment, "checks", "checker", history, complete=True)
    if confirmed["dispatch"]:
        history += (Message("reply", "b", "checks", "checker", "Acknowledged", "a"),
                    Message("result", "c", "checks", "checker", "Checked", "a"))
    return dict(mode="simulated chat", lost_acknowledgment=True,
                history=[asdict(m) for m in history], confirmed=confirmed,
                recovered=reconcile(assignment, "checks", "checker", history, complete=True))
