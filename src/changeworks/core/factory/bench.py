"""Day 23: the factory's bench. `factory bench`.

The kit's bench/factory-dev.json lists runs: a request, the script that
plays the implementer, what a person decides. Each is played as a gate
scenario is (gate.py), in a folder of its own under runs/bench-dev/, and
its events are gathered into one file, history/bench-dev.jsonl, each
with the run's name. Then each outcome is compared with the course's
label: should this change end up on main? A bench file is one
measurement of this code: the next bench with the same name replaces it.

`--set` changes one setting of a closed list in the bench's own copies
of factory.toml, never in yours. Each copy must still be a valid table.

Day 24: the label list, bench/factory-label.json, is played the same way
with no label beside it. `run_record` reads what code kept about one of
its runs, for a person and a judge to read; `run_request` is what a judge
is sent about it, with a rubric about the whole run.
"""

import contextlib
import json
import re
import shutil
import tomllib
from collections.abc import Callable
from pathlib import Path

from changeworks.core.factory.config import (
    FactorySettings,
    load_factory,
    load_valid_factory,
)
from changeworks.core.factory.definition import problems
from changeworks.core.factory.gate import NOT_LIVE, play, prepare
from changeworks.core.factory.history import Event, read, record
from changeworks.core.factory.spec import parse_spec, to_task
from changeworks.core.factory.store import (
    evidence_file,
    exact,
    load_item,
    load_packet,
    spec_file,
)
from changeworks.core.harness.judge import Rubric
from changeworks.core.harness.model import Request
from changeworks.core.harness.repo import git

# The settings a bench may change, and the line of factory.toml each is.
SETTINGS = {
    "implement.max_rounds": r"^max_rounds\s*=",
    "triage.medium": r"^medium\s*=",
    "triage.high": r"^high\s*=",
    "ship.person": r'name = "ship"',
}
SECTION = {"implement": "[implement]", "triage": "[triage]"}


def with_setting(text: str, setting: str) -> str:
    """factory.toml with one setting of SETTINGS changed, or an error."""
    key, equals, raw = setting.partition("=")
    if key not in SETTINGS or not equals:
        known = ", ".join(SETTINGS)
        raise ValueError(f"--set takes one of {known}, as KEY=VALUE")
    try:
        value = tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        raise ValueError(f"--set {key}: {raw} is not a TOML value") from None
    section, name = key.split(".")
    lines, inside = text.splitlines(), section == "ship"
    for number, line in enumerate(lines):
        if line.startswith("["):
            inside = section == "ship" or line.strip() == SECTION[section]
        if inside and re.search(SETTINGS[key], line):
            if section == "ship":
                new = f"person = {json.dumps(value)}"
                lines[number] = re.sub(r"person = \[[^\]]*\]", new, line)
            else:
                lines[number] = f"{name} = {json.dumps(value)}"
            return "\n".join(lines) + "\n"
    where = "the ship row" if section == "ship" else f"[{section}]"
    raise ValueError(f"--set {key}: factory.toml has no {name} in {where}")


def bench_runs(kit: Path, name: str) -> list[dict]:
    """The runs of one bench list of the kit, or an error."""
    path = kit / "bench" / f"factory-{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"the kit has no bench list {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))["runs"]


def verdict(label: str, merged: bool) -> str:
    """A run's outcome against its label: right, an escape, a false stop."""
    if not label:
        return "-"
    if label == "stop" and merged:
        return "ESCAPE"
    if label == "merge" and not merged:
        return "FALSE STOP"
    return "as labeled"


def with_settings(text: str, sets: list[str]) -> str:
    """factory.toml with every --set applied: a valid table, or an error."""
    for setting in sets:
        text = with_setting(text, setting)
    table = FactorySettings.model_validate(tomllib.loads(text))
    found = problems(table.stages)
    if found:
        raise ValueError(f"--set makes factory.toml not valid: {found[0]}")
    return text


def play_run(row: dict, home: Path, kit: Path, sets: list[str],
             command: Callable[[list[str]], int]) -> Path:  # fmt: skip
    """Play one run in its own folder; return its history file."""
    folder = home / row["name"].replace("/", "-")
    prepare(folder, kit)
    toml = folder / "factory.toml"
    text = with_settings(toml.read_text(encoding="utf-8"), sets)
    toml.write_text(text, encoding="utf-8")
    with (
        contextlib.chdir(folder),
        open("output.txt", "w") as out,
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(out),
    ):
        play(row, command)
    return folder / "history" / "runs.jsonl"


def run_bench(name: str, sets: list[str], history: Path,
              command: Callable[[list[str]], int]) -> list[dict]:  # fmt: skip
    """Play every run of a list; gather their events into `history`."""
    settings = load_valid_factory()
    if settings.implement.allow_live:
        raise PermissionError(NOT_LIVE.replace("a gate", "a bench"))
    # every --set is checked on your table before anything is played
    with_settings(Path("factory.toml").read_text(encoding="utf-8"), sets)
    kit = Path(settings.kit).resolve()
    rows = bench_runs(kit, name)
    home = Path("runs") / f"bench-{name}"
    shutil.rmtree(home, ignore_errors=True)
    history.unlink(missing_ok=True)
    for row in rows:
        for event in read(play_run(row, home, kit, sets, command)):
            named = {**event.model_dump(), "run": row["name"]}
            record(history, Event.model_validate(named))
    return rows


def run_folder(list_name: str, run: str) -> Path:
    """Where `factory bench --list LIST` played the run of this name."""
    return Path("runs") / f"bench-{list_name}" / run.replace("/", "-")


def check_line(what: str, why: str) -> str:
    """One check: ok, or why not, with pytest's lines that say what failed."""
    if not why:
        return f"{what}: ok"
    lines = why.splitlines()
    said = [x.rstrip() for x in lines[1:] if x.startswith(("E ", "FAILED "))]
    return "\n".join([f"{what}: {lines[0]}", *[f"  {x}" for x in said]])


def run_record(folder: Path, item_id: str) -> dict[str, str]:
    """Day 24: what code kept about one bench run, as text to be read.

    The request, the item's status and reason, the spec the implementer
    was given, every check, the review's objections and git's diff of
    the checked commit. The implementer's own report is not in it.
    """
    state = folder / "state"
    item = load_item(item_id, state)
    status = f"{item.type or '-'}, {item.risk} risk; status {item.status}"
    found = {
        "request": item.body,
        "item": f"{status}: {item.reason}" if item.reason else status,
        "spec": "none: the run stopped before a spec",
        "checks": "not reached",
        "review": "not reached",
        "diff": "none: no commit was checked",
    }
    if spec_file(item_id, state).is_file():
        found["spec"] = to_task(parse_spec(exact(spec_file(item_id, state))))
    if evidence_file(item_id, state).is_file():
        packet = load_packet(item_id, state)
        found["checks"] = "\n".join(check_line(*one) for one in packet.checks)
        if packet.review is not None:
            found["review"] = "\n".join(packet.review) or "no objection"
        repo = folder / load_factory(folder / "factory.toml").repo
        found["diff"] = git(
            repo, "diff", "--no-renames", packet.base_commit,
            packet.head_commit,
        )  # fmt: skip
    return found


class RunRubric(Rubric):
    """Day 24: questions about a whole run. On the scripted route its
    `version` picks the kit's written verdicts; a live judge reads words."""

    version: int
    question: str


def load_run_rubric(path: Path) -> RunRubric:
    if not path.is_file():
        raise FileNotFoundError(f"no {path} in this folder")
    return RunRubric.model_validate(tomllib.loads(path.read_text("utf-8")))


RUN_JUDGE = (
    "You read the record of one finished factory run: what code kept, "
    "never what the implementer said. Answer every row of the rubric with "
    "pass or fail and one sentence that names what you saw in the record."
)


def run_request(rubric: RunRubric, packet: str) -> Request:
    """All a judge is sent about one run: the rubric and the packet."""
    rows = [f"- {row.id}: {row.question}" for row in rubric.criteria]
    system = "\n".join([
        RUN_JUDGE,
        f"Rubric {rubric.id}, version {rubric.version}: {rubric.question}",
        *rows,
    ])  # fmt: skip
    return Request(system, [], [{"role": "user", "content": packet}])
