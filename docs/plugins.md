# Plugin guide (Claude Code and Codex)

This repository is both a plugin and the marketplace (plugin catalog) that offers it, for Claude Code and for Codex. The install commands are in the [README](../README.md#install-as-a-plugin). This page explains how it works and what to do when it does not.

## Layout

There is one copy of the skills and the code. The repository root is the plugin.

| Path | What it is |
| --- | --- |
| `.claude-plugin/marketplace.json` | Claude Code catalog |
| `.claude-plugin/plugin.json` | Claude Code plugin description |
| `.agents/plugins/marketplace.json` | Codex catalog |
| `.codex-plugin/plugin.json` | Codex plugin description |
| `skills/` | The four skills, read by both programs |
| `plugin-skills/run-agency/` | The helper skill |
| `scripts/agency_cli.py` | The launcher that runs the toolkit |

The plugin and the marketplace are both named `agency-toolkit`. So the full install name is `agency-toolkit@agency-toolkit`, and the skills are named like `agency-toolkit:project-kickoff`.

The plugin contains no hooks, MCP servers, apps, commands or agents. Nothing in it starts by itself.

## How the assistant runs the toolkit

Both programs tell the assistant where a skill's `SKILL.md` file is. The plugin root is that file's absolute path without its last three parts (`/x/skills/NAME/SKILL.md` gives `/x`), and the launcher is in its `scripts/` folder. The helper skill tells the assistant to run it like this:

    python3 -I "<plugin root>/scripts/agency_cli.py" doctor

`<plugin root>` is the installed plugin folder. You can run the same command yourself. Add `--help` to list the commands.

The launcher:

- needs Python 3.10 or newer, and says so if yours is older;
- runs the Agency code that came with the plugin, even if your folder has its own `agency` folder;
- stays in your current folder, so file names you give mean your files;
- refuses to run a command from inside the plugin folder, where an update would lose your files;
- does not write anything into the plugin folder.

Some help and error messages still show `python3 -m agency.NAME`. That form is for a [checkout](../README.md#start-from-a-checkout). With the plugin, use the launcher and put `NAME` after it.

Examples that use `python3 -m examples.…` need a checkout. The launcher does not run them.

The toolkit's approval flags work as they do in a checkout. Some commands write local files without a flag, and `landing` contacts the remote you name without one. See [Scope and safety](../README.md#scope-and-safety).

## Versions and updates

There is one version number. The plugin version is the toolkit version.

- **Claude Code** updates a plugin installed from a Git marketplace only when the version number changes. A new commit with the same number is ignored.
- **Codex** follows the commit for Git marketplaces. `codex plugin marketplace upgrade agency-toolkit` brings in any new commit. Codex may also do this by itself when it starts.

A marketplace added from a local folder behaves differently. Claude Code reads the plugin straight from that folder, so edits apply in the next session or after `/reload-plugins`. Codex keeps a copy. `marketplace upgrade` does not apply to it; run `codex plugin add agency-toolkit@agency-toolkit` again.

Claude Code's documentation says that auto-update is off for most marketplaces that you add yourself. Use the two update commands in the README.

To release a new version, see [Releasing a new version](release.md#releasing-a-new-version).

## What gets copied

Both programs copy the whole repository, including documentation and tests. There is no list of files to leave out.

- The files are about 8 MB. Documentation pictures are most of it.
- Claude Code also keeps its own clone of a Git marketplace. In our test that was about 14 MB more.
- Codex's copy of a Git marketplace includes the Git data, and Codex keeps the clone too. Each is about 15 MB.
- If you add a **local folder**, Claude Code reads the plugin from that folder. Version 2.1.358 also copies the folder's files into its plugin cache when you install, including files Git ignores, such as a `.env` file. Codex copies every file too. Do not install from a folder that holds passwords or keys.

After you uninstall, Claude Code may leave the cached version folder on disk. Its documentation says old versions are removed after 14 days.

## Plugins with the same name

These results come from tests with two copies under different marketplaces.

- **Claude Code** installs both without an error. For a skill both have, the copy installed first wins. A command such as `claude plugin uninstall agency-toolkit`, without the part after `@`, acts on one of them without saying which. Always type the full name.
- **Codex** installs both and lists their skills under identical names. Remove the one you do not want by its full name.

The same **marketplace** name from a different place is also a risk. Claude Code points the name at the new place, and installed plugins then update from there. Codex refuses in some cases, but replaces a local folder with a Git address without warning. Only add an `agency-toolkit` marketplace from a source you trust.

A personal skill with the same name, such as your own `project-kickoff`, stays separate in Claude Code. `/project-kickoff` is yours and `/agency-toolkit:project-kickoff` is the plugin's.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| The skills do not show up | In Claude Code, run `/reload-plugins` or start a new session. In Codex, start a new session. Then check `claude plugin list` or `codex plugin list`. |
| You want to see which skills loaded | `claude plugin details agency-toolkit` lists five. In Codex, `codex debug prompt-input hi` prints what a new session is told, including the skill names. |
| Claude Code says it is already at the latest version | The version number did not change. If a release was just made, refresh with `claude plugin marketplace update agency-toolkit`, wait a minute and update again. |
| Codex still has the skills after you removed the marketplace | Run `codex plugin remove agency-toolkit@agency-toolkit`. |
| Claude Code cannot clone from GitHub because you have no SSH key | Its documentation says to set `CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1`. We did not test this. |
| `python3` is missing or older than 3.10 | Install Python 3.10 or newer and make sure `python3` runs it. |
| The assistant does not know how to run the toolkit | Ask it to use `agency-toolkit:run-agency`. |

## Rerun the install proof

From a checkout, with the program installed:

    python3 scripts/check_plugin_install.py claude
    python3 scripts/check_plugin_install.py codex

The script uses a new, empty home folder and no sign-in. It adds the marketplace, installs, checks the five skills, runs the toolkit from the installed folder, updates, uninstalls and removes. It tests the last commit, not uncommitted edits, unless you add `--working-tree`. Add `--git` to serve the repository from a local Git server, and `--program PATH` to choose the program. Exit status 0 means passed, 1 means a step failed, and 3 means not tested because a program is missing.

## Sources

Official Claude Code documentation:

- <https://code.claude.com/docs/en/plugins/create-marketplace>
- <https://code.claude.com/docs/en/plugins/marketplace-reference>
- <https://code.claude.com/docs/en/plugins/manifest-reference>
- <https://code.claude.com/docs/en/plugins/loading>
- <https://code.claude.com/docs/en/plugins/host-marketplace>
- <https://code.claude.com/docs/en/plugins/cli-reference>
- <https://code.claude.com/docs/en/plugins/components>
- <https://code.claude.com/docs/en/skills>

Codex source code for the plugin and marketplace formats:

- <https://github.com/openai/codex/tree/rust-v0.180.0>
- [core-plugins/src/marketplace.rs](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core-plugins/src/marketplace.rs)
- [core-plugins/src/marketplace_add.rs](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core-plugins/src/marketplace_add.rs)
- [core-plugin-common/src/plugin_id.rs](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core-plugin-common/src/plugin_id.rs)
- [utils/plugins/src/plugin_namespace.rs](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/utils/plugins/src/plugin_namespace.rs)
- [plugin-materialization/src/store.rs](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/plugin-materialization/src/store.rs)
