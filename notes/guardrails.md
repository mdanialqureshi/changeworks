# Guardrails checklist (sign before anything is deployed)

Every place money could be charged, with its guardrail. Settings were read on the official pages on **24 Nov 2026**; check each one again on the day you sign, because defaults change. `changeworks doctor` checks what an API exposes; this file covers the rest. Sign each line with your initials and the date.

**The one expected cost:** a Claude plan that includes Claude Code. The cheapest is Pro, $20/month or $17/month billed annually. Everything below keeps every other cost at $0, or capped at a balance you chose.

## 1. Claude plan (the default route)

- [ ] **Usage credits are off.** claude.ai → Settings → Usage → "Usage credits" is off. With it off, you only use your plan's included usage, and that covers Claude Code too. ([manage usage credits](https://support.claude.com/en/articles/12429409-manage-extra-usage-for-paid-claude-plans)) · signed: ____ date: ____
- [ ] **No API key in the shell where Claude Code runs.** `echo $ANTHROPIC_API_KEY` prints nothing. An API key always wins over the plan in `claude -p` and bills the API. · signed: ____ date: ____
- [ ] **I know the plan token's lifetime.** `claude setup-token` makes a token that lasts one year. Deleting the repo secret does not invalidate it. Until I've run the revocation steps in `RUNBOOK.md`, usage credits stay off for the token's whole life. · signed: ____ date: ____

## 2. Claude API (optional: the `harness` engine only)

- [ ] **Prepaid credits only, auto-reload off.** Console → Billing: auto-reload is not set (if it is, **Manage auto-reload** → off). I bought at most $5 (or the minimum the Console shows). Credits are non-refundable and expire after a year. ([paying for API usage](https://support.claude.com/en/articles/8977456-how-do-i-pay-for-my-claude-api-usage)) · signed: ____ date: ____
- [ ] **A non-default workspace with its own spend limit**, $5 a month, and the only API key is scoped to it. At the limit, requests return 400 until it resets. ([spend limits](https://platform.claude.com/docs/en/api/rate-limits)) · signed: ____ date: ____
- [ ] **The key lives in AWS SSM as a SecureString** (or a repo secret), never in a file, a prompt, a post or a commit. · signed: ____ date: ____

## 3. AWS

- [ ] **Free plan.** The account was created on the Free plan; "No charges incur during usage". It ends after 6 months or when the credits run out, and then the account closes, with 90 days to upgrade. ([free plans](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)) · signed: ____ date: ____
- [ ] **Root user locked down:** MFA on root; no root access keys; daily work as an MFA'd IAM user through `aws login` (CLI 2.32.0 or later). No long-lived access keys anywhere. · signed: ____ date: ____
- [ ] **If the account is on the Paid plan instead:** a Budget with alarms at $1 and $5 exists **before** the first deploy, and the $5 alert triggers the breaker (deployed first, alone). · signed: ____ date: ____
- [ ] **I know how to stop everything:** `changeworks pause`, then `make destroy`, then the audit says `0 billable resources`. · signed: ____ date: ____

## 4. GitHub

- [ ] **Smokes, checkpoints and the dev set run in public repos** (standard runners are free there). Only the frozen bench runs in a private repo. · signed: ____ date: ____
- [ ] **Private-repo minutes:** with no payment method on file, Actions usage is blocked once the included compute is used. With one on file, an Actions budget of $0 with **Stop usage when budget limit is reached** was set at least one billing cycle before the bench. ([Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions); [budgets](https://docs.github.com/en/billing/concepts/budgets-and-alerts)) · signed: ____ date: ____

## 5. The factory's own caps

- [ ] `factory.toml` caps on the `api` route: $0.25 per task, $2 per day, $5 per month. Plan-route runs never touch the $ caps; they use 40 runs a day, 40 turns and 30 minutes each. `changeworks cost` prints spend so far at every checkpoint. · signed: ____ date: ____

## If you see a charge

Follow `RUNBOOK.md` → "If you see a charge": pause, destroy, revoke, close the taps, read the bill, ask for help.
