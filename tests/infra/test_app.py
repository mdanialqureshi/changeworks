"""app.py synthesizes both stacks from one bundle (found live, 26 Nov 2026).

A single ``lambda_.Code`` shared by the guard stack and the main stack
fails at synth: "Asset is already associated with another stack". The
stack tests build each stack in its own App, so only running app.py
itself catches it.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_app_synthesizes_both_stacks_from_one_bundle(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(ROOT / "infra", project / "infra")
    shutil.copy(ROOT / "app.py", project / "app.py")
    shutil.copy(ROOT / "cdk.json", project / "cdk.json")
    bundle = project / "build" / "lambda" / "changeworks"
    bundle.mkdir(parents=True)
    (bundle / "__init__.py").write_text("")
    out = tmp_path / "cdk.out"
    done = _run_app(project, out)
    assert done.returncode == 0, done.stderr[-2000:]
    assert (out / "ChangeworksGuard.template.json").is_file()
    assert (out / "Changeworks.template.json").is_file()


def test_app_refuses_without_a_bundle(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(ROOT / "infra", project / "infra")
    shutil.copy(ROOT / "app.py", project / "app.py")
    done = _run_app(project, tmp_path / "cdk.out")
    assert done.returncode != 0
    assert "make bundle" in done.stderr


def _run_app(project: Path, out: Path) -> subprocess.CompletedProcess:
    """Run app.py as `cdk synth` does: its own process, in the project."""
    env = {**os.environ, "CDK_OUTDIR": str(out), "PYTHONPATH": str(project)}
    return subprocess.run(
        [sys.executable, "app.py"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
