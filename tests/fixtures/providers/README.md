# Claude Messages API response fixtures (hand-made)

**These are hand-made, not captured from a live call.** Each file is
`{"status", "headers", "body"}` for one `POST /v1/messages` response, shaped
after the documented Messages API (message, content blocks, `usage`, and
error bodies `{"type": "error", "error": {"type", "message"}}`). Error
messages use the wording DESIGN §2.2 step 6 and §2.6 quote; IDs, signatures
and token counts are made up.

| File | What it stands for | Expected |
|---|---|---|
| `success_tool_use.json` | thinking + text + `tool_use`, `stop_reason: tool_use` | a Turn with one call |
| `success_end_turn.json` | thinking + text, `end_turn`, cache read | a Turn with no calls |
| `rate_limit_429.json` | 429 with `retry-after: 30` and ratelimit reset headers | `throttled`, reset = now + 30 s |
| `spend_limit_400.json` | 400 "You have reached your specified API usage limits..." | `budget_exceeded` |
| `credit_low_400.json` | 400 "Your credit balance is too low..." | `monthly_budget` |
| `overloaded_529.json` | 529 `overloaded_error` | retried, then `failed` |

Replace each with a captured response (IDs redacted) at M4's first live
call; keep the expected outcomes.
