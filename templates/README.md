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
| `baseline.yml`, `baseline-settings.json` | `.github/workflows/baseline.yml`, `.github/changeworks/baseline-settings.json` | The bought baseline (M1): see "Bought baseline" below. |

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
  after signing your `notes/guardrails.local.md` (usage credits off).
  Deleting the secret does not invalidate the token.
- variable `CHANGEWORKS_FETCH_URL`: the holdout-fetch function URL.
- secret `CHANGEWORKS_CALLBACK_ROLE_ARN`: the stack output
  `CallbackRoleArn`. A secret, not a variable, because the ARN holds
  your AWS account ID and the demo repo's Actions logs are public:
  GitHub masks secrets in logs, never variables.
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

## Changing a protected file later

The ruleset makes every change to `.github/`, `factory.toml` and the
other code-owned paths wait for a code-owner review and for
`changeworks/verify`. Neither can arrive for your own change: GitHub
never lets a pull request's author approve it, and `changeworks/verify`
comes only from factory runs. With no bypass, you could never repin
`__FACTORY_COMMIT__` or edit `CODEOWNERS` again. A direct push is
refused with `push declined due to repository rule violations`.

The fix: when you create the ruleset, add **Repository admin** to its
bypass list in **For pull requests only** mode. Then:

1. Open a pull request with the change (never push to `main`).
2. Read the diff, then merge it with **Merge without waiting for
   requirements to be met (bypass rules)**.

The factory's App is not an admin, so it still can't merge past the
ruleset. Every bypass shows on the pull request, and direct pushes stay
blocked.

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

## Bought baseline

`baseline.yml` (to `.github/workflows/baseline.yml`) and
`baseline-settings.json` (to `.github/changeworks/baseline-settings.json`)
are the M1 baseline the factory must beat (DESIGN §4): Anthropic's
Claude Code GitHub Action, pinned to v1.0.275's commit (the newest
release at least 14 days old, the factory's pin rule), on your plan
token, with the factory's model (`claude-haiku-5-5`), `--max-turns 40`,
`--setting-sources user`, `--strict-mcp-config`, `--permission-mode
dontAsk`, the same Bash allow-list and the same sandbox. Label an issue
`changeworks:baseline` (only people with write access can start it);
the action commits to a `baseline/…` branch through the GitHub API and
the next step opens a draft PR. Every run is labelled
`billing_mode=subscription` in its name, its step summary and its
`changeworks-baseline` artifact.

Set up, once per repository:

1. Create the baseline's own GitHub App (not the factory's, not the
   official Claude app, whose install grants more):
   `uv run python scripts/app_manifest.py --baseline --repo
   OWNER/demo --repo OWNER/bench` (logged in to `gh` as an admin of
   both). Its manifest grants exactly Contents, Issues and Pull requests
   write and has no webhook; the script checks the App GitHub made
   against that, then puts the private key in each repo's Actions secret
   `BASELINE_APP_PRIVATE_KEY` (on `gh`'s stdin, never printed or written
   to disk) and the client ID in the variable `BASELINE_APP_CLIENT_ID`.
   It refuses a repo that already has the secret. Then open the install
   URL it prints and install the App on **only select repositories**:
   the same repos.
2. Settings → Secrets and variables → Actions: secret
   `CLAUDE_CODE_OAUTH_TOKEN` (as above).
3. Lint: `uv run python -m changeworks.workflow_lint
   .github/workflows/baseline.yml`. A workflow that uses the action is
   linted in baseline mode: every factory rule, plus the action's
   `claude_args` and `settings`, its inputs (checked against the pinned
   `action.yml`), the App token's three permissions on this repo only,
   the job's `contents: read`, `issues: labeled` as the only trigger,
   and the labels. The module docstring says why each factory rule
   does or doesn't apply.
4. After a run: `uv run changeworks baseline record --run <run URL>
   --prices prices.json [--task T-01]` adds it to `runs/baseline/`
   (`ledger.jsonl`, `history.jsonl` and its labels), engine
   `claude-code-action`; `changeworks metrics --from
   runs/baseline/history.jsonl` reads it as it reads a factory export.
   A PR opened counts as the baseline's would-merge; M7's scorer judges
   its branch head.

Know the limits: no holdouts, no hash-bound gates, no ledger of its own
(what M2–M6 add). The pinned action bundles Claude Code 2.1.323,
while the factory pins 2.1.326: M7's report must state that binary
difference. v1.0.275 predates the action's fix that restores
`GITHUB_OUTPUT` when the session ends (v1.0.290); the sandbox's write
limits keep the session out of `$RUNNER_TEMP`, and build test 5.8
checks the step outputs on a real run. While the job runs, the action writes the App
token into `.git/config` (the settings deny `Read(./.git/**)`; the token
is revoked when the job ends). The job holds no `id-token`, so it
cannot ask the callback role for anything; M4's test that the role
refuses the baseline workflow uses a copy given `id-token: write`.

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
