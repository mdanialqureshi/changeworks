"""Day 1: the model's side of the conversation, and a scripted stand-in.

A model only ever returns text and tool requests (a Turn). Everything else
in this package is the harness: ordinary code that you own.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, ValidationError


class Call(BaseModel):
    """One tool request from the model: a name and arguments, no more."""

    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    args: dict


class Turn(BaseModel):
    """One model reply: some text and zero or more tool requests."""

    model_config = ConfigDict(extra="forbid")
    text: str = ""
    calls: list[Call] = []


@dataclass
class Request:
    """Everything the model is given for one turn. It remembers nothing."""

    system: str
    tools: list[dict]
    messages: list[dict]


class Model(Protocol):
    """Anything that can turn a Request into a Turn."""

    def complete(self, request: Request) -> Turn: ...


class ScriptExhausted(Exception):
    """The scripted model was asked for a turn its script does not have."""


class ScriptedModel:
    """Plays back scripted turns and records every request it was given."""

    def __init__(self, turns: list[Turn]) -> None:
        self.turns = turns
        self.requests: list[Request] = []

    def complete(self, request: Request) -> Turn:
        position = len(self.requests)
        if position >= len(self.turns):
            raise ScriptExhausted(f"the script has no turn {position + 1}")
        self.requests.append(request)
        return self.turns[position]


def load_turns(path: Path) -> list[Turn]:
    """Read a JSON Lines script: one model turn per line."""
    turns = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            turns.append(Turn.model_validate_json(line))
        except ValidationError as exc:
            problem = exc.errors()[0]
            where = ".".join(str(part) for part in problem["loc"])
            message = f"{path.name} line {number}: {problem['msg']}"
            raise ValueError(f"{message} ({where})") from exc
    return turns
