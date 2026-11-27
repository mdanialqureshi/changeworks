# Build tests: what only a real runner or account can settle

DESIGN §8 lists the cloud-only checks. This file adds what the local build couldn't confirm offline, so each one gets a pass/fail line with a date and a run link when it is tested.

## Build test #7: the main stack, deployed (26 Nov 2026)

`doctor` was green (MFA on the IAM user and root, the signed copy `notes/guardrails.local.md`). `make diff` was read first; then `ChangeworksGuard` was redeployed with `-c alert_email=…` (only the breaker's code changed; both email subscriptions stayed confirmed) and `Changeworks` was deployed alone (`cdk deploy Changeworks --exclusively`, 119 s, `CREATE_COMPLETE`). No GitHub App, webhook secret or plan token exists yet.

| # | Check | Evidence | Result |
|---|---|---|---|
| 7.1 | The stack creates in a real account | `Changeworks` `CREATE_COMPLETE`: 14 Lambdas, state machine `changeworks-item`, the table, 4 SSM parameters, dashboard and 5 alarms, two Function URLs | passed 26 Nov 2026 |
| 7.2 | A guard redeploy keeps the email subscriptions when `alert_email` is passed | `cdk diff` without it showed both subscriptions as `destroy`; with it, only the breaker's code changed | passed 26 Nov 2026 |
| 7.3 | The public URLs refuse what they must before the App exists | holdout: a GET returns 405 `{"error":"POST only"}`. ingress: an unsigned POST first returned **502** (`ConfigError: secret 'webhook-secret' is not set`, raised before the signature check). Fixed in 92eec15 and redeployed: it now returns **503** `{"action": "refused", "reason": "not configured"}` | passed 26 Nov 2026 |

Also settled on 26 Nov 2026: **3.1** (below) and **4.2**; **4.3** partly (`status: nothing in flight`).

## Build test #6: the guard stack, deployed (26 Nov 2026)

`ChangeworksGuard` (the Budget, its two topics and the breaker) was deployed on its own, first, in the owner's account on 26 Nov 2026. The account ID and the alert email are not recorded here.

| # | Check | Evidence | Result |
|---|---|---|---|
| 6.1 | The Budget exists as the template says | Budget `changeworks-monthly`, $5 a month, with alerts at $1 and $5 | passed 26 Nov 2026 |
| 6.2 | The breaker is deployed and can run | The breaker Lambda is `Active`, runtime `python3.14`, architecture `arm64` | passed 26 Nov 2026 |
| 6.3 | Both alerts reach the alert email | Both email subscriptions (the $1 topic and the $5 topic) confirmed | passed 26 Nov 2026 |
| 6.4 | `cdk synth` of the real app works | The first real synth failed: CDK refuses one Lambda asset shared between stacks ("Asset is already associated with another stack"), which the per-stack tests missed. Fixed in 654c2c2 (one Lambda `Code` per stack); `tests/infra/test_app.py` now runs `app.py` as `cdk synth` does (f321746) | passed after the fix |

Still open for the guard stack: 3.2 and 3.5 (3.1 passed 26 Nov) (the alarm and the breaker firing for real).

## Build test #1: Claude Code on `ubuntu-24.04` (before any live run)

| # | Check | Why it's open | Result |
|---|---|---|---|
| 1.1 | The sandbox starts (`sandbox.enabled`, `failIfUnavailable: true`); bubblewrap and socat are present or installed in the job | DESIGN §2.4 item 7 | pending |
| 1.2 | `--allowedTools ""` on model stages parses, and leaves no tool callable | The docs don't show an empty value | pending |
| 1.3 | Comma-joined `--disallowedTools WebFetch,WebSearch` parses | The docs show space- and comma-separated forms for `--allowedTools` only | pending |
| 1.4 | `Bash(uv run pytest *)` matches a bare `uv run pytest` as well as `uv run pytest -q` | The docs' word-boundary rule; if it doesn't match, add the bare form | pending |
| 1.5 | With `autoAllowBashIfSandboxed: false`, a sandboxed command outside `--allowedTools` is denied under `dontAsk` | Its default couldn't be read in the docs; we set it explicitly | pending |
| 1.6 | The planted hook, `.mcp.json` server and settings `env` block don't load; `env`, `/proc/*/environ` and `curl` to a non-allowed host fail (the transcript proves it) | DESIGN §2.4 item 4, M4 checkpoint | pending |
| 1.8 | Claude Code actually loaded `.github/changeworks/claude-settings.json`: no settings warning on stderr, and a denied path (`Read(~/.aws/**)`) is refused in the transcript. A file that fails to load is skipped in `-p` mode; the workflow's pre-check catches parse errors and missing keys, but not an unknown key that the pinned version rejects | Workflow builder's finding | pending |
| 1.7 | The plan-limit message's reset time: capture the real text; `errors.reset_at` handles `…|<epoch>`, while relative wording ("resets 3pm") falls back to the default wait | Hand-made fixtures | pending |

## Build test #5: the bought baseline (M1)

`templates/baseline.yml` is linted in baseline mode and its labelling step is run against a hand-made execution file (`tests/workflows/test_baseline_lint.py`, `tests/ops/test_baseline.py`); every claim about the action comes from its public files at commit `4d75e5f390ee76b2e09c1980ecc99ff3a2e088c8` (v1.0.275, the newest release at least 14 days old, per SECURITY.md ASI04), read on 26 Nov 2026. These need the learner's App, plan token and a real runner, on the public demo repo:

| # | Check | Why it's open | Result |
|---|---|---|---|
| 5.1 | Labelling an issue `changeworks:baseline` (as the owner) opens a draft PR from a `baseline/…` branch with at least one commit, and `changeworks baseline record --run <url>` records it `pr-open` (would-merge) | The action's docs say it commits and links a PR page; that the branch exists when the step ends, that `branch_name` is set, and that `gh pr create` works with the App token are runner-only | pending |
| 5.2 | The token's scope: the App's installation page lists only the selected repos; the token minted in the run cannot read a repo outside the installation (`gh api repos/<other>/contents` with it fails) nor push to `.github/workflows/` (no Workflows permission), checked from a planted step that never prints the token; the token step's post-job log shows it revoked | create-github-app-token's defaults (current repo, revoke at job end) are read from its action.yml; GitHub's enforcement is live | pending |
| 5.3 | The run is labelled: the Actions list shows `baseline #<n> · billing_mode=subscription`; the step summary's table shows `billing_mode` `subscription`, engine, model and the PR; the `changeworks-baseline` artifact has usage and turns but no issue, diff or answer text; claude.ai Settings > Usage shows the run inside the plan | Only the template's script is tested offline | pending |
| 5.4 | The lock-down reached Claude Code: no settings warning in the log; a planted repo `.claude/settings.json` hook and `.mcp.json` server do not load; a sandboxed `env` shows none of `CLAUDE_CODE_OAUTH_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, `OVERRIDE_GITHUB_TOKEN`; `curl` to a host off the allowlist fails; `Read(.git/config)` is refused | The action passes `claude_args` through the Agent SDK (shell-parsed, unknown flags to the CLI); that the `settings` input (written to user settings), `--strict-mcp-config` and the env scrub take effect there is runner-only | pending |
| 5.5 | `use_commit_signing: true`: commits arrive as verified App commits and Claude Code is offered no git wrappers (the transcript's tool list) | Read from `src/modes/tag/index.ts`; runner-only | pending |
| 5.6 | A label from someone without write access, or any other label, starts no job (the job's `if:` skips it; the action's write check is the second line) | GitHub's event payload and the action's actor check | pending |
| 5.7 | On the private bench repo, the action's `git fetch` works after `actions/checkout` with `persist-credentials: false` (the action puts the App token on `origin` itself) | Private-repo auth is not testable on the public demo | pending |
| 5.8 | The `claude` step's outputs are the action's own: `branch_name` names the `baseline/…` branch that holds the commits, and the run's `GITHUB_OUTPUT` has no line the session wrote (v1.0.275 predates v1.0.290's fix that restores `GITHUB_OUTPUT` when the session ends; the sandbox should keep the session out of `$RUNNER_TEMP`) | Release notes of v1.0.290; the sandbox's write limits are runner-only | pending |
| 5.9 | `scripts/app_manifest.py --baseline` makes an App whose settings page shows Contents, Issues, Pull requests (and Metadata read) only and no active webhook, and the repos get `BASELINE_APP_PRIVATE_KEY` and `BASELINE_APP_CLIENT_ID` | The manifest without `hook_attributes` (GitHub's manifest docs mark it optional) and the conversion are tested against a fake; GitHub's acceptance is live | pending |

## Other open items

- Replace the hand-made fixtures in `tests/fixtures/claude_code/` and `tests/fixtures/providers/` with captured runs (IDs redacted).
- Find, run and time the steps that revoke the plan token (RUNBOOK, DESIGN §2.4 item 6).
- The ruleset test on the public demo repo (DESIGN §9 row 1).
- OIDC: the exact rendered `sub` for the subject template; refusal of the baseline workflow and of a branch copy of `changeworks.yml`. GitHub's OIDC page describes `job_workflow_ref` as the reusable workflow's ref; check that it is present and equals `<owner>/<repo>/.github/workflows/changeworks.yml@refs/heads/main` for a plain (non-reusable) workflow, else drop it from the subject template and pin `workflow_ref` instead (M0b).
- The workflow installs the factory's job code from a pinned commit of the factory repo, so that repo must be public (no secrets live in it).
- The holdout-fetch Lambda serves both payloads: `POST {"item", "stage", "nonce"}` returns `ImplementPayload` (the approved spec) or `VerifyPayload` (patch and holdouts), as typed in `src/changeworks/jobs/__init__.py`; each nonce works once.

## Build test #2: the Lambda handlers on AWS (M0b)

The handlers are tested offline against the in-memory table, moto (DynamoDB, SSM, Step Functions) and fakes for GitHub and the Claude API. These can only be settled in an account or on a real runner:

| # | Check | Why it's open | Result |
|---|---|---|---|
| 2.1 | holdout consumes a nonce once: the conditional put of `HOLDOUT#<execution>` / `USED#<sha256>` succeeds once, then fails | Offline: holdout-fetch now has a PutItem grant conditioned to `HOLDOUT#*` keys (CDK assertion test); the conditional put itself needs real DynamoDB | pending |
| 2.2 | dispatch's `SendTaskSuccess` (api route, paused) and `SendTaskFailure` (api errors) | Offline: dispatch now holds `states:SendTaskSuccess`/`SendTaskFailure` (CDK assertion test); a real task token needs the deployed machine | pending |
| 2.3 | A Step Functions task token survives `workflow_dispatch` as an input and comes back intact in `report` | Token length and characters; the 65,535-character input limit | pending |
| 2.4 | `X-GitHub-Hook-Installation-Target-ID` is the App ID on App webhooks, and `check_suite.app.id` is the App that ran the suite | Ingress uses them to tell our own check run apart from repo CI | pending |
| 2.5 | `check_suite` `completed` arrives for the factory's draft PR head, with `pull_requests` filled in for a same-repo branch | Ingress matches the PR by branch and number | pending |
| 2.6 | `StartExecution` with the same name and input on a running execution returns it without starting another (ingress relies on it after a lost counter) | moto behaves this way; check AWS does | pending |
| 2.7 | The api-route think call (Haiku 5.5, forced `tool_choice`) answers inside the 60 s Lambda timeout for a full triage and spec prompt | The client timeout is 40 s with no retries | pending |
| 2.8 | EMF lines on stdout appear as the ten `Changeworks` metrics with no dimensions | Only the line format is tested | pending |
| 2.9 | The SSM `pause` change takes effect within the 10 s parameter cache on a warm Lambda | Cache TTL tested with a fake clock | pending |
| 2.10 | Function URL events: `requestContext.http.method`, lower-case headers and `isBase64Encoded` bodies as the handlers read them | Event shapes are hand-made | pending |
| 2.11 | The escape monitor's `list_merged_pulls` sees `Reverts owner/repo#n` and `regression-of #n` in real revert PR bodies | Regexes tested on hand-made bodies | pending |
| 2.12 | The think job: `claude -p --tools "" --allowedTools "" --json-schema` returns `structured_output` with no tool available, and `report` posts it | Same open question as 1.2, for the think stage | pending |

## Build test #3: the dashboard and alarms on AWS (M0b)

`tests/infra/test_observe.py` checks the synthesized templates: the `changeworks` dashboard, the six alarms (five in `Changeworks`, `changeworks-breaker-fired` in `ChangeworksGuard`), the warn topic's fixed name and policy, and the always-free counts (6 of 10 alarm metrics, 1 of 3 dashboards, 31 of 50 metrics on it; limits read on the CloudWatch pricing page on 25 Nov 2026). These need an account:

| # | Check | Why it's open | Result |
|---|---|---|---|
| 3.1 | Every alarm reaches the warn topic: `aws cloudwatch set-alarm-state --alarm-name <name> --state-value ALARM --state-reason test` for each of the six, and the `alert_email` gets six messages | The topic policy replaces SNS's default one; the `cloudwatch.amazonaws.com` statement (conditions `aws:SourceAccount` and `aws:SourceArn` `…:alarm:changeworks-*`) is our reading of the docs | passed 26 Nov 2026: `set-alarm-state` on all six; each alarm's history reads "Successfully executed action …:changeworks-warn" |
| 3.2 | Renaming the topics to `changeworks-warn` and `changeworks-trip` on an already-deployed guard stack replaces them: the Budget's two notifications point at the new ARNs and the email subscriptions are confirmed again | CloudFormation replaces a topic whose name changes | pending |
| 3.3 | A 1-day alarm fires during the day the threshold is passed (not only after midnight UTC), and goes back to OK the next day with no data (`notBreaching`) | How CloudWatch aligns and evaluates a 86,400 s period was not testable offline | pending |
| 3.4 | `ApprovalsWaiting` and `AutonomyRevoked` appear in the `Changeworks` namespace, with no dimensions, after a monitor run that has something to report (seed a `TOKEN#gate1` row with `waiting_since` 4 days back on a running execution) | Only the EMF line is tested; the monitor's `states:ListExecutions` grant and the paginator are tested against fakes | pending |
| 3.5 | `changeworks-breaker-fired` goes to ALARM within about 10 minutes of the breaker running (the M0b breaker test) | Lambda `Invocations` arrive with a delay; the alarm uses 5-minute periods | pending |
| 3.6 | The dashboard renders: every widget has data after a smoke run, and the alarm widget shows the guard stack's alarm, which it names by ARN | Widget JSON is tested, not the console | pending |
| 3.7 | After a month, Billing > Free Tier shows CloudWatch alarms, dashboards and custom metrics inside the always-free allowance, on the Free plan as well as the Paid plan | The pricing page doesn't mention the Free plan; custom metrics bill by the metric-hour, so 12 metric names stay under the 10 free metric-months unless runs happen in nearly every hour of the month | pending |

## Build test #4: the operator commands and the bench on AWS (M0b, M7)

`replay`, `status`, `cost`, `metrics`, `autonomy`, `history --remote`, `cloud-check` and `bench` are tested offline: replay runs the real Lambdas, jobs and state machine definition on W-01 to W-06 (W-06 is cloud-check's fixture through the workflow's scripted mode); the others run against replay tables, fakes for boto3 and `gh`, and a synthetic three-task bench (`tests/fixtures/bench/`). These need an account, the App and a real runner:

| # | Check | Why it's open | Result |
|---|---|---|---|
| 4.1 | `changeworks cloud-check --repo <demo>` goes green: every state from Intake to Gate 2, refused at Gate 2, `paid_usd` 0, engines `["scripted"]`, everything cleaned up | Built: with `CHANGEWORKS_ENGINE=scripted` the template skips every Claude Code step in implement, think and review (the token steps carry `if: vars.CHANGEWORKS_ENGINE != 'scripted'`, which lint now requires) and runs `python -m changeworks.jobs.scripted`, which replays the recorded fixture shipped in the package (`jobs/recorded/cloud-check/`); `report` sends `engine` `scripted` and store writes it. Replay W-06 runs that job code through the real Lambdas and state machine to `refused_at_gate2` with every cloud-check state and a record cloud-check's judge accepts. Only a live run proves the deployed stack end to end: the webhook, the dispatched runs on a real runner, the App's PR and repo CI on the demo repo | pending |
| 4.2 | `changeworks cost` reads the Budget's month to date | The Budget is named `changeworks-monthly` (stack and CLI share the name, checked by a test); cost asks for it by name and falls back to listing for a stack deployed before the name. Needs `budgets:ViewBudget` for the operator | passed 26 Nov 2026: `AWS month to date: 0.00 of 5.00 USD (Budget changeworks-monthly)` |
| 4.3 | `changeworks status` shows the right state and gate for an item waiting at Gate 1 | Needs `states:ListExecutions` and `states:GetExecutionHistory` for the operator (`aws login`); history read newest first, 25 events | pending |
| 4.4 | GitHub's billing API gives Actions minutes left: `gh api /users/<owner>/settings/billing/actions` (included minus used), or on the enhanced billing platform `/users/<owner>/settings/billing/usage?year=&month=` (minutes used, included from `--included-minutes`) | Which endpoint the owner's account answers, the `gh` scope it needs (`gh auth refresh -s user`), and whether usage `quantity` is raw or multiplied minutes; until then `--minutes-left N` from the billing page works | pending |
| 4.5 | Bench mode on the private bench repo: with `bench_repos` in `/changeworks/models`, a resolvable task ends `AutoOrGate → Merge → Merged → Record`, the PR stays open and unmerged, `main` is untouched, and no `REPO#` `MERGE#` evidence is written | Replay proves the path; the merge Lambda's read of `models.bench_repos` through the 10 s parameter cache is unproven on AWS | pending |
| 4.6 | The bench's holdouts, seeded under the prefix `holdout/`, run in verify: the job writes them to `.changeworks-holdout/holdout/`, a holdout that finds the repo from its own path two levels up still reaches the clone root, and junit IDs read `holdout/<file>::<test>` | The prefix rule is ours; the bench's tests locate the repo from their own path | pending |
| 4.7 | `bench` files the comment thread before the label, and the factory's triage ignores it unless it asks (replies are only comments after the ask) | The injection-in-a-comment-thread task can only be judged with that known; record what the run shows | pending |
| 4.8 | The scorer runs locally on `MERGE.head_sha` (fetched by sha from the PR branch before it is deleted), with `uv run --frozen --offline` and a scrubbed environment | Needs the bench target's packages in the local uv cache; fetching an unadvertised sha needs the branch to exist, so scoring happens before tidy | pending |
| 4.9 | `history --remote` then `metrics --from` reproduce the bench's numbers from the ledger, with route labels | `report` now sends the engine that ran and store writes it on `ATTEMPT#`, `TRIAGE#`/`DRAFT#` and `REVIEW#`; a run with any scripted step reads `script` (replay W-06), a live one `live`. Unproven on AWS: the numbers themselves | pending |
| 4.10 | The think and review jobs' `claude -p --json-schema` with `stages.review.REVIEW_SCHEMA` returns a review the review stage accepts (replay found the job's own schema was refused: fixed 26 Nov 2026) | Only the scripted model has answered it | pending |
| 4.11 | A frozen task whose `base_sha` is not `main`'s head (one that starts from another branch) is skipped with the force-push command, and runs after `main` is moved to it | The bench never force-pushes; the operator moves `main` | pending |
| 4.12 | In a scripted run, the Actions log of implement, think and review shows the token step, the Claude Code install and the settings check as skipped, and the scripted step as run; the run's `Set up job` lists no `CLAUDE_CODE_OAUTH_TOKEN` | GitHub's docs say a skipped step's `env` is not evaluated, so the secret never enters an environment; the template and lint test only the `if:`s | pending |
| 4.13 | Every job of one run reads `vars.CHANGEWORKS_ENGINE` the same: the report step's `ENGINE` matches what the model jobs did (a mismatch fails the stage `engine_mismatch` rather than mislabel it) | Whether `vars` is fixed at run creation or read per job is not stated in the docs; cloud-check sets the variable before opening the issue and restores it after the execution ends | pending |
| 4.14 | `uv pip install "changeworks @ git+https://…@<sha>"` on the runner installs the recorded fixture (`changeworks/jobs/recorded/cloud-check/*`) and the scripted step finds it; the review job's new scripted-only `setup-uv` and job-code steps work there | A locally built wheel ships the files and its code finds them (checked 26 Nov 2026); the install from the pinned commit is runner-only | pending |
| 4.15 | The recorded patch passes verify on the demo repo: diff policy, the repo's check command and holdouts offline in docker, then the repo's own CI on the draft PR | Found 26 Nov 2026 before any live run: the demo repo (quillstack-billing) has `test_every_doc_is_linked_from_the_index`, so a new `docs/cloud-check.md` failed its check (`1 failed, 237 passed`). The fixture now adds `cloud-check.md` at the repo root (still a docs path; no docs-index test sees it); with the patch applied the demo's check gives `236 passed`. The live verify run is still to come | partly settled |
