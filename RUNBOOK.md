# Changeworks runbook

What to do when something goes wrong, or when you're done. Every command runs from the repo root. Prices and settings were checked on **24 Nov 2026**; check them again on the day.

## Signing in to AWS (every terminal)

Every `aws`, `make` and `cdk` command here acts as whoever the AWS profile signs in. Use a separate profile, `changeworks`, never `default`:

1. `aws login --profile changeworks` (AWS CLI 2.32.0 or later). On the sign-in page choose **IAM user**, never root.
2. `aws sts get-caller-identity --profile changeworks`: the ARN must end in `:user/<name>`, never `:root`.
3. `export AWS_PROFILE=changeworks`, once in every terminal, before any `aws`, `make` or `cdk` command. This keeps a root session left in `default` from ever being used.

If root was ever signed in to `default`, drop that session with `aws logout --profile default`. An `aws login` left waiting in another terminal can sign `default` in again, so close it. `uv run changeworks doctor` prints the profile it checked (`aws profile`), and fails when `AWS_PROFILE` is unset and `default` is root.

## If you see a charge

Do these in order. Don't stop to investigate first: stopping the spend comes before understanding it.

1. **Stop new work.** `uv run changeworks pause`. This sets `/changeworks/pause` to `true`; every model stage and every dispatch checks it first. Then cancel running Actions runs: `gh run list --workflow changeworks.yml --status in_progress`, then `gh run cancel <id>` for each (or the repo's Actions tab).
2. **Remove what bills.** `make destroy`. It runs `cdk destroy --all --force` and then an audit of tagged resources and log groups. It must end with `0 billable resources`. If it doesn't, the audit names what's left: delete it in the console and run `make audit` again.
3. **Revoke credentials.**
   - The Claude plan token: follow "Revoking the plan token" below.
   - The Claude API key: Claude Console → API keys → the key → delete.
   - The repo secrets: repo → Settings → Secrets and variables → Actions → delete `CLAUDE_CODE_OAUTH_TOKEN` and any `ANTHROPIC_API_KEY`.
   - The GitHub Apps: Settings → Applications → Installed GitHub Apps → uninstall; then Developer settings → GitHub Apps → delete.
4. **Close the taps.**
   - claude.ai → Settings → Usage → "Usage credits" off.
   - Claude Console → Billing → auto-reload off; Settings → Spend limits lowered.
   - GitHub → Billing → Budgets: an Actions budget of $0 with **Stop usage when budget limit is reached**.
5. **Read the bill.**
   - AWS Billing: bills by service, and the Free Tier page.
   - Claude Console: Usage and Billing.
   - claude.ai: Settings → Usage.
   - GitHub: Billing → Usage.
6. **Ask for help.** Post the output of `uv run changeworks cost` in the community. For an unexpected AWS charge, open a billing support case in the AWS console.

## Pause and resume

- `uv run changeworks pause` stops new items and new dispatches. Running executions finish the stage they're in, then stop with `paused`.
- `uv run changeworks resume` sets `pause` back to `false`. Gate approvals sent while paused were refused: send them again.
- The kill switch fails closed: if `/changeworks/pause` is missing or unreadable, the factory treats it as paused.

## When the breaker fires

The $5 Budget alert (actual spend) reaches the breaker. It:

1. sets the ingress function's reserved concurrency to 0, so webhooks get throttled at the door;
2. sets `pause` to `true`;
3. stops every running execution of `changeworks-item`.

It does **not** cancel GitHub Actions runs or delete anything. To recover, follow "If you see a charge" from step 2. Before you resume, find the cause. Then reset ingress with `aws lambda put-function-concurrency --function-name changeworks-ingress --reserved-concurrent-executions 5` (or redeploy with `make deploy`), and run `changeworks resume`.

## Teardown (end of the project, or month 6 on the AWS Free plan)

1. `uv run changeworks history --remote` exports the ledger and run records to `history/` in your repo.
2. `make destroy`, then confirm `0 billable resources`.
3. Revoke the plan token and delete the API key (below).
4. Uninstall and delete the GitHub Apps.

The case study, the video and the exported ledger don't depend on a live endpoint, so your resume link survives teardown.

## Revoking the plan token

`claude setup-token` makes a token that lasts one year. **Deleting the repo secret does not invalidate it.**

> **Status: not yet verified.** DESIGN §2.4 item 6 makes this a build step before any live run: find the revocation path, run it, and time it. Until that's done and written here, keep usage credits **off** for the token's whole life (it's signed in your `notes/guardrails.local.md`), so a leaked token can spend nothing beyond your plan's included usage.

## Rotating secrets

- **Webhook secret:** generate a new one, store it with `scripts/app_manifest.py --rotate webhook`, update it on the App's settings page. Deliveries signed with the old secret fail until both sides match.
- **App private key:** generate a new key on the App's page, store it with `scripts/app_manifest.py --rotate key`, then delete the old key there.
- **API key:** create the new key in the same non-default workspace, store it in SSM (`/changeworks/secret/api-key`, SecureString), delete the old one.

The factory never prints, logs or commits any of these. If you find one in a log, treat it as leaked: rotate it, then find out how it got there.
