"""Shared fixtures for the engine tests. No test calls a model or claude."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from engines_support import SPEC

from changeworks.engines.base import EngineJob
from changeworks.state.ledger import Route
from changeworks.untrusted import spec_hash


@pytest.fixture
def make_job(tmp_path: Path) -> Callable[..., EngineJob]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def make(**overrides: object) -> EngineJob:
        route = Route(overrides.pop("route", Route.API))
        fields: dict[str, object] = {
            "workspace": workspace,
            "spec_text": SPEC,
            "spec_hash": spec_hash(SPEC),
            "allowed_paths": ("src/billing/totals.py", "tests/test_totals.py"),
            "max_turns": 30,
            "minutes": 30,
            "usd_cap": Decimal("0.25") if route is Route.API else None,
            "model": "claude-haiku-5-5",
            "route": route,
        }
        fields.update(overrides)
        return EngineJob(**fields)

    return make
