---
name: run-agency
description: Run the bundled Agency toolkit, for example its environment check (doctor), offline tutorial, team preview, plan runner or project memory. Use when the user asks to run, try or check Agency or one of its commands.
---

# Run Agency

The toolkit is `scripts/agency_cli.py` in this plugin's root folder. The plugin root is this SKILL.md's absolute path without its last three parts: for example, `/x/plugin-skills/run-agency/SKILL.md` gives `/x`. Use the launcher's absolute path, quoted, with Python 3.10 or newer. Stay in the user's folder so that relative paths mean their files. Never `cd` into or write to the plugin folder; the launcher refuses to run there.

    python3 -I "<plugin root>/scripts/agency_cli.py" doctor
    python3 -I "<plugin root>/scripts/agency_cli.py" tutorial
    python3 -I "<plugin root>/scripts/agency_cli.py" team "Add a search box" --team build

These run offline: an environment check, a guided tutorial on made-up data, and a team preview that runs no worker. Run the launcher with `--help` to list the commands, or add `--help` after a command for its options. `run PLAN.json` runs a plan offline with built-in local workers.

Other commands can write files, run tests or use the network, some without asking for an approval flag:

- Write files: `memory` (every subcommand, even `recall`, creates its `--db` file), `capacity`, `showcase --out DIR` (also starts a local browser), and any command given an output or state path.
- Run tests on patched code: the `verify` subcommand of `acceptance`, `change` or `isolation`.
- Use the network: the live, read or send modes of `team`, `memory run`, `readiness`, `remote`, `chat`, `inbox`, `watch`, `dispatch`, `notify`, `develop`, `bundle`, `change`, `supervise`, `adapt` and `pull`; and `landing`, which contacts the remote you pass without an approval flag.

Before running one of these, say what it will do and get the user's agreement. Never add an approval flag (such as `--approve`, any `--approve-...`, `--live`, `--send`, `--read` or `--confirm`) that the user has not agreed to for that exact action.
