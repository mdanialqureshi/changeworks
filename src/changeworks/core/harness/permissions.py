"""Day 3: what a tool call is allowed to do, decided by code.

The model asks. This module answers allow, deny or ask before anything
runs. No rule here depends on what the prompt says.
"""

import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.model import Call

WRITE_TOOLS = ("edit_file", "write_file", "run_command")


class Policy(BaseModel):
    """The [permissions] section of harness.toml."""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["read_only", "workspace_write"] = "workspace_write"
    protected: list[str] = [".env", ".env.*", ".git", ".git/*", "*.pem"]
    allow_commands: list[str] = []
    deny_commands: list[str] = ["rm", "sudo", "curl", "wget", "ssh"]
    tools: list[str] = []  # Day 12: when not empty, the only tools allowed


@dataclass
class Decision:
    """allow, deny or ask, with an error code and a reason for the model."""

    action: Literal["allow", "deny", "ask"]
    code: str = ""
    reason: str = ""


ALLOW = Decision("allow")


def deny(reason: str, code: str = "denied") -> Decision:
    return Decision("deny", code, reason)


def resolve_inside(workspace: Path, path: str) -> Path | None:
    """The real location of a path, or None when it is outside the workspace.

    resolve() removes ".." and follows symlinks, so a link that points out
    of the workspace is caught as well.
    """
    root = workspace.resolve()
    target = (root / path).resolve()
    return target if target.is_relative_to(root) else None


def check_path(policy: Policy, workspace: Path, path: str) -> Decision:
    """A path must stay inside the workspace and off the protected list."""
    target = resolve_inside(workspace, path)
    if target is None:
        return deny(f"{path} is outside the workspace", "outside_workspace")
    relative = target.relative_to(workspace.resolve()).as_posix()
    for pattern in policy.protected:
        if fnmatch(relative, pattern) or fnmatch(target.name, pattern):
            return deny(f"protected path: {pattern}")
    return ALLOW


def on_allow_list(policy: Policy, argv: list[str]) -> bool:
    """True when the command starts with the words of an allow rule."""
    for rule in policy.allow_commands:
        prefix = shlex.split(rule)
        if argv[: len(prefix)] == prefix:
            return True
    return False


def check_command(policy: Policy, command: str) -> Decision:
    """Deny rules first, then the allow-list. Anything else needs a person."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return deny("not a command line the harness can split")
    for word in argv:
        if word in policy.deny_commands:
            return deny(f"deny rule: {word}")
    if not on_allow_list(policy, argv):
        return Decision("ask", "denied", f"not on the allow-list: {command}")
    for word in argv:
        if word.startswith(("/", "~")) or ".." in Path(word).parts:
            return deny(f"argument outside the workspace: {word}")
    return ALLOW


def check_call(policy: Policy, workspace: Path, call: Call) -> Decision:
    """Decide one tool call before it runs. A headless run cannot ask."""
    if policy.tools and call.name not in policy.tools:
        return deny(f"{call.name} is not on this agent's tool list")
    if policy.mode == "read_only" and call.name in WRITE_TOOLS:
        return deny(f"read_only mode: {call.name} is not available")
    decision = ALLOW
    if call.name == "run_command":
        decision = check_command(policy, str(call.args.get("command", "")))
    elif "path" in call.args:
        decision = check_path(policy, workspace, str(call.args["path"]))
    if decision.action == "ask":
        return deny(f"{decision.reason}; a headless run cannot ask")
    return decision
