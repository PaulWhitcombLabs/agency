# Operator Corrections and Supervised Steering

`agency.steering` stores scoped, operator-approved behavior corrections in a private (`0600`) local SQLite file, and `agency.adapt` binds explicitly selected rule revisions into a supervised team run (`agency.supervise`).

Together, they let an operator record a durable correction once, preview an approval digest bound to the exact selected rule revisions, and enforce those rules on a specific role in subsequent runs without modifying any model weights or automatically learning from model output.

## CLI vs. Library

`agency.steering` and `agency.adapt` both provide a CLI and a Python library API, with one important difference for execution:

| Step | CLI (`python3 -m ...`) | Python library (`from agency import ...`) |
| --- | --- | --- |
| Record a rule | `python3 -m agency.steering record ... --approve` | `steering.record(..., approve=True)` |
| Preview matching active rules | `python3 -m agency.steering preview ...` | `steering.select(db, project, role, request)` |
| Check a single output | `python3 -m agency.steering verify ...` | `steering.verify(rules, output)` |
| Inspect revision history | `python3 -m agency.steering history ...` | `steering.history(db, project, role, ...)` |
| Preview a team run + digest (offline) | `python3 -m agency.adapt preview SPEC ...` | `adapt.preview(spec, steering_db=..., rules=..., run_id=...)` |
| Execute a team run | `python3 -m agency.adapt run SPEC ... --approve DIGEST` (dispatches to configured providers) | `adapt.run(spec, ..., approval=digest, runner=...)` (accepts a custom Python `runner` for offline or deterministic runs) |

* **CLI `adapt run`** calls `supervise` with `runner=None`, which dispatches to configured local or remote providers.
* **Library `adapt.run`** accepts `runner: Callable[[str, str, str, str, int], str] | None = None`, making it runnable completely offline with a deterministic Python callable.

## Runnable Offline Example (Python Library)

The following self-contained script uses only the Python 3.10+ standard library and runs completely offline from the repository root:

1. Runs a supervised `build` team with no steering rules.
2. Records an operator-approved steering rule for the `planner` role (`approve=True`).
3. Previews and runs a second team with that exact revision selected, showing that only `planner` receives the policy instruction and that `supervise` enforces the required and forbidden literals before downstream roles start.
4. Demonstrates both ways a stale approval fails closed.

```python
import tempfile
from pathlib import Path

from agency import adapt, steering
from agency.adapt import AdaptError
from agency.supervise import SuperviseError

ROLES = ["planner", "builder", "tester", "reviewer"]

SPEC = {
    "request": "Update the blank Message hint on the support form",
    "project": "support-form",
    "team": "build",
    "routes": [
        {
            "provider": "local-sim",
            "host": "local",
            "roles": ROLES,
            "slots": 4,
            "used": 0,
            "available": True,
            "cost": 0,
        }
    ],
    "entries": [],
}


class DemoRunner:
    """Offline runner that follows policy instructions when present in the prompt."""

    def __init__(self) -> None:
        self.prompts: dict[str, str] = {}

    def __call__(
        self, role: str, provider: str, host: str, prompt: str, timeout: int
    ) -> str:
        self.prompts[role] = prompt
        if adapt.STEERING_HEADER in prompt:
            return f"{role}: place hint beside Message field"
        return f"{role}: place hint at top of form"


with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    steering_db = tmp / "steering.sqlite3"

    # 1. Baseline run with no steering rules selected.
    base_preview = adapt.preview(
        SPEC, steering_db=steering_db, rules={}, run_id="run-1"
    )
    base_runner = DemoRunner()
    base_result = adapt.run(
        SPEC,
        steering_db=steering_db,
        rules={},
        run_id="run-1",
        approval=base_preview["digest"],
        state=tmp / "run-1-state.json",
        capacity_db=tmp / "run-1-cap.sqlite3",
        runner=base_runner,
        show_output=True,
    )
    print("Baseline planner output:", base_result["roles"]["planner"]["output"])

    # 2. Record durable operator feedback for the planner role.
    rev_v1 = steering.record(
        steering_db,
        project="support-form",
        role="planner",
        trigger="Message hint",
        instruction="Place the blank hint beside the Message field, not at the top.",
        required=["beside Message"],
        forbidden=["top of form"],
        reason="Keep validation feedback next to the field that needs attention.",
        approve=True,
    )
    print("Recorded revision:", rev_v1)

    # 3. Preview and run with the exact revision selected for planner.
    steered_preview = adapt.preview(
        SPEC,
        steering_db=steering_db,
        rules={"planner": [rev_v1]},
        run_id="run-2",
    )
    assert steered_preview["digest"] != base_preview["digest"]

    steered_runner = DemoRunner()
    steered_result = adapt.run(
        SPEC,
        steering_db=steering_db,
        rules={"planner": [rev_v1]},
        run_id="run-2",
        approval=steered_preview["digest"],
        state=tmp / "run-2-state.json",
        capacity_db=tmp / "run-2-cap.sqlite3",
        runner=steered_runner,
        show_output=True,
    )
    print("Steered planner output:", steered_result["roles"]["planner"]["output"])
    assert adapt.STEERING_HEADER in steered_runner.prompts["planner"]
    assert adapt.STEERING_HEADER not in steered_runner.prompts["builder"]

    # 4a. Stale approval (digest mismatch): passing run-1's digest with rules fails closed.
    try:
        adapt.run(
            SPEC,
            steering_db=steering_db,
            rules={"planner": [rev_v1]},
            run_id="run-2",
            approval=base_preview["digest"],
            state=tmp / "run-3-state.json",
            capacity_db=tmp / "run-3-cap.sqlite3",
            runner=DemoRunner(),
        )
    except SuperviseError as exc:
        print("Stale digest rejected:", exc)

    # 4b. Stale approval (superseded rule): recording v2 deactivates v1.
    rev_v2 = steering.record(
        steering_db,
        project="support-form",
        role="planner",
        trigger="Message hint",
        instruction="Place the blank hint beside Message and preserve sign-in.",
        required=["beside Message", "sign-in"],
        forbidden=["top of form"],
        reason="Also require explicit sign-in preservation.",
        approve=True,
    )
    print("Superseded by:", rev_v2)

    try:
        adapt.run(
            SPEC,
            steering_db=steering_db,
            rules={"planner": [rev_v1]},
            run_id="run-4",
            approval=steered_preview["digest"],
            state=tmp / "run-4-state.json",
            capacity_db=tmp / "run-4-cap.sqlite3",
            runner=DemoRunner(),
        )
    except AdaptError as exc:
        print("Superseded revision rejected:", exc)
```

## Equivalent CLI Walkthrough (Offline Preview + Verification)

Run these commands in one POSIX shell from the repository root. None contacts a provider. They assume `./steering-demo` does not exist yet; revision IDs and run state from an earlier walkthrough would not match.

### 1. Create the demo directory and `spec.json`

`local-sim` is a placeholder provider for offline use only.

```sh
mkdir -m 0700 ./steering-demo
cat > ./steering-demo/spec.json <<'EOF'
{
  "request": "Update the blank Message hint on the support form",
  "project": "support-form",
  "team": "build",
  "routes": [
    {
      "provider": "local-sim",
      "host": "local",
      "roles": ["planner", "builder", "tester", "reviewer"],
      "slots": 4,
      "used": 0,
      "available": true,
      "cost": 0
    }
  ],
  "entries": []
}
EOF
```

### 2. Record an operator-approved rule

`--approve` is required; omitting it fails with exit code `2` (`Error: operation not permitted.`). At least one `--required` or `--forbidden` fragment is required.

```sh
python3 -m agency.steering record \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner \
  --trigger "Message hint" \
  --instruction "Place the blank hint beside the Message field, not at the top." \
  --required "beside Message" \
  --forbidden "top of form" \
  --reason "Keep validation feedback next to the field that needs attention." \
  --approve
```

This prints the revision ID (for example, `rev-000001-v1`).

### 3. Inspect matching active rules, verify a candidate output, and view history

```sh
python3 -m agency.steering preview \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner \
  --request "Update the blank Message hint on the support form"

python3 -m agency.steering verify \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner \
  --request "Update the blank Message hint on the support form" \
  --output "planner: place hint beside Message field"

python3 -m agency.steering history \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner
```

`verify` prints `PASS` (exit `0`) or `FAIL` (exit `1`). It also prints `PASS` when no rule matches, so check that `preview` lists the expected revision first.

### 4. Preview a supervised run with the selected revision

Pass one or more `--rule ROLE=REVISION_ID` flags:

```sh
python3 -m agency.adapt preview ./steering-demo/spec.json \
  --run-id hint-v1 \
  --steering-db ./steering-demo/steering.sqlite3 \
  --rule planner=rev-000001-v1
```

The JSON output includes `"digest"` (bound to the assembled team, `run_id`, `timeout`, and exact selected rules) and `"steering"` (with `"selection_digest"` and the resolved rule fields).

### 5. Supersede an incorrect rule

Suppose review shows that the hint belongs below the field, so the first rule is wrong. Record a replacement with the same `--project`, `--role`, and `--trigger`:

```sh
python3 -m agency.steering record \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner \
  --trigger "Message hint" \
  --instruction "Place the blank hint below the Message field." \
  --required "below Message" \
  --forbidden "beside Message" \
  --reason "The earlier placement was wrong." \
  --approve

python3 -m agency.steering history \
  --db ./steering-demo/steering.sqlite3 \
  --project support-form \
  --role planner
```

`record` prints `rev-000002-v2`. History keeps both revisions, with `rev-000001-v1` now `"active": false`. Selecting the old ID, as in step 4, now fails with exit code `2`.

### 6. Approve and verify the next scoped run

Preview the replacement under a new run ID:

```sh
python3 -m agency.adapt preview ./steering-demo/spec.json \
  --run-id hint-v2 \
  --steering-db ./steering-demo/steering.sqlite3 \
  --rule planner=rev-000002-v2
```

Review the output. To approve it, set `DIGEST` to its `"digest"` value, then run it with a stand-in runner. This exercises approval, prompt scoping, and output checks, not a real model's behavior.

```sh
DIGEST='<DIGEST_FROM_PREVIEW>'

python3 - "$DIGEST" <<'EOF'
import contextlib
import io
import json
import sys

from agency import adapt

prompts = {}


def runner(role, provider, host, prompt, timeout):
    prompts[role] = prompt
    if role == "planner":
        return "planner: place hint below Message field"
    return f"{role} finished"


captured = io.StringIO()
with contextlib.redirect_stdout(captured):
    code = adapt.main(
        [
            "run", "./steering-demo/spec.json",
            "--run-id", "hint-v2",
            "--steering-db", "./steering-demo/steering.sqlite3",
            "--rule", "planner=rev-000002-v2",
            "--approve", sys.argv[1],
            "--state", "./steering-demo/hint-v2-state.json",
            "--capacity-db", "./steering-demo/capacity.sqlite3",
            "--show-output",
        ],
        runner=runner,
    )
if code != 0:
    raise SystemExit(code)

result = json.loads(captured.getvalue())
assert result["status"] == "completed", result
assert "rev-000002-v2" in prompts["planner"]
assert all("rev-000002-v2" not in prompts[r] for r in ("builder", "tester", "reviewer"))
print("Verified:", result["roles"]["planner"]["output"])
EOF
```

Expect `Verified: planner: place hint below Message field`.

#### Switching to a real provider

The stand-in run proves nothing about a real provider, and its approval does not carry over.

> **Warning:** Do not use `adapt run` on the CLI with the `local-sim` route. An approved run can exit `0` with `"status": "held"`, leaving `planner` `"unknown"` with `"claim_held": true`. That claim occupies a slot until you [recover it](#recovering-a-held-adapted-run).

For a `"host": "local"` route, this CLI can use these providers on a POSIX system:

* `claude`: the `claude` executable must be on `PATH`.
* `neon`: the `agy` executable must be on `PATH`, and `AGENCY_NEON_MODEL` must be set to a supported Neon model ID.

Set up the provider's own sign-in first; API key variables are not passed to it. A preview does not check any of this. Remote routes need a specific SSH alias and separate setup on that host.

Replace the `local-sim` route in `spec.json`, then use:

* **A new run ID** (`hint-v2-real` below).
* **A new `--state` path.** Do not reuse `hint-v2-state.json` or its companion `hint-v2-state.json.queue.db`.
* **A new digest** from previewing the edited spec with that run ID. If you pass `--timeout`, use the same value for `preview` and `run`.
* **A deliberately chosen `--capacity-db`.** The command below keeps `./steering-demo/capacity.sqlite3`, so claims still active there continue to count. A new ledger cannot see those claims or earlier run ID bindings. If the spec sets `usage_db`, it must name the same file as `--capacity-db`.

A route's freshness window is its optional `readiness` object, with exactly `observed_at` and `expires_at` (non-negative integer Unix seconds, `expires_at >= observed_at`). The route is eligible only while `observed_at <= now <= expires_at`. Without `readiness`, this check does not apply. Do not copy old values or extend `expires_at` by hand; obtain current evidence (see [readiness](readiness.md)). Changing either value can change the digest, so preview again. If the spec uses `pools`, those have [separate checks](assembly.md).

```sh
python3 -m agency.adapt preview ./steering-demo/spec.json \
  --run-id hint-v2-real \
  --steering-db ./steering-demo/steering.sqlite3 \
  --rule planner=rev-000002-v2
```

Review the output, set `DIGEST` to its new `"digest"` value, then run. This command contacts the provider.

```sh
DIGEST='<DIGEST_FROM_REAL_PREVIEW>'

python3 -m agency.adapt run ./steering-demo/spec.json \
  --run-id hint-v2-real \
  --steering-db ./steering-demo/steering.sqlite3 \
  --rule planner=rev-000002-v2 \
  --approve "$DIGEST" \
  --state ./steering-demo/hint-v2-real-state.json \
  --capacity-db ./steering-demo/capacity.sqlite3 \
  --show-output
```

Validation and approval errors print `{"error": "..."}` to stderr and exit with code `2`. A role that fails a rule during a run is different: the command can exit `0`, so check that `"status"` is `"completed"`.

#### Recovering a held adapted run

`agency.adapt` has no recovery command. Use `agency.supervise --recover` with the held run's own `--run-id`, `--state`, `--capacity-db` and approval digest.

First verify on the host and provider that the role's work is no longer running, and review what it did. A held status alone does not show this.

Only then invoke `python3 -m agency.supervise` with the spec path (the parser requires it) and these flags. For the `planner` role of `hint-v2-real`:

* `--run-id hint-v2-real`
* `--state ./steering-demo/hint-v2-real-state.json`
* `--capacity-db ./steering-demo/capacity.sqlite3`
* `--approve` with the `"digest"` from that run's output
* `--recover planner`
* `--evidence` with a description of what you actually verified
* `--confirm`, which states that you completed this review

Repeat for each `"unknown"` role; `"blocked"` roles hold no claim from this run. Recovery releases the claim and marks the role `recovered_failed`; it does not retry or complete it. To try again, use a new run ID, state path, preview and digest. Do not delete the state or ledger files to free a slot. See [manual recovery](supervision.md#step-3-unknown-holds-and-manual-recovery).

## How Stale Approvals Fail

`agency.adapt` and `agency.supervise` fail closed before dispatching any worker or writing run state when an approval no longer matches the live run inputs or active rule set:

1. **Missing approval (`AdaptError`)**: calling `adapt.run(..., approval=None)` raises `AdaptError("an approval digest from preview is required to run")`. On the CLI, `--approve` is a required argument for `run`.
2. **Changed rule selection or spec (`SuperviseError`)**: `adapt.preview` translates the selected rules into `supervise`'s declarative `rules` mapping (`instructions`, `revisions`, `required`, `forbidden`) and hashes them into the canonical SHA-256 `digest`. Reusing an older digest after adding, removing, or changing any selected rule, `run_id`, `timeout`, or spec field fails with `SuperviseError`.
3. **Superseded revision (`AdaptError`)**: recording a new revision in `agency.steering` for the same `(project, role, trigger)` (case-insensitive) marks the previous revision inactive (`active = 0`). If `adapt.run` is called with the older revision ID and its old preview digest, `_resolve` checks live active matches via `steering.select` and fails with `AdaptError("selected rule is not an active match for this project, role and request")`.
4. **Non-compliant role output (`PolicyViolationError` / failed role)**: during execution, `supervise` checks the role's output against `required` and `forbidden` literals before marking that role done. If a role violates a selected rule, downstream roles that depend on it do not start from the non-compliant output.

## Limitations

* **No automatic learning or selection**: `agency.adapt` never records, edits, or retires rules, and never auto-applies rules from the store. Every revision requires explicit operator approval (`--approve` / `approve=True`) and explicit per-role selection (`--rule ROLE=REVISION_ID` / `rules={role: [rev_id]}`).
* **Literal substring matching only**: `required` and `forbidden` checks are case-insensitive (`casefold()`) literal substring checks, not semantic verification, regex matching, or code/test execution. A role can include a required phrase while still producing semantically incorrect work.
* **Trigger matching is substring or wildcard**: `steering.select` matches active rules for `(project, role)` when `trigger == "*"` or `trigger.casefold() in request.casefold()`, returning explicit matches before wildcards up to `MAX_ACTIVE_RULES` (`50`).
* **No standalone delete or deactivate command**: `agency.steering` only supersedes a rule when a newer revision is recorded for the same `(project, role, trigger)`. To stop applying a rule in a run, omit it from `--rule` / `rules=`.
* **Storage and size bounds**: Rules are stored in a local private (`0600`) regular SQLite file (symlinks are rejected). Limits enforced in `agency/steering.py`: `MAX_SCOPE_LEN = 128`, `MAX_TEXT_LEN = 2000`, `MAX_FRAGMENTS = 32`, `MAX_FRAGMENT_LEN = 256`, `MAX_ACTIVE_RULES = 50`, `MAX_HISTORY_LIMIT = 200`, and `MAX_REVISIONS_PER_SCOPE = 500`. Conflicting `required` and `forbidden` fragments (within a rule or across active rules for the same `(project, role)`) are rejected.
* **No OS sandbox for custom runners**: Passing a custom Python `runner=` to `adapt.run` executes in the current Python process with the caller's privileges.
