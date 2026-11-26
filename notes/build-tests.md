# Build tests: what only a real runner or account can settle

DESIGN §8 lists the cloud-only checks. This file adds what the local build couldn't confirm offline, so each one gets a pass/fail line with a date and a run link when it is tested.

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
| 2.1 | holdout consumes a nonce once: the conditional put of `HOLDOUT#<execution>` / `USED#<sha256>` succeeds once, then fails | The stack grants holdout table **read only**, so the put is denied (403 on every fetch) until a narrow write grant is added | pending |
| 2.2 | dispatch's `SendTaskSuccess` (api route, paused) and `SendTaskFailure` (api errors) | The stack grants `states:SendTask*` to ingress and gate only | pending |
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
| 3.1 | Every alarm reaches the warn topic: `aws cloudwatch set-alarm-state --alarm-name <name> --state-value ALARM --state-reason test` for each of the six, and the `alert_email` gets six messages | The topic policy replaces SNS's default one; the `cloudwatch.amazonaws.com` statement (conditions `aws:SourceAccount` and `aws:SourceArn` `…:alarm:changeworks-*`) is our reading of the docs | pending |
| 3.2 | Renaming the topics to `changeworks-warn` and `changeworks-trip` on an already-deployed guard stack replaces them: the Budget's two notifications point at the new ARNs and the email subscriptions are confirmed again | CloudFormation replaces a topic whose name changes | pending |
| 3.3 | A 1-day alarm fires during the day the threshold is passed (not only after midnight UTC), and goes back to OK the next day with no data (`notBreaching`) | How CloudWatch aligns and evaluates a 86,400 s period was not testable offline | pending |
| 3.4 | `ApprovalsWaiting` and `AutonomyRevoked` appear in the `Changeworks` namespace, with no dimensions, after a monitor run that has something to report (seed a `TOKEN#gate1` row with `waiting_since` 4 days back on a running execution) | Only the EMF line is tested; the monitor's `states:ListExecutions` grant and the paginator are tested against fakes | pending |
| 3.5 | `changeworks-breaker-fired` goes to ALARM within about 10 minutes of the breaker running (the M0b breaker test) | Lambda `Invocations` arrive with a delay; the alarm uses 5-minute periods | pending |
| 3.6 | The dashboard renders: every widget has data after a smoke run, and the alarm widget shows the guard stack's alarm, which it names by ARN | Widget JSON is tested, not the console | pending |
| 3.7 | After a month, Billing > Free Tier shows CloudWatch alarms, dashboards and custom metrics inside the always-free allowance, on the Free plan as well as the Paid plan | The pricing page doesn't mention the Free plan; custom metrics bill by the metric-hour, so 12 metric names stay under the 10 free metric-months unless runs happen in nearly every hour of the month | pending |
