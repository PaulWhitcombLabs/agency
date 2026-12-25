# Skill guide index

The four guides under [`skills/`](../skills/) are written advice for a person or agent to read. Having them in a checkout does **not** install, load or run them, and reading one grants no permissions. If you [install the plugin](plugins.md), Claude Code or Codex lists them as skills and may use one when your request fits. To use a guide, open its `SKILL.md`, check its limits and "do not use" notes, and give it to whoever is doing the work.

The examples below are requests you might make. They are not commands.

By default, the offline [team assembly](assembly.md) preview does not read these `SKILL.md` files. A schema 2 catalog manifest can [explicitly select them](skills.md) for named roles.

| Guide | Use it for | Example request |
| --- | --- | --- |
| [project-kickoff](../skills/project-kickoff/SKILL.md) | Setting scope, constraints and verification before changes begin | "Kick off this feature. List what already exists before changing anything." |
| [agent-spec-writer](../skills/agent-spec-writer/SKILL.md) | Specialist role definitions and task contracts | "Write a task contract for a read-only reviewer." |
| [prove-checks-both-ways](../skills/prove-checks-both-ways/SKILL.md) | Showing that a check passes good input and fails bad input | "Prove this new validator rejects the broken file for the right reason." |
| [delivery-verification](../skills/delivery-verification/SKILL.md) | Confirming accepted work is on the intended remote branch | "The merge is reported done. Verify it before calling it delivered." |
