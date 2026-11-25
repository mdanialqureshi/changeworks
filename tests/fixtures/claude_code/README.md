# Claude Code stream-json fixtures (hand-made)

**These are hand-made, not captured from a live run.** Their shapes follow
the documented `claude -p --output-format stream-json --verbose` format
(code.claude.com/docs/en/headless and the Agent SDK message types, read
2026-11-25): a `system`/`init` event, `assistant` and `user` events
wrapping Messages API content, optional `system`/`api_retry` events, and a
final `result` event carrying `subtype`, `is_error`, `num_turns`, `result`,
`usage` and `total_cost_usd`. IDs, paths, signatures and costs are made up.

| File | What it stands for | Expected engine status |
|---|---|---|
| `success.jsonl` | read, edit, run the checks, summary | `done` |
| `plan_limit.jsonl` | plan limit mid-run; reset as `...\|<epoch>` (2026-11-25 18:00 UTC) | `throttled` |
| `spend_limit_400.jsonl` | Console spend limit: 400 "specified API usage limits" | `budget_exceeded` |
| `credit_low.jsonl` | 400 "credit balance is too low" | `monthly_budget` |
| `max_turns.jsonl` | `error_max_turns` after `--max-turns` | `stopped` |

`total_cost_usd` is deliberately far from the list price of `usage`: the
engine must price `usage` from the dated table and ignore it (DESIGN §2.5).

Replace each with a captured run (IDs redacted) once the M4 build tests run
on the runner; keep the expected statuses.
