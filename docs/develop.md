# Develop, Deliver, and Verify

This guide walks through the Agency development workflow: generating an independently reviewed single-file patch from a trusted local Git repository, inspecting and committing it yourself, optionally opening a gated GitHub pull request on a new `agency/` branch, and verifying the remote branch SHA read-only.

## Scope and boundaries

- **Trusted repository and machine only.** Scratch workspaces narrow what Git does, but they are not a sandbox.
- **Approved non-secret input only.** Do not pass live secrets, credentials, tokens, or sensitive paths. `agency.develop` rejects sensitive directories (such as `.git`, `.github`, `.ssh`, `.aws`), sensitive filenames/extensions (such as `.env`, `.pem`, `.key`), null bytes, and common secret patterns.
- **Different providers required.** The reviewer (`--reviewer`) must be a different provider than the author (`--provider`).
- **No automatic execution, merge, deployment, or activation.**
  - `agency.develop` never mutates or pushes your source repository and never executes repository code (`.py` replacements are syntax-checked only via `compile`).
  - `agency.pull` pushes one new `agency/<name>` branch and opens one unmerged pull request (`merge: "never"`). It never merges, never retries, and runs no repository hooks or scripts.
  - `agency.landing` is read-only (`git ls-remote --refs`). A verified remote SHA proves only that the remote advertises that commit at `refs/heads/<branch>`—never checkout, merge, deployment, or runtime activation.

## Step 1: Preview and generate a reviewed single-file patch

Start with a trusted local repository that has its own real `.git` directory and note the full 40-character lowercase commit SHA you want to edit (`git rev-parse HEAD`).

Preview first (default; makes no external calls and writes no patch):

```bash
python3 -m agency.develop \
  --repo /path/to/trusted/repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --file src/example.py \
  --request "Fix the greeting punctuation." \
  --provider claude \
  --reviewer neon \
  --output /tmp/example.patch
```

When the preview looks right, add `--approve` to clone that exact commit into a temporary detached scratch workspace, generate the replacement, syntax-check `.py` files, and run independent review:

```bash
python3 -m agency.develop \
  --repo /path/to/trusted/repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --file src/example.py \
  --request "Fix the greeting punctuation." \
  --provider claude \
  --reviewer neon \
  --output /tmp/example.patch \
  --approve
```

You can also supply a local candidate file instead of an author model with `--replacement /path/to/candidate.py` (in which case `--provider` is optional, while `--reviewer` is still required).

**Limits and checks (`agency.develop` / `agency.workspace` / `agency.review`):**
- Source file must be a single tracked regular UTF-8 file smaller than `12 KiB` (`12288` bytes); replacement text must be valid UTF-8 up to `1,000,000` bytes.
- Commits containing symlinks or submodules are refused before checkout.
- Review fails closed on any provider error, malformed or duplicate-key JSON, schema mismatch, or `patch_sha256` mismatch.
- `--output` must not already exist (refuses to overwrite; created with mode `0600`) and is written only when the independent review returns `decision: "accept"` for the exact diff SHA-256.
- `--timeout` must be a positive integer in seconds (default `150`) and applies to each model/review call.
- Exit `0`: preview or accepted patch written. Exit `1`: rejected review or any error. Exit `2`: malformed command line.

## Step 2: External human inspection, testing, and commit

Agency does not apply patches to your repository or run your test suite. Inspect the patch, apply it in your own working tree, run your tests, and commit locally:

```bash
cat /tmp/example.patch
cd /path/to/trusted/repo
git apply /tmp/example.patch
# Run your own test suite here
git add src/example.py
git commit -m "Fix greeting punctuation"
```

Record the base commit SHA (`git rev-parse main`) and the new local commit SHA (`git rev-parse HEAD`) for the optional delivery step.

## Step 3 (Optional): Approval-digest gated GitHub pull request

`python3 -m agency.pull` requires a trusted local repository, a trusted machine, and an authenticated `gh` CLI session for `github.com`.

Run a preview first (contacts nothing and prints an `approval` SHA-256 digest bound to every field):

```bash
python3 -m agency.pull \
  --repo /path/to/trusted/repo \
  --target owner/repo \
  --base main \
  --base-sha 0123456789abcdef0123456789abcdef01234567 \
  --branch agency/fix-greeting \
  --revision fedcba9876543210fedcba9876543210fedcba98 \
  --title "Fix greeting punctuation"
```

Inspect every field in the JSON preview, then pass the exact `approval` digest to `--approve`:

```bash
python3 -m agency.pull \
  --repo /path/to/trusted/repo \
  --target owner/repo \
  --base main \
  --base-sha 0123456789abcdef0123456789abcdef01234567 \
  --branch agency/fix-greeting \
  --revision fedcba9876543210fedcba9876543210fedcba98 \
  --title "Fix greeting punctuation" \
  --approve <64-char-hex-digest-from-preview>
```

**Limits and exit codes (`agency.pull`):**
- `--branch` must be a new `agency/<name>` branch different from `--base`; pushing uses `--force-with-lease` against an absent ref and refuses existing branches.
- `--title` must be one printable line of at most 200 characters.
- Confirms `--base-sha` before and after pushing, opens one pull request, and verifies the opened PR matches the approved `target`, `base`, `base_sha`, `branch`, `revision`, `title`, `state: "open"`, and `merged: false`.
- Exit `0`: preview or verified delivery. Exit `2`: refused before anything was sent. Exit `3`: partial work (prints fixed manual recovery steps; never retries automatically).

## Step 4 (Optional): Independent read-only branch verification

Verify independently that the remote advertises the exact commit SHA on `refs/heads/<branch>`:

```bash
python3 -m agency.landing \
  --remote https://github.com/owner/repo.git \
  --branch agency/fix-greeting \
  --expected fedcba9876543210fedcba9876543210fedcba98
```

**Limits and exit codes (`agency.landing`):**
- `--remote` accepts only an `https://` URL (no embedded credentials, query string, or fragment) or an absolute path to a local bare Git repository.
- `--expected` must be a full lowercase hexadecimal SHA (40-character SHA-1 or 64-character SHA-256).
- Runs read-only `git ls-remote --refs` with global/system Git config, prompts, redirects, and non-allowed protocols disabled.
- Exit `0` only when the remote advertises the exact expected SHA on `refs/heads/<branch>`; exit `1` on any mismatch, invalid input, timeout, or error.
- Verification confirms remote ref visibility only; it does not mean the branch is merged, deployed, or active.
