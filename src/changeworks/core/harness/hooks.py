"""Day 6: hooks, the checks the harness runs whatever the model says.

pre_tool can block a call, post_tool can add facts to a result, and stop
decides whether "done" is accepted. A failing check pushes back on the
model with the evidence: that is backpressure.
"""

import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.model import Call
from changeworks.core.harness.permissions import resolve_inside
from changeworks.core.harness.tools import ToolError, execute

EDIT_TOOLS = ("edit_file", "write_file")


class HookSettings(BaseModel):
    """The [hooks] section of harness.toml. Everything is off by default."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    write_protected: list[str] = []
    after_edit: str = ""
    checks: list[str] = []
    max_refusals: int = 2


@dataclass
class HookResult:
    """What a hook decided, and the text to pass on to the model."""

    ok: bool
    message: str = ""


def run_check(workspace: Path, command: str) -> HookResult:
    """Run one check command. A check that cannot run counts as failing."""
    try:
        code, output = execute(workspace, command)
    except ToolError as err:
        code, output = 1, f"{err.code}: {err.detail}\n"
    if code == 0:
        return HookResult(True, f"`{command}` passed")
    return HookResult(
        False, f"`{command}` failed (exit code {code}):\n{output}"
    )


def pre_tool(hooks: HookSettings, workspace: Path, call: Call) -> HookResult:
    """Before an edit: refuse files the agent must never change."""
    target = resolve_inside(workspace, str(call.args.get("path", "")))
    if call.name not in EDIT_TOOLS or target is None:
        return HookResult(True)
    relative = target.relative_to(workspace.resolve()).as_posix()
    for pattern in hooks.write_protected:
        if fnmatch(relative, pattern):
            return HookResult(False, f"a hook protects {relative} from edits")
    return HookResult(True)


def post_tool(hooks: HookSettings, workspace: Path, call: Call) -> HookResult:
    """After an edit to a Python file: run the fast check on that file."""
    path = str(call.args.get("path", ""))
    if call.name not in EDIT_TOOLS or not path.endswith(".py"):
        return HookResult(True)
    if not hooks.after_edit:
        return HookResult(True)
    command = hooks.after_edit.replace("{path}", shlex.quote(path))
    return run_check(workspace, command)


def run_checks(hooks: HookSettings, workspace: Path) -> HookResult:
    """Run every check in order. The first one that fails is the result."""
    for command in hooks.checks:
        result = run_check(workspace, command)
        if not result.ok:
            return result
    return HookResult(True, f"checks passed: {'; '.join(hooks.checks)}")


def stop(hooks: HookSettings, workspace: Path) -> HookResult:
    """The model says it is done. Believe the checks, not the claim."""
    result = run_checks(hooks, workspace)
    if result.ok:
        return result
    refusal = "You said the task is finished, but this check fails. Fix it."
    return HookResult(False, f"{result.message}\n{refusal}")
