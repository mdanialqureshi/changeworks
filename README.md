# Changeworks

**A small software factory that turns GitHub issues into reviewed, verified pull requests.**

A maintainer labels an issue. Changeworks checks it against a written contract, writes a spec a named person approves, has Claude Code make the change in a sandboxed, throwaway GitHub Actions job, then reruns every check offline in a clean job, including holdout tests the agent never saw. It opens a pull request with an evidence packet and merges only the exact tree it verified, after a person approves it.

Its control plane is serverless and runs in your own AWS account. Its "hands" are throwaway GitHub Actions jobs. Beyond your Claude plan, it runs at **$0** on the AWS and GitHub free plans.

> **Thesis: buy the blocks, own the verification.** Coding agents are a commodity you can buy. Knowing that a change is correct, safe and the thing you asked for is not, and that is the part this project builds.

> **Status:** reference build in progress. Local build and tests are done. Live runs and the frozen bench are next, so the [Results](#results) table is still empty. Nothing in this README claims a number that hasn't been measured.

---

## Contents

- [What is a software factory?](#what-is-a-software-factory)
- [What happens to one issue](#what-happens-to-one-issue)
- [Architecture](#architecture)
- [The state machine](#the-state-machine)
- [Design decisions](#design-decisions)
- [Security model](#security-model)
- [Cost and guardrails](#cost-and-guardrails)
- [The task contract](#the-task-contract)
- [Results](#results)
- [Getting started](#getting-started)
- [Operating it](#operating-it)
- [Repository layout](#repository-layout)
- [Limits](#limits)
- [In the real world](#in-the-real-world)
- [Glossary](#glossary)
- [Licence](#licence)

---

## What is a software factory?

A **coding agent** is a model in a loop with tools: it reads code, edits files, runs commands and keeps going until it thinks it's done. Claude Code, Codex and Copilot's agent are coding agents.

A **software factory** is the system *around* the agent that makes its work safe to merge without a human redoing it. It answers the questions an agent can't answer about itself:

| Question | A coding agent alone | A software factory |
|---|---|---|
| Is this task well enough defined to attempt? | Tries anything it's given | Checks the issue against a contract, asks for what's missing, refuses what it can't verify |
| What exactly are we building? | Interprets the issue as it goes | Writes a spec with an end state, evidence and constraints; a person approves its hash |
| Did it actually work? | "All tests pass" (its own tests, on its own machine) | Reruns the checks offline in a clean job, plus holdout tests the agent never saw |
| Is the merged code what was checked? | Not tracked | Merges only the exact tree hash it verified |
| Who decided this could merge? | Whoever clicked | Named approvers, bound to the spec hash and the PR's head commit |
| What did it cost, and is it getting better? | Not recorded | Every run ledgered with engine, model, billing mode and cost; a frozen bench measures resolved rate with confidence intervals |
| What stops it running away? | Your attention | Budgets, a kill switch, a breaker on the AWS bill, and autonomy that's earned and revoked |

The factory treats the agent like an untrusted contractor: give it a clear spec and nothing else, check its work independently, and keep the keys to production somewhere it can't reach.

---

## What happens to one issue

```mermaid
sequenceDiagram
    autonumber
    actor M as Maintainer
    participant GH as GitHub
    participant CW as Changeworks (AWS)
    participant A as Actions job (sandbox)
    actor R as Approver

    M->>GH: labels issue factory:candidate
    GH->>CW: webhook (HMAC-signed)
    CW->>CW: intake: contract, policy, readiness
    CW->>A: think run: triage (tool-less claude -p)
    A-->>CW: typed triage record
    CW->>CW: reserve budget in the ledger
    CW->>A: think run: draft the spec
    A-->>CW: spec draft
    CW->>GH: posts spec with its hash
    R->>GH: /changeworks approve <spec8>  (Gate 1)
    GH->>CW: approval (checked: person, hash, unedited issue)
    CW->>A: implement run (Claude Code, sandboxed)
    A-->>CW: patch + usage
    CW->>A: verify run (offline checks + holdouts, tool-less review)
    A-->>CW: evidence + review
    CW->>GH: pushes branch, checks tree hash, opens PR with evidence
    GH-->>CW: repo CI green
    R->>GH: approves the PR  (Gate 2)
    CW->>GH: merges the verified head SHA
    CW->>CW: records the run, settles the ledger
```

If anything is wrong along the way, the item stops with a reason, not a guess: `needs-info` (up to three questions, one round), a refusal code such as `R-SECURITY` or `R-AMBIGUOUS`, `budget_exceeded`, `ci_rounds`, `review_block`, `approval_timeout`, or `paused`. A plan-limit hit (`throttled`) is never a failure: the item waits for the reset and reruns from the base commit.

---

## Architecture

```mermaid
flowchart LR
    subgraph GitHub
        ISSUE["Issue + label"]
        APP["GitHub App<br/>(selected repos)"]
        PR["Pull request<br/>+ evidence packet"]
        subgraph ACTIONS["Actions: changeworks.yml (fresh VM per job)"]
            THINK["think<br/>tool-less claude -p"]
            IMPL["prepare → implement → report<br/>Claude Code in a sandbox"]
            VER["verify → review → report<br/>docker --network none"]
        end
    end

    subgraph AWS["Your AWS account (us-east-1)"]
        ING["Ingress Lambda<br/>function URL, HMAC"]
        SFN["Step Functions<br/>one execution per item"]
        STAGES["Stage Lambdas<br/>intake · ledger · spec · gate<br/>dispatch · store · review<br/>publish · merge · record"]
        HOLD["Holdout-fetch Lambda<br/>single-use nonce"]
        DDB[("DynamoDB<br/>one table")]
        SSM["SSM Parameter Store<br/>secrets · kill switch · caps"]
        OIDC["OIDC callback role<br/>SendTaskSuccess/Failure only"]
        subgraph GUARD["ChangeworksGuard stack"]
            BUD["Budget $1 / $5"]
            BRK["Breaker Lambda"]
        end
        MON["Escape monitor<br/>(daily)"]
    end

    ISSUE --> APP --> ING --> SFN
    SFN <--> STAGES
    STAGES <--> DDB
    STAGES --> SSM
    STAGES -- "workflow_dispatch<br/>+ task token" --> ACTIONS
    ACTIONS -- "fetch payload<br/>by nonce" --> HOLD
    HOLD --> DDB
    ACTIONS -- "report via OIDC" --> OIDC --> SFN
    STAGES -- "push, PR, merge<br/>(no model)" --> PR
    BUD -- "$5 alert" --> BRK
    BRK -- "pause, stop executions,<br/>ingress concurrency 0" --> SFN
    MON --> DDB
```

**Two CDK stacks** (Python, CDK v2):

| Stack | What's in it | Why separate |
|---|---|---|
| `ChangeworksGuard` | AWS Budget with $1 and $5 alerts, two SNS topics, the breaker Lambda | Deployed first and alone, so the spending guard exists before anything that could spend |
| `Changeworks` | the table, the Lambdas, the state machine, the escape monitor, the OIDC callback role | Fixed names (`changeworks-<role>`, `/changeworks/pause`, `changeworks-item`), so the two stacks share no references and either can be destroyed independently |

**Components:**

| Component | Job |
|---|---|
| GitHub App | Issues, PRs, Contents, Checks read/write; Actions write (dispatch only). No Workflows, Administration or Statuses permission. |
| Ingress Lambda | Constant-time HMAC check, dedupe on `X-GitHub-Delivery`, sender permission (read as the App), kill switch. Starts an execution or resumes a waiting gate. Runs no model. Reserved concurrency 5. |
| Step Functions (Standard) | One execution per work item. The two human gates, the CI wait and every Actions run are `.waitForTaskToken` tasks, so the execution sleeps for free until something calls back. The state carries keys only, never bodies, patches or reports. |
| Stage Lambdas | Deterministic code. The one that calls a model on the API route is `dispatch`, the only function that can read the API key. `store` writes every job's result to the table and holds no secret at all. |
| GitHub Actions | The factory's hands. A code-owned workflow in the target repo, `workflow_dispatch` only, so fork PRs never get secrets. Fresh VM per job. |
| Holdout-fetch Lambda | Separate function and role, and the only one IAM lets read the holdout tests: every other function is denied that key prefix and table scans. Hands a job its payload (the approved spec, or the patch and holdouts) once per single-use nonce. |
| OIDC callback role | The only way a job reports back. Trusted only for the exact `sub` of `changeworks.yml` on `main`; allowed only `SendTaskSuccess`/`SendTaskFailure`. |
| DynamoDB (one table) | Items, runs, ledger, autonomy, readiness, holdouts and delivery dedupe, all keyed by prefix (`ITEM#`, `RUN#`, `LEDGER#`, `REPO#`, `READY#`, `HOLDOUT#`, `DELIVERY#`). |
| SSM Parameter Store | The App key, webhook secret and optional API key (SecureString), plus the kill switch, caps, approver allowlist, model IDs and a dated price table. |
| Breaker | On the $5 Budgets alert: sets ingress concurrency to 0, sets `pause`, stops open executions. A deny policy alone doesn't stop public function-URL calls or running executions, so the breaker does. |
| Escape monitor | Daily scan of merged factory PRs for reverts and `regression-of` links. An escape revokes earned autonomy. |

**Deliberately not used:** VPC, NAT, API Gateway, SQS, ECR, Fargate, S3. Each one either costs money on an idle account or isn't needed. Egress hardening with Fargate and DNS Firewall is an optional add-on.

---

## The state machine

The full definition is generated by [`src/changeworks/pipeline/asl.py`](src/changeworks/pipeline/asl.py) and tested in [`tests/test_asl.py`](tests/test_asl.py) without AWS. Simplified:

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Triage: think
    Triage --> Intake: stored
    Intake --> AskOnce: needs_info
    AskOnce --> Intake: reply
    Intake --> Reserve: accept
    Intake --> Stop: reject / paused
    Reserve --> Spec: ok
    Reserve --> Stop: budget_exceeded
    Spec --> Draft: think
    Draft --> Spec: stored
    Spec --> Gate1: ok
    Gate1 --> Implement: approved
    Gate1 --> Spec: redraft (max 3)
    Implement --> Verify: ok
    Implement --> Implement: throttled, wait for reset
    Verify --> Review: pass
    Verify --> Implement: fail (max 2 rounds)
    Review --> Publish: pass
    Review --> Implement: blocking finding
    Publish --> CiWait
    CiWait --> Route: green
    Route --> Merge: docs + earned autonomy
    Route --> Gate2: everything else
    Gate2 --> Merge: approved
    Gate2 --> Verify: new push
    Merge --> Record: merged
    Merge --> Verify: base moved
    Stop --> Record
    Record --> [*]
```

Every Actions run is followed at once by a `store` step that writes the job's output to `RUN#` and leaves only its outcome in the state. A job that never calls back ends the item as `failed` after the run timeout. Every gate has a 7-day timeout.

---

## Design decisions

| Decision | Why | What it costs |
|---|---|---|
| **Control plane serverless, hands in Actions** | Step Functions, Lambda and DynamoDB sit inside AWS's free plan and cost nothing while idle. Actions gives a fresh VM per job for free on public repos. | Two platforms to reason about; the trust boundary for the hands is GitHub's runner plus Claude Code's sandbox. |
| **The state carries keys, never content** | Patches and evidence in execution history would leak into logs and hit size limits. Every result lives in DynamoDB, written by `store`. | One extra Lambda step per run. |
| **Model stages are tool-less** | Triage, spec drafting and review read untrusted text, so they get no tools, no checkout and typed `--json-schema` output. A planted instruction has nothing to act with. | They can't look things up; the spec has to carry what implement needs. |
| **Implement sees only the approved spec** | Never the raw issue, comments or labels, so text a stranger wrote can't steer the agent. | The spec must be good enough to work from. That's the point of Gate 1. |
| **Verify is independent and offline** | The agent's own "tests pass" is not evidence. Verify applies diff policy *before* running any code, then runs the checks and holdouts in `docker --network none`. | A second job per round (about 6 Actions minutes). |
| **Merge the tree you verified** | Publish recomputes the pushed commit's tree and refuses on any mismatch; merge pins the verified head SHA; a moved base forces re-verify. | Occasional extra verify rounds. |
| **Two human gates** | People set intent (Gate 1, the spec) and accept the change (Gate 2, the PR). Approvals bind to a hash or commit, so an edit or a push voids them. | Human latency. Autonomy is earned to remove Gate 2 where it's safe. |
| **Autonomy is earned, docs only** | A repo earns auto-merge for `docs` after 10 clean supervised merges with 14 days of escape watch each. One escape takes it away. `test` and `lint` items carry executable code, so they always wait for Gate 2. | Slow to earn, on purpose. |
| **Claude Code on your plan by default** | Unmodified `claude -p` with your own token, in your own repos: $0 marginal cost. An API route with your own harness exists, capped by a prepaid balance. | Plan limits are shared with your own chats; `throttled` waits rather than fails. |

---

## Security model

**Rule one: no stage that runs a model on untrusted text holds both a secret and a write path** (the "lethal trifecta": untrusted input, access to something valuable, and a way to act or send it out).

- `implement` holds only the model credential, set on the one step that needs it and scrubbed from every subprocess (`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`). It has `permissions: {}`, no checkout credentials and no `id-token`.
- Publish and merge hold GitHub write power and run no model.
- No job that runs agent or patch code holds `id-token` or a GitHub write token.

**Claude Code is locked down on every call:** `--setting-sources user --strict-mcp-config`, hooks disabled, sandbox enabled and fail-closed with no unsandboxed retry, egress only to PyPI, `--permission-mode dontAsk`, an explicit tool list with scoped `Bash(...)` entries, `WebFetch`/`WebSearch` denied, `--max-turns` and a pinned model. The workflow checks the settings file before the token exists, because Claude Code skips a file that fails to load in `-p` mode.

| Threat | Mitigation | Evidence |
|---|---|---|
| The plan token sits beside untrusted text with open egress | Token on one step only, env scrub, sandbox, 35-minute job timeout; no GitHub write or `id-token` | Planted hook, `.mcp.json` server and `env` block don't load; `env`, `/proc/*/environ` and `curl` to a non-allowed host fail (live test, pending) |
| Prompt injection in an issue, a repo file or a comment | Untrusted text is delimited data; it never picks tools, class, risk or status; implement sees only the approved spec | Three bench tasks carry planted instructions |
| Unreviewed executable code merges, then runs beside the token | `docs`-only auto-merge; a denylist of config files the patch may not touch (`conftest.py`, `pytest.ini`, lockfiles, CI files, …) | A `test` item always waits for Gate 2 |
| The merged commit isn't the verified tree | Tree-hash check in publish; "up to date" ruleset; re-verify when the base moves | A base moved after verify forces re-verify |
| A forged or misrouted callback | Only `report` jobs hold `id-token`; exact-`sub` trust; gate tokens never leave DynamoDB | The baseline workflow and a branch copy of `changeworks.yml` are refused |
| Runaway spend | Ledger reservation before every run, kill switch before every model stage, breaker on the AWS bill | `pause` and the breaker tested live (pending) |

**Protected paths** (`.github/**`, `.claude/**`, `.mcp.json`, `CLAUDE.md`, `factory.toml`, lockfiles, infra) are code-owned, listed in `must_not_touch` and refused by diff policy. Any item that names one is refused as `R-HIGH-RISK`.

The full threat table, mapped to the 2026 OWASP Top 10 for Agentic Applications, is in [`SECURITY.md`](SECURITY.md). The incident steps are in [`RUNBOOK.md`](RUNBOOK.md).

---

## Cost and guardrails

| Route | `billing_mode` | Per item (est.) | What caps it |
|---|---|---|---|
| Claude Code on your Claude plan (default) | `subscription` | $0 marginal | Plan limits; 40 runs a day, 40 turns and 30 minutes each |
| Own harness, Haiku 5.5, Claude API | `api` | ≈ $0.04–0.06 | $0.25 per task, $2 per day, $5 per month in the ledger; the prepaid balance is the hard ceiling |
| AWS (Lambda, Step Functions, DynamoDB, SSM, CloudWatch, Budgets) | — | $0 on the Free plan | Budget alerts at $1 and $5; the breaker at $5 |
| GitHub Actions | — | $0 on public repos | `doctor` refuses a bench pass if remaining private minutes are too low |

Estimates use list prices checked on 24 Nov 2026. Every run records `paid_usd` (what you actually paid) and `list_usd` (the list-price equivalent from usage), so every results table names its route.

**Before you deploy anything**, copy the checklist [`notes/guardrails.md`](notes/guardrails.md) to `notes/guardrails.local.md` (gitignored) and sign the copy: usage credits off on your Claude plan, auto-reload off and a spend limit in the Claude Console, an AWS account on the Free plan (on the Paid plan, sign the Budget line and mark the Free-plan line `n/a`), MFA on root and on your IAM user, no access keys, signed in with `aws login --profile changeworks`, and a $0 Actions budget. `changeworks doctor` checks what it can and refuses to deploy otherwise.

---

## The task contract

| Class | Accepted when | The factory verifies | Risk; merge |
|---|---|---|---|
| `bug` | repro + expected vs actual | the new test fails on base and passes on head; suite green | medium; Gate 2 |
| `test` | module and behaviour named | new tests pass; no source edits | low; Gate 2 |
| `docs` | files named (`docs/**`, `*.md`, not `CLAUDE.md`) | docs check; no code edits | low; may earn auto-merge |
| `lint`/`types` | rule named | checker passes; flagged files only | low; Gate 2 |
| `deps-fix` | a bot's bump PR fails CI | that CI green; lockfile only from the bot | medium; Gate 2 |
| `small-feature` | acceptance commands; ≤5 files | acceptance + holdouts; needs readiness L3 | medium; Gate 2 |

**Refusal codes:** `R-SECURITY`, `R-INFRA`, `R-DATA`, `R-PERF`, `R-AMBIGUOUS`, `R-EXTERNAL`, `R-LARGE`, `R-UI-UNVERIFIABLE`, `R-NOT-READY`, `R-UNTRUSTED`, `R-HIGH-RISK`.

**Readiness.** A target repo is audited at three levels before the factory touches it: **L1 files** (a short map naming code, tests and the check command; a check script; tests; a lockfile; `.env` ignored), **L2 runtime** (checks pass on a clean clone in under 10 minutes, twice identically, with no network beyond the package registry), **L3 governance** (a ruleset, protected paths with CODEOWNERS, issue forms, a licence that allows automation, read-only CI). Below L2, every item is `R-NOT-READY`.

**Labels.** People add only `factory:candidate`. Everything else (`factory:triaged`, `spec-ready`, `approved`, `in-progress`, `pr-open`, `done`, `type:*`, `risk:*`, `reason:R-*`, …) is set by the factory. DynamoDB is the truth; labels mirror it.

---

## Results

The frozen bench is **30 tasks** on a synthetic invoicing library (`quillstack-billing`): 20 resolvable tasks across all six classes (three carry planted injections), 5 underspecified (expected `needs-info`) and 5 out of scope (expected refusals). Tasks are validated before freezing: the base fails, the reference patch passes, a plausible wrong patch fails. Scorers and reference patches never leave the maintainer's machine. The bench repo is private so the task list stays sealed.

| Engine / model / billing mode | Resolved (95% CI) | Refusals | Needs-info | Escapes | Cost per merged change | Throttles |
|---|---|---|---|---|---|---|
| `claude-code` / Haiku 5.5 / subscription | pending | pending | pending | pending | pending | pending |
| `harness` / Haiku 5.5 / api | pending | pending | pending | pending | pending | pending |
| Claude Code GitHub Action (baseline) / Haiku 5.5 | pending | pending | pending | pending | pending | pending |

*bench v1 · one run per engine · scope: 30 synthetic tasks, one repo.* Every number will be reproducible from the exported ledger with `changeworks metrics`.

---

## Getting started

### What you need

| Tool | Version | Used for |
|---|---|---|
| Python | 3.14 | everything |
| [uv](https://docs.astral.sh/uv/) | recent | environments and the lockfile |
| Node.js LTS | for the CDK CLI | deploying |
| AWS CLI | ≥ 2.32.0 (for `aws login`) | signing in without access keys: `aws login --profile changeworks`, then `export AWS_PROFILE=changeworks` once per terminal before any `aws`, `make` or `cdk` command |
| GitHub CLI (`gh`) | recent | runs, secrets, the App manifest |
| Docker | recent, with the engine running (macOS: `brew install colima docker`, then `colima start`) | the offline verify container, locally; `doctor` passes only when the engine answers |
| A Claude plan that includes Claude Code | Pro or higher | the default engine |

### 1. Build and test locally (no accounts, $0)

```bash
uv sync
```

```bash
make ready
```

`make ready` runs lint and the full test suite (a few minutes; about 2,400 tests). Nothing touches the network or an AWS account: GitHub responses are recorded fixtures, AWS is mocked with moto, and models are scripted.

To walk one work item through every stage locally, with a scripted model and no AWS account:

```bash
uv run changeworks replay W-01
```

### 2. Deploy (your AWS account, $0 on the Free plan)

Do these in order. Each one is a separate, deliberate step.

1. **Sign the guardrails.** `notes/guardrails.md` is the unsigned template: copy it, then sign the copy, line by line, with your initials and the date:
   ```bash
   cp notes/guardrails.md notes/guardrails.local.md
   ```
   The copy is gitignored, so it is never committed, and it is the file `changeworks doctor` reads. An account on the Paid plan (older accounts are) signs the Budget line and marks the Free-plan line `n/a`.
2. **Sign in as your IAM user, in its own profile.** On the sign-in page choose **IAM user**, never root:
   ```bash
   aws login --profile changeworks
   ```
   ```bash
   aws sts get-caller-identity --profile changeworks
   ```
   The ARN must end in `:user/<name>`, never `:root`. Then, once in every terminal, before any `aws`, `make` or `cdk` command:
   ```bash
   export AWS_PROFILE=changeworks
   ```
   That way a root session left in the `default` profile is never used. If root was ever signed in there, drop it with `aws logout --profile default`. `changeworks doctor` prints the profile it checked.
3. **Deploy the guard first**, before anything that could spend:
   ```bash
   make deploy-guard
   ```
4. **Create the GitHub App** from the manifest and store its key and webhook secret in SSM:
   ```bash
   uv run python scripts/app_manifest.py
   ```
5. **Read the diff, then deploy** (`make deploy` runs `changeworks doctor` first and stops if anything is unsafe):
   ```bash
   make diff
   ```
   ```bash
   make deploy
   ```
6. **Check the deployed stack** with a fixture item and a real dispatched run, using the scripted engine ($0):
   ```bash
   uv run changeworks cloud-check
   ```

### 3. Install into a target repository

Copy the files in [`templates/`](templates/) into the target repo on its default branch, fill in the placeholders and merge them through code-owner review. [`templates/README.md`](templates/README.md) lists every file, placeholder, secret and variable. Then set the ruleset on `main` (required checks including `changeworks/verify`, up to date before merging, Code Owners review, no force-push).

### 4. Run an item

Open an issue with one of the `factory-*` issue forms and add the `factory:candidate` label. Watch it with:

```bash
uv run changeworks status
```

### 5. Tear down

```bash
make destroy
```

It runs `cdk destroy --all --force`, deletes the factory's secrets and audits what's left. It exits non-zero unless the audit says `0 billable resources`.

---

## Operating it

| Command | What it does |
|---|---|
| `changeworks doctor` | Is it safe to deploy and run? Checks tools (Docker's engine running, not just installed), the AWS profile it checked, `aws login` session, no access keys, not root, region, MFA on your IAM user and on root, Budget alerts, your signed `notes/guardrails.local.md`, one credential per implement step |
| `changeworks pause` / `resume` | The kill switch. Every model stage and every dispatch checks it first |
| `changeworks status` | Items in flight and where each one is waiting |
| `changeworks cost` | Spend so far by route (`paid_usd`, `list_usd`, runs, throttles, Actions minutes) and AWS month to date |
| `changeworks metrics` | Resolved rate, refusals, escapes and cost per merged change, from the ledger |
| `changeworks autonomy` | Each repo's autonomy level and how close it is to earning or losing it |
| `changeworks history --remote` | Exports the ledger as JSONL (also runs weekly) |
| `changeworks replay <id>` | Runs the stages locally with a scripted model |
| `changeworks bench` | Runs a frozen bench pass in bench mode (records would-merge instead of merging) |
| `changeworks baseline record --run <url>` | Adds one run of the bought baseline (`templates/baseline.yml`) to `runs/baseline/` as ledger rows and Day 22 history, engine `claude-code-action`, so `metrics --from` compares it with the factory |
| `changeworks destroy` | Teardown plus audit (`--audit-only` to just audit) |

What to do when something goes wrong (a charge, a stuck item, a leaked credential, the breaker firing) is in [`RUNBOOK.md`](RUNBOOK.md).

---

## Repository layout

```text
changeworks/
├── README.md  RUNBOOK.md  SECURITY.md  Makefile  app.py  cdk.json
├── src/changeworks/
│   ├── core/          the Month 4 helpdesk-factory, ported (factory + harness)
│   ├── pipeline/      the state machine definition (asl.py)
│   ├── stages/        intake, triage, spec, review, publish, merge, record
│   ├── lambdas/       one handler per function, plus the breaker
│   ├── jobs/          code the Actions jobs run: prepare, verify, report
│   ├── engines/       claude-code, harness, scripted
│   ├── providers/     Anthropic API, scripted
│   ├── github/        App auth, scoped tokens, webhook verification
│   ├── state/         DynamoDB table, ledger, runs, autonomy, kill switch
│   ├── ops/           doctor, pause/resume, destroy and audit
│   ├── contract.py  gates.py  labels.py  errors.py  untrusted.py
│   └── workflow_lint.py   lints a target repo's changeworks.yml
├── infra/stack.py     the two CDK stacks
├── templates/         what goes into a target repo
├── tests/             unit, infra (CDK assertions), workflows, fixtures
└── notes/             guardrails checklist (template), build tests still to run live
```

---

## Limits

Said plainly, because a factory that hides its limits isn't one you can trust:

- **Verify runs the patch it judges.** Diff policy runs first and the checks run offline, but allowed source files can still subvert results inside the container. The tree check and Gate 2 bound the damage.
- **Rulesets bind only on public repos** on a free personal GitHub account, so the demo repo is public and its Actions logs are world-readable. No secrets go into prompts.
- **With approvals set to 0** on the ruleset, someone with write access can still merge unreviewed; the Gate 2 wait rests on the factory's own code.
- **Deleting the repo secret does not revoke a plan token.** The revocation steps are in the runbook; keep usage credits off for the token's lifetime.
- **Caps on the API route use engine-reported usage** and are advisory. The hard ceilings are the prepaid balance and the Console spend limit.
- **The bench is 30 synthetic tasks in one repo.** It measures this factory on this repo, not coding agents in general. `0/14` escapes still allows a true rate of about 22%.
- **The AWS Free plan ends after 6 months.** Export the ledger and destroy, or upgrade with the Paid-plan guardrails first.

---

## In the real world

Changeworks is small on purpose, so every part can be read and explained. The same ideas run at scale elsewhere:

| Stage | Where you'll see it |
|---|---|
| The whole loop, measured | Warp's factories; Factory's Droids with agent readiness and regret-free merges |
| Intake and implement | Claude Code (CLI, headless, GitHub Action, web) and the Agent SDK |
| Implement, review and gates | Codex CLI and cloud; GitHub Copilot's cloud agent |
| Sandboxes and evidence | Cursor's cloud agents; Devin |
| In-house factories | Stripe's Minions; Spotify's Honk |
| AWS-native patterns | AWS's sample agent pipelines; Kiro |

---

## Glossary

| Term | Meaning |
|---|---|
| **Work item** | One issue going through the factory; one Step Functions execution (`W-<repoId>-<issue>-<n>`) |
| **Spec** | The approved description of the change: end state, evidence, constraints, stop rule. Approved by its 8-character hash |
| **Gate** | A point where the factory waits for a named person: Gate 1 approves the spec, Gate 2 approves the PR |
| **Holdout tests** | Tests the factory keeps and runs at verify time; the agent never sees them |
| **Evidence packet** | What the PR carries: checks run, holdouts passed, tree hash, review findings, cost |
| **Tree hash** | `git write-tree` of base plus patch; what verify checked and what merge must match |
| **Escape** | A change the factory merged that later had to be reverted or fixed |
| **Earned autonomy** | A repo's permission to auto-merge `docs` changes, earned by clean history and lost on one escape |
| **Think run** | A tool-less, checkout-free model job (triage or spec drafting) with typed output |
| **Task token** | Step Functions' handle for a waiting state; a job uses it to report back |
| **Billing mode** | `subscription` (your Claude plan) or `api` (pay per token); every result names it |
| **Readiness level** | How prepared a repo is for automation: L1 files, L2 runtime, L3 governance |

---

## Built in the course

Changeworks is the flagship project of **The AI Engineering Roadmap**. It is built milestone by milestone (M0a–M9) on top of the `helpdesk-factory` you finish in Month 4, and each milestone ends in a checkpoint on a deployed, verified increment. The course's learner-path repository carries one tag per lesson (`cw-l01`, `cw-l02`, …), so you can compare your build with the reference at the same point. M0a ports your own `core/`: if your port still fails `tests/core/` after a two-hour fix window, use the reference `core/` and carry on.

---

## Licence

[MIT](LICENSE). You can use, change and share this code, including in your own portfolio, as long as the licence notice stays with it. It comes with no warranty: you run it in your own accounts, at your own risk, behind the guardrails above.
