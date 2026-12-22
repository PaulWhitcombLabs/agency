# Agency Offline Tutorial

This guide walks step by step through `python3 -m agency.tutorial`, an offline demonstration of project memory, team previews, checkpoint replay, and memory revisions.

For installation, platform support, provider sign-in prerequisites, and live runs, see the [Quickstart](quickstart.md).

## What This Tutorial Uses

- **Simulated provider**: An in-process deterministic callback labelled `simulated-offline`.
- **Temporary storage**: A temporary SQLite journal that is deleted automatically when the command exits.
- **No external dependencies**: No network access, subprocesses, provider accounts, or persistent files are used. It runs anywhere Python 3.10+ is available.

## Run the Tutorial

First, confirm your Python environment is ready:

```bash
python3 -m agency.doctor
```

Then run the guided walkthrough:

```bash
python3 -m agency.tutorial
```

To inspect the full structured report (including task digests, revision history, and all verification checks), pass `--json`:

```bash
python3 -m agency.tutorial --json
```

Exit codes:
- `0`: All verification checks passed (`PASS`).
- `1`: One or more verification checks failed (`FAIL`).

## Step-by-Step Walkthrough

The tutorial uses a synthetic scenario: updating the blank-message validation hint on a fictional `support-portal` form with the `build` team, while keeping a separate `billing-portal` project isolated in the same journal.

### Step 1: Project Memory and Separation

The tutorial stores a note under key `hint-placement` in two separate projects inside a temporary journal:
- `support-portal/hint-placement`: `"Show the blank-message hint in a banner at the top of the form."`
- `billing-portal/hint-placement`: `"Show invoice errors in the summary sidebar."`

Recalling `hint-placement` from `support-portal` returns only its own rule, confirming project isolation.

### Step 2: Offline Team Preview (Zero Sends)

Next, the tutorial previews the `build` team for `"Update the blank-message validation hint on the support form"` with note key `hint-placement` (`live=False`, `approved=False`):
- `status` is `preview` and `executed` is `False`.
- `provider_calls` is `0`—nothing is sent to the provider callback.
- Note values stay hidden from the preview payload while the planned roles (`planner`, `tester`, `builder`, `reviewer`) and note keys are shown.

### Step 3: Initial Run with the Simulated Provider (`tutorial-v1`)

The tutorial runs `run_id="tutorial-v1"` with the labelled `simulated-offline` callback:
- Every role executes once (`checkpoints` all show `sent`) and produces a digest.
- The `builder` output reflects the v1 `support-portal` rule (banner at the top of the form).

### Step 4: Replay from Checkpoints (Zero Sends)

The tutorial re-runs `run_id="tutorial-v1"` with the exact same inputs:
- Every role reuses its checkpointed output (`checkpoints` all show `reused`).
- `provider_calls` is `0`.
- The `builder` output and role digests match Step 3 identically.

### Step 5: Memory Revision and Changed Result (`tutorial-v2`)

Finally, the tutorial corrects `support-portal/hint-placement` to revision `2` with a recorded reason:
- New rule: `"Show the blank-message hint directly beside the Message field."`
- Reason: `"Move the error beside the Message field so keyboard and screen-reader users see it in context."`
- `billing-portal/hint-placement` remains unchanged.
- Running under a new `run_id="tutorial-v2"` calls the simulated provider for each role (`sent`) and produces updated builder output and digests reflecting the v2 rule.

## Verification Checks

At the end of the run, `python3 -m agency.tutorial` reports `Verification: PASS (8/8 checks)` across:

1. `project_separation` — `support-portal` and `billing-portal` store independent values for the same key.
2. `preview_sent_nothing` — Offline preview makes `0` provider calls and omits note values.
3. `initial_run_completed` — `tutorial-v1` completes with `sent` checkpoints and uses the v1 rule.
4. `replay_reused_checkpoints` — Replaying `tutorial-v1` makes `0` provider calls and reuses identical outputs and digests.
5. `memory_revised_with_history` — Correcting the note increments the revision to `2` and preserves history with the reason.
6. `changed_result_after_revision` — `tutorial-v2` runs with the updated rule and produces new outputs and digests.
7. `other_project_unaffected` — `billing-portal` keeps its original rule after the `support-portal` revision.
8. `simulated_provider_only` — Only the in-process simulated callback was invoked.

## Next Steps

- Run the scripted support-form workflow demo: `python3 -m agency demo`
- Preview a team plan offline: `python3 -m agency.team 'Add a form hint' --team build`
- Return to the [Quickstart](quickstart.md) to verify tool availability with `python3 -m agency.doctor`, sign in to a live provider CLI, and run live mode.
