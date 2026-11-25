"""Day 14: one interface for anything that can do the work.

A runner gets a task and a workspace and reports what happened. This
harness is one runner. A headless coding agent started as a command is
another. A report is a claim, never proof: whoever asked checks what the
workspace holds afterwards (a goal, a judge, later the factory).
"""

import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from changeworks.core.harness.config import Settings
from changeworks.core.harness.loop import Run, run_loop
from changeworks.core.harness.model import Model
from changeworks.core.harness.session import SessionLog

NOT_LIVE = "a command runner starts a real program: it needs live=True"


@dataclass
class RunReport:
    """What a runner says about one task."""

    runner: str
    live: bool  # False: a scripted model was replayed
    status: str
    reason: str
    final_text: str


class Runner(Protocol):
    """Anything that can work on a task inside a workspace."""

    def run(self, task: str, workspace: Path) -> RunReport: ...


@dataclass
class HarnessRunner:
    """This harness as a runner: its loop, its settings, its session log."""

    model: Model
    settings: Settings
    folder: Path  # where session.jsonl goes

    def run(self, task: str, workspace: Path) -> RunReport:
        self.folder.mkdir(parents=True, exist_ok=True)
        run = Run(self.folder.name, self.folder, borrowed=workspace)
        run.log = SessionLog(self.folder / "session.jsonl")
        run_loop(self.model, task, run, self.settings)
        status, said = str(run.status), run.final_text
        return RunReport("harness", False, status, run.reason, said)


@dataclass
class CommandRunner:
    """A headless coding agent started as a command. Optional and live.

    The command gets the task on standard input and the workspace as its
    working folder. It runs outside this harness: no path jail, no
    permission policy, no budget but the timeout.
    """

    command: str
    live: bool = False  # the caller sets this to True, on purpose
    timeout: float = 600

    def run(self, task: str, workspace: Path) -> RunReport:
        if not self.live:
            raise PermissionError(NOT_LIVE)
        argv = shlex.split(self.command)
        name = Path(argv[0]).name
        how = {"cwd": workspace, "input": task, "timeout": self.timeout}
        try:  # check=False: a failing command is reported, not raised
            done = subprocess.run(
                argv, **how, capture_output=True, text=True, check=False
            )
        except subprocess.TimeoutExpired:
            reason = f"no end after {self.timeout:g} seconds"
            return RunReport(name, True, "timeout", reason, "")
        status = "completed_unverified" if done.returncode == 0 else "failed"
        reason = f"`{name}` ended with exit code {done.returncode}"
        return RunReport(name, True, status, reason, done.stdout.strip())
