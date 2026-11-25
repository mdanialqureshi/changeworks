# Brief: the Lambda handlers (M0b build, local only)

Repo: `reference/changeworks` (git, last commit is the ASL store/think change). Design: `../../portfolio/design/DESIGN.md` v0.4 (§2.1, §2.2, §2.4 are the ones that matter). Read `src/changeworks/pipeline/asl.py` first: it is the contract every handler must meet. Then `infra/stack.py` (function names, env, `SECRET_READERS`), `src/changeworks/lambdas/breaker.py` (house style for a handler + moto test), `src/changeworks/jobs/__init__.py` and `jobs/report.py` (what a run's callback carries), and the stage modules in `src/changeworks/stages/`.

## What to build

`src/changeworks/lambdas/` gets one module per function in `ROLES` plus `ingress`, `holdout`, `monitor`, and a shared `common.py`. Each exposes `handler(event, context)` and a pure function that takes its clients as arguments (like `breaker.trip`), so tests inject moto/fakes.

`common.py`: env reading (fail closed on a missing variable), boto3 clients built lazily, an SSM parameter cache with a short TTL, secret reading from `/changeworks/secret/<name>` (SecureString, only the names in `SECRET_READERS` for that role), the kill switch (`state/killswitch.py`), the GitHub client from the app key, and EMF metric lines (stdout JSON, namespace `Changeworks`). No secret value is ever logged or returned.

| Function | Input (from the ASL) | Does | Returns `outcome` (+ data) |
|---|---|---|---|
| ingress | API Gateway/Function URL event | verify webhook HMAC (constant time), dedupe `DELIVERY#`, route: new labelled issue → `StartExecution` (name from repo/issue/delivery); approval comment/label/CI status → `SendTaskSuccess` on the stored `TOKEN#<gate>` after the checks in `gates.py`; anything else 2xx and ignored | HTTP response |
| intake | `_keys` | `stages.intake.intake` with a `triager` that returns stored raw output for (execution, `asked`) if present, else stores the prompt + schema and raises a local `NeedModel` → handler returns `think` | accept / needs_info / reject codes / paused / think |
| ledger | stage `reserve` | reserve per §2.2 step 3 (`state/ledger.py`), write `RUN#/RESERVATION` | ok / budget / paused |
| spec | `_keys` | `stages.spec.spec` with a `drafter` keyed by (execution, `drafts`), same `think` pattern | ok / think / paused / failed |
| gate | stages gate1, gate2, needs_info, ci + `task_token` | store `TOKEN#<gate>` (hash only where possible), post the ask; for needs_info post `intake.needs_info_comment`; on approval the ingress writes `APPROVAL#gate1/gate2` | (callback arrives later) |
| dispatch | stages triage, draft, implement, verify + `task_token` | mint a single-use nonce (`HOLDOUT#<execution>` / `NONCE#`), `workflow_dispatch` `changeworks.yml` on the default branch with stage, item, nonce, token. **api route:** for triage/draft only, call the Anthropic provider itself (Haiku 5.5, `--json-schema`-equivalent tool) and `SendTaskSuccess` on its own token at once. Implement/verify always go to Actions | none (it is a wait) |
| store | `_keys` + `callback` | validate the callback against the stage's typed output (add pydantic models next to `jobs/report.py`'s builders, one per stage incl. `think`); write `RUN#<execution>` rows: `ATTEMPT#n` (implement: patch ref, usage), `VERIFY#n#r` (evidence), `REVIEW#n#r` raw, `TRIAGE#asked` / `DRAFT#drafts` raw; never echo the payload | the callback's outcome; for `throttled` include `wait_seconds` (CountThrottle reads `$.last.data.wait_seconds`) |
| review | `_keys` | `stages.review.review` reading the stored raw review (no GitHub, no secret) | pass / blocking / needs_human |
| publish | `_keys` | `stages.publish.publish` | ok |
| merge | stage `route` or `merge` | `stages.merge.route` / `stages.merge.merge` by stage | auto/gate2/base_moved/needs_human; merged/base_moved |
| record | `{stage, item, stop}` | `stages.record.record` | — |
| holdout | `POST {"item","stage","nonce"}` over the OIDC role | consume the nonce once (conditional delete); serve `ImplementPayload`, `VerifyPayload` or a new `ThinkPayload` (prompt + JSON schema, nothing else) | payload or 403 |
| monitor | EventBridge schedule | escape monitor per §2.2 step 11 / `state/autonomy.py` | — |

Every stage handler: kill switch first (paused → `paused`), item keys only in, no body/patch/report in the return value (the ASL test bans those words in the state). Idempotent on retry: a Lambda retry or a rerun after `think` must not double-post comments or double-reserve (conditional writes; check `stages/*` for side effects before the model call and guard them).

## The template's `think` stage

`templates/changeworks.yml` gets `think` as a third stage option: one job, no checkout, `permissions: {}` except what `report` needs, fetch the `ThinkPayload` by nonce, run `claude -p` with `--tools ""`, `--allowedTools ""`, `--json-schema <schema>`, the same lock-down flags and settings pre-check as implement, then `report` posts the raw JSON (size-capped). The verify run's review job stays as it is. Extend `workflow_lint.py` and its fixtures so a think job with any tool, a checkout or `id-token` fails lint. Add `report.build_think`.

## Rules

- Offline only: no network, no AWS account, no new dependencies (moto extras present: dynamodb, events, sns, ssm, stepfunctions). If you need another moto extra, stop and say so.
- `uv run --offline pytest -q` and `uv run --offline ruff check .` / `ruff format --check .` must pass. The full suite takes ~2 minutes; run it in the background.
- Don't change `pipeline/asl.py` or `infra/stack.py` semantics; if the contract is wrong, say what and why in your report instead.
- Don't commit or push; leave the tree for me to review. Write files only inside this repo.
- Report: files added, test counts, every contract question you hit, and anything you couldn't test offline (append those to `notes/build-tests.md`).
