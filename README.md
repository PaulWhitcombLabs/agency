# Agency Architecture Guide

Agency is a toolkit for coordinating multi-step agent work from an operator's own machine. A plan declares its tasks, inputs, guides and dependencies. A coordinator checks the plan, runs independent work in parallel within set limits and records what happened.

**This repository contains the architecture guide and ten diagrams only. Agency’s source code is not included.** Implementation labels, module paths, API names and starter guides describe the system being documented; they are not files or links in this repository.

## How to read this guide

The sections run from the core workflow to optional remote work, Slack requests and delivery. Each pairs one diagram with three points:

- **Rationale:** why this part of the design exists.
- **Handoff:** what passes from one party to the next, and what must be true first.
- **Limits:** what the design does not do or prove.

The diagrams are explanatory, not specifications or test evidence. Where a diagram suggests more than the text describes, the stated limits apply.

**Core workflow**

1. [How Agency works](#1-how-agency-works)
2. [Ten specialist roles](#2-ten-specialist-roles)
3. [Building a worker](#3-building-a-worker)
4. [Parallel work and dependencies](#4-parallel-work-and-dependencies)
5. [Handoffs and recovery](#5-handoffs-and-recovery)
6. [Learning from a correction](#6-learning-from-a-correction)
7. [Verifying the change](#7-verifying-the-change)

**Optional features, enabled and approved separately**

8. [Choosing a worker host](#8-choosing-a-worker-host)
9. [Slack requests and recovery](#9-slack-requests-and-recovery)
10. [Delivering a reviewed change](#10-delivering-a-reviewed-change)

### Terms used throughout

| Term | Meaning |
| --- | --- |
| Operator | The person who starts runs, reviews previews and gives approvals |
| Coordinator | The component that checks a plan, orders its tasks and passes results between them |
| Supervisor | An optional coordinator for team runs that keeps durable local records of each role |
| Worker | The function, model or tool that performs one assignment |
| Digest | A fingerprint of exact content, used to tie an approval to what was reviewed |
| Slot | One unit of concurrent capacity on a host |
| Held | A state for work whose outcome is unknown and must be checked by a person |

## 1 How Agency works

![Diagram 1: How Agency works](docs/diagrams/01.png)

**Rationale.** Coordination is easier to inspect when the plan is explicit. Tasks, inputs and dependencies are declared before work starts, so structural errors surface before any worker runs. One coordinator owns the order of work, which gives each run a single trace to examine.

**Handoff.** The operator supplies a plan. The coordinator validates it, gives each ready task its assignment and collects the result. A missing input pauses the work that depends on it. An invalid plan fails before any task runs. A supervised team run adds one more condition: the operator must approve the digest of an exact preview.

**Limits.** The operator starts each run. Agency does not replan on its own, run as an unattended background supervisor, merge changes or deploy them. Ordinary runs have no operating system sandbox or process isolation.

## 2 Ten specialist roles

![Diagram 2: Ten specialist roles](docs/diagrams/02.png)

**Rationale.** A narrow role gives a worker a clear responsibility and gives the reviewer a clear standard to judge it against. Separating production from checking also makes it visible when a plan has no independent review.

| Role | Responsibility |
| --- | --- |
| Planner | Milestones, interfaces and acceptance criteria |
| Architect | System boundaries, contracts, data flow and trade-offs |
| Researcher | Evidence, comparisons and findings |
| Builder | Implementation and integration |
| Debugger | Reproduction, root cause and targeted fixes |
| Tester | Automated tests and edge cases |
| Reviewer | Correctness, clarity and regressions |
| Auditor | Security, compliance, licensing and readiness |
| Analyst | Metrics, benchmarks, risks and quantitative trade-offs |
| Writer | Documentation and technical summaries |

**Handoff.** A team template selects only the roles it needs and defines which roles wait for others. In a build team, for example, the builder receives the planner's output, and the reviewer receives the outputs of both the builder and the tester.

**Limits.** A role shapes instructions. It grants no system or repository permissions and does not establish that a worker is competent at the task. Team templates use this fixed catalog. Other plans may use custom role labels, which do not extend it.

## 3 Building a worker

![Diagram 3: Building a worker](docs/diagrams/03.png)

**Rationale.** A worker's behavior depends on what it is given. Assembling the role, guides, selected context and route in advance lets the operator inspect those inputs before anything is sent. Selecting context explicitly also limits accidental disclosure and irrelevant material.

**Handoff.** The operator chooses which guides to offer, which roles may receive them and which context entries to include. Assembly returns a preview of each worker and dispatches nothing. A supervised run then needs its own approval, which also covers the run identifier, timeout, host slots and policy.

**Limits.** Guides are advisory text and grant no permissions. Approving an assembly preview does not approve a run. Input scopes and operation grants restrict assignments, but they do not isolate the worker's process.

## 4 Parallel work and dependencies

![Diagram 4: Parallel work and dependencies](docs/diagrams/04.png)

**Rationale.** Parallel work saves time only when tasks are independent. Declared dependencies show which tasks can overlap and which must wait. Allowing one writer per artifact prevents two tasks from competing to define the same result.

**Handoff.** A dependent task becomes ready when every result it needs is complete. If one input is missing, only the work that depends on it pauses, and unrelated tasks continue. In a supervised run, a ready role also needs a free slot on its assigned host.

**Limits.** Slots cap concurrency; they do not guarantee speed. In a step-based plan, a step with more tasks than slots is rejected before anything runs. The coordinator enforces the dependencies it is given and cannot detect one that the plan omits.

## 5 Handoffs and recovery

![Diagram 5: Handoffs and recovery](docs/diagrams/05.png)

**Rationale.** Routing results through the coordinator keeps the path from one worker to the next visible. Recovery follows a conservative rule: a lost response does not prove that the work failed, so sending it again could duplicate its effects.

**Handoff.** A worker returns its output to the coordinator, which supplies it to the tasks that declare the dependency. In a supervised run, the output must first pass any configured policy checks. Completion is recorded before the slot is released, and earlier outputs reach later prompts marked as untrusted data.

| Situation | Supervised response |
| --- | --- |
| Output passes its checks | Record completion, release the slot and make dependent roles eligible |
| Output violates policy | Record a final failure, release the slot and dispatch no further roles |
| Outcome is unknown | Hold the role and any slot it has claimed, block dependent roles and do not resend |
| Run restarts with the same approval and state | Keep completed results and leave held roles on hold |

To recover a held role, the operator checks what happened at the host or provider, then supplies written evidence and explicit confirmation. Recovery records the role as failed and releases its slot.

**Limits.** Recovery does not accept a replacement output. Running the work again needs a new run identifier and a new approval. Holds do not expire on their own. Marking output as untrusted signals risk but does not make the content safe. Duplicate protection relies on keeping the same local records.

## 6 Learning from a correction

![Diagram 6: Learning from a correction](docs/diagrams/06.png)

**Rationale.** Feedback is useful beyond one task only if it becomes a precise rule. It should not become policy merely because it appeared in a message. Separating the reply, the written rule and its later use keeps a person responsible for each decision.

**Handoff.** A reviewed reply is shown as evidence. The operator writes the rule, including when it applies and what output must or must not contain, then approves the exact preview. The rule is saved as a revision. The operator must select that revision before it affects a later run.

**Limits.** Agency does not derive rules from chat, apply saved rules automatically or fine-tune models. Rules stay in local storage with no remote synchronization. Text checks can confirm that required wording is present or forbidden wording is absent, but not that the result is correct in every respect.

## 7 Verifying the change

![Diagram 7: Verifying the change](docs/diagrams/07.png)

**Rationale.** Review and testing answer different questions. Review judges whether a change is appropriate; tests check specific behavior. Tying both to the exact patch prevents approval of one version from being reused for another.

**Handoff.** A proposed patch goes to a reviewer from a different provider. If the patch changes, it needs a new review. With separate approval, acceptance tests run in a disposable clone, so the source repository stays unchanged. The review, test receipt and final signoff together form the evidence for any later delivery.

**Limits.** Review by a different provider reduces shared blind spots but does not guarantee correctness. Evidence records are unsigned local files, so they do not authenticate who wrote them. A disposable clone is not a sandbox. Optional test isolation needs a supported Linux host and explicit approval, covers only the acceptance test process and does not guarantee safety against hostile code. If isolation is requested but unavailable, the tests do not run.

## 8 Choosing a worker host

![Diagram 8: Choosing a worker host](docs/diagrams/08.png)

**Rationale.** Host choice affects capacity, data exposure and trust. Recording routes and slots before dispatch makes those choices reviewable. Preferring an eligible local route avoids sending work to another machine unnecessarily.

**Handoff.** The operator lists the available routes and their capacity. In a supervised run, the approved preview names the route for each role, and one approval covers every role listed. The supervisor claims a slot before sending work and releases it after recording completion. An unknown outcome keeps the slot held. Remote work uses a trusted host that the operator has already configured for secure shell access.

Claiming a slot directly from the capacity ledger is a separate path. It selects the least-loaded host among those listed and holds the slot until the operator releases it. Each remote prompt sent outside a supervised run needs its own approval.

**Limits.** The capacity ledger counts claims; it does not discover hosts or check that they are reachable. Optional readiness checks make a real model call once approved. Agency neither provisions cloud workers nor sandboxes hosts. Use remote routes only with non-sensitive text.

## 9 Slack requests and recovery

![Diagram 9: Slack requests and recovery](docs/diagrams/09.png)

**Rationale.** A chat message can request work, but it should not authorize work by itself. Separate steps for reading, sending and replying let the operator inspect what crosses each boundary.

**Handoff.** Each step has its own consent:

1. **Poll:** With approval, Agency checks one thread for new replies and stores a hash of each reply's text, not the text itself.
2. **Review:** The operator separately approves fetching the text of a reply.
3. **Send:** The operator approves the exact text, host and provider for dispatch.
4. **Notify:** The worker's reply stays local. A short completion notice can be posted to the thread with separate approval.

If a send has an unknown outcome, Agency holds the request. The operator checks what happened at the destination and reconciles the record before continuing.

**Limits.** Polling is bounded and read-only; it never posts, calls a model or dispatches work. Duplicate protection applies only within the same local ledger. Agency does not coordinate work autonomously through chat. Use this path only with non-sensitive text.

## 10 Delivering a reviewed change

![Diagram 10: Delivering a reviewed change](docs/diagrams/10.png)

**Rationale.** A verified change is not yet a delivered change, and a delivered branch is not an active system. Keeping these states separate prevents a passing test or a new branch from being reported as a deployment.

**Handoff.** For local delivery, the operator reviews an exact preview covering the destination, branches, files and test evidence. After approval, Agency creates a new topic branch in a local bare repository. If the base branch has moved, the evidence is stale and the change must be reviewed and tested again.

Opening one unmerged pull request is a separate workflow with its own approval. A separate read-only check can confirm that a branch points to the expected commit.

**Limits.** Merging, deployment and activation remain with the operator. Ordinary local delivery reruns no tests and accepts unsigned local records. Records that claim isolated testing need separate approval and a fresh isolated run before delivery. Rejecting ordinary records requires an explicit setting that is off by default.

## Shared design principles

- **Preview before action.** Approval is tied to exact content where the workflow uses a digest. Changed content needs a new preview.
- **Separate permissions.** Approval to read, send, test or deliver does not imply approval for another step.
- **Unknown is not failed.** Uncertain work is held for investigation, not repeated automatically.
- **Evidence has a scope.** A trace, review or test receipt supports only the claim it covers.
- **People keep final control.** Rules, recovery, merging and activation require a human decision.

Automated checks for the described system run on Linux with simulated external services. They do not establish compatibility with a live model provider, chat workspace, code host or remote machine.

## License and attribution

This guide and its diagrams are part of the Agency project and are licensed under the [Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0). Redistribution and modification are subject to the license terms, including its notice and attribution requirements.
