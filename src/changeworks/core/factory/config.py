"""Day 15: factory settings, read from factory.toml.

The stage table is checked by definition.py. Later days add one section
each, as harness.toml grew in Blocks 1 and 2. Day 17: [triage]. Day 19:
[implement]. Day 22: `ship`, `release`, `run` and the gate read the
settings through load_valid_factory. Day 27: [autonomy]. Day 30: `route`
and `inbox`, for a factory pointed at your own product.
"""

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from changeworks.core.factory.definition import Stage, problems
from changeworks.core.factory.intake import TriageRules
from changeworks.core.factory.policy import Autonomy
from changeworks.core.factory.worktree import ImplementSettings
from changeworks.core.harness.config import apply_overrides


class FactorySettings(BaseModel):
    """Every factory setting."""

    model_config = ConfigDict(extra="forbid")
    kit: str = "../factory-kit-v1"
    repo: str = "../triage-practice"  # the repository the factory changes
    base: str = "main"  # the branch a change starts from and is shipped to
    route: Literal["replay", "manual"] = "replay"  # who answers the stages
    inbox: str = ""  # your requests; "" is the kit's inbox
    stages: list[Stage] = []
    triage: TriageRules = TriageRules()
    implement: ImplementSettings = ImplementSettings()
    autonomy: Autonomy = Autonomy()


def load_factory(
    path: Path = Path("factory.toml"), overrides: list[str] | None = None
) -> FactorySettings:
    """Read factory.toml. FACTORY_KIT and --set values override the file."""
    if not path.exists():
        raise FileNotFoundError(f"no {path} in this folder")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if os.environ.get("FACTORY_KIT"):
        data["kit"] = os.environ["FACTORY_KIT"]
    apply_overrides(data, overrides or [])
    return FactorySettings.model_validate(data)


def load_valid_factory() -> FactorySettings:
    """The settings, or an error while the stage table breaks the definition.

    `factory validate` prints such a table and says what is wrong with it.
    A command that releases, or that can end in a release, starts here:
    a table nobody would sign decides nothing.
    """
    settings = load_factory()
    found = problems(settings.stages)
    if found:
        raise ValueError(
            f"factory.toml is not valid: {found[0]} (`factory validate` "
            "shows the table)"
        )
    return settings


def stage(settings: FactorySettings, name: str) -> Stage:
    """One row of the stage table, by name."""
    for one in settings.stages:
        if one.name == name:
            return one
    raise ValueError(f"factory.toml has no stage {name}")
