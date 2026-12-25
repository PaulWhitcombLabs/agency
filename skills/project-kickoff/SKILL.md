---
name: project-kickoff
description: >-
  Start a new project, sprint, or isolated delivery slice by establishing scope,
  delivery branch and remote base, prior implementation inventory, constraints,
  timebox, ownership, milestones, approval gates, and verification criteria
  before any code or state changes begin. Activate when starting a new effort,
  scoping a change, or resetting expectations before implementation.
---

# Project Kickoff

> Commands written `python3 -m agency.NAME` are for an Agency checkout. From an installed plugin, run `python3 -I "<plugin root>/scripts/agency_cli.py" NAME` with the same arguments; the plugin root is this SKILL.md's absolute path without its last three parts (`/x/skills/NAME/SKILL.md` gives `/x`). Stay in the user's folder; never `cd` into the plugin folder.

Use this skill to produce a verifiable kickoff brief before editing files,
creating branches, or dispatching workers.

## Roles and Optional Tools

- **Orchestrator** means whoever coordinates the work: a person or a
  coordinating function (for example, a lead agent). It is not a required
  program or service.
- **Solo Git work:** with no separate orchestrator or workers, you hold that
  role. Record yourself as the single owner and writer, mark hosts, quota, and
  team readbacks "not applicable", and still check for your own active work
  (`git status`, `git branch`, `git worktree list`). Approval gates still apply.
- **Agency commands are optional.** Use them only where the repository provides
  them; otherwise use the plain Git or manual equivalent and name it in the
  brief.

## Scoped Permissions

- **Allowed (read-only / local preview):**
  - Inspect repository files, documentation, and existing tests.
  - Run offline Agency diagnostics and previews (`python3 -m agency.doctor`,
    `python3 -m agency.assemble`).
  - Query remote branch state read-only (`python3 -m agency.landing` or
    read-only Git ref inspection).
- **Allowed local write (only when requested):**
  - Record kickoff notes in a local project memory database
    (`python3 -m agency.memory remember` / `correct`). This writes to disk; it is
    not a read-only or preview action.
- **Not allowed without separate explicit approval:**
  - Modifying source files, committing, pushing, opening pull requests, or
    merging branches.
  - Dispatching live provider runs (`--live --approve`), running remote
    commands, or posting external notifications.
  - Installing dependencies or accessing secrets, credentials, or external
    accounts.

## Actionable Steps

1. **Confirm delivery target and remote base.**
   - Identify the intended delivery branch (for example, `agency/<slug>`), the
     target base branch, and the exact current base commit SHA on the remote.
   - Verify the remote base read-only before planning work. Require exactly one
     line with that exact ref:
     ```bash
     git ls-remote --refs <remote> refs/heads/<base-branch>
     ```
     Optionally, in an Agency repository:
     ```bash
     python3 -m agency.landing \
       --remote <https-url-or-absolute-bare-repo-path> \
       --branch <base-branch> \
       --expected <base-commit-sha>
     ```
   - With no remote, record the output of
     `git rev-parse --verify <base-branch>` as a **local-only** base. It does not
     show remote state, and nothing can be reported as delivered.
   - If the base changes later, verify the new SHA and check whether the change
     affects the deliverable or its dependencies. Keep one writer for
     integration, repeat the host, quota, and active-work check, and rerun
     verification on the integrated result. Earlier results do not cover it.
   - If a required dependency is not in the base, record it and hold only the
     work that needs it. Do not copy or rebuild it without agreed scope.
2. **Inventory prior implementations and tests.**
   - Locate existing modules, CLI entry points, documentation, and tests
     covering the problem area.
   - Classify each item into:
     - **Reuse unchanged:** existing APIs, workflows, or tests that already
       satisfy requirements.
     - **Concrete gaps:** missing behavior or evidenced incompatibilities that
       justify new work.
   - Do not plan a parallel replacement for existing code without documented
     evidence of incompatibility.
3. **Define scope, outstanding work, and constraints.**
   - State the single deliverable and explicit non-goals.
   - List hard constraints: runtime/language version, dependency policy (for
     example, standard library only), privacy/redaction rules, and forbidden
     paths or operations.
   - Enumerate any outstanding work or open blockers carried over from prior
     attempts.
4. **Set timebox, ownership, and milestones.**
   - State the timebox and pause/handoff threshold.
   - Before assigning work, ask the orchestrator to check which approved hosts
     are available, the remaining quota, and what work is already active. Mark
     anything it cannot confirm as unknown.
   - List workers confirmed as started, grouped by host, separately from jobs
     that are pending or uncertain. A queued or submitted job is not a started
     worker.
   - Never resend uncertain work. Hold it until its outcome is independently
     verified.
   - Assign clear ownership per role or task with non-overlapping file scopes.
   - Ask each started worker for a team readback: the deliverable, its file
     scope, non-goals, and gates in its own words. Resolve mismatches before it
     edits. A readback shows understanding only; it is not delivery
     verification, and neither is a worker's completion report.
   - Break execution into ordered milestones with explicit entry and exit
     criteria.
   - When using Agency team orchestration, preview the team and dependency
     graph offline first:
     ```bash
     python3 -m agency.assemble <plan-input.json>
     ```
5. **Specify decision handling, approval gates, and verification plan.**
   - First check recorded decisions, including `recall` and `history` in an
     existing `agency.memory` journal. Do not ask again when a record covers the
     same action, target, scope, and conditions. If any differ, or the record was
     replaced, withdrawn, or expired, it does not cover the action.
   - Proceed without asking on a choice that is reversible, inside the agreed
     scope, and behind no gate. Note what you chose.
   - When a decision is needed, explain the options that are actually
     available, what each one changes, and which you recommend and why.
   - Record each answer with its action, target, scope, limits, source, and date
     in the brief (or in the journal when local memory writes were requested). A
     note records what the operator said; it grants nothing beyond that.
   - When a recorded decision changes, keep its history: use `correct` with a
     reason, never a new key. Use the same journal and project as the original
     record, and only when local memory writes were requested:
     ```bash
     python3 -m agency.memory --db <db-path> --project <project> \
       correct <key> "<new-decision-and-scope>" --reason "<why-it-changed>"
     python3 -m agency.memory --db <db-path> --project <project> history <key>
     ```
     Without that request, note the old value, new value, and reason in the
     brief.
   - A changed action, target, scope, or condition needs reapproval. Hold the
     affected work until the operator explicitly approves the new terms; running
     `correct` is not approval.
   - Treat each of these as a distinct explicit gate: spending money,
     publication (including releases), credential use, deletion, production
     changes, and merging. Approval for one does not cover another.
   - List every other action that requires explicit operator approval (for
     example, live execution, test execution in a disposable clone, or PR
     creation) and note that preview digests do not carry over across changes.
   - While a decision is pending, hold only the work that depends on it and
     continue unrelated work.
   - Define observable verification checks (for example,
     `python3 -B -m unittest discover -s tests`).
   - If using `agency.change`, plan its three phases separately:
     - `preview` computes the approval digest and never runs tests. With
       `--approve-review` it also runs the review and saves a patch, so that
       needs its own approval.
     - `verify` runs the tests in a disposable clone and needs
       `--approve-tests`.
     - `finalize` binds a later, separate signoff to the test receipt. It runs
       no tests, merges nothing, and delivers nothing.
   - When delivery to a remote is in scope, plan the final read-only readback
     with the `delivery-verification` guide: record the accepted commit and its
     base, then check the landed commit and the accepted content on the remote
     branch. A tip match (`agency.landing`) does not compare content. Otherwise
     report "accepted, not delivered".
6. **Persist kickoff baseline (optional).**
   - If using local project memory, record the agreed kickoff keys (branch,
     base SHA, constraints, timebox, milestones) with
     `python3 -m agency.memory --db <db-path> --project <project> remember <key> "<value>"`.

## Observable Verification

Kickoff is complete only when a written kickoff brief contains all of the
following verifiable artifacts:

- Confirmed intended delivery branch, base branch, and verified remote base
  commit SHA (with read-only ref output or `agency.landing` exit code `0`), or a
  base explicitly labelled local-only when there is no remote.
- Prior implementation inventory listing existing files/tests to reuse
  unchanged and concrete, evidenced gaps.
- Explicit list of outstanding work, constraints, and non-goals.
- Timebox, role/file ownership map, and ordered milestones.
- Orchestrator's check of approved hosts, quota, and active work, with started
  workers by host listed separately from pending or uncertain jobs (solo work:
  single owner and active-work check).
- Approval gate table distinguishing offline previews from consent-gated
  actions.
- Decisions recorded with their scope, and open ones listed with options, a
  recommendation, and the work each one holds.
- Concrete verification commands and, when remote delivery is in scope, the
  `delivery-verification` readback required before completion.
- Team readbacks recorded separately from delivery verification results.
- For each changed decision, its reason, new scope, and reapproval status.

## When This Skill Is Inappropriate

- **Mid-flight status check or recovery:** When work is already underway,
  report current state, blockers, and next actions from recorded evidence
  instead of starting a new kickoff.
- **Trivial single-line local fix:** Skip full kickoff ceremony when a task
  has no branching, coordination, or multi-step risk.
- **Executing changes or releases:** This skill plans and verifies readiness
  only; it does not authorize editing code, running live models, merging, or
  publishing.
