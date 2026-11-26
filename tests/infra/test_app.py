"""app.py synthesizes both stacks from one bundle (found live, 26 Nov 2026).

A single ``lambda_.Code`` shared by the guard stack and the main stack
fails at synth: "Asset is already associated with another stack". The
stack tests build each stack in its own App, so only running app.py
itself catches it.
"""

import runpy
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_app_synthesizes_both_stacks_from_one_bundle(tmp_path, monkeypatch):
    project = tmp_path / "project"
    shutil.copytree(ROOT / "infra", project / "infra")
    shutil.copy(ROOT / "app.py", project / "app.py")
    shutil.copy(ROOT / "cdk.json", project / "cdk.json")
    bundle = project / "build" / "lambda" / "changeworks"
    bundle.mkdir(parents=True)
    (bundle / "__init__.py").write_text("")
    out = tmp_path / "cdk.out"
    monkeypatch.setenv("CDK_OUTDIR", str(out))
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    runpy.run_path(str(project / "app.py"), run_name="__main__")
    assert (out / "ChangeworksGuard.template.json").is_file()
    assert (out / "Changeworks.template.json").is_file()


def test_app_refuses_without_a_bundle(tmp_path, monkeypatch):
    project = tmp_path / "project"
    shutil.copytree(ROOT / "infra", project / "infra")
    shutil.copy(ROOT / "app.py", project / "app.py")
    monkeypatch.setenv("CDK_OUTDIR", str(tmp_path / "cdk.out"))
    monkeypatch.syspath_prepend(str(project))
    with pytest.raises(SystemExit, match="make bundle"):
        runpy.run_path(str(project / "app.py"), run_name="__main__")
