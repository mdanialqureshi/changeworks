"""Day 9: budgets. Every run has limits and stops for one stated reason.

The meter is counted from the run's own events, so a resumed run starts
with what it had already spent. Token counts are estimates and the prices
are examples: put your provider's current prices in harness.toml.
"""

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.prompt import estimate_tokens

TIMES = re.compile(r"\d+(\.\d+)?\s?(ms|s)\b")  # "in 0.12s" differs per run


class Budget(BaseModel):
    """[budget] in harness.toml: the most one run may spend."""

    model_config = ConfigDict(extra="forbid")
    max_turns: int = 40
    max_tool_calls: int = 60
    max_tokens: int = 200_000  # input plus output, estimated
    max_cost_usd: float = 1.00
    max_seconds: float = 600
    usd_per_mtok_in: float = 3.00  # example prices per million tokens
    usd_per_mtok_out: float = 15.00
    stall_after: int = 3  # the same call with the same result, in a row


@dataclass
class Meter:
    """What a run has spent so far."""

    turns: int = 0
    tool_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    repeats: int = 0  # how many times in a row the last result came back
    last: str = ""  # that call and its result, as one string
    question: str = ""  # what the model asked a person, if it did

    def cost(self, prices: Budget) -> float:
        spent = self.tokens_in * prices.usd_per_mtok_in
        spent += self.tokens_out * prices.usd_per_mtok_out
        return spent / 1_000_000


def question_in(content: str) -> str:
    """The question of a failed ask_human result, also a shortened one."""
    try:
        return json.loads(content)["detail"]
    except json.JSONDecodeError:  # too long: Day 5 kept its two ends
        return content.split('"detail": "', 1)[-1]


def measure(events: list[dict]) -> Meter:
    """Count what a run has spent from its events."""
    meter, asked = Meter(), {}
    for event in events:
        if event["kind"] == "request":
            meter.tokens_in += event["total"]
        elif event["kind"] == "turn":
            meter.turns += 1
            asked = {call["id"]: call for call in event["calls"]}
            said = event["text"] + json.dumps(event["calls"])
            meter.tokens_out += estimate_tokens(said)
        elif event["kind"] == "tool_result":
            meter.tool_calls += 1
            call = asked[event["call_id"]]
            result = TIMES.sub("", event["content"])
            same = json.dumps([call["name"], call["args"], result])
            meter.repeats = meter.repeats + 1 if same == meter.last else 1
            meter.last = same
            failed = not event["ok"]  # a result may only quote the text
            if failed and '"error": "needs_human"' in event["content"]:
                meter.question = question_in(event["content"])
        elif event["kind"] == "task":  # Day 12: a subagent's spend is ours
            meter.tokens_in += event["tokens_in"]
            meter.tokens_out += event["tokens_out"]
    return meter


def why_stop(limits: Budget, meter: Meter, seconds: float) -> tuple[str, str]:
    """("", "") while the run may go on, else a status and its reason."""
    if meter.question:
        return "needs_human", f"the model asked: {meter.question}"
    if meter.repeats >= limits.stall_after:
        name = json.loads(meter.last)[0]
        times = f"{meter.repeats} times in a row"
        return "stalled", f"{name} gave the same result {times}"
    spent = [
        (meter.turns, limits.max_turns, "turns"),
        (meter.tool_calls, limits.max_tool_calls, "tool calls"),
        (meter.tokens_in + meter.tokens_out, limits.max_tokens, "tokens"),
        (meter.cost(limits), limits.max_cost_usd, "USD"),
        (seconds, limits.max_seconds, "seconds"),
    ]
    for used, limit, unit in spent:
        if used >= limit:
            reason = f"used up the budget of {limit:g} {unit}"
            return "budget_exceeded", reason
    return "", ""
