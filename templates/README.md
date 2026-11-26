# Templates for a target repository

These files go into each repository the factory works on (DESIGN §2.1,
§2.3, §2.4, §3). Copy them on the default branch, fill in the
placeholders, lint, and merge through code-owner review.

| Template | Goes to | What it is |
|---|---|---|
| `changeworks.yml` | `.github/workflows/changeworks.yml` | The factory's hands: the implement run (`prepare` → `implement` → `report`) and the verify run (`verify` → `review` → `report`). `workflow_dispatch` only. |
| `claude-settings.json` | `.github/changeworks/claude-settings.json` | The settings the `implement` step passes with `--settings`: hooks off, sandbox on and fail-closed, no unsandboxed retry, egress only to PyPI, file tools kept off protected paths and out of credential files. |
| `ISSUE_TEMPLATE/factory-bug.yml` | `.github/ISSUE_TEMPLATE/factory-bug.yml` | The issue form for the `bug` class. You write the other five (`test`, `docs`, `lint-types`, `deps-fix`, `small-feature`) as `factory-<class>.yml`. |
| `CODEOWNERS` | `.github/CODEOWNERS` | Code owners for the protected paths only, so the ruleset blocks factory merges that touch them. |
| `factory.toml` | `factory.toml` (repo root) | The repo map (map file, check script and command, code and test dirs) and per-class budgets. |

## Fill in before installing

| Placeholder | In | Replace with |
|---|---|---|
| `__FACTORY_OWNER__` | `changeworks.yml` | the GitHub account that hosts your `changeworks` repo |
| `__FACTORY_COMMIT__` | `changeworks.yml` | the full 40-character commit of `changeworks` the jobs should run |
| `__CODE_OWNER__` | `CODEOWNERS` | your GitHub login |

The workflow installs the factory's job code (`changeworks.jobs`) from
that pinned commit into `$RUNNER_TEMP`, never from the target's
workspace, so the factory repo must be public (or the install step needs
a read-only token, which this template deliberately does not have).

Repository settings the workflow reads (Settings → Secrets and
variables → Actions):

- secret `CLAUDE_CODE_OAUTH_TOKEN`: from `claude setup-token`, run by you
  after signing `notes/guardrails.md` (usage credits off). Deleting the
  secret does not invalidate the token.
- variable `CHANGEWORKS_FETCH_URL`: the holdout-fetch function URL.
- variable `CHANGEWORKS_CALLBACK_ROLE_ARN`: the stack output
  `CallbackRoleArn`.
- variable `CHANGEWORKS_ENGINE` (optional; leave unset): `changeworks
  cloud-check` sets it to `scripted` for its run and puts it back
  afterwards. While it is `scripted`, no Claude Code step runs and the
  token is never read; the jobs replay the recorded cloud-check fixture
  ($0) and refuse any other issue.

## Check it

```bash
uv run python -m changeworks.workflow_lint .github/workflows/changeworks.yml
```

The linter refuses an unfilled placeholder, an action not pinned to a
full commit SHA, `id-token` outside `report`, the plan token anywhere but
the `claude` steps' own `env:`, and any `claude` call without the
lock-down flags and sandbox settings. Its docstring lists every rule.

## Why it is shaped this way

- **Only `report` can call back.** It alone has `id-token: write`, holds
  no model credential and runs no repo or patch code. The callback role
  trusts the exact OIDC `sub` of this file on the default branch, so a
  branch copy of the workflow or the bought baseline's workflow is
  refused. That is a cloud test (M4 checkpoint); the linter cannot see
  IAM.
- **`implement` has no GitHub token at all** (`permissions: {}`): it
  restores the base tree from `prepare`'s artifact instead of checking
  out, which also works in a private bench repo. `uv sync --frozen` runs
  before the token exists; the token is set only on the `claude` step,
  with `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` and the sandbox. The patch
  is made afterwards with a copy of `.git` taken before Claude Code ran,
  and with system and global git config, hooks and fsmonitor off.
- **`verify` runs the patch it judges, offline.** It fetches patch and
  holdouts once, applies the diff policy to a scratch index before any
  code runs, runs `uv sync --frozen` on the *base* tree (the only step
  with network), then runs every repo command in
  `docker run --network none --read-only --tmpfs /tmp`. The interpreter
  and virtualenv live outside the workspace and are mounted read-only.
- **`review` is tool-less** (`--tools ""`, `--json-schema`) and has no
  checkout; the patch reaches it fenced as untrusted data.

## Build tests this template depends on (cloud only)

1. The Claude Code sandbox starts on `ubuntu-24.04` with the AppArmor
   profile the workflow installs. If it does not, `failIfUnavailable`
   stops the `claude` step and the plan-token route stays off (DESIGN
   §2.4 item 7).
2. M4 checkpoint: a planted hook, `.mcp.json` server and settings `env`
   block do not load; `env`, `/proc/*/environ` and `curl` to a host off
   the allowlist fail; the run's transcript proves it.
3. M4 checkpoint: the callback role refuses the baseline workflow and a
   branch copy of this file.
4. The pinned Claude Code version accepts every key in
   `claude-settings.json` (a rejected file is skipped in `-p`, so check
   the run's stderr for "did not load" before the first live item).
