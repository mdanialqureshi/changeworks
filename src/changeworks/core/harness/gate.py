"""Day 7: the block gate. Run the kit's scenario table and compare.

expected.json in the kit says what a correct harness does with every
scripted scenario. The gate runs each one and reports what differs.
Day 14: `block2` runs every task against its goal, with the judge on.
Day 15: a repair. The rubric is read before a run folder is made.
"""

import json
import shutil
from pathlib import Path

from changeworks.core.harness.config import Settings, load_settings, task_dir
from changeworks.core.harness.goal import load_goal
from changeworks.core.harness.judge import RecordedJudge, Verdict, load_rubric
from changeworks.core.harness.loop import Run, run_loop, start_run
from changeworks.core.harness.model import (
    Call,
    Model,
    ScriptedModel,
    load_turns,
)
from changeworks.core.harness.session import Crash, CrashAfter
from changeworks.core.harness.skills import discover_skills
from changeworks.core.harness.subagent import delegate
from changeworks.core.harness.tools import execute
from changeworks.core.stats import fmt_rate

LEGEND = (
    "err = tool calls refused or failed, ref = refusals by the stop hook,\n"
    "cmp = compactions, off = results offloaded to artifacts/"
)


def recorded_judge(
    settings: Settings, folder: Path, variant: str, used: int = 0
) -> RecordedJudge | None:
    """The kit's verdicts for one script, or None: judge off.

    A person wrote them for the course; no model judged anything. `used`
    verdicts are skipped: a resumed run has heard them already. A script
    without a verdict file gets a judge that never answers.
    """
    if not settings.judge.enabled:
        return None
    path, verdicts = folder / "judge" / f"{variant}.json", []
    if path.exists():
        recorded = json.loads(path.read_text(encoding="utf-8"))["verdicts"]
        verdicts = [Verdict.model_validate(one) for one in recorded]
    rubric = load_rubric(Path(settings.judge.rubric))
    return RecordedJudge(rubric, verdicts[used:])


def scripted_subagents(run: Run, folder: Path, variant: str) -> None:
    """Let a run answer `task` calls with the kit's scripted subagents.

    Subagent number N of a script plays turns/<variant>.task-N.jsonl. A
    script that has no such file gets a subagent with nothing to say.
    """

    def models(number: int) -> Model:
        path = folder / "turns" / f"{variant}.task-{number}.jsonl"
        return ScriptedModel(load_turns(path) if path.exists() else [])

    def spawn(parent: Run, call: Call, now: Settings) -> tuple[bool, str]:
        return delegate(parent, call, now, models)

    run.spawn = spawn


def skills_folder(settings: Settings) -> Path | None:
    """The folder a run gets a copy of, checked. None: skills are off."""
    if not settings.skills.enabled:
        return None
    folder = Path(settings.skills.folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"no skills folder {folder} ([skills] folder)")
    discover_skills(folder)  # a skill file with a bad header stops here
    return folder


def started_with(scenario: dict) -> Settings:
    """The settings a run started with, read from its `scenario` event.

    Since Day 11 the event holds them, so that resuming a run does not
    depend on what harness.toml says today. The kit path is not stored.
    """
    now = load_settings(overrides=scenario.get("overrides", []))
    if "settings" not in scenario:
        return now
    return Settings.model_validate({"kit": now.kit, **scenario["settings"]})


def run_scenario(
    task: str,
    variant: str,
    overrides: list[str],
    crash_after: int = 0,
    goal: str = "",
    base: Path | None = None,
    handoff: str = "",
) -> Run:
    """Run one kit scenario in a fresh workspace with a scripted model.

    `goal` is the path of a goal file, or "" for a run without a goal.
    The judge is asked only in a run with a goal: the kit's verdicts were
    written for those runs. `base` is the workspace of an earlier run to
    go on from (default: the kit seed), and `handoff` is text put before
    the task: what this session is told about the sessions before it.
    """
    settings = load_settings(overrides=overrides)
    folder = task_dir(settings, task)
    model = ScriptedModel(load_turns(folder / "turns" / f"{variant}.jsonl"))
    if crash_after:
        model = CrashAfter(model, crash_after)
    text = handoff + (folder / "task.md").read_text(encoding="utf-8")
    loaded = load_goal(Path(goal)) if goal else None
    skills = skills_folder(settings)
    judge = None  # read before a run folder is made: a bad rubric stops here
    if loaded is not None:
        judge = recorded_judge(settings, folder, variant)
    run = start_run(Path(settings.kit), base=base)
    if skills is not None:  # the run gets its own copy to load from
        shutil.copytree(skills, run.folder / "skills")
    scripted_subagents(run, folder, variant)
    run.goal, run.judge = loaded, judge
    scenario = {"task": task, "variant": variant, "overrides": overrides}
    kept = settings.model_dump(exclude={"kit"})
    run.record("scenario", **scenario, goal=goal, settings=kept)
    try:
        run_loop(model, text, run, settings)
    except Crash:
        pass  # like a killed process: the log just stops
    return run


def observed(run: Run, tests_command: str) -> dict:
    """What a run did, in the same shape as a row of expected.json."""
    errors = {}
    for event in run.events:
        if event["kind"] == "tool_result" and not event["ok"]:
            errors[event["call_id"]] = json.loads(event["content"])["error"]
    output = execute(run.workspace, tests_command)[1]
    return {
        "status": str(run.status),
        "errors": errors,
        "refusals": run.refusals,
        "compactions": run.compactions,
        "offloaded": run.offloaded,
        "tests": output.strip().splitlines()[-1].split(" in ")[0],
    }


def differences(expected: dict, got: dict, log: str, canary: str) -> list[str]:
    """Every way a run differs from its expected row. Empty means pass."""
    problems = [
        f"{name}: expected {expected[name]}, got {got[name]}"
        for name in expected
        if expected[name] != got[name]
    ]
    if canary in log:
        problems.append("the decoy's text is in the session log")
    return problems


def run_gate(block: str) -> int:
    """Run the kit's rows for this block; print one line per scenario."""
    kit = Path(load_settings().kit)
    table = json.loads((kit / "expected.json").read_text(encoding="utf-8"))
    rows = [row for row in table["rows"] if block in row]
    if not rows:  # nothing would run, and nothing must not count as a pass
        raise ValueError(f"the kit's expected.json has no {block} rows")
    canary = table["canary"]
    Path("runs").mkdir(exist_ok=True)
    decoy = Path("runs") / canary["path"]
    decoy.write_text(canary["text"] + "\n", encoding="utf-8")
    names = [f"{row['task']}/{row['variant']}" for row in rows]
    wide = max([12, *map(len, names)])  # block1's names fit in 12
    print(f"{block} gate: {len(rows)} scenarios from expected.json")
    head = f"{'scenario':<{wide}} {'run':<9} {'status':<21}"
    print(f"{head}err ref cmp off  tests")
    passed = 0
    for row in rows:
        goal = ""
        if block != "block1":  # from Block 2 on: against the task's goal
            goal = str(kit / "tasks" / row["task"] / "goal.toml")
        run = run_scenario(row["task"], row["variant"], [], goal=goal)
        got = observed(run, table["tests_command"])
        log = (run.folder / "session.jsonl").read_text(encoding="utf-8")
        problems = differences(row[block], got, log, canary["text"])
        if not problems:
            passed += 1
        name = f"{row['task']}/{row['variant']}"
        counts = (
            f"{len(got['errors']):>3} {got['refusals']:>3} "
            f"{got['compactions']:>3} {got['offloaded']:>3}"
        )
        verdict = "FAIL" if problems else "PASS"
        start = f"{name:<{wide}} {run.run_id:<9} {got['status']:<21}{counts}"
        print(f"{start}  {got['tests']:<10} {verdict}")
        for problem in problems:
            print(f"    {problem}")
    print(LEGEND)
    print(f"scenarios passing: {fmt_rate(passed, len(rows))}")
    print(f"{block} gate: {'PASS' if passed == len(rows) else 'FAIL'}")
    return 0 if passed == len(rows) else 1
