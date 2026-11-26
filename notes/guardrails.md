# Guardrails checklist (sign before anything is deployed)

**This file is the template. Don't sign it here.** Copy it, then sign the copy:

```bash
cp notes/guardrails.md notes/guardrails.local.md
```

`notes/guardrails.local.md` is gitignored, so your signed copy is never committed, and it is the file `changeworks doctor` reads. Until it exists, `doctor` fails and prints that `cp` command. This template stays unsigned (a test checks it).

Every place money could be charged, with its guardrail. Settings were read on the official pages on **24 Nov 2026**; check each one again on the day you sign, because defaults change. `changeworks doctor` checks what an API exposes; this file covers the rest. In your copy, tick each line and sign it with your initials and the date. A line that doesn't apply to you gets `signed: n/a date: n/a` and the reason after it, for example `signed: n/a date: n/a (Paid plan)`. You sign it yourself: no tool or assistant signs it for you.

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

Sign in with a separate profile, never `default`. Run `aws login --profile changeworks` (AWS CLI 2.32.0 or later) and choose **IAM user** on the sign-in page, not root. `aws sts get-caller-identity --profile changeworks` must show an ARN ending in `:user/<name>`, never `:root`. Then run `export AWS_PROFILE=changeworks` once in every terminal, before any `aws`, `make` or `cdk` command, so a root session left in `default` is never used. To drop a root session from `default`: `aws logout --profile default`. An `aws login` left waiting in another terminal can sign `default` in again, so close it.

**Free plan or Paid plan: sign one of the next two lines and mark the other `n/a`.** An account on the Paid plan (older accounts are) signs the Budget line and marks the Free-plan line `n/a`, with the reason "Paid plan".

- [ ] **Free plan.** The account was created on the Free plan; "No charges incur during usage". It ends after 6 months or when the credits run out, and then the account closes, with 90 days to upgrade. ([free plans](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)) · signed: ____ date: ____
- [ ] **Paid plan: the Budget comes first.** A Budget with alerts at $1 and $5 exists **before** anything else is deployed (`make deploy-guard`, deployed first, alone), and the $5 alert triggers the breaker. · signed: ____ date: ____
- [ ] **Root user locked down, old keys deleted.** MFA on root and on my IAM user (`changeworks doctor` checks both). No root access keys (as root: account name, top right → Security credentials → Access keys shows none). Daily work as that IAM user through its own profile, `changeworks`, never `default`: `aws login --profile changeworks`, then `export AWS_PROFILE=changeworks`. Old access keys found and deleted: `aws iam list-access-keys --user-name <name>` lists them, `aws iam get-access-key-last-used --access-key-id <id>` shows when each was last used; deactivate each one (`aws iam update-access-key --user-name <name> --access-key-id <id> --status Inactive`), then delete it (`aws iam delete-access-key --user-name <name> --access-key-id <id>`). `aws login` sessions need no keys. · signed: ____ date: ____
- [ ] **I know how to stop everything:** `changeworks pause`, then `make destroy`, then the audit says `0 billable resources`. · signed: ____ date: ____

## 4. GitHub

- [ ] **Smokes, checkpoints and the dev set run in public repos** (standard runners are free there). Only the frozen bench runs in a private repo. · signed: ____ date: ____
- [ ] **Private-repo minutes:** with no payment method on file, Actions usage is blocked once the included compute is used. With one on file, an Actions budget of $0 with **Stop usage when budget limit is reached** was set at least one billing cycle before the bench. ([Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions); [budgets](https://docs.github.com/en/billing/concepts/budgets-and-alerts)) · signed: ____ date: ____

## 5. The factory's own caps

- [ ] `factory.toml` caps on the `api` route: $0.25 per task, $2 per day, $5 per month. Plan-route runs never touch the $ caps; they use 40 runs a day, 40 turns and 30 minutes each. `changeworks cost` prints spend so far at every checkpoint. · signed: ____ date: ____

## If you see a charge

Follow `RUNBOOK.md` → "If you see a charge": pause, destroy, revoke, close the taps, read the bill, ask for help.
