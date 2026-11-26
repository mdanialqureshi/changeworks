"""Load the operator scripts by path: ``scripts/`` is not a package."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(name: str) -> ModuleType:
    """``scripts/<name>.py`` as a module (cached under ``scripts_<name>``)."""
    key = f"scripts_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def app_manifest() -> ModuleType:
    return load("app_manifest")


@pytest.fixture(scope="session")
def subject() -> ModuleType:
    return load("subject")


@pytest.fixture(scope="session")
def seed_holdouts() -> ModuleType:
    return load("seed_holdouts")


@pytest.fixture(scope="session")
def seed_readiness() -> ModuleType:
    return load("seed_readiness")
