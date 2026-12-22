# Local promotion of a verified change

`agency.promote` takes a change that has passed `agency.change finalize` and puts it on a new topic branch in a bare repository on the same machine. It is a Python API; there is no command line entry point.

## Use

`evidence` holds the keyword arguments of `agency.change.finalize_change`: the test receipt, the pre-test review, the post-test signoff, the digests, the actors, the generation and the timestamps. The gate is run again from these, so a saved "passed" result is not accepted in their place.

```python
from pathlib import Path
from agency import promote

args = dict(
    repo=Path("./my-repo"),
    patch_path=Path("./out/change.patch"),
    destination="/absolute/path/to/delivery.git",
    topic_branch="agency/add-rounding",
    base_branch="main",
    evidence=evidence,
)
plan = promote.preview_promotion(**args)   # writes nothing
# A person reads the plan and approves its digest.
result = promote.promote_change(approval=plan["approval"], **args)
```

`result["status"]` is `delivered`, or `already_delivered` when the branch already holds exactly this commit.

## What is checked

- The patch file still has the reviewed SHA-256, and it and the allowlist reproduce the tested approval digest.
- The applied files have the reviewed bytes, and the committed objects hold those same bytes.
- The commit has one parent, the reviewed revision. It is dated from that parent, so a retry produces the same commit id.
- The destination base branch is at the reviewed revision, before delivery and after it.
- The topic branch starts with `agency/`, differs from the base branch, and is only ever created. An existing branch with other content is refused.
- The approval digest covers the repository, destination, branches, revision, generation, actors, files, digests and test results.

## Changes tested in isolation

Isolation is optional and needs a [supported Linux host](isolation.md). To deliver a change whose tests ran in the sandbox:

1. Run `python3 -m agency.isolation preview` with the reviewed patch, the same allowed files and the same timeout. Approve its top-level `digest`.
2. Run `python3 -m agency.change verify` as usual, adding `--isolated --isolation-digest <digest>`. The ordinary `--approval-digest` is still required. If the sandbox is unavailable, no tests run and no receipt is saved.
3. Add `"isolation_digest": "<digest>"` to the post-test signoff.
4. Pass `--isolation-digest <digest>` to `python3 -m agency.change finalize`, or include `isolation_digest` in `evidence` for promotion.

In Python, `agency.change.verify_change` takes `isolated=True` and `isolation_digest`.

The test receipt records the isolation digest, the policy and the checks that passed. Finalize requires the policy and checks to equal the current ones in `agency.isolation`, and the digest to match both the caller's approval and the signoff. Promotion then derives the digest again from the patch. If the isolation policy has changed since the run, preview and test again.

### Preview, finalize and delivery

| Step | Runs tests | Writes to the destination | Approval needed |
|---|---|---|---|
| `agency.isolation preview` | No | No | None; it produces the isolation `digest` |
| `agency.change verify --isolated` | Yes, in the sandbox | No | `--approval-digest`, `--isolation-digest` and `--approve-tests` |
| `agency.change finalize` | No | No | `--isolation-digest`, matching the receipt and signoff |
| `preview_promotion` | No | No | None; it produces the delivery `approval` digest |
| `promote_change` | Yes, again, if the records claim isolation | Yes, creates the topic branch | `approval`, plus `approve_tests=True` if the records claim isolation |

A passed finalize or a promotion preview delivers nothing. Only `promote_change` delivers.

When isolation is required, `evidence` must include `isolation_digest`, and both calls must set `require_isolation=True`. Here `args` is as in [Use](#use):

```python
plan = promote.preview_promotion(require_isolation=True, **args)   # runs no tests, writes nothing
# A person reads the plan, then approves its digest and a new test run.
result = promote.promote_change(
    approval=plan["approval"],   # the exact digest from this preview
    approve_tests=True,          # consent to run the tests again
    require_isolation=True,      # refuse ordinary records
    **args,
)
```

`preview_promotion` never runs tests. For an isolated change, the plan includes `isolation` and `isolation_rerun: true`, both covered by the approval digest, so an ordinary approval cannot be replayed. For an ordinary run those entries are absent and ordinary promotions are unchanged. Isolation claims in an ordinary run's records are refused unless the caller supplies an `isolation_digest`; an ordinary receipt with no claim cannot satisfy one.

`require_isolation` defaults to `False`. Without it, ordinary records are accepted and no tests are rerun, so someone who can rewrite the records can remove the isolation claims and `isolation_digest` to get an ordinary promotion. If isolation matters, pass `require_isolation=True` to both `preview_promotion` and `promote_change`; set it in your own code, not from the records.

To deliver an isolated change, `promote_change` requires both the exact preview `approval` digest and explicit `approve_tests=True`. Before any write to the destination, `promote_change` runs a fresh `agency.isolation.verify` for the reviewed revision, patch, allowlist, timeout and current isolation policy, and verifies that the fresh run's digest, checks, applied files and test-tree digest match the reviewed change. If the sandbox is unavailable or the rerun fails, promotion fails closed and nothing is pushed. The delivery result includes `isolation_rerun_result` with the fresh run's digest, policy, checks, `tests_sha256`, `results_sha256` and `tests_run`.

## Destination rules

The destination must be an absolute, canonical path (no symlinks, no whitespace) to a bare repository separate from the source. URLs are refused. A destination with any hook file other than `*.sample` is refused.

The base and topic branches must be ordinary branches. A symbolic ref is refused, including one whose target does not exist, and so is a branch reached through a filesystem symlink. `HEAD` may point at a branch as usual.

Only these settings may appear in the destination `config`; any other key is refused, including includes, hooks, URL rewrites and hidden refs:

- `core.`: `repositoryFormatVersion`, `fileMode`, `bare`, `ignoreCase`, `precomposeUnicode`, `symlinks`, `logAllRefUpdates`, `sharedRepository`
- `extensions.`: `objectFormat`, and `refStorage` when it is `files` or `reftable`
- `receive.`: `autogc`, `denyCurrentBranch`, `denyDeleteCurrent`, `denyDeletes`, `denyNonFastForwards`, `fsckObjects`
- `gc.auto`, `transfer.fsckObjects`, `user.name`, `user.email`
- `remote.<name>.`: `url`, `fetch`, `mirror`

A destination holding a `config.worktree` or `commondir` file is refused, whatever the file contains.

Branch readback runs outside any repository, so the caller's working directory and its Git config do not affect it. Only the exact `refs/heads/<branch>` counts; other refs that end in the same path are ignored.

## Limits

- Delivery creates a branch only. It does not merge, publish, deploy or activate anything.
- If the base branch moves, the receipt is stale: review and test again. This also applies to a retry after a successful delivery.
- If the base branch moves during delivery, an error is raised and the new topic branch remains for a person to review.
- Destinations with other settings must have those settings removed or use a separate delivery repository.
- The destination config is checked before delivery, and the topic branch again just before the push. These checks are not a lock: another process that changes the destination in between is not excluded.
- The evidence records are unsigned local files, and both repositories must be trusted. These checks do not authenticate who wrote a record and are not a sandbox.
- For records claiming isolation, `promote_change` runs the actual tests again in the sandbox before any write to the destination. Matching records alone cannot stand in for that run. It does **not** close the unsigned-record gap: it does not authenticate the author, the reviewer or any record, and does not show that a review or the earlier test run happened.
- A passing rerun is only as honest as the tests. Untrusted test code can [misreport its own result](isolation.md#limits).
