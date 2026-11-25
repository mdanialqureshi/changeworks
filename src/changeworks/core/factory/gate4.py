"""Day 28: the gate of Block 4. `factory gate block4`.

The kit's expected.json has a `block4` list. A row is a short list of
factory commands, typed in a folder of its own under runs/gate-block4/
(your settings with the paths changed and the row's settings applied, a
repository built from the kit, no state, no history), and what must be
true afterwards: each command's exit code, the status of named items,
the sequence of events each named item has in the history, and the
autonomy level. It is a gate of its own because Day 27 changed what the
Block 3 gate holds fixed: here the order of the runs is part of the row.
No row is live, and the gate refuses to start while factory.toml allows
a live runner.
"""

import contextlib
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from changeworks.core.factory.bench import with_settings
from changeworks.core.factory.config import load_valid_factory
from changeworks.core.factory.gate import NOT_LIVE, prepare
from changeworks.core.factory.history import read
from changeworks.core.factory.policy import level
from changeworks.core.factory.store import load_item
from changeworks.core.stats import fmt_rate

HOME = Path("runs") / "gate-block4"
HISTORY = Path("history") / "runs.jsonl"
LEGEND = (
    "level = the autonomy level the row's history gives, items = the\n"
    "status of each item the row names; each row's commands and output:\n"
    f"{HOME}/NAME/output.txt"
)


def with_earn(text: str, earn: int) -> str:
    """factory.toml with `earn` under [autonomy] set, or the table added."""
    lines, inside = text.splitlines(), False
    for number, line in enumerate(lines):
        if line.startswith("["):
            inside = line.strip() == "[autonomy]"
        if inside and re.match(r"\s*earn\s*=", line):
            lines[number] = f"earn = {earn}"
            return "\n".join(lines) + "\n"
    return text.rstrip("\n") + f"\n\n[autonomy]\nearn = {earn}\n"


def row_settings(text: str, settings: dict) -> str:
    """A row's settings in its copy of factory.toml: a valid table."""
    if "autonomy.earn" in settings:
        text = with_earn(text, settings["autonomy.earn"])
    sets = [
        f"{key}={json.dumps(value)}"
        for key, value in settings.items()
        if key != "autonomy.earn"
    ]
    return with_settings(text, sets)


def rows_of(kit: Path) -> list[dict]:
    """The kit's block4 rows, or an error: none is no pass."""
    table = json.loads((kit / "expected.json").read_text(encoding="utf-8"))
    rows = table.get("block4", [])
    if not rows:
        raise ValueError("the kit's expected.json has no block4 rows")
    return rows


def observed(want: dict, exits: list[int]) -> dict:
    """How a row ended, in the shape of its `expect` object."""
    events = read(HISTORY)
    earn = load_valid_factory().autonomy.earn
    return {
        "exits": exits,
        "status": {item: load_item(item).status for item in want["status"]},
        "events": {
            item: [f"{e.stage} {e.outcome}" for e in events if e.item == item]
            for item in want["events"]
        },
        "level": level(events, earn)[0] if earn else 2,
    }


def play_row(
    row: dict, kit: Path, command: Callable[[list[str]], int]
) -> dict:
    """Type one row's commands in its own folder; the output goes to a file."""
    folder = HOME / row["name"]
    prepare(folder, kit)
    toml = folder / "factory.toml"
    text = row_settings(toml.read_text(encoding="utf-8"), row["settings"])
    toml.write_text(text, encoding="utf-8")
    with contextlib.chdir(folder), open("output.txt", "w") as out:
        exits = []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            for argv in row["commands"]:
                print(f"$ factory {' '.join(argv)}", flush=True)
                exits.append(command(argv))
        return observed(row["expect"], exits)


def differences(got: dict, want: dict) -> list[str]:
    """Every way a row's result differs from what it expects."""
    found = []
    if got["exits"] != want["exits"]:
        found.append(
            f"exit codes: expected {want['exits']}, got {got['exits']}"
        )
    for item, status in want["status"].items():
        if got["status"][item] != status:
            found.append(
                f"{item}: expected {status}, got {got['status'][item]}"
            )
    for item, steps in want["events"].items():
        if got["events"][item] != steps:
            seen = got["events"][item]
            found.append(f"{item} events, expected: {', '.join(steps)}")
            found.append(f"{item} events, got:      {', '.join(seen)}")
    if got["level"] != want["level"]:
        found.append(f"level: expected {want['level']}, got {got['level']}")
    return found


def run_block4(command: Callable[[list[str]], int]) -> int:
    """Play every row; print one line for each and every difference."""
    settings = load_valid_factory()
    if settings.implement.allow_live:
        raise PermissionError(NOT_LIVE)
    kit = Path(settings.kit).resolve()
    rows = rows_of(kit)
    shutil.rmtree(HOME, ignore_errors=True)
    wide = max(len(row["name"]) for row in rows)
    print(f"block4 gate: {len(rows)} rows from expected.json")
    print(f"{'row':<{wide}}  commands  level  items")
    passed = 0
    for row in rows:
        got = play_row(row, kit, command)
        found = differences(got, row["expect"])
        items = ", ".join(f"{k} {v}" for k, v in got["status"].items())
        mark = "FAIL" if found else "PASS"
        print(
            f"{row['name']:<{wide}}  {len(row['commands']):>8}  "
            f"{got['level']:>5}  {items}  {mark}"
        )
        for problem in found:
            print(f"    {problem}")
        passed += not found
    print(LEGEND)
    print(f"rows passing: {fmt_rate(passed, len(rows))}")
    print(f"block4 gate: {'PASS' if passed == len(rows) else 'FAIL'}")
    return 0 if passed == len(rows) else 1
