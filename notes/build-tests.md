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
| 1.7 | The plan-limit message's reset time: capture the real text; `errors.reset_at` handles `…|<epoch>`, while relative wording ("resets 3pm") falls back to the default wait | Hand-made fixtures | pending |

## Other open items

- Replace the hand-made fixtures in `tests/fixtures/claude_code/` and `tests/fixtures/providers/` with captured runs (IDs redacted).
- Find, run and time the steps that revoke the plan token (RUNBOOK, DESIGN §2.4 item 6).
- The ruleset test on the public demo repo (DESIGN §9 row 1).
- OIDC: the exact rendered `sub` for the subject template; refusal of the baseline workflow and of a branch copy of `changeworks.yml`.
