# Using skill guides in a team

The repository's `skills/` directory holds longer guides, one per `<id>/SKILL.md`. You can give chosen guides to chosen roles in an [offline team assembly](assembly.md). Nothing is loaded unless you name it.

A catalog comes in two formats:

| | Schema 1 (inline) | Schema 2 (`SKILL.md` opt-in) |
| --- | --- | --- |
| Guide text | `guide` field in the JSON, up to 2000 characters | named files under `skills_dir`, up to 16,384 bytes each |
| Screening | control characters and secret-like patterns | the same, plus some prompt-injection patterns, front matter and symlink checks |
| No term matches | may fill a place left after built-in guides | not selected |

The rest of this page covers schema 2.

The steps below assume a repository checkout. An installed Python package may not include `skills/`. To have Claude Code or Codex use these guides as skills, [install the plugin](plugins.md) instead.

## Choose guides

Save this as `guides.json` in the repository root:

```json
{
  "schema_version": 2,
  "skills_dir": "skills",
  "skills": [
    {
      "id": "prove-checks-both-ways",
      "version": "1.0.0",
      "roles": ["tester"],
      "terms": ["validator", "prove-checks-both-ways"]
    }
  ]
}
```

- `skills_dir` is the directory you approve. A relative path starts from the manifest's own directory.
- `id` is the guide's directory name.
- `version` is a label you choose. The guide files have no version of their own.
- `roles` lists who may receive the guide.
- `terms` are lowercase words that match it to a request, and at least one must match for the guide to be selected. A term joined by hyphens or underscores matches when all its words appear, so adding the `id` as a term lets a request ask for the guide by name.

The manifest decides which directory is read and which roles receive each guide. `skills_dir` is not confined to the manifest's folder, so use only a manifest you wrote or have reviewed.

## Assemble

Save this as `team.json` beside it:

```json
{
  "project": "sample-cli",
  "request": "Build a csv validator module",
  "team": "build",
  "catalog_path": "guides.json",
  "routes": [
    {
      "provider": "local-sim",
      "host": "local",
      "roles": ["planner", "tester", "builder", "reviewer"],
      "slots": 4,
      "used": 0,
      "available": true,
      "cost": 0
    }
  ]
}
```

Then run this from the repository root:

```sh
python3 -m agency.assemble team.json
```

The tester's `skills` list starts with `prove-checks-both-ways`, followed by the built-in `testing` guide. Other roles do not receive it. This is a preview; no worker runs.

## Selection limits

- One manifest can name up to 64 guides. The [supplied set](guide-index.md) has four.
- Assembly gives each role at most two guides. Matching guides come first, ordered by the number of matching terms and then by manifest order. Built-in guides follow.
- A listed guide whose terms do not match is left out, even if the role has a free place. It is never used as a fallback.
- Every listed file is still read and checked, so one invalid guide fails the whole manifest.
- To see more matches for a role, call `agency.catalog.select_skills` with `limit` up to 8.

## Safety and changes

- A guide is passed on whole or rejected. It is never shortened. Files over 16,384 bytes fail.
- The directory, guide folders and `SKILL.md` files must not be symlinks.
- Front matter may contain only `name` and `description`, and `name` must match the directory.
- Invalid UTF-8, control characters, and text matching the secret or prompt-injection patterns are rejected. These patterns do not catch everything, so review a guide before using it.
- Guides are text. Agency does not run commands or code found in them, but a worker may act on what it reads.
- Files are read again for each assembly. If a selected guide changes, the preview digest changes too, so an earlier approval no longer matches.

## Python

```python
from agency.catalog import load_skills_directory

guides = load_skills_directory("skills", [
    {
        "id": "delivery-verification",
        "version": "1.0.0",
        "roles": ["reviewer"],
        "terms": ["delivery-verification"],
    },
])
```

This returns the same entry shape as `load_catalog`. To use guides in assembly, pass a manifest as `catalog_path`.
