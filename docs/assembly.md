# Offline Team Assembly Preview

`python3 -m agency.assemble` builds an offline, explainable team assembly preview from a single UTF-8 JSON input file. It combines five stdlib-only modules:

- `agency.roster` — public roles, built-in skill slugs, team templates, and task dependency decomposition
- `agency.catalog` — roster-derived curated guides and optional explicit versioned JSON skill catalog import
- `agency.context` — project- and role-scoped context selection, explicit journal memory loading, safety filtering, and a UTF-8 byte budget
- `agency.routing` — explainable route selection, local capacity ledger usage merging, and caller policy filtering
- `agency.assemble` — orchestrator and CLI that ties all four together and attaches a canonical SHA-256 `digest`

Nothing is dispatched, no network calls are made, and no files are modified by `agency.assemble`.

## Prerequisites

- Python 3.10+ using only the standard library (no third-party packages or dependency installs).
- A clean checkout of this repository (run commands from the repository root so `python3 -m agency.assemble` resolves `agency`).
- A single UTF-8 JSON input file up to `1,048,576` bytes (1 MiB) containing `request`, `project`, and `routes` (plus optional `entries`, `team`, `catalog_path`, the all-or-nothing triplet `journal_path`, `journal_keys`, `journal_roles`, and optional routing/pool controls `route_policy`, `preferred_by_role`, `usage_db`, and `pools`).

## CLI Usage

```sh
python3 -m agency.assemble path/to/assembly-input.json
```

- **Exit code `0`**: prints the JSON assembly preview to `stdout`.
- **Exit code `2`**: prints `{"error": "..."}` to `stderr` when arguments, JSON syntax, file size, schema fields, safety checks, or route eligibility fail.

Related local CLI commands for optional SQLite inputs:

```sh
# Record a project note in a local journal for journal_path / journal_keys / journal_roles
python3 -m agency.memory --db path/to/journal.sqlite --project sample-cli remember parser-rule "The cli parser rejects empty arguments with exit code 2."

# Record and release active slot claims in a local capacity ledger for agency.routing.routes_with_usage
python3 -m agency.capacity --db path/to/capacity.sqlite claim job-1 --slots local=4 remote=2 --eligible local remote
python3 -m agency.capacity --db path/to/capacity.sqlite release job-1 local --verified
```

## Choose a Team and Guides

Set `team` yourself when you know the kind of work. If you omit it, assembly matches keywords in the request and falls back to `build`, so a request such as "Write a welcome letter" gets a build team.

| Work | `team` | Roles |
| --- | --- | --- |
| Writing | `docs` | `researcher`, `writer`, `reviewer` |
| Research | `research` | `researcher`, `analyst`, `writer`, `reviewer` |
| Building | `build` | `planner`, `tester`, `builder`, `reviewer` |

To add your own guides, set `catalog_path` to a JSON catalog. A relative path starts from the directory where you run the command. Without `catalog_path`, only the built-in guides are used; a `skills/` directory is never loaded automatically. Browse the [skill guide index](guide-index.md) for supplied guides, and see [Using skill guides in a team](skills.md) for the catalog format and a runnable example.

Each role gets at most two guides, and matching custom guides come before the built-in one chosen for that role:

- **One matching custom guide**: the role gets it plus its chosen built-in guide.
- **Two or more matching custom guides**: they fill both places, and the role loses its built-in guide.

The two catalog formats differ when no term matches. A schema 1 (inline) guide for the role can still fill a place left after the built-in guides. A schema 2 (`SKILL.md`) guide is left out unless at least one of its terms matches.

To keep the built-in guide, make sure no more than one custom guide matches each role for the request. Narrow `roles` and `terms` in the catalog, then check each worker's `skills` in the preview.

The chosen built-in guide depends on the request. For example, a `builder` request that mentions `python` gets `python-stdlib` first, so one matching custom guide leaves no place for the general `implementation` guide.

## Python API Reference

### `agency.assemble.assemble`

```python
from agency.assemble import assemble

preview = assemble(
    request,
    project="sample-cli",
    routes=routes,
    entries=entries,
    team=None,              # Optional; inferred from request keywords, defaults to "build"
    catalog_path=None,      # Optional; explicit local JSON skill catalog path
    journal_path=None,      # Optional; must be provided with journal_keys and journal_roles
    journal_keys=None,
    journal_roles=None,
    route_policy=None,      # Optional; dict forwarded to agency.routing.apply_policy
    preferred_by_role=None, # Optional; {role: provider} forwarded to choose_route(preferred=...)
    usage_db=None,          # Optional; explicit local agency.capacity SQLite ledger path
    pools=None,             # Optional; {"policy": {...}, "pools": {...}} for agency.pools
)
```

- **Limits**: `MAX_REQUEST_CHARS = 4096` (sourced from `agency.catalog.MAX_REQUEST_CHARS`), `MAX_PROJECT_CHARS = 128`, `MAX_INPUT_BYTES = 1_048_576`, `DEFAULT_SKILL_LIMIT = 2`, `DEFAULT_CONTEXT_BUDGET = 4096`.
- **Input validation**: rejects empty strings, disallowed control characters, prompt-injection and secret-like patterns in `request`, `project`, `entries[*]["text"]`, loaded journal entries, and provider names, plus path separators (`..`, `/`, `\`) in `project` and provider names. Local file paths (such as `usage_db`) are never emitted into the preview or transmitted prompts.
- **Routing policy and pools**:
  - `usage_db`: merges active slot claims via `agency.routing.routes_with_usage` before policy filtering and route selection.
  - `route_policy`: filters candidate routes via `agency.routing.apply_policy` (`local_only`, `max_cost`, `allowed_providers`, `blocked_providers`, `min_free_slots`, `min_remaining`); unknown keys and empty results fail closed.
  - `preferred_by_role`: passes per-role `preferred` provider to `agency.routing.choose_route`; fails closed if the preferred provider is unavailable.
  - `pools`: validates an explicit `{"policy": {...}, "pools": {...}}` object using `agency.pools.PoolPolicy`, `agency.pools.parse_pools` with real-time freshness (`int(time.time())`), and `agency.pools.route_availability`. Rejects permissive overrides (such as `allow_unknown: true` or caller-supplied `now`) and fails closed with explainable refusals when pools are exhausted, stale, or unconfigured.
- **Return shape**: `project`, `request`, `team`, `workers` (each with `role`, `depends`, `skills`, `context`, `route`), and `digest` (hex SHA-256 of the canonical JSON with `sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False` before `digest` is added). Legacy specs without `route_policy`, `preferred_by_role`, or `pools` preserve this exact shape; when any of those options are supplied, a normalized `routing_policy` summary is included before hashing so `digest` binds both effective routing policy and chosen host/provider.

### `agency.roster`

- `ROLES`: 10 public roles (`planner`, `builder`, `tester`, `reviewer`, `researcher`, `architect`, `debugger`, `writer`, `analyst`, `auditor`).
- `SKILLS`: 14 built-in skill slugs and guides.
- `TEAMS`: 14 team templates (`build`, `feature`, `bugfix`, `refactor`, `research`, `design`, `review`, `docs`, `release`, `security`, `performance`, `prototype`, `investigation`, `migration`).
- `select(team: str, request: str) -> list[dict]`: returns ordered role steps with `role`, `skill`, `guide`, `job`, and `needs`.

### `agency.catalog`

- `CURATED_SKILLS`: derived directly from `agency.roster.SKILLS` (version `"1.0.0"`), role defaults, and role keyword rules.
- `load_catalog(catalog_path: str | Path) -> tuple[dict, ...]`: loads a regular (non-symlink) UTF-8 JSON file up to `MAX_CATALOG_BYTES = 131_072` with exact top-level keys `schema_version` (`1`) and `skills` (up to `MAX_CUSTOM_SKILLS = 64`, each with exact keys `id`, `version`, `roles`, `terms` up to `MAX_TERMS_PER_SKILL = 16` / `MAX_TERM_LEN = 32`, and `guide` up to `MAX_GUIDE_CHARS = 2000`). Rejects duplicate keys, unknown roles, curated ID collisions, invalid Unicode/control characters, and secret-like patterns with `CatalogError`. Schema version `2` instead has exact top-level keys `schema_version`, `skills_dir`, and `skills`, and reads each named `SKILL.md` from that directory. It also screens those files for some known injection phrases, which schema `1` guides are not checked for. See [Using skill guides in a team](skills.md).
- `select_skills(role: str, request: str, *, catalog_path=None, limit=2, selected=None) -> list[dict[str, str]]`: enforces `MAX_REQUEST_CHARS = 4096` and `limit` in `1..8` (`MAX_LIMIT = 8`), returning entries with `id`, `version`, `guide`, and `reason`. When `selected` (a step from `agency.roster.select`) is passed — as `agency.assemble.assemble` does — that roster-selected skill is placed first among curated built-ins (`"roster selection for role '<role>' (curated)"`), followed by other keyword-matched role rules and the role default. Overall order is matched custom skills (most matched terms, catalog order, `id`), then curated built-ins, then unmatched schema `1` custom skills, truncated to `limit`. Unmatched schema `2` guides are never returned.

### `agency.context`

- `load_journal_entries(project, journal_path, keys, *, roles, priority=0) -> list[dict]`: loads approved project memory entries by explicit `keys` from a regular (non-symlink) local SQLite journal (`agency.journal.Journal`), emitting entries with `id = "journal:<key>"`, `project`, `roles`, `text`, and `priority`.
- `select_context(project, role, request, entries, *, budget=4096, journal_path=None, journal_keys=None, journal_roles=None) -> list[dict]`: validates each entry against required keys (`id`, `project`, `roles`, `text`) and optional `priority` (`int`, default `0`; `bool` and unknown keys rejected). When `journal_path`, `journal_keys`, and `journal_roles` are all provided, appends loaded journal entries before filtering.
- Filters to exact `project` match, `role` membership, non-risky `text` (`is_risky_text` / `check_safe_text` reject control characters, prompt-injection patterns, and secret-like patterns), and at least one shared token with `request`.
- Sorts by `(-matched_terms, -priority, id, original_index)` and packs greedily within `budget` UTF-8 bytes. Returns items with `id`, `text`, and `reason`.

### `agency.routing`

- `choose_route(role: str, routes: list[dict], *, preferred: str | None = None) -> dict[str, str]`: validates required keys (`provider`, `host`, `roles`, `slots`, `used`, `available`) and optional keys (`remaining`, `cost`, `readiness`); rejects unknown keys and `bool` values for integer fields. `readiness` is an object with exactly `observed_at` and `expires_at` (non-negative integer Unix seconds, `expires_at >= observed_at`); a route outside that window is not eligible.
- Normalizes local host aliases (`local`, `localhost`, `127.0.0.1`, `::1`) to `"local"` and remote aliases (`remote`, `cloud`, `hosted`) to `"remote"`; other non-empty hostnames are preserved as remote.
- Excludes offline routes (`available: false`), role mismatches, full routes (`slots - used <= 0`), exhausted quotas (`remaining <= 0`), and paid routes (`cost > 0`) unless `preferred` explicitly selects that provider.
- Orders eligible routes by local before remote, lower `cost`, lower utilization ratio (`used / slots`), more free slots, then input order. Raises `RoutingError` if none qualify. Returns `provider`, `host`, and `reason`.
- `routes_with_usage(routes: list[dict], db: str | Path) -> list[dict]`: returns a copy of `routes` with active claim counts (`status = 'active'`) from an explicit local `agency.capacity` SQLite ledger merged into `used` as `min(max(used, ledger_active), slots)`. Fails closed with `RoutingError` on missing, unsafe, or unreadable ledgers; never creates a ledger or probes hosts.
- `apply_policy(routes: list[dict], *, local_only=False, max_cost=None, allowed_providers=None, blocked_providers=None, min_free_slots=None, min_remaining=None) -> list[dict]`: filters routes by caller policy constraints and fails closed with `RoutingError` if none qualify.

## Runnable Synthetic Example

Save the following synthetic input as `assembly-example.json`:

```json
{
  "project": "sample-cli",
  "request": "Fix bug in python cli parser test coverage",
  "routes": [
    {
      "provider": "local-sim",
      "host": "localhost",
      "roles": ["debugger", "tester", "builder"],
      "slots": 4,
      "used": 1,
      "available": true,
      "remaining": 20,
      "cost": 0
    },
    {
      "provider": "remote-review",
      "host": "hosted",
      "roles": ["reviewer"],
      "slots": 2,
      "used": 0,
      "available": true,
      "cost": 0
    }
  ],
  "entries": [
    {
      "id": "ctx-parser",
      "project": "sample-cli",
      "roles": ["debugger", "builder"],
      "text": "The cli parser rejects empty arguments with exit code 2.",
      "priority": 10
    },
    {
      "id": "ctx-tests",
      "project": "sample-cli",
      "roles": ["tester", "reviewer"],
      "text": "Keep python test coverage deterministic without network calls.",
      "priority": 5
    }
  ]
}
```

Run the CLI from the repository root:

```sh
python3 -m agency.assemble assembly-example.json
```

### Expected Evidence

The command exits with `0` and prints a deterministic JSON preview containing `project`, `request`, `team`, `workers`, and a 64-character hex `digest`:

- **Team and roles (`team: "bugfix"`)**:
  - Omitting `team` matches `bug` and `fix` to `"bugfix"` in `agency.roster.TEAMS`:
    1. `debugger` (`depends: []`)
    2. `tester` (`depends: ["debugger"]`)
    3. `builder` (`depends: ["debugger"]`)
    4. `reviewer` (`depends: ["builder", "tester"]`)
- **Skills (`limit=2` per worker, roster-derived curated guides)**:
  - `debugger`: `debugging` (`"roster selection for role 'debugger' (curated)"`).
  - `tester`: `testing` (`"roster selection for role 'tester' (curated)"`).
  - `builder`: `python-stdlib` (`"roster selection for role 'builder' (curated)"`), then `implementation` (`"default curated guide for role 'builder'"`).
  - `reviewer`: `code-review` (`"roster selection for role 'reviewer' (curated)"`).
- **Context (`budget=4096` UTF-8 bytes per worker)**:
  - `debugger` and `builder` receive `ctx-parser` with `"reason": "matched 2 term(s); priority=10"` (`cli`, `parser`).
  - `tester` and `reviewer` receive `ctx-tests` with `"reason": "matched 3 term(s); priority=5"` (`python`, `test`, `coverage`).
- **Routes**:
  - `debugger`, `tester`, and `builder` select `local-sim` on `local` (normalized from `localhost`) with `"selected local-sim on local (local); role=<role>; free_slots=3/4; cost=0; remaining=20"`.
  - `reviewer` selects `remote-review` on `remote` (normalized from `hosted`) with `"selected remote-review on remote (remote); role=reviewer; free_slots=2/2; cost=0"`.

## Explicit Limits

- **No dispatch or subscription probing**: `agency.assemble` only produces an offline JSON preview. It never invokes providers, never sends prompts, never checks live accounts or subscriptions, and never mutates local or remote state.
- **Explicit route and ledger metadata**: `agency.assemble` uses caller-supplied `routes`; `agency.routing.routes_with_usage` can merge active slot counts from an explicit local `agency.capacity` SQLite ledger, but neither queries live hosts or providers.
- **Explicit local inputs only**: `entries`, optional `catalog_path`, and optional `journal_path` / `journal_keys` / `journal_roles` are supplied explicitly by the caller. The modules do not scan home directories, environment variables, git history, or external memory stores.
- **Advisory guides only**: skill guides and context entries are static text. They cannot execute commands, import modules, or grant permissions.
