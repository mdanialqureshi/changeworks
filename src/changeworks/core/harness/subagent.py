"""Day 12: the task tool. A subagent is a second loop with its own context.

The parent hands over one question. The child starts with nothing but
that question, reads as much as it needs with read-only tools, and only
its last words go back. What the child read never enters the parent's
context.
"""

from collections.abc import Callable

from changeworks.core.harness.budget import measure
from changeworks.core.harness.config import Settings
from changeworks.core.harness.loop import Run, Status, run_loop
from changeworks.core.harness.model import Call, Model
from changeworks.core.harness.session import SessionLog
from changeworks.core.harness.tools import fail

CHILD_TOOLS = ["read_file", "list_files", "search_text"]
Models = Callable[[int], Model]  # the model for subagent number 1, 2, ...


def child_settings(settings: Settings) -> Settings:
    """The parent's settings, cut down: three read tools, no stop checks."""
    limits = {"mode": "read_only", "tools": CHILD_TOOLS}
    policy = settings.permissions.model_copy(update=limits)
    hooks = settings.hooks.model_copy(update={"enabled": False})
    return settings.model_copy(update={"permissions": policy, "hooks": hooks})


def start_child(parent: Run, number: int) -> Run:
    """A run with a log of its own that works in the parent's workspace."""
    folder = parent.folder / f"task-{number}"
    folder.mkdir()
    name = f"{parent.run_id}/task-{number}"
    child = Run(name, folder, borrowed=parent.workspace)
    child.log = SessionLog(folder / "session.jsonl")
    return child


def delegate(
    parent: Run, call: Call, settings: Settings, models: Models
) -> tuple[bool, str]:
    """Answer one `task` call: run a child loop, return its last words."""
    prompt = str(call.args.get("prompt", "")).strip()
    if not prompt:
        return fail("bad_arguments", "prompt: say what the subagent must do")
    number = sum(event["kind"] == "task" for event in parent.events) + 1
    child = start_child(parent, number)
    run_loop(models(number), prompt, child, child_settings(settings))
    spent = measure(child.events)
    used = {"tokens_in": spent.tokens_in, "tokens_out": spent.tokens_out}
    ended = {"status": str(child.status), "turns": child.turns}
    parent.record("task", call_id=call.id, run=child.run_id, **ended, **used)
    if child.status is not Status.COMPLETED_UNVERIFIED:
        reason = f"the subagent stopped: {child.status}: {child.reason}"
        return fail("task_failed", reason)
    return True, child.final_text
