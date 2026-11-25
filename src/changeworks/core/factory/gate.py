"""Day 21: the block gate of the factory. `factory gate block3`.

The kit's expected.json has a `factory` list: scenarios, each with the
script that plays the implementer, what a person decides, and how the
item must end. A scenario gets a folder of its own under
runs/gate-block3/: your settings with the paths changed, a repository
built from the kit, a state folder. The gate then types what you would
type (`factory run`, and for the person `factory approve` and `factory
release`) and compares. Your own state/ and repository are not touched.
No scenario is live, and the gate refuses to start while factory.toml
allows a live runner.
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
    load_valid_factory,
)
from changeworks.core.factory.store import load_item
from changeworks.core.harness.repo import git, snapshot
from changeworks.core.stats import fmt_rate

HOME = Path("runs") / "gate-block3"
BY = "a kit scenario"  # the name under a decision the gate plays
ASKS = {
    "specced": ("spec", "approve"),
    "awaiting_human": ("release", "release"),
}
NOT_LIVE = (
    "a gate never starts a live program: set allow_live = false under "
    "[implement] in factory.toml, then run the gate again"
)
LEGEND = (
    "asked = the decisions the factory stopped for and left to a person\n"
    "(the kit's scenario plays that person; at your keyboard it is you),\n"
    "last = the last stage that wrote into the item, main = the base\n"
    f"branch of the scenario's own repository; details: {HOME}/"
)


def with_paths(text: str, kit: Path, repo: Path | None = None) -> str:
    """A settings file with `kit` (and `repo`) pointing somewhere else.

    With a repository, a `base` line goes too: the gate's is on `main`.
    """
    names = "kit|repo|base" if repo else "kit"
    kept = [
        line
        for line in text.splitlines()
        if not re.match(rf"\s*({names})\s*=", line)
    ]
    first = [f"kit = {json.dumps(str(kit))}"]
    if repo:
        first.append(f"repo = {json.dumps(str(repo))}")
    return "\n".join(first + kept) + "\n"


def build_repo(kit: Path, repo: Path) -> None:
    """The practice repository as Day 20 left it, made from the kit."""
    shutil.copytree(kit / "seed", repo)
    snapshot(repo, "seed")
    shutil.copytree(kit / "practice", repo, dirs_exist_ok=True)
    snapshot(repo, "Make the repository agent-ready; add the policy")


def prepare(folder: Path, kit: Path) -> None:
    """One scenario's folder: settings, a repository, no state yet."""
    folder.mkdir(parents=True)
    repo = Path("practice")  # the scenario is played from inside its folder
    text = Path("factory.toml").read_text(encoding="utf-8")
    text = with_paths(text, kit, repo)
    now = FactorySettings.model_validate(tomllib.loads(text))
    if now.repo != str(repo):
        raise ValueError("the gate could not point factory.toml at its copy")
    (folder / "factory.toml").write_text(text, encoding="utf-8")
    if Path("harness.toml").is_file():
        text = Path("harness.toml").read_text(encoding="utf-8")
        text = with_paths(text, kit)
        (folder / "harness.toml").write_text(text, encoding="utf-8")
    build_repo(kit, folder / repo)


def play(scenario: dict, command: Callable[[list[str]], int]) -> list[str]:
    """Type one scenario. Returns the decisions a person was asked for."""
    item, people = scenario["item"], scenario["people"]
    walk = ["run", item, "--variant", scenario["variant"]]
    command(["intake"])
    command(walk)
    asked = []
    for _ in ASKS:  # each kind of decision is asked for once at most
        about, verb = ASKS.get(load_item(item).status, ("", ""))
        if not about or about in asked:
            break
        asked.append(about)
        if about not in people:
            break  # nobody answers: the item waits, as it must
        no = ["--reject"] if people[about] == "reject" else []
        command([verb, item, "--by", BY, *no])
        command(walk)
    return asked


def observed(item_id: str, asked: list[str], before: str) -> dict:
    """How a scenario ended, in the shape of the kit's `block3` object."""
    item = load_item(item_id)
    moved = git(Path("practice"), "rev-parse", "main") != before
    return {
        "risk": item.risk,
        "asked": asked,
        "last": item.history[-1].split(":")[0],
        "status": item.status,
        "main": "moved" if moved else "as it was",
    }


def run_scenario(scenario: dict, kit: Path, command: Callable) -> dict:
    """Play one scenario in its own folder; the output goes to a file."""
    folder = HOME / scenario["name"].replace("/", "-")
    prepare(folder, kit)
    with contextlib.chdir(folder), open("output.txt", "w") as out:
        before = git(Path("practice"), "rev-parse", "main")
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            asked = play(scenario, command)
        return observed(scenario["item"], asked, before)


def scenarios(kit: Path, block: str) -> list[dict]:
    """The kit's scenarios for this block, or an error: none is no pass."""
    table = json.loads((kit / "expected.json").read_text(encoding="utf-8"))
    rows = [row for row in table.get("factory", []) if block in row]
    if not rows:
        raise ValueError(f"the kit's expected.json has no {block} scenarios")
    return rows


def report(row: dict, got: dict, want: dict, wide: int) -> bool:
    """Print one scenario's line, and under it every way it differs."""
    problems = [
        f"{name}: expected {want[name]}, got {got[name]}"
        for name in want
        if want[name] != got[name]
    ]
    asked = ", ".join(got["asked"]) or "-"
    start = f"{row['name']:<{wide}}  {got['risk']:<6}  {asked:<13}  "
    end = f"{got['last']:<9}  {got['status']:<14}  {got['main']:<9}"
    print(f"{start}{end}  {'FAIL' if problems else 'PASS'}")
    for problem in problems:
        print(f"    {problem}")
    return not problems


def run_gate(block: str, command: Callable[[list[str]], int]) -> int:
    """Play every scenario of the block; print one line for each."""
    settings = load_valid_factory()  # no row is played under a bad table
    if settings.implement.allow_live:
        raise PermissionError(NOT_LIVE)
    kit = Path(settings.kit).resolve()
    rows = scenarios(kit, block)
    shutil.rmtree(HOME, ignore_errors=True)
    wide = max(len(row["name"]) for row in rows)
    print(f"{block} gate: {len(rows)} scenarios from expected.json")
    head = f"{'scenario':<{wide}}  {'risk':<6}  {'asked':<13}  {'last':<9}  "
    print(f"{head}{'status':<14}  main")
    passed = 0
    for row in rows:
        got = run_scenario(row, kit, command)
        passed += report(row, got, row[block], wide)
    print(LEGEND)
    print(f"scenarios passing: {fmt_rate(passed, len(rows))}")
    print(f"{block} gate: {'PASS' if passed == len(rows) else 'FAIL'}")
    return 0 if passed == len(rows) else 1
