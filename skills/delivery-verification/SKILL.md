---
name: delivery-verification
description: "Use when accepted work is claimed or required to be on a specific remote branch (after a push or merge, including squash or rebase merges), before reporting it as delivered."
---

# Delivery verification

> Commands written `python3 -m agency.NAME` are for an Agency checkout. From an installed plugin, run `python3 -I "<plugin root>/scripts/agency_cli.py" NAME` with the same arguments; the plugin root is this SKILL.md's absolute path without its last three parts (`/x/skills/NAME/SKILL.md` gives `/x`). Stay in the user's folder; never `cd` into the plugin folder.

Show that the accepted content is on the intended remote branch now. A successful push command, a "merged" label or a local branch does not show this.

This applies only when the task includes delivery to a remote. If the work was accepted but not meant to be delivered yet, report "accepted, not delivered" and stop.

## Permissions

- Read-only on the remote: list refs and fetch.
- Fetch only into a disposable clone, so the working copy and its refs stay as they are.
- Use existing, authorized access. Do not add or print credentials.
- Do not push, merge, rebase, revert or delete. If delivery is missing, report it; fixing it needs its own approval.

## Steps

1. Fix the four inputs from the task and review records, not from memory or the current checkout:
   - remote and branch intended;
   - accepted commit `A` (the exact reviewed version);
   - its base `B` (the commit the review compared against);
   - landed commit `M` reported for the push or merge.
   If any is unknown, report **unverified**.
2. Read the remote branch tip `T` with `git ls-remote --refs <remote> refs/heads/<branch>`. Require exactly one line with that exact ref.
3. In the disposable clone, fetch the branch and make sure `A`, `B`, `M` and `T` are all present.
4. Check that `M` is in the branch: `git merge-base --is-ancestor M T`. Exit 0 means yes, 1 means no, anything else means the check did not run.
5. Check the content:
   - **Ordinary merge or fast-forward:** `git merge-base --is-ancestor A T` shows the accepted commit is in the branch's history. Still do the content comparison below, because a later or merge-time change can undo it.
   - **Squash or rebase merge:** `A` is normally *not* an ancestor. That alone does not mean the work is missing, and matching commit messages do not mean it is there. Compare content.
6. List the accepted paths, including deletions: `git diff --name-only --no-renames B A`. An empty list means there is nothing to verify, so report **unverified**.
7. Compare those paths, passing every one of them:
   `git diff --quiet --no-renames --no-ext-diff --no-textconv --ignore-submodules=none A T -- <paths>`
8. **Negative control.** Run the same command with `B` in place of `T`. It must exit 1. If it exits 0, the comparison cannot tell accepted from unaccepted content.

## Reading the comparison

- `A` against `T` exits 0, and the control exits 1: the accepted paths are identical on the branch.
- `A` against `T` exits 1: inspect the difference. Other work may have touched the same files, the merge may have been resolved differently, or the change may have been reverted. Do not call it delivered on file names or a partial match. To call it delivered, show that every accepted hunk is present in `T` and that any merge-time edit was reviewed; rerun the relevant tests on `T` if authorized. Otherwise report **differs**.
- Any other exit status: the comparison failed. Report **unverified**.

## Verification

Report the remote, branch, `A`, `B`, `M`, `T`, the path count, both exit statuses and the time of the check, with one verdict:

- **Delivered**: `M` is in `T`, and the accepted content is shown to be present.
- **Differs** or **not delivered**: state what is missing or changed.
- **Unverified**: an input was missing or a command could not run (access, network, missing objects, timeout). This is neither success nor proof of absence.

"Delivered" says nothing about deployment, installation, release or whether the running system uses the change. Verify those separately if they are claimed.

## Before delivery

This skill does not grant permission to deliver. Whoever does should confirm:

- **Pinned head:** the head being merged is still `A`. If it moved, review the new head first.
- **Visibility:** permission names the destination and whether it is private or public. Approval for private delivery never covers publishing, releasing or widening access; public needs its own explicit approval.

## Acceptance beyond the branch

When the claim is that it installs or works, check each of these in the real target environment, or an approved equivalent you name. Simulated or offline checks do not count as real ones.

- **Clean install:** install the delivered version where no earlier copy, cache or local file can satisfy it. Record the version, commands and results, then exercise the main behavior.
- **Rollback:** restore the previous version and confirm it works. A written plan is not evidence. Run this only where approved.

List every check as passed, failed or **skipped**, with the reason for each skip. A skipped check is never reported as passed.

## In an Agency repository

`python3 -m agency.landing --remote <remote> --branch <branch> --expected <full-sha>` can replace the tip comparison in step 2 once you have a candidate `T`. It accepts an absolute path to a local bare repository or a credential-free HTTPS URL.

- Exit 0 means the branch tip is exactly that commit. It does not compare content.
- Exit 1 means not confirmed: a different tip, an unsupported remote, no access or an invalid input all look the same. Do not read it as "not delivered".

If the branch has moved past `M`, a tip check against `M` fails even though the work may be there. Continue with steps 3 to 8.

## When not to use

- No delivery was requested or claimed.
- Delivery is not to a git branch, such as a package, artifact or running service. Verify that destination directly.
- The work has not been accepted yet. Review it first.
