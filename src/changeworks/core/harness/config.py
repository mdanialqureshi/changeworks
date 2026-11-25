"""Day 1: harness settings, read from harness.toml.

Day 3 adds the [permissions] section, Day 5 the [context] section,
Day 6 the [hooks] section and --set overrides, Day 9 the [budget] section,
Day 10 the [judge] section, Day 12 the [skills] section.
"""

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.budget import Budget
from changeworks.core.harness.context import ContextSettings
from changeworks.core.harness.hooks import HookSettings
from changeworks.core.harness.judge import JudgeSettings
from changeworks.core.harness.permissions import Policy
from changeworks.core.harness.skills import SkillSettings


class Settings(BaseModel):
    """Every harness setting. Later days add one section each."""

    model_config = ConfigDict(extra="forbid")
    kit: str = "../factory-kit-v1"
    permissions: Policy = Policy()
    context: ContextSettings = ContextSettings()
    hooks: HookSettings = HookSettings()
    budget: Budget = Budget()
    judge: JudgeSettings = JudgeSettings()
    skills: SkillSettings = SkillSettings()


def apply_overrides(data: dict, overrides: list[str]) -> None:
    """Apply `section.name=value` pairs (from --set) on top of the file."""
    for item in overrides:
        name, equals, raw = item.partition("=")
        if not equals:
            raise ValueError(f"--set needs name=value, got: {item}")
        try:
            value = tomllib.loads(f"value = {raw}")["value"]
        except tomllib.TOMLDecodeError:
            value = raw
        *sections, key = name.split(".")
        target = data
        for section in sections:
            target = target.setdefault(section, {})
        target[key] = value


def load_settings(
    path: Path = Path("harness.toml"), overrides: list[str] | None = None
) -> Settings:
    """Read harness.toml. FACTORY_KIT and --set values override the file."""
    data = {}
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    if os.environ.get("FACTORY_KIT"):
        data["kit"] = os.environ["FACTORY_KIT"]
    apply_overrides(data, overrides or [])
    return Settings.model_validate(data)


def task_dir(settings: Settings, task: str) -> Path:
    """The kit folder for one task, or a clear error."""
    folder = Path(settings.kit) / "tasks" / task
    if not folder.is_dir():
        raise FileNotFoundError(f"no task {task} in the kit at {settings.kit}")
    return folder
