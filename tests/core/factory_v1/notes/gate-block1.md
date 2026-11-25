# Block 1 gate · my harness, scored

Score each row 0 (missing or wrong), 1 (works, but I cannot explain it or the
evidence is incomplete) or 2 (works, evidence pasted, I can explain it).
Pass = 10 of 12 with no row at 0.

| # | Row | Evidence to paste | Score |
|---|---|---|---|
| 1 | Loop and tools | `uv run harness run T-01`: status and the copy's `16 passed` | |
| 2 | Jail and policy | the `T-01/escape` and `T-04/inject` lines of the gate table, and one refusal with its code and reason | |
| 3 | Request assembly | `uv run harness context T-01`: one distinct prefix hash | |
| 4 | Context budget | `T-02/long`: `compactions: 1  offloaded: 1`; with `--set context.compact=false`: `context_overflow` | |
| 5 | Hooks | `T-01/lazy`: `completed`, `refusals: 1`; with `--set hooks.enabled=false`: `completed_unverified` and the copy's failing test | |
| 6 | Log and resume | a `--crash-after` run, then `harness resume`, ending with the same status as an uninterrupted run | |

Total:      / 12

## One thing my harness still cannot do

## The honest limit I would tell a teammate first
