# Agency Quickstart

`agency-orchestrator` 1.0.0 is a Python 3.10+ standard-library-only package with no runtime dependencies. It is run from a source checkout or from an installed [Claude Code or Codex plugin](plugins.md), with no PyPI package and no long-term compatibility guarantee; see the [Release Guide](release.md) for its limits.

For a step-by-step offline walkthrough of project memory, team previews, checkpoint replay, and memory revisions, see the [Offline Tutorial](tutorial.md).

## Platforms and Testing Scope

- **Native POSIX worker hosts (Linux and macOS)**: Optional native worker and Git/provider execution (`live`, `develop`, and `showcase`) requires a POSIX environment with POSIX process groups; `showcase` is the optional Chrome/Chromium browser walkthrough (tested on Linux), separate from the stdlib-only core. Subprocess handling supports Python 3.10+ via a standard `wait` fallback when `os.waitid` (`P_PID`, `WNOWAIT`) is unavailable.
- **Phone and PC clients (including Windows)**: Phone and non-POSIX PC clients are separate from native POSIX worker hosts and are not supported as native worker hosts. Basic local runs using the stdlib-only core (`demo`, `tutorial`, `doctor`, and offline team previews) run anywhere Python 3.10+ is available without Git, provider CLIs, or a browser.
- **Testing scope**: The automated checks run on Linux with simulated services.

## Prerequisites

- **Python (stdlib-only core)**: Python 3.10 or newer (`python3`). Basic local runs (`doctor`, `tutorial`, `demo`, `run`, and offline team previews) need only Python's standard library and none of the optional tools below.
- **Optional local tools** (separate from the stdlib-only core; needed only for optional Git/GitHub or browser flows):
  - `git` on `PATH` for optional Git workflows (`develop`, `pull`, and read-only `landing`, which queries the named repository's remote on invocation without a consent flag).
  - `gh` (GitHub CLI) on `PATH` and signed in for optional gated pull requests (`pull`).
  - Chrome or Chromium (`google-chrome`, `chromium`, or `chromium-browser`) on `PATH`, or passed via `--browser`, for the optional `showcase` browser walkthrough (Linux).
- **Optional live provider CLIs (required only for `--live --approve`)**:
  - `agy` on `PATH` for `--provider neon`, or
  - `claude` on `PATH` for `--provider claude`.
  - **Provider sign-in prerequisites**: Install the chosen provider CLI locally and complete its sign-in flow before running live mode. Live mode uses your local CLI session and account, and may consume quota or incur usage.
  - **Optional callback**: Programmatic callers can supply an in-process callback instead of invoking a built-in live CLI provider.
  - Only `neon` and `claude` are built-in CLI providers.

## Run from the Source Checkout (No Install)

The core package needs only the standard library at runtime. From the root of a source checkout, run it with Python 3.10+; no virtual environment, `pip`, or build tools are needed:

```bash
python3 -m agency.doctor
```

## Optional: Install into a Virtual Environment

Install only if you need to import `agency` from outside the checkout. Use a virtual environment rather than installing into the system Python.

Building the package requires build tools even though running it does not. By default, `pip` creates a separate build environment and tries to download those tools, which fails without access to a package index. An offline build therefore needs these in the virtual environment beforehand:

- `pip`. Creating the environment with `python3 -m venv` requires the `venv` and `ensurepip` modules, which some operating systems package separately.
- `setuptools` 70.1 or newer. Versions from 61.0 up to 70.1 also work if the `wheel` package is installed.

A new virtual environment may contain an older `setuptools` or none at all. To supply it offline, first place compatible wheel files for `setuptools` (and any of its requirements) in a local directory, for example by downloading them on a connected machine.

From the checkout root, replacing `/path/to/wheels` with that directory:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-index --find-links /path/to/wheels "setuptools>=70.1"
.venv/bin/python -m pip install --no-index --no-build-isolation .
```

Then run commands with the environment's interpreter, for example from another directory:

```bash
/path/to/checkout/.venv/bin/python -m agency.doctor
```

The install is a copy, so reinstall after changing the source. Editable installs (`pip install -e .`) are not documented as supported: the declared minimum, `setuptools` 61.0, cannot perform them for this `pyproject.toml`-only project.

## Verify Your Setup (`python3 -m agency.doctor`)

Run the offline, read-only readiness check before using live or repository features:

```bash
python3 -m agency.doctor
```

Useful flags:
- `--json`: Emit the full diagnostic report as JSON.
- `--strict`: Exit with code `1` if any optional feature is not `ready`.

What `doctor` checks:
- Python version (minimum 3.10), OS family (`POSIX` vs `non-POSIX`), and `PATH` availability for `git`, `gh`, `agy`, `claude`, and Chrome/Chromium.
- Per-feature status (`ready`, `limited`, or `unavailable`) for `offline`, `live`, `develop`, `pull`, `landing`, and `showcase`.
- **Scope**: `PATH` lookup only. No tool is executed; provider sign-in, GitHub CLI sign-in, network access, and repository state are not checked.

Exit codes for `python3 -m agency.doctor`:
- `0`: Core runtime is ready (and all features are ready when `--strict` is set).
- `1`: `--strict` was passed and at least one optional feature is `limited` or `unavailable`.
- `2`: Unusable environment.

Python older than 3.10 is not supported. No `doctor` exit code is guaranteed on an unsupported interpreter.

## Offline Walkthroughs

### Guided Offline Tutorial (`python3 -m agency.tutorial`)

Run the self-contained tutorial covering project memory, offline previews, checkpoint replay, and memory revisions with a simulated in-process provider:

```bash
python3 -m agency.tutorial
```

See the [Offline Tutorial](tutorial.md) for a step-by-step explanation of the output and verification checks.

### Scripted Support-Form Demo (`python3 -m agency demo`)

Run the scripted offline support-form demo without a browser, accounts, or network access:

```bash
python3 -m agency demo
```

Add `--json` to print the full trace.

What this demo does:
- Runs a local scripted workflow where a fictional support form is missing its field list: the builder pauses while sign-in and copy tasks proceed, then a fresh run finishes once `Message` is supplied.
- Scheduling, permission checks, and artifact passing run locally in Python; worker replies, chat recovery, and delivery are simulated.
- Exit codes for `python3 -m agency`: `0` complete, `1` paused/denied/failed, `2` malformed plan or command.

## Team CLI (`python3 -m agency.team`)

### List Available Teams

```bash
python3 -m agency.team --list
```

### Offline Preview

Preview the planned team tasks and disclosure without making any live provider calls:

```bash
python3 -m agency.team 'Add a form hint' --team build
```

If you pass `--live` without `--approve`, the command refuses execution and exits with code `2` without calling any provider.

### Live Mode (Non-Sensitive Text Only)

To send approved, non-sensitive text prompts to a built-in live provider (`neon` or `claude`), pass both `--live` and `--approve`.

The `neon` provider, which is also the default when `--provider` is omitted, has no default model. Before a live `neon` run, set `AGENCY_NEON_MODEL` to a Neon model that you, the operator, have configured, on the machine that runs `agy`:

```bash
export AGENCY_NEON_MODEL=gemini-4-neon-high
```

`gemini-4-neon-high` is an ID listed by the `agy` CLI; use one that your own installation lists. If the variable is missing or is not a Neon model ID, Agency refuses before starting `agy`. In `agency.team`, the affected tasks report only `Task execution failed.` and the command exits `1`. For an SSH host, see [Neon model on the execution host](remote-work.md#neon-model-on-the-execution-host). The value is a model ID, never a key or token. Approving a run does not prove which model served it. See [Choose the Neon model](readiness.md#choose-the-neon-model) for the accepted format.

The default per-task timeout is **90 seconds** (valid range: `1` to `600`). Use `--timeout` to adjust it—for example, `--timeout 240` for 240 seconds:

```bash
python3 -m agency.team 'Add a form hint' --team build --live --approve --provider neon --timeout 240
```

```bash
python3 -m agency.team 'Add a form hint' --team build --live --approve --provider claude --timeout 240
```

### Exit Codes (`python3 -m agency.team`)

- `0`: Offline preview succeeded (`"preview"`), all live tasks completed (`"completed"`), or `--list` succeeded.
- `1`: Live run finished with partial or failed tasks (`"partial"` or `"failed"`).
- `2`: Missing/invalid arguments or configuration, or `--live` passed without `--approve` (`"refused"`).

## Skill Guides

Four written guides are included in the source checkout:

- [`project-kickoff`](../skills/project-kickoff/SKILL.md)
- [`agent-spec-writer`](../skills/agent-spec-writer/SKILL.md)
- [`prove-checks-both-ways`](../skills/prove-checks-both-ways/SKILL.md)
- [`delivery-verification`](../skills/delivery-verification/SKILL.md)

The Agency toolkit never loads them by itself: a catalog must name each one you want. An [installed plugin](plugins.md) does list them as skills for Claude Code or Codex. Guides are advisory text and grant no capabilities.

## Verification and Troubleshooting

| Symptom | Likely Cause | Next Step |
| --- | --- | --- |
| `agency.doctor` fails to run or reports an unusable environment | Active `python3` may be older than 3.10, which is not supported | Switch to Python 3.10+ and re-run `python3 -m agency.doctor`. |
| `live`, `develop`, or `showcase` is `unavailable` (`needs: a POSIX system`) | Running on a non-POSIX client (such as Windows) | Use offline commands locally, or run native workers on a POSIX host (Linux or macOS). |
| `develop` is `limited` | Only one provider CLI (`agy` or `claude`) is on `PATH` | Install a second provider CLI for independent review, or pass `--replacement` to use one provider. |
| `showcase` is `limited` | No Chrome/Chromium binary found on `PATH` | Install Chrome or Chromium on `PATH`, or pass `--browser` with the executable path. |
| `doctor` shows `live: ready`, but `--live --approve` fails | Provider CLI is not signed in, lacks quota, or cannot reach the network | `doctor` only checks `PATH`. Verify the CLI is signed in and working directly, then retry. |
| `agency.team --live` exits `2` (`"refused"`) | `--approve` was omitted | Add `--approve` to explicitly authorize live provider calls. |

## Safety, Privacy, and Limits

- **No OS sandbox—trusted CLI only**: Tool restrictions are requested via CLI flags (such as `agy --settings` and `claude --tools ""`), not enforced by an OS sandbox. The child process runs as your current user with process hygiene (an empty temporary working directory, an allow-listed environment, its own process group, and bounded I/O), not isolation. There is no guarantee a CLI or tool cannot modify local files; use only trusted, locally installed `agy` or `claude` binaries.
- **Non-sensitive text prompts only**: Only send synthetic, non-sensitive text. Never include credentials, API keys, tokens, secrets, or personal/private data in requests or examples.
- **Dependency outputs are forwarded**: Downstream tasks in a team receive earlier tasks' outputs as untrusted data inside their prompts.
- **OS process visibility**: Your request is passed via CLI `argv` to `python3 -m agency.team`, and for `neon` (`agy`) the full prompt is passed in the child process argument list (`argv`), where it may be visible to other local processes or users via OS process listings.
- **Provider retention**: Prompts and forwarded dependency outputs are sent to the selected provider, where provider-side logging or retention may apply under your account terms.
- **Remote branch verification queries remotes on invocation**: Unlike approval-gated live or mutating commands, the optional read-only `agency.landing` command queries the named repository's remote on invocation without a consent flag.
