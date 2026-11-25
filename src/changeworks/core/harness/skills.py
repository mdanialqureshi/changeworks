"""Day 12: skills. Instructions that enter the context only when needed.

A skill is a folder with a SKILL.md: a header with a name and a one-line
description, then a body. Every request carries the index (one line per
skill). A body enters the context only when the model asks for it with
the load_skill tool.
"""

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict

HEADER = "a skill file starts with ---, name: and description: lines, ---"
INDEX = (
    "# Skills",
    "Instructions kept out of this prompt. If one fits the task, call",
    "load_skill with its name before you start.",
)


class SkillSettings(BaseModel):
    """The [skills] section of harness.toml."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    folder: str = "skills"


@dataclass
class Skill:
    """One SKILL.md: what the index shows, and what is loaded on demand."""

    name: str
    description: str
    body: str


def read_skill(path: Path) -> Skill:
    """Split a SKILL.md into its header fields and its body."""
    parts = path.read_text(encoding="utf-8").split("---\n", 2)
    lines = parts[1].splitlines() if len(parts) == 3 else []
    fields = dict(line.split(": ", 1) for line in lines if ": " in line)
    if not {"name", "description"} <= set(fields):
        raise ValueError(f"{path}: {HEADER}")
    return Skill(fields["name"], fields["description"], parts[2].lstrip("\n"))


def discover_skills(folder: Path) -> list[Skill]:
    """Every skill under a folder, in name order. No folder: no skills."""
    return [read_skill(path) for path in sorted(folder.glob("*/SKILL.md"))]


def skill_index(skills: list[Skill]) -> str:
    """What every request says about the skills. "" when there are none."""
    if not skills:
        return ""
    rows = [f"- {skill.name}: {skill.description}" for skill in skills]
    return "\n".join(["", *INDEX, *rows, ""])
