# Agency 1.0.0 Release Guide

This guide defines the repeatable offline acceptance workflow, capability boundaries, and explicit limits for Agency `1.0.0`, evaluated from a source checkout. To install it as a plugin, see the [Plugin guide](plugins.md). It is not a publication or general-availability announcement.

## Repeatable Offline Acceptance (Clean Checkout)

Agency `1.0.0` is intended to be evaluated directly from a clean source checkout. The stdlib-only core needs only Python 3.10+ and its standard library, with no third-party Python packages; basic local runs need no accounts, browser, Git, provider CLIs, or external network access.

### Test prerequisites

The test suite needs more than the runtime does:

- **Git 2.28 or newer**, for `git init -b`. Some tests that need Git skip when it is absent; others fail.
- **A POSIX system** for the permission, symlink and executable fixtures. Automated checks are run on Linux.
- **Loopback networking**, for the real sandbox and browser tests. The local receiver tests run `agency.remote --receive` as a subprocess over standard input and output, with no socket.
- **Sandbox (optional)**: real isolation tests need Linux, [bubblewrap and the other isolation requirements](isolation.md#requirements). They skip where the sandbox is unavailable.
- **Browser (optional)**: real browser tests need Chrome or Chromium (see below) and run only with `AGENCY_TEST_BROWSER=1`.

From the repository root (`-B` stops that Python process writing `__pycache__`):

```bash
python3 -B -m agency.doctor
python3 -B -m agency.tutorial
python3 -B -m agency demo
python3 -B -m agency run examples/card.json
python3 -B -m examples.csv_rows
python3 -B -m unittest discover -s tests
```

`-B` does not carry over to child processes, and some tests start children that can still write `__pycache__` into the source tree. Setting `PYTHONDONTWRITEBYTECODE=1` does not reach children given a replacement environment. If the checkout must stay clean, run the commands in a disposable copy of it.

Separately from the stdlib-only core, on a Linux host with a trusted Chrome or Chromium binary that supports headless mode and DevTools pipes, with its browser sandbox working, you can also run the optional loopback browser walkthrough and browser tests (see [browser requirements](../SHOWCASE.md#requirements-and-boundaries)):

```bash
report_root="$(mktemp -d)"
python3 -B -m agency showcase --out "$report_root/form-report"
echo "$report_root/form-report/index.html"
AGENCY_TEST_BROWSER=1 python3 -B -m unittest discover -s tests
```

The report is written outside the checkout, to a new temporary directory. Remove that directory when you have finished with the report.

## Verification Scope

- **Automated checks**: Repository tests run on Linux with simulated services only (in-process callbacks, temporary SQLite databases, fixture `ssh`/`gh` stand-ins, and subprocess receivers fed over standard input and output). The loopback HTTP receiver belongs to the browser walkthrough: a real browser submits to it only in the walkthrough and the opt-in browser tests. Automated tests do not contact live model providers, Slack, GitHub, or remote SSH hosts.
- **Not covered**: Simulated checks are not evidence of compatibility with live services or of behavior in your environment.
- **What a pass means**: Report skipped tests alongside the result. A skipped sandbox or browser test is not evidence that the feature works. A passing run covers only the host and tool versions used; it does not establish support for every Python 3.10+ or Git 2.28+ version, security against hostile code, or release approval.

## Supported vs Optional Capabilities

The module names below are examples, not a complete inventory. See the [Architecture Map](architecture.md) for more modules, their tests and boundaries. Basic local runs need only the stdlib-only core; optional showcase, Git/GitHub, provider, and distributed flows require extra local tools at run time.

- **Supported offline core (stdlib-only)**: Basic local runs using the local parallel DAG coordinator (`agency`, `agency.engine`), environment diagnostics (`agency.doctor`), guided offline tutorial (`agency.tutorial`), offline team prompt previews (`agency.team`), and private (`0600`) local SQLite project memory and restart-safe checkpoints (`agency.memory`, `agency.journal`).
- **Optional Chrome/Chromium showcase**: The loopback browser walkthrough (`agency.showcase`) is separate from the stdlib-only core and requires Linux, loopback networking, and a trusted Chrome or Chromium binary.
- **Included skill guides**: [`project-kickoff`](../skills/project-kickoff/SKILL.md), [`agent-spec-writer`](../skills/agent-spec-writer/SKILL.md), [`prove-checks-both-ways`](../skills/prove-checks-both-ways/SKILL.md), and [`delivery-verification`](../skills/delivery-verification/SKILL.md). They are advisory text, available from a source checkout. The Agency toolkit loads them only when a catalog names them; an [installed plugin](plugins.md) also lists them as skills for Claude Code or Codex.
- **Basic operator-approved corrections**: A reviewed reply is recorded only with separate digest approval, using operator-written fields, and applies only when selected by revision ([Corrections guide](corrections.md)). No automatic rule learning.
- **Optional Git, provider, and distributed flows**: Separate from basic local runs, these optional modules require local tools (`git`, `gh`, `ssh`, or signed-in provider CLIs) and command-specific consent flags (except read-only `agency.landing`, which queries the named repository's remote on invocation without a consent flag): live text prompt teams (`agency.team` with `--live --approve` and local provider CLIs), reviewed single-file patch generation, gated pull requests, and read-only remote branch verification (`agency.develop`, `agency.pull`, `agency.landing`), plus distributed building blocks for slot claims, OpenSSH remote prompts, Slack notifications/reads, and split review-then-send dispatch (`agency.capacity`, `agency.remote`, `agency.chat`, `agency.inbox`, `agency.dispatch`). The developer chooses which pre-configured hosts to use.

## Releasing a New Version

The plugin and the toolkit share one version number. Claude Code users get an update only when it changes, so every release must raise it. Change it in all of these places:

1. `pyproject.toml`
2. `agency/__init__.py`: `__version__` and the first line of the description at the top
3. `.claude-plugin/plugin.json`
4. `.codex-plugin/plugin.json`
5. `PRODUCT_VERSION` in `tests/test_product_version.py`
6. The version written in this guide and other documentation

Then run the tests. Run the [install proof](plugins.md#rerun-the-install-proof) for both programs.

## Distribution and Registry Scope

Agency `1.0.0` is run from a source checkout or from an installed [plugin](plugins.md), which is a copy of this repository. It is not published to PyPI or any other package registry, no publication is promised, and no long-term compatibility guarantee is implied.

## Evidence Requirements Before Enabling Integrations

Before enabling any optional live provider, OpenSSH, Git/PR, or Slack module:

1. Pass the offline acceptance commands above from a clean checkout.
2. Run `python3 -m agency.doctor` and confirm local tooling and permissions match your target environment.
3. Review generated offline previews, input-binding approval digests (which bind reviewed inputs rather than acting as a secret, proof of identity, or single-use token), and local SQLite receipts before passing any command-specific operator consent flag.
4. When an external call returns an unknown outcome, verify the remote state manually before resolving a held run; Agency does not retry uncertain external operations automatically.

## Explicit Limits

- Preview commands run offline.
- **External actions** (live model calls, SSH probes and prompts, Slack reads and sends, and branch pushes or pull requests) require command-specific explicit operator consent flags. The exception is the read-only branch verification command (`agency.landing`), which queries the named repository's remote directly on invocation without a consent flag.
- **Local memory and ledger writes** are not all flag-gated. `agency.memory` `remember`, `correct` and `resolve`, `agency.capacity` `claim` and `release`, and `agency.watch dismiss` write to the named local database when invoked, without an approval flag. `agency.steering record` requires `--approve`. Consent to a local write does not authorize an external action.
- Optional network modules accept only non-sensitive text. Trusted local Git/SSH tooling and signed-in provider CLIs may use their existing local credentials within their approved workflows.
- Registered Python worker callbacks and optional local CLI integrations run with your user privileges and local environment; Agency provides no OS sandbox, process isolation, or hard callback timeout for them. The optional [`agency.isolation`](isolation.md) sandbox covers only the acceptance test process and does not guarantee safety against hostile code.
- Agency does not provide automatic merge, automatic rule learning, unattended background supervision, cloud worker provisioning, production IAM/access controls, or deployment activation.
