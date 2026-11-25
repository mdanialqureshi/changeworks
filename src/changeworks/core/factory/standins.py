"""Day 17: what stands in for a model on the scripted route. Day 18: specs.
Day 19: the implementer. Day 20: the reviewer, and the holdout tests.
Day 24: a judge of whole runs.

Every answer this module hands out was written by hand for the course
and is read from the kit. No model produced it and none is called. A
stand-in is given to a stage through the same interface a live model
would use (`Model.complete`), so the stage cannot tell the difference:
that is what makes the stage testable, and it is all a stand-in proves.
"""

import json
from collections.abc import Callable
from pathlib import Path

from changeworks.core.harness.config import load_settings
from changeworks.core.harness.judge import (
    RecordedJudge,
    Rubric,
    Verdict,
    load_rubric,
)
from changeworks.core.harness.model import (
    Request,
    ScriptedModel,
    Turn,
    load_turns,
)
from changeworks.core.harness.runner import HarnessRunner, Runner


def triage_model(kit: Path, source: str) -> ScriptedModel:
    """A model whose one reply is the kit's text for this request."""
    path = kit / "scripted" / "triage" / f"{source}.txt"
    if not path.is_file():
        raise FileNotFoundError(
            f"the kit has no triage answer for {source}: on the scripted "
            f"route only the kit's own requests can be triaged"
        )
    return ScriptedModel([Turn(text=path.read_text(encoding="utf-8"))])


def spec_model(kit: Path, source: str) -> ScriptedModel:
    """A model whose one reply is the kit's spec draft for this request."""
    path = kit / "scripted" / "spec" / f"{source}.toml"
    if not path.is_file():
        raise FileNotFoundError(
            f"the kit has no spec draft for {source}: on the scripted "
            f"route only the kit's ready requests get a spec"
        )
    return ScriptedModel([Turn(text=path.read_text(encoding="utf-8"))])


def variants(turns: Path) -> list[str]:
    """The scripts of a task that can play round 1."""
    names = [path.stem for path in sorted(turns.glob("*.jsonl"))]
    return [name for name in names if "." not in name]


def implementer(
    kit: Path, source: str, variant: str, runs: Path
) -> Callable[[int], Runner]:
    """Round n's runner: this harness, replaying the kit's turns for it.

    Round 1 plays tasks/T-NN/turns/<variant>.jsonl and round n plays
    <variant>.round-n.jsonl. Where the kit has no such file the stand-in
    has nothing more to say: its run ends at once as `script_ended`. A
    script cannot read the task it is given, so a second round shows
    that the factory asks again, not that a model would do better.
    """
    table = json.loads((kit / "scripted" / "implement.json").read_text())
    task = table["tasks"].get(source)
    if task is None:
        raise FileNotFoundError(
            f"the kit has no implementer script for {source}: on the "
            f"scripted route only requests with a kit task are implemented"
        )
    turns = kit / "tasks" / task / "turns"
    if variant not in variants(turns):
        known = ", ".join(variants(turns))
        raise FileNotFoundError(
            f"no script {task}/{variant}; scripts: {known}"
        )

    def runner_for(n: int) -> Runner:
        name = variant if n == 1 else f"{variant}.round-{n}"
        path = turns / f"{name}.jsonl"
        script = load_turns(path) if path.is_file() else []
        model, settings = ScriptedModel(script), load_settings()
        return HarnessRunner(model, settings, runs / f"round-{n}")

    return runner_for


def holdout(kit: Path, source: str) -> Path | None:
    """The kit's holdout tests for the task a request is about, if any.

    They were written for the course from the task's acceptance criteria.
    In a factory of your own somebody writes them from the spec, away
    from the implementer; here that work was done for you.
    """
    table = json.loads((kit / "scripted" / "implement.json").read_text())
    task = table["tasks"].get(source, "")
    path = kit / "tasks" / task / "holdout" / "test_holdout.py"
    return path if task and path.is_file() else None


def reviewer(kit: Path, source: str, variant: str) -> RecordedJudge:
    """A judge whose one answer is the kit's text for this script's change.

    The kit has an answer only for scripts whose change can reach the
    review. For any other change the stand-in has no answer, and no
    answer counts as an objection to every row of the rubric.
    """
    path = kit / "scripted" / "review" / f"{source}.json"
    answers = {}
    if path.is_file():
        answers = json.loads(path.read_text(encoding="utf-8"))["variants"]
    rubric = load_rubric(kit / "rubrics" / "change-quality.toml")
    found = answers.get(variant)
    verdicts = [Verdict.model_validate(found)] if found else []
    return RecordedJudge(rubric, verdicts)


class NamedJudge:
    """Day 24: the kit's written verdict for each run, found by its name.

    It reads the run's name from the packet and nothing else: a packet
    that changes, or a rubric whose words change, gets the same answer.
    A run it has no verdict for gets an empty one: no verdict at all.
    """

    def __init__(self, rubric: Rubric, verdicts: dict[str, Verdict]) -> None:
        self.rubric = rubric
        self.verdicts = verdicts
        self.requests: list[Request] = []

    def judge(self, request: Request) -> Verdict:
        self.requests.append(request)
        text = request.messages[0]["content"]
        name = text.partition("<run>\n")[2].partition("\n")[0]
        return self.verdicts.get(name, Verdict())


def run_judge(kit: Path, rubric: Rubric, version: int) -> NamedJudge:
    """The stand-in for a judge of runs: labels/judge-vN.json of the kit.

    The file is chosen by the rubric's version line. Its verdicts were
    written for the course; no model produced them and none is called.
    """
    path = kit / "labels" / f"judge-v{version}.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"the kit has no written verdicts for {rubric.id} version "
            f"{version}: on the scripted route only versions 1 and 2 have "
            f"answers"
        )
    table = json.loads(path.read_text(encoding="utf-8"))
    if table["rubric"] != rubric.id:
        raise ValueError(f"{path.name} answers {table['rubric']}, not "
                         f"{rubric.id}")  # fmt: skip
    found = table["verdicts"].items()
    verdicts = {name: Verdict.model_validate(v) for name, v in found}
    return NamedJudge(rubric, verdicts)
