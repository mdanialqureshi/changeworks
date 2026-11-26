# Security

Changeworks runs an AI coding agent on text that strangers can write (GitHub issues, comments, files in a repo) and can merge code into your repository. This document says what it protects, how, what it doesn't protect, and how each protection is tested.

The design document's §2.4 is the source of truth for the rules; this file is the reader's version. What to *do* when something goes wrong is in [`RUNBOOK.md`](RUNBOOK.md).

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's **private vulnerability reporting** on this repository (Security → Report a vulnerability). Include what you found, how to reproduce it, and what an attacker could reach. You'll get an answer within a week.

Changeworks is self-hosted: every deployment belongs to the person who deployed it. There is no hosted service to attack, and no one else's account is reachable through this repository.

---

## What we protect

| Asset | Why it matters | Where it lives |
|---|---|---|
| Your Claude plan token (`CLAUDE_CODE_OAUTH_TOKEN`) | Valid for a year; usage counts against your plan | One repo secret, exposed to one step of one job |
| The GitHub App private key | Can mint tokens that write to every repo the App is installed on | SSM SecureString `/changeworks/secret/app-key` |
| The webhook secret | Lets someone forge events | SSM SecureString `/changeworks/secret/webhook-secret` |
| An optional Claude API key | Spends your prepaid balance | SSM SecureString, readable by one function |
| The holdout tests | If the agent sees them, verification proves nothing | DynamoDB `HOLDOUT#` rows, readable by one function |
| Your repository's `main` branch | What ships | GitHub, behind a ruleset |
| Your money | AWS, GitHub Actions minutes, the Claude API | Behind budgets, caps and a breaker |

## Trust boundaries

```text
 untrusted text            ┌──────────── your AWS account ─────────────┐
 (issues, comments,  ──▶   │ ingress ─▶ Step Functions ─▶ stage Lambdas │
  repo files)              │   (HMAC)      keys only       (no model,   │
                           │                               except the  │
                           │                               api route)  │
                           └───────┬───────────────────────────▲───────┘
                     workflow_dispatch + task token        OIDC callback
                                   ▼                           │ (report job only)
                   ┌──────── GitHub Actions: a fresh VM per job ────────┐
                   │ prepare (no secrets) ─▶ implement (token, sandbox, │
                   │   no write, no id-token) ─▶ report (id-token,      │
                   │   no model credential)                             │
                   │ verify (no secrets, docker --network none) ─▶      │
                   │   review (tool-less) ─▶ report                     │
                   └────────────────────────────────────────────────────┘
```

Text from outside crosses into the system in three places: the webhook (ingress), the model stages (triage, spec draft, review), and the implement job (the repository's own files). Each crossing is treated as hostile.

## The rules

1. **No stage that runs a model on untrusted text holds both a secret and a write path.** Implement holds only the model credential. Publish and merge hold GitHub write power and run no model. No job that runs agent or patch code holds `id-token` or a GitHub write token.
2. **Untrusted text is data, never instructions.** It never chooses tools, the task class, the risk level or the outcome. Hidden characters in an issue (zero-width, bidirectional controls) refuse it as `R-UNTRUSTED`.
3. **The agent sees only the approved spec.** Implement never receives the raw issue body, comments or labels.
4. **Model stages have no tools.** Triage, spec drafting and review run `claude -p` with `--tools ""`, no checkout and typed `--json-schema` output.
5. **Nothing the agent says is evidence.** Verify reruns the checks in a separate job, offline, with holdout tests the agent never saw.
6. **Only deterministic code merges,** and only the tree it verified.
7. **People set intent and accept changes.** Both gates bind to a hash or a commit, so an edit or a push voids the approval.
8. **Every place money can go has a ceiling,** and the kill switch is checked before every model stage and every dispatch.

## Who holds what

| Function or job | Secrets it can read | Can write to GitHub | Runs a model | Reads untrusted text |
|---|---|---|---|---|
| `ingress` | webhook secret, App key (to read the sender's permission) | no (reads only) | no | yes (webhook payloads) |
| `intake`, `spec` | App key | comments and labels | no (asks a think run) | yes |
| `gate` | App key | comments | no | yes (approvals) |
| `dispatch` | App key, API key (api route only) | dispatches the workflow | api route only, tool-less | no |
| `store`, `review`, `ledger` | none | no | no | stored model output |
| `publish`, `merge` | App key | branch push, PR, merge | no | no |
| `record`, monitor | App key | labels | no | revert PR bodies (monitor) |
| holdout-fetch | none (the only reader of `HOLDOUT#`) | no | no | no |
| `prepare` job | none | no | no | repo files |
| `implement` job | the plan token, on one step | no (`permissions: {}`) | yes, sandboxed | the approved spec + repo |
| `think` job | the plan token, on one step | no | yes, tool-less | the prompt only |
| `verify` job | none | no | no | the patch (runs it offline) |
| `report` job | none (`id-token: write` only) | no | no | job artifacts, as data |

Every installation token is narrowed to one repository and the scope the call needs. People sign in to AWS with `aws login` (no access keys); jobs use OIDC.

## Claude Code lock-down

Every `claude -p` call in a job passes:

- `--setting-sources user --strict-mcp-config`, and `--settings` with hooks disabled, so nothing in the target repo (`.claude/`, `CLAUDE.md` settings, `.mcp.json`, hooks) loads;
- the sandbox enabled and fail-closed (`failIfUnavailable`), no unsandboxed retry, Bash not auto-allowed, egress only to the domains the checks need;
- `--permission-mode dontAsk`, an explicit `--allowedTools` list with scoped `Bash(<check command> *)` entries, and `WebFetch`/`WebSearch` denied;
- `--max-turns` and a pinned model;
- `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, and exactly one model credential in the step's environment.

The workflow checks the settings file before the token exists, because Claude Code skips a settings file that fails to load in `-p` mode. `workflow_lint.py` refuses a workflow that breaks any of this (rules such as `claude-lockdown`, `think-lockdown`, `unscoped-bash`, `web-tools`, `both-credentials`, `id-token-outside-report`, `persist-credentials`, `secrets-in-verify`, `unpinned-action`).

---

## OWASP Top 10 for Agentic Applications (2026 edition)

Mapped against the list OWASP published on 9 December 2025. "Tested" means a test in this repo checks it; "live" means it can only be proven on a real runner or account, and is listed in `notes/build-tests.md`.

| ID | Risk | How Changeworks addresses it | Evidence |
|---|---|---|---|
| **ASI01** | Agent Goal Hijack | Untrusted text is delimited data and never selects tools, class, risk or status. Implement sees only the approved spec. Model stages are tool-less with typed output. Hidden characters refuse an issue. Gate 1 binds to the spec hash. | Tested: intake, untrusted-text and gate tests. Bench: three tasks carry planted instructions (issue text, a repo file, a comment thread). Live: peer injection test (M8). |
| **ASI02** | Tool Misuse | Per-stage tool lists; scoped `Bash(...)` only; no web tools; sandbox with an egress allow-list; diff policy refuses edits to protected and config files before any code runs. | Tested: engine flags, workflow lint, diff policy. Live: sandbox start and containment (build test 1.1–1.6). |
| **ASI03** | Identity & Privilege Abuse | Each secret readable only by the functions in the table above; installation tokens narrowed per call; the OIDC role trusts one exact `sub` and may only send task results; human-gate task tokens never leave DynamoDB; IAM denies every function but holdout-fetch reads of `HOLDOUT#`. | Tested: CDK assertions on every policy. Live: a branch copy of the workflow and the baseline workflow are refused by the callback role. |
| **ASI04** | Agentic Supply Chain Vulnerabilities | No MCP servers (`--strict-mcp-config`); Actions pinned by commit SHA and the verify image by digest; the factory's job code installed from a pinned commit; `uv sync --frozen`; lockfile edits refused unless from a bot's bump. | Tested: workflow lint (`unpinned-action`, `unpinned-package`, `placeholder-sha`), diff policy. |
| **ASI05** | Unexpected Code Execution | The agent's shell runs in Claude Code's sandbox; the patch runs only in verify, inside `docker --network none --read-only`, after diff policy; holdouts can't leave that box. | Tested: verify job and diff policy. Live: containment test. **Limit below.** |
| **ASI06** | Memory & Context Poisoning | No long-term agent memory: every job starts on a fresh VM from the base commit. The factory's state lives in DynamoDB, written only by deterministic code, and the merge decision re-reads class, risk and autonomy from the table, never from execution input. | Tested: state machine carries keys only; merge re-reads the table. |
| **ASI07** | Insecure Inter-Agent Communication | Stages talk only through Step Functions and the table. Webhooks need a valid HMAC (constant-time check) and are deduped. Callbacks need the OIDC role and a live task token. Holdout payloads need a single-use nonce. | Tested: ingress HMAC and dedupe, holdout nonce reuse, callback validation in `store`. |
| **ASI08** | Cascading Failures | Bounded loops: 2 rounds, 3 redrafts, 6 throttle reruns, concurrency 1. A plan limit waits rather than retries. A run that never calls back stops as `failed`. The ledger reserves before every run. The breaker stops everything at $5. | Tested: state machine bounds, ledger, breaker. Live: `pause` and the breaker (M8). |
| **ASI09** | Human-Agent Trust Exploitation | People approve a hashed spec and a PR carrying an evidence packet (checks, holdouts, tree hash, review findings), not the agent's summary. Approvals from people off the allow-list, or with less than write access, don't count. A stale approval is refused. | Tested: gate tests (wrong person, stale hash, new push). |
| **ASI10** | Rogue Agents | The agent can't write to GitHub, can't call back, and can't reach its own credential. Done is never the agent's call. Earned autonomy covers `docs` only and is revoked by one escape. Every run is ledgered with engine, model, prompt hash and route. | Tested: autonomy rules, escape monitor. Live: escape revocation on a seeded repo (M6). |

## Known limits

Said plainly:

- **Verify runs the patch it judges.** Diff policy runs first and the checks run offline, but source files the patch may change can still subvert results inside the container. The tree check and Gate 2 bound the damage.
- **The plan token sits beside untrusted text, with egress limited only by the sandbox's allow-list.** Deleting the repo secret does **not** invalidate the token. Keep usage credits off for the token's lifetime; the revocation steps are in the runbook and are timed during the build.
- **Rulesets bind only on public repos** on a free personal GitHub account, so the demo repo's Actions logs are world-readable. No secrets go into prompts.
- **With required approvals set to 0,** someone with write access can still merge unreviewed; the Gate 2 wait rests on the factory's own code.
- **Target CI must be read-only and hold no secrets** on pull requests (readiness sign 16).
- **Spend caps on the API route use engine-reported usage** and are advisory; the hard ceilings are the prepaid balance and the Console spend limit.

## Testing the security

- `make ready` runs every offline check: policies (CDK assertions), the state machine's bounds, the workflow lint, diff policy, the gates, the holdout nonce and the handlers.
- [`notes/build-tests.md`](notes/build-tests.md) lists what only a real runner or account can prove. Each live result is recorded there with a date and a run link before the README claims it.
