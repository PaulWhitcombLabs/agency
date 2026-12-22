# Isolated Acceptance Tests (Linux, optional)

`agency.isolation` runs the tests from the [changes guide](changes.md) inside an unprivileged Linux sandbox. The disposable clone, patch checks, `unittest` harness and receipt are the existing `agency.acceptance` ones. Only the way the test process starts is different.

If the sandbox cannot be created and checked, no project code runs. There is no fallback to an ordinary run.

## Requirements

- Linux with [bubblewrap](https://github.com/containers/bubblewrap) already installed at `/usr/bin/bwrap` or `/usr/local/bin/bwrap`, owned by root and not setuid.
- Unprivileged user namespaces allowed by the host. Some distributions and containers block them.
- A writable `/var/tmp` that is not a link into `/tmp`, used briefly by the isolation check.

Agency does not install bubblewrap, use `sudo` or change host settings.

## Check the host

```bash
python3 -m agency.isolation check
```

This uses an empty temporary project. It exits `0` if every check passes and `2` if isolation is unavailable.

## Preview, approve and run

```bash
python3 -m agency.isolation preview \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --patch ./out/change.patch \
  --allow src/calculator.py \
  --allow src/formatter.py
```

Use the top-level `digest` from that output, not `acceptance.digest`. It covers the isolation policy as well as the patch, so a digest from `agency.acceptance preview` is refused here.

```bash
python3 -m agency.isolation verify \
  --repo ./my-repo \
  --revision 0123456789abcdef0123456789abcdef01234567 \
  --patch ./out/change.patch \
  --allow src/calculator.py \
  --allow src/formatter.py \
  --approval-digest bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --approve-tests
```

| Exit code | Meaning |
|---|---|
| `0` | Tests passed in the sandbox |
| `1` | Tests failed, timed out or ran zero tests |
| `2` | Refused: invalid input, missing approval or isolation unavailable |

The output holds the normal acceptance receipt under `acceptance`, plus the isolation checks that passed.

## What the tests can access

| Resource | Access |
|---|---|
| Project checkout | Read-only |
| Git history (`.git`) | Hidden; appears empty |
| `HOME`, `TMPDIR`, `/tmp` | Writable, discarded afterwards |
| `/usr`, system libraries, the running Python installation or virtual environment | Read-only |
| Home directory, source repository, the rest of `/etc`, other host files | Not mounted |
| Network, including services on the host's `localhost` | None |
| Environment | The short fixed list set by `agency.acceptance`, with `PATH` replaced by Python's generic default (`os.defpath`) |

Tests that write into the project directory or need its Git history will fail. Write to a temporary directory instead.

Tests that start programs by name find only those on the generic `PATH`, not ones in a virtual environment. Use `sys.executable` to start the same Python. Tests can still see the paths of the checkout and the running Python installation.

If Python's installation directory contains your home directory, the source repository or the workspace, the run is refused because mounting it would expose them.

## What is checked before each run

Immediately before the tests, a small built-in probe runs with the same sandbox settings. It tries to:

- read and write in two temporary host directories holding only a synthetic file, one in the default temporary directory and one in `/var/tmp`;
- write to the checkout;
- list Git history;
- connect to a temporary listener on the host's `localhost`.

The host then checks for itself that no file appeared and no connection arrived. It first connects to the listener directly, so a broken listener cannot pass as a blocked network. It also compares kernel namespace identifiers inside and outside. No external address is contacted.

The sandbox always covers `/tmp`, so the `/var/tmp` file is there to reveal an unintended mount of the host root, `/var` or `/var/tmp`. It cannot reveal every possible extra mount, such as one of an unrelated directory. The probe never opens real host files to find out.

## Use with `agency.change` and `agency.promote`

`agency.change verify` can run tests through `agency.isolation.verify` when explicitly approved. Pass `--isolated` and `--isolation-digest <digest>` (the top-level `digest` from `agency.isolation preview` for the same revision, patch, allowlist, and timeout) in addition to `--approval-digest` and `--approve-tests`. In Python, `agency.change.verify_change` takes `isolated=True` and `isolation_digest`. If the sandbox is unavailable, no tests run and no receipt is saved; there is no fallback to an ordinary run.

The saved test receipt records the isolation digest, policy, and passed checks. `agency.change finalize` then requires `--isolation-digest <digest>` matching both the receipt and `"isolation_digest"` in the post-test signoff, and requires the recorded policy and checks to equal the current ones in `agency.isolation`. Without `isolation_digest`, any record claiming isolation is refused; an ordinary receipt cannot satisfy an isolated finalize. `agency.promote` derives the isolation digest again from the patch and includes an `isolation` entry in the plan and result, covered by its approval digest.

Neither `finalize` nor `preview_promotion` runs tests or delivers anything. Delivery is `agency.promote.promote_change`, which for records claiming isolation needs the exact preview `approval` digest and `approve_tests=True`, and reruns the tests in the sandbox before writing to the destination. Pass `require_isolation=True` to both promotion calls to reject ordinary records; it is off by default. See the [promotion guide](promote.md#changes-tested-in-isolation) for the step-by-step sequence.

## Limits

- **Not a guarantee against hostile code.** The sandbox shares the host kernel and has no system call filter. Use a separate virtual machine for code you do not trust.
- **Only time is limited.** CPU, memory and process counts are not capped. Test output is also held in memory until the run ends.
- **Scratch space uses host memory.** `HOME`, `TMPDIR` and `/tmp` are `tmpfs` mounts, so files written there use RAM or swap until the sandbox exits. Agency sets no size limit. The kernel default is usually half of RAM for each mount, not for all of them together, so tests can exhaust host memory before the timeout. If that matters, run Agency inside a virtual machine, container or control group with a memory limit.
- **Tests can misreport themselves.** They share a process with the harness, so deliberately malicious test code could forge a pass. Isolation limits what tests can reach, not whether they are honest.
- **Committed secrets stay visible.** Tests can read every file in the checked-out commit, and anything stored under `/usr` or in the Python environment.
- **Unsigned local records.** The `agency.change` test receipt and signoff records are unsigned local files. Checking `isolation_digest`, the policy, and the passed checks confirms that the records agree with each other, the current policy, and (during `agency.promote`) the patch; it does not authenticate who wrote them or prove that the sandbox ran. Someone who can rewrite the receipt and signoff consistently with a matching digest can present an ordinary run as an isolated one to `finalize` and `preview_promotion`. `promote_change` then still has to rerun the tests in the sandbox, but that rerun does not authenticate the author, reviewer or records, and tests can still misreport themselves.
