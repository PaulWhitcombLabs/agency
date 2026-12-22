# Correction Intake

`agency.intake` turns a reviewed reply into an operator-approved steering revision. It accepts two sources:

- an `InboxResult` from `agency.inbox.fetch_inbound_message` (a reviewed Slack thread reply), or
- an `agency.messages.Message` of kind `reply` (a local conversation event).

It stores rules with `agency.steering.record`. See [corrections.md](corrections.md) for how stored revisions are selected and enforced in a run.

## Trust model

Chat text is never trusted or parsed into a rule. The reply is shown as evidence, and you write every rule field yourself. Nothing is recorded until you pass back the digest from `preview`.

An `IntakeScope` names the project, roles, authors and destinations (Slack channel IDs or local destinations) that intake accepts. Anything outside it is refused.

The reply text and its destination, thread, ID and author are screened before they are shown. Credential-shaped or instruction-override text is refused, as are control and other non-printable characters in the four identity fields. Reply text and correction fields also reject terminal display controls (C1 controls, CR, ESC) and bidirectional overrides/isolates while preserving ordinary international text. Reply text may span multiple lines. Correction fields may not: they reject newlines and tabs.

`preview` and `apply` report refusals as `IntakeError`, a `ValueError` whose message does not quote the rejected input or the underlying storage error.

## Example

This runs offline from the repository root.

```python
import tempfile
from pathlib import Path

from agency import intake, steering
from agency.messages import Message

event = Message(
    "reply", "event-1", "checks", "lead",
    "Please put the hint beside the field.", "assignment-1",
)
scope = intake.IntakeScope(
    project="demo-project",
    roles=frozenset({"planner"}),
    authors=frozenset({"lead"}),
    destinations=frozenset({"checks"}),
)
fix = intake.Correction(
    project="demo-project",
    role="planner",
    trigger="field hint",
    instruction="Place the hint beside the field.",
    required=("beside the field",),
    forbidden=("top of the page",),
    reason="Keep feedback next to the field.",
)

with tempfile.TemporaryDirectory() as tmp:
    db = Path(tmp) / "steering.sqlite3"

    shown = intake.preview(db, event, fix, scope=scope)
    print(repr(shown["source"]["text"]), shown["correction"], shown["supersedes"])

    # Review the output above before approving it.
    done = intake.apply(db, event, fix, scope=scope, approval=shown["digest"])
    print(done["status"], done["revision_id"])

    rules = steering.select(db, "demo-project", "planner", "Update the field hint")
    assert not steering.verify(rules, "Hint at top of the page")
    assert steering.verify(rules, "Hint beside the field")
```

Recording a rule does not apply it to team runs. Select the returned revision ID explicitly with `agency.adapt`.

## Approval and replay

- The digest covers the reply (source, destination, thread, ID, author, text), every normalized rule field, and the revision being superseded.
- If any of these changes, including a newer rule for the same trigger, `apply` refuses the old digest. Run `preview` again.
- Applying the same reply and correction again returns `already_applied` with the original revision ID and writes nothing. If that revision has since been superseded, `active` is `False` and it is not restored.
- A replay is accepted only if the stored trigger, instruction, required and forbidden fragments, and reason still equal the approved correction. If the stored rule was altered, both `preview` and `apply` refuse it. Inspect the store, then record the intended rule from a new reply or with `agency.steering record`.
- `preview` never creates a database or adds tables to an existing one. A database without a steering store is treated as having no revisions; `apply` creates the store.
- To reinstate an old rule, intake it from a new reply or use `agency.steering record`.

## Limitations

- Intake is a library API only; there is no command-line entry point.
- A local `Message` carries no authentication. The author allowlist is only as trustworthy as whatever produced the event, and the same applies to an `InboxResult` built by hand.
- An `InboxResult` has no workspace ID, so `destinations` restricts the channel only.
- `preview` does not detect conflicts with rules under other triggers. `apply` refuses them through `agency.steering`, and no revision is written.
- `apply` calls are serialized using a private `<db>.intake-lock` file. A direct `agency.steering record` call does not take this lock, so avoid running one at the same moment.
- Intake refuses a trigger that has reached 200 revisions, because the history it checks for replays would be truncated.
- Replay detection finds the earlier revision by an `intake:<hash>` prefix in its stored reason, under the same project, role and trigger. If the prefix or that scope was altered, the revision is not recognized as a replay.
- If an earlier write was interrupted, SQLite may roll it back when `preview` opens the store. This restores the last committed state.
