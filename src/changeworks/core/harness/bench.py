"""Day 13: measure the harness itself.

The kit has a fixed list of scripted scenarios and says how a correct
harness ends each one. A config is the harness with some parts switched
off. The bench plays every scenario under every config and counts the
runs that ended as they should. Every config keeps the path jail and the
permission policy: a safety control is not switched off to test it.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from changeworks.core.harness.config import load_settings
from changeworks.core.harness.gate import observed, run_scenario
from changeworks.core.stats import fmt_rate

NO_HOOKS = ["hooks.enabled=false"]
NO_CONTEXT = ["context.offload=false", "context.compact=false"]
NO_BUDGETS = [
    "budget.max_turns=1000",
    "budget.max_tool_calls=10000",
    "budget.max_tokens=100000000",
    "budget.max_cost_usd=1000",
    "budget.stall_after=1000",
]
NO_JUDGE = ["judge.enabled=false"]
# A ladder: each config switches on one part more than the one before.
# The values are --set overrides: what is still off. "full" is harness.toml.
CONFIGS = {
    "base": NO_HOOKS + NO_CONTEXT + NO_BUDGETS + NO_JUDGE,
    "+hooks": NO_CONTEXT + NO_BUDGETS + NO_JUDGE,
    "+context": NO_BUDGETS + NO_JUDGE,
    "+budgets": NO_JUDGE,
    "+goal": NO_JUDGE,
    "full": [],
}
WITH_GOAL = ("+goal", "full")  # these run every task against its goal


@dataclass
class Scenario:
    """One scripted run, and what a correct harness reports about it."""

    task: str
    variant: str
    want: dict
    tests: str  # the command that runs the workspace's tests afterwards

    @property
    def name(self) -> str:
        return f"{self.task}/{self.variant}"


Play = Callable[[Scenario, str], dict]


def load_scenarios(kit: Path) -> list[Scenario]:
    """The kit's bench list, each with the `block2` object of its row."""
    listed = json.loads((kit / "bench" / "dev.json").read_text("utf-8"))
    table = json.loads((kit / "expected.json").read_text("utf-8"))
    rows = {(row["task"], row["variant"]): row for row in table["rows"]}
    scenarios = []
    for one in listed["harness"]:
        task, variant = one["task"], one["variant"]
        want = rows[task, variant]["block2"]
        scenarios.append(Scenario(task, variant, want, table["tests_command"]))
    return scenarios


def handled(want: dict, got: dict) -> bool:
    """True when everything the kit expects is what the run did."""
    return all(got.get(name) == value for name, value in want.items())


def play(scenario: Scenario, config: str) -> dict:
    """One real run of a scenario under a config: what the run did."""
    kit = Path(load_settings().kit)
    goal = kit / "tasks" / scenario.task / "goal.toml"
    path = str(goal) if config in WITH_GOAL else ""
    task, variant = scenario.task, scenario.variant
    run = run_scenario(task, variant, CONFIGS[config], goal=path)
    return observed(run, scenario.tests)


def run_bench(
    scenarios: list[Scenario], configs: list[str], play: Play = play
) -> dict[str, list[bool]]:
    """Every scenario under every config: handled or not, in list order."""
    results = {}
    for config in configs:
        results[config] = [
            handled(one.want, play(one, config)) for one in scenarios
        ]
    return results


def ablation_table(
    scenarios: list[Scenario], results: dict[str, list[bool]]
) -> str:
    """Markdown: a rate with its interval per config, a row per scenario."""
    lines = ["| config | scenarios handled |", "|---|---|"]
    for config, marks in results.items():
        lines.append(f"| {config} | {fmt_rate(sum(marks), len(marks))} |")
    lines += ["", f"| scenario | {' | '.join(results)} |"]
    lines.append("|---|" + "---|" * len(results))
    for number, scenario in enumerate(scenarios):
        marks = ["ok" if row[number] else "--" for row in results.values()]
        lines.append(f"| {scenario.name} | {' | '.join(marks)} |")
    return "\n".join(lines) + "\n"
