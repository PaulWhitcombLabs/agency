# Local 2-File Git Change Guide

This guide walks through generating, independently reviewing, and verifying a 2-file unified Git patch against a pinned local commit using `agency.change`, `agency.bundle`, and `agency.acceptance`.

## Scope and Safety Boundaries

- **No automatic execution**: Preview is the default. Reading repository files, calling author/reviewer models, and running tests are all refused until you supply explicit opt-in flags.
- **Consent is two-stage**:
  1. **Review consent** (`--approve` in `agency.bundle` or `--approve-review` in `agency.change preview`) authorizes reading the named tracked UTF-8 files, generating the patch, and running independent review.
  2. **Test consent** (`--approve-tests` plus the exact 64-hex `--approval-digest`) authorizes applying the patch in a disposable detached clone and running the fixed stdlib `unittest` suite.
- **Limits of a trusted project**: These tools are for trusted developer inputs only. They narrow Git operations and `unittest` execution inside a disposable clone, but they are **not** a security sandbox and do not contain hostile code. Agency itself does not run custom shell commands, install dependencies, or request network access during acceptance verification. That does not restrict your test code (or the patched code it imports): in an ordinary run it executes with your user's permissions and can start programs, reach the network, and read or write host files outside the disposable clone. User-entered actor names (`--author`, `--reviewer`, `--active-reviewer`) are caller-supplied labels and do **not** cryptographically authenticate signers.
- **Optional isolation (Linux only)**: With bubblewrap already installed and unprivileged user namespaces allowed, `agency.isolation verify`, or `agency.change verify --isolated --isolation-digest <digest>`, runs the tests in a sandbox with no network and without your home directory or source repository mounted; if the sandbox is unavailable, no tests run. `agency.acceptance verify`, and `agency.change verify` without `--isolated`, are not sandboxed. The sandbox still exposes some read-only host paths and is not a guarantee against hostile code. See [Isolated Acceptance Tests](isolation.md) for access rules and limits.
- **Landing scope (manual apply/commit only)**: None of these CLIs modify your source repository or create commits, branches, tags, or pushes. Applying and committing a verified patch is always a manual step.

## Prerequisites

- A local Git repository (for example `./my-repo`) with a clean target commit (`REVISION`, a full 40-character lowercase hex commit SHA).
- Two tracked, non-secret UTF-8 source files (for example `src/calculator.py` and `src/formatter.py`). Test files, hidden paths, and sensitive build/credential files are rejected by the allowlist validator.
- A `tests/` directory with `unittest`-discoverable tests. A run with zero discovered tests, or with every test skipped, is never treated as passing. A partly skipped run can pass.

## Paired Workflow (`python3 -m agency.change`)

`agency.change` combines `agency.bundle`, `agency.acceptance`, and `agency.evidence.acceptance_gate` into three ordered subcommands: `preview`, `verify`, and `finalize`.

### 1. Dry-Run Preview (No File Reads, No Model Calls, No Tests)

```bash
python3 -m agency.change preview \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --generation gen-1 \
  --file src/calculator.py \
  --file src/formatter.py \
  --request "Add rounding support and format currency output consistently." \
  --provider author-provider \
  --reviewer reviewer-provider \
  --patch-output ./out/change.patch \
  --review-output ./out/review.json
```

This validates arguments and prints a preview JSON summary without reading source files or calling external providers.

### 2. Approved Pre-Test Patch Review and Offline Approval Digest

Add `--approve-review` to generate the 2-file patch in a scratch workspace, syntax-check Python files without executing them, submit the exact unified diff to the independent reviewer, and compute the offline `approval_digest` and independent `expected_applied_files_sha256`:

```bash
python3 -m agency.change preview \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --generation gen-1 \
  --file src/calculator.py \
  --file src/formatter.py \
  --request "Add rounding support and format currency output consistently." \
  --provider author-provider \
  --reviewer reviewer-provider \
  --patch-output ./out/change.patch \
  --review-output ./out/review.json \
  --approve-review
```

If accepted, this writes `./out/change.patch` and `./out/review.json` (`kind: "pre_test_review"`, refusing to overwrite existing files) and prints:

- `reviewed_patch_sha256`: 64-hex SHA-256 of the reviewed whole patch.
- `expected_applied_files_sha256`: 64-hex SHA-256 of the reviewed post-patch file contents, computed independently from the scratch replacements before tests run.
- `approval_digest`: 64-hex canonical digest binding `revision`, sorted `allowlist`, fixed `unittest` command, `patch_sha256`, and `timeout`.

No tests are executed in this phase.

#### Use Operator-Reviewed Candidate Files

If you already have the changed files, for example from a supervised run, pass them with `--replacement FILE=PATH` instead of calling an author model. First read the output yourself and save the full text of each changed file as a regular UTF-8 file outside the repository. A candidate is a whole file, not a diff or a raw model reply.

```bash
python3 -m agency.change preview \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --generation gen-1 \
  --file src/calculator.py \
  --file src/formatter.py \
  --replacement src/calculator.py=./candidates/calculator.py \
  --replacement src/formatter.py=./candidates/formatter.py \
  --request "Add rounding support and format currency output consistently." \
  --provider author-provider \
  --reviewer reviewer-provider \
  --patch-output ./out/change.patch \
  --review-output ./out/review.json
```

- Without `--approve-review`, this checks the arguments and lists the candidate paths. It does not open the candidates, so a missing file or a symlink is only refused in the approved run.
- With `--approve-review`, it reads the candidates and calls only the reviewer. The author provider is not called.
- Every `--file` needs exactly one `--replacement`, and no other files may be named. Malformed, duplicate, missing, symlinked, or hardlinked candidates are refused before the reviewer is called or anything is saved.
- `--provider` is still required. Here it is your statement of who wrote the candidates, and it is recorded as `author`. It must differ from `--reviewer`. Nothing checks it, and no record links the candidates to a supervised run or proves who wrote them. Name the actual author, so that the reviewer is really independent.

Approving the review does not approve tests or delivery. Continue with `verify` and `finalize` below, using the same author label for `--author`.

### 3. Digest-Bound Test Run and Test Receipt (`verify`)

`verify` runs the acceptance tests once and saves a test receipt. It does not take a post-test signoff: passing `--signoff-record` to `verify` (or `review_result` to `agency.change.verify_change`) is refused before any test runs, because a signoff that exists before the test run is not evidence of a later review.

Supply `--review-record ./out/review.json`, the saved pre-test patch review record from step 2 (checked for exact `author`, `reviewer`, `revision`, `generation`, `reviewed_patch_sha256`, and `approval_digest`; its `expected_applied_files_sha256` is carried into the receipt), and `--receipt-output`, a new file path (an existing path is refused before tests run).

```bash
python3 -m agency.change verify \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --patch ./out/change.patch \
  --allow src/calculator.py \
  --allow src/formatter.py \
  --reviewed-patch-sha256 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --approval-digest bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --approve-tests \
  --generation gen-1 \
  --author author-provider \
  --reviewer reviewer-provider \
  --review-record ./out/review.json \
  --receipt-output ./out/receipt.json
```

If the tests pass, this prints `status: "tests_passed"` and writes `./out/receipt.json` (`kind: "test_receipt"`) containing `generation`, `revision`, `author`, `reviewer`, `reviewed_patch_sha256`, `expected_applied_files_sha256`, `approval_digest`, and the `receipt` from `agency.acceptance.verify`. If the tests fail, no receipt file is written. This step does not run the acceptance gate and is not a final approval.

### 4. Post-Test Signoff Bound to the Receipt (`finalize`)

After step 3, the reviewer writes a separate signoff JSON object (`./out/signoff.json`) with `kind: "post_test_signoff"`, `decision: "accept"`, `author`, `provider`, `revision`, `generation`, `patch_sha256`, `applied_files_sha256`, `approval_digest`, and the `tests_sha256` and `results_sha256` copied from `receipt` in `./out/receipt.json`.

`finalize` never runs tests. It reads the three records, checks them against the supplied approvals, requires the signoff's `tests_sha256` and `results_sha256` to equal the values in the receipt, and then runs the acceptance gate:

```bash
python3 -m agency.change finalize \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --reviewed-patch-sha256 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --approval-digest bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --generation gen-1 \
  --author author-provider \
  --reviewer reviewer-provider \
  --active-reviewer reviewer-provider \
  --review-record ./out/review.json \
  --receipt-record ./out/receipt.json \
  --signoff-record ./out/signoff.json \
  --tests-completed-at 1000.0 \
  --review-dispatched-at 1010.0 \
  --review-decided-at 1020.0
```

Replace the placeholder 64-hex digests and timestamps with the actual values from step 2 and your external clock.

`finalize` refuses, without running anything:

- a signoff with no valid `tests_sha256` or `results_sha256` (for example one prepared before the test run);
- a signoff whose `results_sha256` or `tests_sha256` differs from the receipt (for example a signoff written for an earlier run, or a receipt edited afterwards);
- a receipt record that is not `kind: "test_receipt"` or that names a different `generation`;
- the pre-test review record or the receipt record passed as `--signoff-record`.

The review, receipt, and signoff records are unsigned local files. These checks confirm that the records agree with each other and with the supplied digests; they do not authenticate who wrote a record or prove that the tests ran. This also applies to the isolation entry of an isolated run, which needs `--isolation-digest` at `finalize` and does not prove that the sandbox ran (see [limits](isolation.md#limits)).

## Standalone CLI Workflow (`agency.bundle` + `agency.acceptance`)

You can also run patch generation/review and acceptance verification separately.

### 1. Generate and Review a 2-File Patch (`agency.bundle`)

Preview (default):

```bash
python3 -m agency.bundle \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --file src/calculator.py \
  --file src/formatter.py \
  --request "Add rounding support and format currency output consistently." \
  --provider author-provider \
  --reviewer reviewer-provider \
  --output ./out/change.patch
```

Execute with `--approve`. This example uses local candidate files (one `--replacement FILE=PATH` per `--file`), so no author model is called. `--provider` is still required: it is your unverified label for who wrote the candidates.

```bash
python3 -m agency.bundle \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --file src/calculator.py \
  --file src/formatter.py \
  --request "Add rounding support and format currency output consistently." \
  --provider author-provider \
  --reviewer reviewer-provider \
  --replacement src/calculator.py=./candidates/calculator.py \
  --replacement src/formatter.py=./candidates/formatter.py \
  --output ./out/change.patch \
  --approve
```

### 2. Compute Offline Acceptance Preview (`agency.acceptance preview`)

```bash
python3 -m agency.acceptance preview \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --patch ./out/change.patch \
  --allow src/calculator.py \
  --allow src/formatter.py \
  --timeout 60
```

Record the returned `digest` value.

### 3. Run Acceptance Tests in a Disposable Clone (`agency.acceptance verify`)

```bash
python3 -m agency.acceptance verify \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --patch ./out/change.patch \
  --allow src/calculator.py \
  --allow src/formatter.py \
  --approval-digest bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --approve-tests \
  --timeout 60
```

## Exact Evidence and the Acceptance Gate

- **Exact evidence**: `agency.acceptance verify` returns a structured `AcceptanceReceipt` containing SHA-256 hashes and metadata (including `digest`, `patch_sha256`, `actual_diff_sha256`, `applied_files_sha256`, `tests_sha256`, `results_sha256`, file paths, the command, `tests_run`, `returncode`, and `output_truncated`), never raw diff or test output. `tests_run` includes skipped tests and the receipt has no skip count, so it does not show how many tests actually executed.
- **Verification checks**: The verifier confirms that the patch matches the approved SHA-256, only allowlisted tracked UTF-8 files were modified (no renames, mode changes, creations, deletions, or untracked files), and the structured `unittest` harness reported every discovered test as run, with no failures, errors, or unexpected successes, and not every test skipped. Skips and expected failures can therefore be part of a passing run. A skip raised in `setUpClass` or `setUpModule` leaves tests uncounted, so that run is refused.
- **Acceptance gate**: `agency.change finalize` first checks that the post-test signoff's `tests_sha256` and `results_sha256` equal the saved receipt's values, then passes the receipt from `agency.change verify`, the separate post-test signoff `review_result` (including `approval_digest`), and the independent expectations (`expected_patch_sha256`, `expected_applied_files_sha256`, `expected_approval_digest`) computed during review/preview—never receipt values compared to themselves—to `agency.evidence.acceptance_gate`. The gate enforces independent `author != reviewer`, active reviewer membership, an `accept` decision bound to the exact digests, matching `revision` and `generation`, and the ordering of caller-supplied timestamps. It cannot tell whether those timestamps are genuine.

## Manual Apply and Commit

After `finalize` passes, inspect and land the patch manually in your local repository on a dedicated branch:

```bash
git -C ./my-repo apply --check ../out/change.patch
git -C ./my-repo apply ../out/change.patch
git -C ./my-repo diff
git -C ./my-repo add src/calculator.py src/formatter.py
git -C ./my-repo commit -m "Add rounding support and consistent currency formatting"
```
