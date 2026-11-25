"""The scripted provider: core's ``ScriptedModel``, for symmetry (DESIGN §4).

``changeworks replay`` and the harness engine's tests run the harness on
recorded turns at $0 (§6 "Replay path"). This module only re-exports the
core harness's scripted model and adds a loader, so callers import every
provider from ``changeworks.providers``.

Rule decided here: a scripted model reports no usage (``usage`` is zero),
so a replay's ``list_usd`` is $0.
"""

from __future__ import annotations

from pathlib import Path

from changeworks.core.harness.model import (
    ScriptedModel,
    ScriptExhausted,
    load_turns,
)
from changeworks.state.runs import Usage

__all__ = [
    "ScriptExhausted",
    "ScriptedModel",
    "ScriptedProvider",
    "load_turns",
]


class ScriptedProvider(ScriptedModel):
    """A ``ScriptedModel`` that also reports (zero) usage, like a provider."""

    usage = Usage()
    last_usage = Usage()

    @classmethod
    def from_file(cls, path: Path) -> ScriptedProvider:
        """Load a JSON Lines script of turns (core's ``load_turns``)."""
        return cls(load_turns(Path(path)))
