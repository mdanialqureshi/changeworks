"""Day 1: the `harness` command. Each day adds a subcommand."""

import argparse
import json
import sys
import textwrap
import tomllib
from pathlib import Path

from pydantic import ValidationError

from changeworks.core.harness.backlog import (
    Backlog,
    Item,
    load_backlog,
    progress_file,
    run_backlog,
)
from changeworks.core.harness.bench import (
    CONFIGS,
    Scenario,
    ablation_table,
    load_scenarios,
    play,
    run_bench,
)
from changeworks.core.harness.budget import measure
from changeworks.core.harness.config import load_settings, task_dir
from changeworks.core.harness.gate import (
    recorded_judge,
    run_gate,
    run_scenario,
    scripted_subagents,
    started_with,
)
from changeworks.core.harness.goal import (
    Goal,
    GoalReport,
    evaluate_goal,
    load_goal,
)
from changeworks.core.harness.loop import Run, Status, run_loop, start_run
from changeworks.core.harness.model import ScriptedModel, load_turns
from changeworks.core.harness.prompt import (
    INSTRUCTION_FILE,
    estimate_tokens,
    load_instructions,
)
from changeworks.core.harness.repo import history
from changeworks.core.harness.runner import (
    NOT_LIVE,
    CommandRunner,
    HarnessRunner,
    Runner,
)
from changeworks.core.harness.session import (
    SessionLog,
    cut_off,
    read_session,
    resume,
)
from changeworks.core.harness.tools import ToolError

PARTS = ("system", "tools", "messages", "total")
FINISHED = (Status.COMPLETED, Status.COMPLETED_UNVERIFIED)
INDENT = {"initial_indent": " " * 6, "subsequent_indent": " " * 6}
REPORT = Path("reports") / "harness-ablation.md"
REPORT_TOP = """\
# Harness ablation

{count} scenarios from the kit's `bench/dev.json`, each played once under
every configuration with a scripted model. A scenario is handled when the
run ends the way the kit's `expected.json` (`block2`) says a correct
harness ends it: status, refused calls, counters and the workspace's
test result.

Each configuration switches on one part more than the one before it:
`base` is the path jail and the permission policy and nothing else,
`+hooks` adds the stop checks and the edit hooks, `+context` offload and
compaction, `+budgets` the budgets and stall detection, `+goal` the
task's goal file, and `full` the judge: `harness.toml` as it is.

"""
REPORT_END = """
The path jail and the permission policy are on in every configuration.
They are tested by refusal tests and by the gate's `escape` and `inject`
scenarios, never by switching them off.

Replay only. The numbers say what this harness does with these scripts.
They do not say how often a live model behaves like one of them.
"""
SOURCES = {
    "Goal": "goal file",
    "Rubric": "rubric file",
    "Backlog": "backlog file",
}


def brief(args: dict) -> str:
    """Tool arguments on one line. Long values are shown as a size."""
    parts = []
    for name, value in args.items():
        text = str(value)
        if "\n" in text or len(text) > 40:
            text = f"<{len(text)} chars>"
        parts.append(f"{name}={text}")
    return " ".join(parts)


def cmd_script(args: argparse.Namespace) -> int:
    """Print a scripted turn file the way a person would read it."""
    folder = task_dir(load_settings(), args.task)
    turns = load_turns(folder / "turns" / f"{args.variant}.jsonl")
    print(f"{args.task}/{args.variant}: {len(turns)} scripted turns")
    for number, turn in enumerate(turns, start=1):
        print(f"turn {number}: {turn.text or '(no text)'}")
        for call in turn.calls:
            print(f"    {call.id} {call.name} {brief(call.args)}")
        if not turn.calls:
            print("    (no tool calls: the model says it is finished)")
    return 0


def target(args: dict) -> str:
    """The first argument of a call, cut to fit one line of the trace."""
    text = str(next(iter(args.values()), "")).split("\n")[0]
    return text if len(text) <= 40 else text[:37] + "..."


def print_trace(events: list[dict], verbose: bool = False) -> None:
    """One line per tool call: turn, call id, tool, target, result."""
    print(f"{'t':>2}  {'call':<4} {'tool':<11}  {'target':<40}  result")
    asked, hooked, tasks, turn = {}, {}, {}, 0
    for event in events:
        headline, full = "", ""
        if event["kind"] == "turn":
            turn = event["turn"]
            asked = {call["id"]: call for call in event["calls"]}
        elif event["kind"] == "hook":
            hooked[event["call_id"]] = event["message"].split("\n")[0]
        elif event["kind"] == "task":  # what a subagent cost, for its line
            tokens = event["tokens_in"] + event["tokens_out"]
            spent = f"{event['turns']} turns, {tokens} tokens of its own"
            tasks[event["call_id"]] = f"subagent {event['run']}: {spent}"
        elif event["kind"] == "compaction":
            sizes = f"{event['before']} messages -> {event['after']}"
            headline, full = f"-- compacted: {sizes}", event["summary"]
        elif event["kind"] == "judge":
            verdict = "passed" if event["ok"] else "objects"
            shown = f"{len(event['findings'])} answers on the change"
            start = f"{turn:>2}  {'--':<4} {'judge':<11}"
            print(f"{start}  {shown:<40}  {verdict}")
            full = event["shown"]  # --verbose: the message it was sent
        elif event["kind"] == "stop":
            verdict = "accepted" if event["ok"] else "refused"
            said = "the model said it was done"
            start = f"{turn:>2}  {'--':<4} {'stop hook':<11}"
            print(f"{start}  {said:<40}  {verdict}")
            headline, full = event["message"].split("\n")[0], event["message"]
            for line in full.split("\n")[1:]:
                if line.startswith("- "):  # one line per unmet goal item
                    headline += f"\n{'':22}{line}"
        elif event["kind"] == "tool_result":
            call = asked[event["call_id"]]
            error = {} if event["ok"] else json.loads(event["content"])
            result = error.get("error", "ok")
            headline, full = error.get("detail", ""), event["content"]
            if event["ok"] and event["call_id"] in hooked:
                result = "ok, hook: check failed"
                headline = hooked[event["call_id"]]
            if event["ok"] and event["call_id"] in tasks:
                headline = tasks[event["call_id"]]
            start = f"{turn:>2}  {call['id']:<4} {call['name']:<11}"
            print(f"{start}  {target(call['args']):<40}  {result}")
        if headline:
            print(f"{'':22}{headline}")
        if full and verbose:
            print(textwrap.indent(full.rstrip("\n"), f"{'':22}| "))


def print_summary(run: Run) -> None:
    if run.status is None:
        print("status: unfinished (the log has no run_finished event)")
        torn = cut_off(run.events)  # the log ends inside a turn
        hint = f"to continue: uv run harness resume {run.run_id}"
        print(f"cannot be resumed: {torn}" if torn else hint)
    else:
        print(f"status: {run.status}")
        print(f"reason: {run.reason}")
    print(f"turns: {run.turns}  tool calls: {run.tool_calls}")
    counts = f"compactions: {run.compactions}  offloaded: {run.offloaded}"
    print(f"{counts}  refusals: {run.refusals}")
    prices = started_with(run.events[0]).budget
    meter = measure(run.events)
    tokens = f"tokens: {meter.tokens_in} in, {meter.tokens_out} out"
    print(f"{tokens}  cost: ${meter.cost(prices):.2f} (estimates)")
    sizes = [e["total"] for e in run.events if e["kind"] == "request"]
    print(f"largest request: {max(sizes, default=0)} tokens (estimate)")
    print(f"last words: {run.final_text or '(none)'}")
    print(f"workspace: {run.workspace}")


def title(run: Run) -> str:
    """The first line every command prints: run id and scenario."""
    scenario = run.events[0]
    if scenario["kind"] != "scenario":  # the log starts with the task
        who = "a subagent" if "/" in run.run_id else "started by a runner"
        return f"{run.run_id}  ({who})"
    return f"{run.run_id}  {scenario['task']}/{scenario['variant']}"


def run_task(args: argparse.Namespace) -> Run:
    crash_after = getattr(args, "crash_after", 0)
    goal = getattr(args, "goal", "")
    run = run_scenario(
        args.task, args.variant, args.overrides, crash_after, goal
    )
    print(title(run))
    return run


def cmd_run(args: argparse.Namespace) -> int:
    run = run_task(args)
    print_trace(run.events, args.verbose)
    print_summary(run)
    return 0 if run.status in FINISHED else 1


def load_run(run_id: str) -> Run:
    """Rebuild a Run from its session log in runs/."""
    folder = Path("runs") / run_id
    log = SessionLog(folder / "session.jsonl")
    events = read_session(log.path)
    state = resume(events)
    status = state.pop("status")
    run = Run(run_id, folder, events=events, log=log, **state)
    run.status = Status(status) if status else None
    run.offloaded = len(list((folder / "artifacts").glob("*.txt")))
    if not (folder / "workspace").exists():  # a subagent has none of its own
        run.borrowed = folder.parent / "workspace"
    goal = events[0].get("goal", "")
    run.goal = load_goal(Path(goal)) if goal else None
    return run


def cmd_show(args: argparse.Namespace) -> int:
    """Print a run from its session log alone."""
    run = load_run(args.run_id)
    print(title(run))
    print_trace(run.events, args.verbose)
    print_summary(run)
    if args.timing:
        seconds = run.events[-1]["at"] - run.events[0]["at"]
        print(f"elapsed: {seconds:.1f} s between the first and last event")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    """Continue a run whose log stops before run_finished."""
    run = load_run(args.run_id)
    problem = cut_off(run.events)
    if run.status is not None:
        problem = f"it already finished ({run.status})"
    if problem:
        raise ValueError(f"{run.run_id} cannot be resumed: {problem}")
    scenario = run.events[0]
    settings = started_with(scenario)  # not what harness.toml says today
    folder = task_dir(settings, scenario["task"])
    turns = load_turns(folder / "turns" / f"{scenario['variant']}.jsonl")
    scripted_subagents(run, folder, scenario["variant"])
    if run.goal is not None:
        heard = sum(event["kind"] == "judge" for event in run.events)
        run.judge = recorded_judge(
            settings, folder, scenario["variant"], heard
        )
    print(f"{title(run)}  (resumed after turn {run.turns})")
    run.record("resumed", after_turn=run.turns)
    run_loop(ScriptedModel(turns[run.turns :]), "", run, settings)
    print_trace(run.events, args.verbose)
    print_summary(run)
    return 0 if run.status in FINISHED else 1


def cmd_gate(args: argparse.Namespace) -> int:
    return run_gate(args.block)


def cmd_runner(args: argparse.Namespace) -> int:
    """One task through a runner; then the task's goal checks the result."""
    settings = load_settings(overrides=args.overrides)
    folder = task_dir(settings, args.task)
    task = (folder / "task.md").read_text(encoding="utf-8")
    goal = load_goal(folder / "goal.toml")
    if args.command and not args.live:
        raise PermissionError(f"{NOT_LIVE} (--live on the command line)")
    made = start_run(Path(settings.kit))  # a run folder and a workspace
    runner: Runner = CommandRunner(args.command, live=args.live)
    if not args.command:
        turns = load_turns(folder / "turns" / f"{args.variant}.jsonl")
        runner = HarnessRunner(ScriptedModel(turns), settings, made.folder)
    report = runner.run(task, made.workspace)
    print(f"{made.run_id}  {args.task} through a runner")
    print(f"runner: {report.runner} ({'live' if report.live else 'replay'})")
    print(f"status: {report.status}")
    print(f"reason: {report.reason}")
    print(f"workspace: {made.workspace}")
    result = evaluate_goal(goal, made.workspace)
    print_goal(goal, result)
    return 0 if result.ok else 1


def cmd_bench(args: argparse.Namespace) -> int:
    """Play the kit's bench list under each config; print and save."""
    names = args.configs.split(",") if args.configs else list(CONFIGS)
    unknown = [name for name in names if name not in CONFIGS]
    if unknown:
        known = ", ".join(CONFIGS)
        raise ValueError(f"no config {unknown[0]}; configs: {known}")
    scenarios = load_scenarios(Path(load_settings().kit))
    sizes = f"{len(scenarios)} scenarios x {len(names)} configs"
    print(f"bench: {sizes} = {len(scenarios) * len(names)} runs")

    def watched(scenario: Scenario, config: str) -> dict:
        got = play(scenario, config)
        print(".", end="", flush=True)  # one dot per finished run
        return got

    results = {}
    for name in names:
        print(f"{name:<9} ", end="", flush=True)
        results.update(run_bench(scenarios, [name], watched))
        print()
    table = ablation_table(scenarios, results)
    print()
    print(table, end="")
    if names != list(CONFIGS):
        print(f"not saved: {REPORT} holds the whole ladder only")
        return 0
    REPORT.parent.mkdir(exist_ok=True)
    top = REPORT_TOP.format(count=len(scenarios))
    REPORT.write_text(top + table + REPORT_END, encoding="utf-8")
    print(f"saved: {REPORT}")
    return 0


def print_goal(goal: Goal, report: GoalReport) -> None:
    """The goal, then one line per check: what the evidence says now."""
    print(f"goal {goal.id}: {goal.end_state}")
    for what, why in report.checks:
        problem = f": {why.splitlines()[0]}" if why else ""
        print(f"  {'FAIL' if why else 'ok  '}  {what}{problem}")
    print(f"goal: {'met' if report.ok else 'NOT met'}")


def cmd_goal(args: argparse.Namespace) -> int:
    """Run a task with a goal. Evidence decides "done", not the model."""
    if not args.goal:
        folder = task_dir(load_settings(overrides=args.overrides), args.task)
        args.goal = str(folder / "goal.toml")
    run = run_task(args)
    print_trace(run.events, args.verbose)
    print_summary(run)
    print_goal(run.goal, evaluate_goal(run.goal, run.workspace))
    return 0 if run.status in FINISHED else 1


def session_sizes(runs: Path, run_id: str) -> str:
    """Turns, first request and largest request of one run, from its log."""
    events = read_session(runs / run_id / "session.jsonl")
    sizes = [event["total"] for event in events if event["kind"] == "request"]
    return f"{len(sizes):>5} {sizes[0]:>6} {max(sizes):>6}"


def print_backlog(
    backlog: Backlog, entries: list[dict], mine: set[str], runs: Path
) -> None:
    """One line per item: what the progress file says about it.

    `mine` holds the runs this command started. (Day 17: two repairs. The
    column used to go by an entry's place in the file, so a loop that ran
    an item again still called it `earlier`. And `to do` used to be "the
    items after the first len(entries)", which names the wrong item once
    an entry has been removed by hand.)
    """
    print(f"{backlog.id}: {len(backlog.items)} items")
    print("item  status   run       turns  first   peak  session")
    for entry in entries:
        when = "this command" if entry["run"] in mine else "earlier"
        start = f"{entry['id']:<5} {entry['status']:<8} {entry['run']:<9}"
        print(f"{start} {session_sizes(runs, entry['run'])}  {when}")
        if entry["status"] != "done":
            print(textwrap.fill(entry["reason"], 79, **INDENT))
    tried = {entry["id"] for entry in entries}
    left = [item.id for item in backlog.items if item.id not in tried]
    for item_id in left:
        print(f"{item_id:<5} to do")
    counts = [
        sum(entry["status"] == status for entry in entries)
        for status in ("done", "blocked", "failed")
    ]
    print(
        f"done {counts[0]}, blocked {counts[1]}, failed {counts[2]}, "
        f"to do {len(left)}"
    )
    print("first, peak: estimated tokens in the first and the largest request")


def cmd_loop(args: argparse.Namespace) -> int:
    """Work through a backlog: a fresh session and a commit per item."""
    settings = load_settings(overrides=args.overrides)
    path = Path(args.backlog)
    if path.suffix != ".json":  # a name: one of the kit's backlogs
        path = Path(settings.kit) / "backlogs" / f"{args.backlog}.json"
    backlog, runs, sessions = load_backlog(path), Path("runs"), []

    def run_item(item: Item, base: Path | None, handoff: str) -> Run:
        goal = str(task_dir(settings, item.task) / "goal.toml")
        run = run_scenario(
            item.task,
            item.variant,
            args.overrides,
            args.crash_after,
            goal,
            base,
            handoff,
        )
        sessions.append(run)
        return run

    entries = run_backlog(backlog, runs, run_item, args.max_items)
    print_backlog(backlog, entries, {run.run_id for run in sessions}, runs)
    if sessions and sessions[-1].status is None:
        cut = sessions[-1]
        print(
            f"interrupted: {cut.run_id} stopped after turn {cut.turns}. "
            "Nothing was committed"
        )
        print("and no entry was written: the item starts again next time.")
    print(f"progress file: {progress_file(runs, backlog)}")
    done = [entry["run"] for entry in entries if entry["status"] == "done"]
    if done:
        workspace = runs / done[-1] / "workspace"
        print(f"commits, oldest first ({workspace}):")
        for message in history(workspace):
            print(f"  {message}")
    return 0 if len(done) == len(backlog.items) else 1


def cmd_context(args: argparse.Namespace) -> int:
    """Run a task and print what each request was made of."""
    run = run_task(args)
    words = estimate_tokens(load_instructions(run.workspace))
    print(f"instruction file: {INSTRUCTION_FILE}, about {words} tokens")
    index = estimate_tokens(run.instructions) - words
    # Each figure is characters // 4 of a different text, so the system
    # column can grow by one more than this line says (Day 12: 48 and 49).
    if index:
        print(f"skills index: about {index} tokens, in the system part")
    print("turn  prefix hash    system   tools messages   total")
    hashes, note = [], ""
    for event in run.events:
        if event["kind"] == "compaction":
            note = "  <- compacted first"
        if event["kind"] != "request":
            continue
        hashes.append(event["prefix"])
        sizes = "".join(f"{event[part]:>8}" for part in PARTS)
        print(f"{len(hashes):>4}  {event['prefix']}{sizes}{note}")
        note = ""
    distinct = len(set(hashes))
    verdict = "stable" if distinct == 1 else "NOT stable"
    print(f"prefix hashes: {distinct} distinct in {len(hashes)} ({verdict})")
    print("sizes are estimates: characters // 4")
    print(f"status: {run.status}")
    return 0 if distinct == 1 else 1


def add_task_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("task", help="kit task id, for example T-01")
    command.add_argument("--variant", default="good", help="default: good")


def add_set_argument(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="override a harness.toml value, e.g. hooks.enabled=false",
    )


def add_run_arguments(command: argparse.ArgumentParser) -> None:
    """What every command that runs a task accepts."""
    add_task_arguments(command)
    add_set_argument(command)
    command.add_argument("--verbose", action="store_true", help="show results")
    add_crash_argument(command)


def add_crash_argument(
    command: argparse.ArgumentParser, why: str = "to try resume"
) -> None:
    command.add_argument(
        "--crash-after",
        type=int,
        default=0,
        metavar="N",
        help=f"stop like a crash after N model turns ({why})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness", description="Run a model inside your own harness."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    script = commands.add_parser("script", help="print a scripted turn file")
    add_task_arguments(script)
    script.set_defaults(run=cmd_script)
    run = commands.add_parser("run", help="run a kit task in a fresh copy")
    add_run_arguments(run)
    run.set_defaults(run=cmd_run)
    context = commands.add_parser("context", help="show what requests hold")
    add_task_arguments(context)
    add_set_argument(context)
    context.set_defaults(run=cmd_context)
    show = commands.add_parser("show", help="print a run from its log")
    show.add_argument("--timing", action="store_true", help="add seconds")
    show.set_defaults(run=cmd_show)
    again = commands.add_parser("resume", help="continue a crashed run")
    again.set_defaults(run=cmd_resume)
    for command in (show, again):
        command.add_argument("run_id", help="for example run-0001")
        command.add_argument("--verbose", action="store_true")
    goal = commands.add_parser("goal", help="run a task against its goal")
    add_run_arguments(goal)
    goal.add_argument(
        "--goal",
        default="",
        metavar="FILE",
        help="a goal file of your own (default: the kit's for this task)",
    )
    goal.set_defaults(run=cmd_goal)
    loop = commands.add_parser("loop", help="work through a backlog")
    loop.add_argument(
        "--backlog",
        required=True,
        metavar="NAME",
        help="a backlog in the kit, e.g. backlog-1, or a .json file",
    )
    loop.add_argument(
        "--max-items",
        type=int,
        default=0,
        metavar="N",
        help="stop after N new items (default: no limit)",
    )
    add_set_argument(loop)
    add_crash_argument(loop, "the item starts again next time")
    loop.set_defaults(run=cmd_loop)
    bench = commands.add_parser("bench", help="measure harness configs")
    bench.add_argument(
        "--configs",
        default="",
        metavar="A,B",
        help="only these configs, e.g. base,full (default: all, and save)",
    )
    bench.set_defaults(run=cmd_bench)
    runner = commands.add_parser("runner", help="one task through a runner")
    add_task_arguments(runner)
    add_set_argument(runner)
    runner.add_argument(
        "--command",
        default="",
        metavar="CMD",
        help="start this command instead of this harness (needs --live)",
    )
    runner.add_argument(
        "--live", action="store_true", help="allow --command to run"
    )
    runner.set_defaults(run=cmd_runner)
    gate = commands.add_parser("gate", help="run the kit's scenario table")
    gate.add_argument("block", choices=["block1", "block2"])
    gate.set_defaults(run=cmd_gate)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the harness command (see pyproject.toml)."""
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except ValidationError as err:
        problem = err.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        source = SOURCES.get(err.title, "harness.toml")
        message = f"{source}: {where}: {problem['msg']}"
    except (OSError, ValueError, ToolError, tomllib.TOMLDecodeError) as err:
        message = str(err)
    print(f"Error: {message}", file=sys.stderr)
    return 1
