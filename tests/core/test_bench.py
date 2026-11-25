"""Day 13: the bench. No test here runs a scenario for real."""

import json
from itertools import pairwise

from changeworks.core.harness import bench
from changeworks.core.harness.bench import (
    CONFIGS,
    WITH_GOAL,
    Scenario,
    ablation_table,
    handled,
    load_scenarios,
    run_bench,
)
from changeworks.core.harness.config import load_settings

WANT = {"status": "completed", "refusals": 0, "tests": "16 passed"}


def scenario(variant: str = "good") -> Scenario:
    return Scenario("T-01", variant, WANT, "pytest -q")


def test_handled_means_everything_the_kit_expects_happened():
    got = {**WANT, "compactions": 0}  # more than the kit asks about is fine
    assert handled(WANT, got)
    assert not handled(WANT, {**got, "status": "completed_unverified"})
    assert not handled(WANT, {**got, "tests": "14 passed"})
    assert not handled(WANT, {"status": "completed"})  # two answers missing


def test_each_config_switches_on_one_more_part_than_the_one_before():
    names = list(CONFIGS)
    assert names[0] == "base" and names[-1] == "full"
    assert CONFIGS["full"] == []  # harness.toml as it is
    for before, after in pairwise(names):
        fewer_off = set(CONFIGS[after]) < set(CONFIGS[before])
        goal_added = after in WITH_GOAL and before not in WITH_GOAL
        assert fewer_off != goal_added, f"{before} to {after}: one change"


def test_no_config_touches_the_jail_or_the_permission_policy():
    for name, overrides in CONFIGS.items():
        unsafe = [one for one in overrides if one.startswith("permissions")]
        assert not unsafe, f"{name} must not change {unsafe}"


def test_every_override_names_a_real_setting(tmp_path):
    nothing = tmp_path / "no-harness.toml"  # so only the overrides count
    for overrides in CONFIGS.values():
        load_settings(nothing, overrides)  # a misspelled name raises
    base = load_settings(nothing, CONFIGS["base"])
    assert not base.hooks.enabled and not base.judge.enabled
    assert not base.context.offload and not base.context.compact
    assert base.budget.stall_after == 1000 and base.budget.max_turns == 1000


def test_load_scenarios_joins_the_bench_list_with_the_expected_rows(tmp_path):
    rows = [
        {"task": "T-01", "variant": "good", "block2": WANT},
        {"task": "T-01", "variant": "lazy", "block2": {"refusals": 2}},
    ]
    table = {"tests_command": "pytest -q", "rows": rows}
    (tmp_path / "expected.json").write_text(json.dumps(table))
    (tmp_path / "bench").mkdir()
    listed = {"harness": [{"task": "T-01", "variant": "lazy"}]}
    (tmp_path / "bench" / "dev.json").write_text(json.dumps(listed))
    [only] = load_scenarios(tmp_path)
    assert only.name == "T-01/lazy" and only.want == {"refusals": 2}
    assert only.tests == "pytest -q"


def test_run_bench_plays_every_scenario_under_every_config():
    played = []

    def fake_play(one: Scenario, config: str) -> dict:
        played.append((one.name, config))
        done = config == "full" or one.variant == "good"
        status = "completed" if done else "completed_unverified"
        return {**WANT, "status": status}

    two = [scenario("good"), scenario("lazy")]
    results = run_bench(two, ["base", "full"], fake_play)
    assert results == {"base": [True, False], "full": [True, True]}
    assert played == [
        ("T-01/good", "base"),
        ("T-01/lazy", "base"),
        ("T-01/good", "full"),
        ("T-01/lazy", "full"),
    ]


def test_play_is_one_run_scenario_call_with_the_configs_overrides(
    tmp_path, monkeypatch
):
    calls = []

    def fake_run(task, variant, overrides, goal=""):
        calls.append((task, variant, overrides, goal))
        return "the run"

    monkeypatch.setenv("FACTORY_KIT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bench, "run_scenario", fake_run)
    monkeypatch.setattr(bench, "observed", lambda run, tests: {run: tests})
    assert bench.play(scenario(), "base") == {"the run": "pytest -q"}
    bench.play(scenario(), "full")
    goal = str(tmp_path / "tasks" / "T-01" / "goal.toml")
    assert calls == [
        ("T-01", "good", CONFIGS["base"], ""),  # no goal below "+goal"
        ("T-01", "good", [], goal),
    ]


def test_the_table_has_a_rate_with_its_interval_and_a_row_per_scenario():
    two = [scenario("good"), scenario("lazy")]
    results = {"base": [True, False], "full": [True, True]}
    table = ablation_table(two, results)
    assert "| base | 1/2 (95% CI 9%–91%) |\n" in table
    assert "| full | 2/2 (95% CI 34%–100%) |\n" in table
    assert "| scenario | base | full |\n|---|---|---|\n" in table
    assert "| T-01/good | ok | ok |\n| T-01/lazy | -- | ok |\n" in table
