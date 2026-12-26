# Agency

Agency is a Python toolkit for coordinating multi-step agent plans on your own machine. Plans declare their inputs, guides and dependencies. Independent tasks run in parallel within a slot limit, and each run produces a trace you can inspect.

The core runs offline on Python 3.10+ with only the standard library; basic local runs need no browser, Git, provider CLIs or network access. The Linux Chrome/Chromium browser walkthrough and integrations for model providers, Git/GitHub, remote hosts and Slack are optional. You choose the hosts and approve gated actions. Local ledger and memory commands write when invoked, and read-only branch verification (`agency.landing`) queries the named repository's remote on invocation.

## Install as a plugin

You can add Agency to Claude Code or Codex as a plugin. Your assistant can then use Agency's skills and run its toolkit from any folder, and you do not need a copy of this repository.

You get five skills (written instructions your assistant can follow):

- `project-kickoff`: agree on scope, limits and checks before work starts.
- `agent-spec-writer`: write clear roles and task descriptions for agents.
- `prove-checks-both-ways`: show that a test passes on good input and fails on bad input.
- `delivery-verification`: confirm that finished work really is on the intended remote branch.
- `run-agency`: run the Python toolkit that comes with the plugin.

You need Python 3.10 or newer (as `python3`), Git, and Claude Code or Codex.

Installing runs none of Agency's code and adds no hooks (commands that start by themselves). During install, the only network use is Claude Code or Codex fetching this repository. The [plugin guide](docs/plugins.md) covers approval rules, versions, name clashes and troubleshooting.

Tested on Linux. Windows and macOS are untested.

### Claude Code

Run these two commands in your terminal. The first adds this repository as a marketplace (a plugin catalog). The second installs the plugin from it. Both are named `agency-toolkit`, so the name appears twice.

```bash
claude plugin marketplace add PaulWhitcombLabs/agency
claude plugin install agency-toolkit@agency-toolkit
```

- **Check that it installed:** `claude plugin list` shows `agency-toolkit@agency-toolkit` as enabled.
- **Start using it:** start a new session. In a session that is already open, run `/reload-plugins`.
- **Try it:** ask "Run the Agency doctor" (a check of what works on your computer). Or ask for a skill by its full name, which starts with the plugin's name: "Use agency-toolkit:project-kickoff to start this task."
- **Update:** run `claude plugin marketplace update agency-toolkit`, then `claude plugin update agency-toolkit@agency-toolkit`. Then reload or start a new session.
- **Uninstall:** run `claude plugin uninstall agency-toolkit@agency-toolkit`, then `claude plugin marketplace remove agency-toolkit`.

### Codex

Run these two commands in your terminal. The first adds this repository as a marketplace (a plugin catalog). The second installs the plugin from it. Both are named `agency-toolkit`, so the name appears twice.

```bash
codex plugin marketplace add PaulWhitcombLabs/agency
codex plugin add agency-toolkit@agency-toolkit
```

- **Check that it installed:** `codex plugin list` shows `agency-toolkit@agency-toolkit` as installed and enabled. If it hangs, run `codex --disable remote_plugin plugin list`.
- **Start using it:** start a new Codex session.
- **Try it:** ask "Run the Agency doctor" (a check of what works on your computer). Or ask for a skill by its full name, which starts with the plugin's name: "Use agency-toolkit:project-kickoff to start this task."
- **Update:** run `codex plugin marketplace upgrade agency-toolkit`. Then start a new session.
- **Uninstall:** run `codex plugin remove agency-toolkit@agency-toolkit`, then `codex plugin marketplace remove agency-toolkit`. Keep this order. If you remove the marketplace first, the skills stay active.

You can also use Agency [from a checkout](#start-from-a-checkout) without any plugin.

## Illustrated walkthrough

These ten diagrams describe Agency’s architecture, from the system map to delivery of a reviewed change. The first seven cover the core workflow. The last three cover optional features that you set up and approve separately. Agency does not provide autonomous chat-driven coordination, unattended dispatch, cloud worker provisioning, automatic rule learning, production access controls, automatic merge or deployment. The [Architecture Map](docs/architecture.md) lists the modules, tests and limits.

- **Core:** [1 How Agency works](#1-how-agency-works) · [2 Ten specialist roles](#2-ten-specialist-roles) · [3 Building a worker](#3-building-a-worker) · [4 Parallel work and dependencies](#4-parallel-work-and-dependencies) · [5 Handoffs and recovery](#5-handoffs-and-recovery) · [6 Learning from a correction](#6-learning-from-a-correction) · [7 Verifying the change](#7-verifying-the-change)
- **Optional:** [8 Choosing a worker host](#8-choosing-a-worker-host) · [9 Slack requests and recovery](#9-slack-requests-and-recovery) · [10 Delivering a reviewed change](#10-delivering-a-reviewed-change)

### 1 How Agency works

![Diagram 1: How Agency works](docs/diagrams/01.png)

This is the system map. A plan names its tasks, inputs, guides and dependencies. The coordinator checks the plan, runs the tasks that are ready and records a trace. Missing inputs pause the dependent work, and an invalid plan fails before any task runs. See the [Contract](#contract).

Team runs can also use the optional [supervisor](docs/supervision.md), which requires approval of an exact preview and keeps durable local records of each role’s state. Worker hosts, Slack and Git delivery connect through separate optional modules.

### 2 Ten specialist roles

![Diagram 2: Ten specialist roles](docs/diagrams/02.png)

The built-in roles are planner, architect, researcher, builder, debugger, tester, reviewer, auditor, analyst and writer. A team template uses only the roles it needs. Roles shape a worker’s instructions; they do not grant system or repository permissions.

### 3 Building a worker

![Diagram 3: Building a worker](docs/diagrams/03.png)

An [offline team assembly](docs/assembly.md) shows each worker’s role, guides and selected context before anything runs. You choose which [starter guides](#skill-guides) to offer and which roles may receive them. The preview dispatches no work.

### 4 Parallel work and dependencies

![Diagram 4: Parallel work and dependencies](docs/diagrams/04.png)

Independent tasks can run at the same time, while a dependent task waits for every result it needs. A missing input pauses only the work that depends on it. In a JSON plan, tasks at the same step run in parallel, and a step with more tasks than slots is rejected before anything runs. In a supervised run, a ready role starts only when its host has a free slot.

### 5 Handoffs and recovery

![Diagram 5: Handoffs and recovery](docs/diagrams/05.png)

Workers do not pass results to each other directly. Each output returns to the coordinator, which supplies it as input to the downstream tasks that declare the dependency. In a [supervised run](docs/supervision.md), the supervisor checks each output against any policy rules you set and records completion in a local job ledger before dependent roles start. Earlier outputs are marked as untrusted data in the next role’s prompt.

If a worker’s outcome is unknown, the supervisor holds the role and its slot, blocks the roles that depend on it and does not resend the work. Restarting with the same approval and state keeps completed results and leaves held roles on hold. To recover a role, first check what happened on its host or provider, then confirm the recovery with written evidence. Recovery records the role as failed and releases its slot. It cannot supply a replacement output, so running the work again needs a new run ID and approval.

### 6 Learning from a correction

![Diagram 6: Learning from a correction](docs/diagrams/06.png)

A reviewed reply can become a rule for later work. You write the rule and approve its exact preview through [correction intake](docs/intake.md). Recording a rule does not apply it: you select the saved revision for a run. Agency does not learn rules on its own.

### 7 Verifying the change

![Diagram 7: Verifying the change](docs/diagrams/07.png)

For repository patches, the [Develop guide](docs/develop.md) uses a reviewer from a different provider and ties the review to the exact patch, so an edited patch needs a new review. With separate approval, [acceptance tests](docs/changes.md) run in a disposable clone, leaving the source repository unchanged. An [optional Linux sandbox](docs/isolation.md) can isolate that test run. Review and test records are unsigned local files.

### 8 Choosing a worker host

![Diagram 8: Choosing a worker host](docs/diagrams/08.png)

*Optional.* Work can run on your machine or, over OpenSSH, on a trusted host you have already configured. A supervised run prefers an eligible local route over a remote one, and one approval of its exact preview covers every role listed there. Recording a role’s completion releases its slot automatically, while an unknown outcome keeps the slot held until you resolve it.

Claiming a slot directly from the ledger works differently: it picks the least-loaded host from the ones you list and holds the slot until you release it. Each remote prompt you send directly, outside a supervised run, needs its own approval. Neither path checks whether a host is reachable. A separate readiness check is optional. See the [Distributed guide](docs/distributed.md).

### 9 Slack requests and recovery

![Diagram 9: Slack requests and recovery](docs/diagrams/09.png)

*Optional.* With your approval, Agency can poll one Slack thread for new replies. Polling stores a hash of each reply’s text, not the text itself. To review a reply, you fetch its text with separate consent. Reading a Slack reply and sending its text to a worker are [separate, approved steps](docs/distributed.md#split-review-then-send-dispatch-agencydispatch). The send approval covers the exact text, host and provider you reviewed. If the outcome is unknown, Agency holds the request instead of resending it, and you check what happened before continuing. The worker’s reply stays local. A short [completion notice](docs/remote-work.md) can be posted to the thread with separate approval.

### 10 Delivering a reviewed change

![Diagram 10: Delivering a reviewed change](docs/diagrams/10.png)

*Optional.* The diagram shows local delivery only: after you approve the exact preview, Agency creates a topic branch in a [local bare repository](docs/promote.md). Opening one [unmerged pull request](docs/develop.md#step-3-optional-approval-digest-gated-github-pull-request) is a separate workflow with its own approval. A separate read-only check (`agency.landing`) queries the named repository's remote on invocation to confirm that a branch points to the expected commit. Merging, deployment and activation remain yours to do.

## Start from a checkout

Agency 1.0.0 can be run from a source checkout, as described here, or [installed as a plugin](#install-as-a-plugin). There is no PyPI package and no long-term compatibility guarantee. Run the commands below from the repository root (the directory containing this file); `examples/`, `skills/` and `tests/` are part of the checkout, not the installable package.

### End-to-end local workflow

Run the full local workflow on a fixed synthetic fixture:

```bash
python3 -m examples.workflow
python3 -m examples.workflow --json
```

**Prerequisites:** Python 3.10+, local `git`, and a supported Linux host with bubblewrap and unprivileged user namespaces ([isolation requirements](docs/isolation.md#requirements)). No extra packages, credentials, external repositories or network access are used; if `git` or OS isolation is unavailable, the command exits non-zero rather than skipping checks.

- **What to look for:** an isolated test failure on the first patch (no receipt, nothing delivered), an approved correction from a simulated Slack reply, fresh review and isolated checks on the corrected patch, and a verified commit SHA on a disposable local Git branch while your checkout stays untouched. Use `--json` for structured output.
- **Local-only behavior:** coordination, digest approvals, local SQLite ledgers, Linux sandbox tests and disposable local Git delivery run entirely on your machine, with no hosted service or remote calls.
- **Stand-ins:** deterministic in-process role replies for this fixed fixture (not arbitrary requests), simulated Slack thread replies, and an independent rule-based structural patch reviewer checking the exact patch digest and changed code on the two fixture files. No live model or external service is called, and the structural reviewer is not a semantic guarantee.

### Quick offline commands

These need only Python 3.10+ and the standard library—no installation, Git, Linux sandbox, account or network access:

```bash
python3 -m agency.doctor
python3 -m agency.tutorial
python3 -m examples.select_guides
```

`agency.doctor` reports which local features are available, `agency.tutorial` runs the guided offline tutorial, and `examples.select_guides` previews opt-in skill guide selection (see [Skill guides](#skill-guides)). For more stdlib-only examples, see [Try the support form](#try-the-support-form) (`python3 -m agency demo`) and [Run your own plan](#run-your-own-plan) (`python3 -m agency run examples/card.json`, `python3 -m examples.csv_rows`).

## What is included

| Capability | Commands or modules | Guide |
| --- | --- | --- |
| Offline coordinator and scripted demo (stdlib core; local scheduling, scripted workers) | `python3 -m agency` | This README |
| Environment diagnostics and guided tutorial (stdlib core; simulated in-process provider) | `agency.doctor`, `agency.tutorial` | [Quickstart](docs/quickstart.md), [Offline Tutorial](docs/tutorial.md) |
| Source-checkout end-to-end workflow (local-only with Linux sandbox and disposable Git; deterministic role, simulated Slack and rule-based structural patch reviewer stand-ins) | `python3 -m examples.workflow [--json]` | [End-to-end local workflow](#end-to-end-local-workflow) |
| Offline opt-in skill guide selection (stdlib core; four checkout guides plus two temporary custom guides, not auto-loaded) | `python3 -m examples.select_guides [--json]` | [Skill guides](#skill-guides), [Skills guide](docs/skills.md) |
| Optional browser walkthrough (Linux with Chrome/Chromium; real browser checks, simulated team/delivery) | `python3 -m agency showcase` | [SHOWCASE.md](SHOWCASE.md) |
| Offline team previews, plus optional live provider CLI prompts | `agency.team` | [Quickstart](docs/quickstart.md) |
| Offline team assembly, opt-in skill catalogs and supervised runs | `agency.assemble`, `agency.catalog`, `agency.supervise` | [Assembly guide](docs/assembly.md), [Skills guide](docs/skills.md), [Supervision guide](docs/supervision.md) |
| Local SQLite project memory and restart-safe runs | `agency.memory` | [Memory guide](docs/memory.md) |
| Operator-approved corrections from reviewed replies and supervised steering | `agency.intake`, `agency.steering`, `agency.adapt` | [Intake guide](docs/intake.md), [Corrections guide](docs/corrections.md) |
| Optional multi-file Git changes: reviewed patches (`agency.bundle`, max 10 input files), 2-file walkthrough, disposable-clone tests, optional Linux sandbox and local bare-repo promotion | `agency.bundle`, `agency.change`, `agency.acceptance`, `agency.isolation`, `agency.promote` | [Changes guide](docs/changes.md), [Isolation guide](docs/isolation.md), [Promotion guide](docs/promote.md) |
| Optional Git/GitHub flows: reviewed single-file patches, gated pull requests and remote branch verification | `agency.develop`, `agency.pull`, `agency.landing` | [Develop guide](docs/develop.md) |
| Optional host slots, route readiness, OpenSSH prompts, Slack watch/reads/notices and reviewed dispatch | `agency.capacity`, `agency.readiness`, `agency.remote`, `agency.chat`, `agency.inbox`, `agency.watch`, `agency.dispatch`, `agency.notify` | [Distributed guide](docs/distributed.md), [Remote workflow](docs/remote-work.md), [Watch guide](docs/watch.md), [Readiness guide](docs/readiness.md) |

## Scope and safety

Preview commands run offline. Gated outbound or mutating CLI actions require their command-specific explicit operator consent flags. Local ledger and memory commands, such as `agency.capacity claim` and `agency.memory remember`, `correct` or `resolve`, write when invoked without a consent flag. The read-only branch verification command (`agency.landing`) directly queries the named repository's remote on invocation without a consent flag. Use the optional network modules only with non-sensitive text. Trusted local Git/SSH tooling and signed-in provider CLIs may use their existing local credentials within their approved workflows.

Ordinary runs have no OS sandbox or process isolation. Ordinary [local promotion](docs/promote.md) reruns no tests and accepts unsigned local records. [Isolated acceptance tests](docs/isolation.md) are optional, need a supported Linux host and explicit approval, and do not guarantee safety against hostile code. Delivering records that claim isolation reruns the tests in the sandbox after separate approval; `require_isolation=True` is off by default and must be set to reject ordinary records. Agency provides no automatic merge, automatic rule learning, cloud provisioning, or production deployment controls. Automated checks run on Linux and simulate external services, so they do not establish compatibility with a live provider, Slack workspace or remote host.

## Find a guide

| If you want to… | Start here |
| --- | --- |
| Run the end-to-end local workflow (Linux sandbox and disposable Git; deterministic role, simulated Slack and structural patch reviewer stand-ins) | [End-to-end local workflow](#end-to-end-local-workflow) (`python3 -m examples.workflow [--json]`) |
| Install as a Claude Code or Codex plugin, or fix a plugin problem | [Plugin guide](docs/plugins.md) |
| Check your environment, install the Python package, or run live provider teams | [Quickstart](docs/quickstart.md) (`python3 -m agency.doctor`, `agency.team`) |
| Run the guided offline tutorial | [Offline Tutorial](docs/tutorial.md) (`python3 -m agency.tutorial`) |
| Run the offline acceptance checks and review limits | [Release Guide](docs/release.md) |
| Find the included modules, tests, and boundaries | [Architecture Map](docs/architecture.md) |
| Preview offline team assembly, skills, context, routing, and pools | [Assembly guide](docs/assembly.md) (`agency.assemble`) |
| Run supervised DAG teams with policy checks, host slots, bridges, and recovery | [Supervision guide](docs/supervision.md) (`agency.supervise`) |
| Read the four starter guides and example requests | [Skill guides](#skill-guides) and [Skill guide index](docs/guide-index.md) |
| Preview individual role guide selections offline or assign guides in a team preview | [Skill guides](#skill-guides) (`python3 -m examples.select_guides [--json]`) and [Skills guide](docs/skills.md) |
| Store local project notes, record corrections, or recover a paused run | [Memory guide](docs/memory.md) (`agency.memory`) |
| Record a reviewed reply as a steering rule, with separate approval | [Intake guide](docs/intake.md) (`agency.intake`) |
| Record steering rules and apply selected revisions in supervised runs | [Corrections guide](docs/corrections.md) (`agency.steering`, `agency.adapt`) |
| Generate, review, and test a multi-file local Git patch (`agency.bundle` max 10 input files; 2-file `agency.change` walkthrough) | [Changes guide](docs/changes.md) (`agency.bundle`, `agency.change`, `agency.acceptance`) |
| Generate a reviewed single-file patch, open a gated PR, or verify a remote branch | [Develop guide](docs/develop.md) (`agency.develop`, `agency.pull`, `agency.landing`) |
| Run change tests in an optional Linux sandbox | [Isolation guide](docs/isolation.md) (`agency.isolation`) |
| Put a verified change on a local topic branch | [Promotion guide](docs/promote.md) (`agency.promote`) |
| Check that configured routes answer (opt-in) | [Readiness guide](docs/readiness.md) (`agency.readiness`) |
| Claim host slots, run OpenSSH prompts, or use Slack notifications/reads and dispatch | [Distributed guide](docs/distributed.md) |
| Follow the review, OpenSSH dispatch, and same-thread completion notice workflow | [Remote workflow](docs/remote-work.md) (`agency.dispatch`, `agency.remote`, `agency.notify`) |
| Watch one Slack thread and queue new replies for review (never posts or dispatches) | [Watch guide](docs/watch.md) (`agency.watch`) |
| Inspect the optional browser walkthrough | [See the browser walkthrough](#see-the-browser-walkthrough) |
| Build a JSON plan or register a Python worker | [Run your own plan](#run-your-own-plan) and [Contract](#contract) |
| Inspect traces and experimental limits | [Inspect the evidence](#inspect-the-evidence) |
| Read the visual walkthrough | [Illustrated walkthrough](#illustrated-walkthrough) |

## Skill guides

Agency 1.0.0 supplies four starter guides in its `skills/` folder:

| Guide | Use it for |
| --- | --- |
| [project-kickoff](skills/project-kickoff/SKILL.md) | Setting scope, constraints and verification before changes begin |
| [agent-spec-writer](skills/agent-spec-writer/SKILL.md) | Writing specialist role definitions and task contracts |
| [prove-checks-both-ways](skills/prove-checks-both-ways/SKILL.md) | Showing that a check passes good input and fails bad input |
| [delivery-verification](skills/delivery-verification/SKILL.md) | Confirming accepted work is on the intended remote branch |

Guides are advisory text and grant no permissions. The Agency toolkit never loads them by itself: it reads them only when named in an explicit catalog manifest, and assigns a guide only when its role and terms match the request. If you [install the plugin](#install-as-a-plugin), Claude Code or Codex lists these guides as skills and may use one when your request fits.

Run the offline [guide selection example](examples/select_guides.py) (stdlib-only; no network access or checkout writes):

```bash
python3 -m examples.select_guides
python3 -m examples.select_guides --json
```

It previews the four checkout guides mapped to roles in a `feature` team preview (alongside a no-catalog baseline) plus two temporary custom `SKILL.md` guides written in a temporary directory across matching and non-matching requests in a `build` preview. Individual role selections—each role’s selected guides and context—appear in the per-role worker lines printed by default, and in full detail (including match reasons and the no-catalog baseline per role) with `--json`. To assign guides to individual roles in your own preview, see the [Skills guide](docs/skills.md) (`python3 -m agency.assemble`) and the [Skill guide index](docs/guide-index.md).

## See the browser walkthrough

This optional standalone demonstration is separate from the stdlib-only core and compares two prebuilt versions of a fictional support form. The correction moves the hint “Please enter a message.” from the top of the page to beside the Message field. Agency did not write the correction.

On Linux with a trusted Chrome or Chromium installed, run this command from the directory containing this README.

    python3 -m agency showcase --out form-report

Open the printed local link. Inspect the original form and its correction, then compare the browser requests with a real loopback receiver. A blank Message must show the hint without sending a submission. A valid signed-in submission must arrive once. The browser measures behavior. Team messages, model replies, review and delivery remain simulations.

Use a new or empty output directory for each run. Pass `--browser` with an absolute path if automatic detection fails. Keep the browser sandbox enabled. See [browser requirements and controls](SHOWCASE.md). The following coordinator example also works without a browser.

## Try the support form

Run the scripted workflow by itself.

    python3 -m agency demo

A fictional support form is missing its field list. The builder pauses while the sign-in and copy tasks proceed. The demo script then adds Message itself and a fresh run finishes. No planner runs, although the printed output credits one. The demo’s `developer` and `checker` roles are custom labels, not built-in specialist roles. The worker replies are scripted. Scheduling, permission checks and artifact passing run locally. Add `--json` for the complete trace.

## Run your own plan

    python3 -m agency run examples/card.json
    python3 -m examples.csv_rows

The card example has three tasks. `heading` and `date` run in parallel, then `assemble` combines their results into a card. Change `title` in `examples/card.json` and run it again. To see a failure, change the `date` task’s `output` to `headline`. Two tasks now claim the same artifact, so the coordinator rejects the plan before running any task. Restore `date-line` to run the plan again.

The [CSV example](examples/csv_rows.py) registers a Python function that counts two rows. Add a row to the table to change its result. Registration and permission are separate. Removing the grant denies the operation.

## Contract

* The [sample plan](examples/card.json) declares a scenario, named text inputs, versioned written guides, task steps, a slot count and a step limit. Tasks at the same step run in parallel. Each artifact has one writer for the entire run. A dependency must finish in an earlier step. List a prior output in both the dependency graph and the consumer’s context.
* Each worker receives an immutable assignment with its role, skill, selected guide, explicitly selected text and attempt number. Guides grant no permissions. Missing inputs or guides pause the dependent work. Invalid plans fail before dispatch.
* Built-in workers join text in declared order or convert it to uppercase. JSON cannot specify a command or import a module. Register only trusted Python functions. They run in the same process with your privileges. The coordinator offers no sandbox or hard timeout for Python callbacks.
* A worker returns a nonblank string up to 65,536 characters. Other results fail the task. A side-effect-free worker can raise `Retry` and set `attempts` from 1 to 8. The default is a single attempt. Ordinary exceptions and uncertain external operations are never retried automatically.
* A plan may contain 1–256 tasks across steps 1–256 with 1–32 slots. CLI plans are UTF-8 JSON up to 1 MiB. Exit 0 means complete, 1 means paused, denied or failed work, and 2 means a malformed plan or command. Traces contain outputs. Use synthetic examples when sharing results.

## Inspect the evidence

Each run starts fresh. In `demo --json`, `initial` preserves the paused assignment and `correction` keeps the current guide, the two attempts and the decisions separate. The scripted builder moves “Please enter a message.” from above the form to beside Message. A changed sign-in requirement or altered hint is a failure.

`messages` simulates a lost acknowledgment and checks the original assignment at its destination. A post permits dispatch. A reply acknowledges the job. A result contains the work. If the outcome is unknown, no resend occurs. `delivery` simulates a reviewed branch at version 2 with version 1 still active. Activation remains pending. These examples do not contact a chat service, publish changes or deploy anything.

## Extend deliberately

Use `agency.Scope.for_task` on a trusted task specification to capture the approved role, skill, worker, input names, attempt budget and output. Pass an independently approved mapping of task IDs to scopes as `scopes=` to `run`. A changed scope is denied before the callable sees data. Review the actual input values and the guide source separately. A scope binds names and versions, not content. The built-in CLI uses only the plan’s own text and the two built-in operations.

The optional [adapter registry](agency/adapters.py) describes model, team chat, local worker, cloud worker, Git and release capabilities. It wraps trusted one-argument Python callables for offline tests. Use a distinct adapter for each destination. Record an explicit, single-use consent bound to the adapter, operation, destination and exact bytes. The registry rejects unsupported operations and missing consent without calling the adapter. Its records are in memory, and a simulated receipt cannot establish live delivery. The registry itself includes no live connectors, credentials, persistence or production access controls (optional live provider, SQLite memory, Git/PR and distributed modules live separately in `agency.team`, `agency.memory`, `agency.develop`, `agency.pull` and `agency.dispatch`).

### Try a scope check

Grants enable specific worker functions, while a scope limits each task to its original input names. Capture scopes before editing the plan, then add a new input name to the first task. The heading writer is denied, the independent date writer completes and assembly pauses. The scope checks input names. It does not validate values or isolate Python code.

```python
import json
from pathlib import Path
from agency import Scope, run

plan = json.loads(Path("examples/card.json").read_text(encoding="utf-8"))
scopes = {t["id"]: Scope.for_task(t) for t in plan["tasks"]}
grants = {"uppercase", "compose"}

first = run(plan, grants=grants, scopes=scopes)
assert first["summary"]["status"] == "complete"

plan["inputs"]["extra"] = "extra text"
plan["tasks"][0]["context"].append("extra")

second = run(plan, grants=grants, scopes=scopes)
assert [t["status"] for t in second["tasks"]] == ["denied", "complete", "paused"]
```

## Run the checks

The core runtime needs only Python’s standard library. The full test suite also needs Git 2.28 or newer, for `git init -b`.

    python3 -B -m unittest discover -s tests

A browser is optional. To include the real browser tests, use a Linux host with a trusted Chrome or Chromium installed ([requirements](SHOWCASE.md)) and run this command.

    AGENCY_TEST_BROWSER=1 python3 -B -m unittest discover -s tests

The tests include a synchronization barrier to prove overlap, repeatable decision traces, malformed plans, a network guard and failure controls.

## License

The source code, documentation, examples, fixtures and tests in this distribution are licensed under the [Apache License, Version 2.0](LICENSE).
