---
name: prove-checks-both-ways
description: "Use when adding or changing a test, validator, linter rule, gate or monitor, or before relying on a passing result as evidence: show that the check passes on a known-good input and fails, for the intended reason, on a known-bad one."
---

# Prove checks both ways

> Commands written `python3 -m agency.NAME` are for an Agency checkout. From an installed plugin, run `python3 -I "<plugin root>/scripts/agency_cli.py" NAME` with the same arguments; the plugin root is this SKILL.md's absolute path without its last three parts (`/x/skills/NAME/SKILL.md` gives `/x`). Stay in the user's folder; never `cd` into the plugin folder.

A check that has only ever passed may be testing nothing.

## Permissions

- Read the code and the check. Run only the check commands already authorized for this task.
- Make seeded defects only in a disposable copy or a test fixture. Never in shared, live or production state.
- Do not install dependencies, reach the network or change history unless that was granted separately.

## Steps

1. State the property in one sentence, and name the failure the check should report when it is broken.
2. Reuse the existing check and its command. Extend it only for a gap you can point to.
3. **Negative control.** Run it against input that lacks the property:
   - new behavior or bug fix: write the test first and run it before the change;
   - existing behavior: seed one small, realistic defect in the disposable copy.
4. Confirm it failed *for the named reason*: the expected assertion or diagnostic. A syntax error, import error, missing file, timeout or "0 tests ran" is not a negative control. Fix the setup and repeat.
5. **Positive control.** Apply the change, or remove the seeded defect, and run the same command in the same environment.
6. Confirm it passed and actually inspected the target: the number of tests or items is above zero, and nothing relevant was skipped or filtered out.
7. Confirm no seeded defect remains, then run the check once more on the exact version you will hand over.

## Verification

Record for each control:

| Field | Negative | Positive |
|---|---|---|
| Version or input | | |
| Command | | |
| Exit status | non-zero | zero |
| Tests or items examined | above zero | above zero |
| Decisive output line | the intended failure | the passing summary |

Report one of:

- **Proven**: both controls behaved as predicted.
- **Not proven**: the check passed on bad input, failed on good input, or failed for another reason. Fix the check before using it as evidence.
- **Not run**: say which control is missing and why. One control alone is never "proven".

A proven check covers the property and defect you exercised, not every way the code can be wrong.

## Optional Agency acceptance demo

The steps above are the general method. This demo does not write tests or replace either control. It only checks that a patch passes tests already committed at the chosen revision.

It needs a patch that only modifies tracked UTF-8 non-test files (no new, deleted or renamed files; hidden and some sensitive paths are refused) and existing `unittest` tests under `tests/`. Write any new test through the general method first.

Required flags (repeat `--allow` for each file):

```
python3 -m agency.acceptance preview --revision <40-hex> --patch <file> --allow <path>
python3 -m agency.acceptance verify --repo <dir> --revision <40-hex> --patch <file> --allow <path> --approval-digest <64-hex from preview> --approve-tests
```

`--approve-tests` authorizes test execution, so get that approval first. `--timeout` is optional; if set, use the same value in both commands.

`verify` runs the whole suite on the patched code in a disposable clone and rejects zero or all-skipped tests. A pass does not show that the relevant test ran or covers the property. It omits raw test output, so run both recorded controls directly.

## When not to use

- Changes with no check to rely on, such as wording-only edits. Review them instead.
- Cases where the bad input could only be produced by damaging real data or services, or by running untrusted code. Use a fixture or a simulation, or report the check as not proven.
- Re-running an unchanged check that already has a recorded pair of controls for the same property and environment.
