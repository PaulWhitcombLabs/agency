# Live Route Readiness

`agency.readiness` checks whether the `neon` and `claude` routes you configured actually answer, then feeds the results to the existing route choice. It is opt-in: without approval it only prints what it would check.

| Module | What it tells you |
| --- | --- |
| `agency.doctor` | Which tools are on PATH. Runs nothing. |
| `agency.pools` | How much allowance you recorded for each provider. |
| `agency.readiness` | Whether a provider answered one fixed prompt, locally or over a trusted SSH alias. |
| `agency.routing` | Which route to use, given those facts. |

## Choose the Neon model

`neon` has no default model. Before using it, set `AGENCY_NEON_MODEL` to the exact model ID you want, as your installed `agy` names it:

```sh
export AGENCY_NEON_MODEL=gemini-4-neon-high
```

- **Neon models only.** The value must look like `gemini-<version>-neon`, with an optional suffix such as `-high`. It is passed unchanged as the single `--model` value, without a shell. If you leave out the suffix, `agy` decides the effort level.
- **No fallback.** If the value is missing or invalid, the call fails before any process starts, and the error does not repeat the value. `claude` is unaffected.
- **Not a secret.** Put only a model ID in it, never a key or token.
- **Set it on each machine.** For a remote host, set it there, where the non-interactive SSH command can see it. Your local value is not sent. Remote errors are generic, so a missing value there is not named in the report.
- **Format check only.** Agency does not check that your account offers the model or which model `agy` reports using. A preview does not check the variable; an approved check reports a missing or invalid value as `failed`.
- **Not part of plan approval.** The variable is read at each call, and the approval digest does not cover it. Keep it unchanged between approving and running a plan, and check readiness again after changing it.

## Command

The input is a JSON object with a `routes` list in the [`agency.routing` format](assembly.md#agencyrouting). An assembly input file works unchanged: its `usage_db`, `route_policy` and `pools` are applied before anything is checked, as `assemble` does. Routes they remove do not appear in the report. With `--role`, `preferred_by_role` is used unless you pass `--preferred`.

```sh
# Preview: starts no process and uses no network
python3 -m agency.readiness routes.json --role builder

# Check local providers
python3 -m agency.readiness routes.json --role builder --approve

# Also check one trusted SSH alias
python3 -m agency.readiness routes.json --role builder --approve --approve-host worker-a
```

The output is JSON with a `report` and a `choice`. `choice` is the selected route when `--role` and `--approve` are both given and a route is ready; otherwise it is `null`.

| Exit code | Meaning |
| --- | --- |
| `0` | Preview printed, or a usable route was found |
| `1` | Checks were approved but no usable route is ready |
| `2` | Invalid arguments or input, or the input's own limits could not be applied or leave no route |

## Python

```python
from agency.readiness import apply_readiness, verify_routes
from agency.routing import choose_route

report = verify_routes(routes, role="builder", approve=True, approved_hosts=["worker-a"])
route = choose_route("builder", apply_readiness(routes, report))
```

`apply_readiness` returns route copies, which also work with `routes_with_usage`, `apply_policy` and `assemble(..., routes=..., pools=...)`. `verify_routes` knows only the routes you pass it. To respect claimed slots and policy before checking, pass it the output of `routes_with_usage` and `apply_policy`.

## What is checked

- **Eligible routes only.** A route is checked only if `choose_route` could pick it: marked available, with a free slot, quota left and a matching role. Paid routes are checked only when their provider is `preferred`.
- **Only hosts you named.** A remote host must match an approved alias exactly, including case. The generic hosts `remote`, `cloud` and `hosted` are always skipped, even if approved, because they do not name a machine. Use the real SSH alias instead.
- **One probe per provider and host**, one at a time, in route order, up to 8 per run.
- **The same path as real work.** Local checks use `providers.run_model`; remote checks use `remote.run_remote` and its fixed receiver command.
- **A fixed prompt.** It contains no project data. The reply must match exactly, and it is never stored or printed.

Each result has a `provider`, `host`, `status`, `reason` and `observed_at`. The status is `ready`, `failed`, `skipped` or `planned` (preview only). A host that is not a plain SSH alias, such as an address or a login, is reported as `<invalid-host>`; several of them for one provider share one result.

## When a route becomes unavailable

`apply_readiness` keeps a route available only if it has a `ready` result no older than `max_age` seconds (default 300, maximum 3600). Routes that failed, timed out, were skipped, are missing from the report or have a future timestamp become unavailable. So do routes with a generic or invalid host, whatever the report says. A route you marked `available: false` stays that way.

`max_age`, `now` and every `observed_at` must be whole, non-negative numbers of seconds. Booleans, decimals and text are rejected with `ValueError`.

If no route is left, `choose_route` raises `RoutingError`. Its message says `offline` for these routes; the reason for each one is in the report.

## Expiry in saved plans

Each route that `apply_readiness` keeps available carries the time its evidence was observed and the time it expires in the optional `readiness` field (`{"observed_at": <int>, "expires_at": <int>}`), so it stays with the route when you save it as JSON or pass it through usage, policy and pools without altering `roles`.

- **`agency.routing.choose_route`** treats a route outside its `readiness` window as unavailable (`readiness expired`). A malformed `readiness` object is rejected with `ValueError`.
- **`agency.assemble`** treats a route outside its window as unavailable. It picks another usable route or refuses the plan. A malformed window is an error. The chosen route's window appears in the plan as `readiness`.
- **`agency.supervise`** assembles the plan again on every call, so an old approval cannot run an expired route. The approval digest covers the window, so renewed evidence needs a new approval.
- **During a run**, the window is checked again before each role is sent. Once it has passed, remaining roles on that route are `blocked`; a role already sent is allowed to finish.

An interrupted run cannot resume with expired or renewed evidence under the same run ID. Check the routes again, then preview and approve a new run ID. Choose a `max_age` that covers the time you need to approve and run the plan.

You can check saved routes again after they expire. `verify_routes` and the command ignore the old window when deciding what to check, but every other eligibility and approval rule still applies: nothing is sent without `--approve`, and remote hosts must be named again. Checking does not change the saved routes or file. Pass the new report to `apply_readiness` to get copies with a fresh window; the old ones still cannot be dispatched. A malformed window is still an error.

Routes that did not come from `apply_readiness` have no `readiness` field and never expire.

## Limits

- Each probe has a time limit (default 60 seconds, maximum 120), and so does the whole run (default 180, maximum 300). Stopping a timed-out process can take a few seconds more.
- A probe is a real model call and uses a small amount of the provider's allowance. It does not claim a capacity slot.
- A `ready` result means the provider answered at that moment. It does not measure remaining quota or guarantee that the next job succeeds.
- Slots, policy and pools are read once, before the checks. Changes made during a run are not noticed.
- Approval covers an alias, not a machine. Your SSH configuration decides where that alias connects.
- Redaction covers invalid hosts only. Reports include your valid SSH aliases and are not signed. Keep them local and use only reports you produced.
- Other providers, including registered callbacks, have no live check and become unavailable in `apply_readiness`. Keep those routes out of the list you pass to it.
- Remote hosts must already be set up as described in [Distributed Remote Workflow](remote-work.md#trusted-host-vs-provisioning).
