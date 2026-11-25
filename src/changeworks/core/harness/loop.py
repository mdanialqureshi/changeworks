"""Day 2: the agent loop. Ask the model, run its tools, feed results back.

Day 3: every tool call is checked against the permission policy first.
Day 4: each request is assembled by prompt.build_request and measured.
Day 5: big results are offloaded; old turns are compacted to fit a budget.
Day 6: hooks run before and after tools and when the model says "done".
Day 7: every event is also appended to the run's session log.
Day 8: the workspace is a git repository, and a goal can decide "done".
Day 9: before every turn the budget decides whether the run may go on.
Day 10: when the checks pass, a judge can still object to "done".
Day 11: a run can start from what an earlier run committed.
Day 12: the skills index is part of a run's requests; a run can answer
`task` calls with a subagent, which works in its parent's workspace.
"""

import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from changeworks.core.harness.budget import measure, why_stop
from changeworks.core.harness.config import Settings
from changeworks.core.harness.context import (
    Notes,
    compact,
    offload_output,
    summarize,
)
from changeworks.core.harness.goal import Goal, evaluate_goal
from changeworks.core.harness.hooks import (
    HookResult,
    post_tool,
    pre_tool,
    stop,
)
from changeworks.core.harness.judge import Judge, second_opinion
from changeworks.core.harness.model import (
    Call,
    Model,
    Request,
    ScriptExhausted,
)
from changeworks.core.harness.permissions import check_call
from changeworks.core.harness.prompt import (
    build_request,
    load_instructions,
    prefix_hash,
    request_sizes,
)
from changeworks.core.harness.repo import clone, snapshot
from changeworks.core.harness.session import SessionLog
from changeworks.core.harness.skills import discover_skills, skill_index
from changeworks.core.harness.tools import fail, run_tool

NOT_COPIED = shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache")


class Status(StrEnum):
    """Why a run stopped. Later days add more reasons."""

    COMPLETED = "completed"
    COMPLETED_UNVERIFIED = "completed_unverified"
    CHECKS_FAILING = "checks_failing"
    CONTEXT_OVERFLOW = "context_overflow"
    SCRIPT_ENDED = "script_ended"
    BUDGET_EXCEEDED = "budget_exceeded"
    STALLED = "stalled"
    NEEDS_HUMAN = "needs_human"


@dataclass
class Run:
    """One run of the loop: where it works and what happened."""

    run_id: str
    folder: Path
    status: Status | None = None
    reason: str = ""
    turns: int = 0
    tool_calls: int = 0
    final_text: str = ""
    instructions: str = ""
    compactions: int = 0
    offloaded: int = 0
    refusals: int = 0
    messages: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    log: SessionLog | None = None
    goal: Goal | None = None
    judge: Judge | None = None
    borrowed: Path | None = None  # a subagent works in its parent's workspace
    spawn: Callable[..., tuple[bool, str]] | None = None  # answers `task`

    @property
    def workspace(self) -> Path:
        return self.borrowed or self.folder / "workspace"

    def record(self, kind: str, **data) -> None:
        """Remember one thing that happened, in order, and log it."""
        event = {"kind": kind, **data}
        self.events.append(event)
        if self.log is not None:
            self.log.append(event)

    def finish(self, status: Status, reason: str) -> Run:
        self.status, self.reason = status, reason
        self.record("run_finished", status=status.value, reason=reason)
        return self


def start_run(
    kit: Path, runs: Path = Path("runs"), base: Path | None = None
) -> Run:
    """Create the next runs/run-NNNN with a fresh workspace.

    The workspace is a copy of the kit seed, or what `base` (the
    workspace of an earlier run) has committed.
    """
    runs.mkdir(parents=True, exist_ok=True)
    taken = [int(p.name[4:]) for p in runs.glob("run-[0-9][0-9][0-9][0-9]")]
    run_id = f"run-{max(taken, default=0) + 1:04d}"
    run = Run(run_id, runs / run_id)
    if base is None:
        shutil.copytree(kit / "seed", run.workspace, ignore=NOT_COPIED)
        snapshot(run.workspace)  # one commit: what the run started from
    else:
        clone(base, run.workspace)
    run.log = SessionLog(run.folder / "session.jsonl")
    return run


def answer(run: Run, call: Call, settings: Settings) -> tuple[bool, str]:
    """Policy, then the pre-tool hook, the tool and the post-tool hook."""
    hooks = settings.hooks
    decision = check_call(settings.permissions, run.workspace, call)
    if decision.action == "deny":
        return fail(decision.code, decision.reason)
    if call.name == "task" and run.spawn is not None:
        return run.spawn(run, call, settings)  # a second loop answers
    if not hooks.enabled:
        return run_tool(run.workspace, call)
    before = pre_tool(hooks, run.workspace, call)
    if not before.ok:
        note = {"call_id": call.id, "message": before.message}
        run.record("hook", hook="pre_tool", **note)
        return fail("denied", before.message)
    ok, content = run_tool(run.workspace, call)
    if not ok:
        return ok, content
    after = post_tool(hooks, run.workspace, call)
    if not after.ok:
        note = {"call_id": call.id, "message": after.message}
        run.record("hook", hook="post_tool", **note)
        content = f"{content}\n[post_tool hook] {after.message}"
    return ok, content


def run_tools(run: Run, calls: list[Call], settings: Settings) -> None:
    """Answer each tool call the model made; keep every result."""
    for call in calls:
        ok, content = answer(run, call, settings)
        kept = offload_output(
            content, run.folder / "artifacts", call.id, settings.context
        )
        if kept != content:
            run.offloaded += 1
            content = kept
        run.tool_calls += 1
        result = {"call_id": call.id, "name": call.name, "ok": ok}
        run.messages.append({"role": "tool", **result, "content": content})
        run.record("tool_result", **result, content=content)


def on_done(run: Run, settings: Settings) -> Run | None:
    """The model says it is done. Finish the run, or refuse and go on."""
    hooks = settings.hooks
    checked = hooks.enabled and bool(hooks.checks)
    if not checked and run.goal is None:
        reason = "the model said it was done; nothing checked that"
        return run.finish(Status.COMPLETED_UNVERIFIED, reason)
    result = stop(hooks, run.workspace) if checked else HookResult(True)
    if result.ok and run.goal is not None:
        result = evaluate_goal(run.goal, run.workspace)
    judged = result.ok and run.judge is not None
    if judged:  # the second key: asked only when the first one turned
        task, said = run.messages[0]["content"], result.message
        logged, result = second_opinion(run.judge, task, run.workspace, said)
        run.record("judge", ok=result.ok, **logged)
    run.record("stop", ok=result.ok, message=result.message)
    if result.ok:
        return run.finish(Status.COMPLETED, result.message)
    if judged and run.refusals >= hooks.max_refusals:
        reason = "the checks pass, but the judge still objects"
        return run.finish(Status.NEEDS_HUMAN, reason)
    if run.refusals >= hooks.max_refusals:
        reason = f"checks still fail after {run.refusals} refusals"
        return run.finish(Status.CHECKS_FAILING, reason)
    run.refusals += 1
    run.messages.append({"role": "user", "content": result.message})
    return None


def next_request(run: Run, settings: Settings) -> Request | None:
    """Build the next request. Compact first if it is over the budget."""
    limits = settings.context
    request = build_request(run.instructions, run.messages)
    over = request_sizes(request)["total"] > limits.budget_tokens
    if over and limits.compact:
        summary = summarize(run.events, Notes(run.folder).read())
        smaller = compact(run.messages, summary, limits.keep_recent)
        if len(smaller) < len(run.messages):  # else: nothing old to cut
            sizes = {"before": len(run.messages), "after": len(smaller)}
            run.messages = smaller
            run.compactions += 1
            run.record("compaction", **sizes, summary=summary)
            request = build_request(run.instructions, run.messages)
    if request_sizes(request)["total"] > limits.budget_tokens:
        return None
    return request


def run_loop(model: Model, task: str, run: Run, settings: Settings) -> Run:
    """Ask the model, run the tools it asks for, repeat until it stops."""
    if not run.messages:  # a resumed run already has its transcript
        skills = discover_skills(run.folder / "skills")
        run.instructions = load_instructions(run.workspace)
        run.instructions += skill_index(skills)  # the index, never a body
        run.messages.append({"role": "user", "content": task})
        run.record("run_started", task=task, instructions=run.instructions)
    started = time.monotonic()
    while True:
        seconds = time.monotonic() - started
        status, reason = why_stop(
            settings.budget, measure(run.events), seconds
        )
        if status:
            return run.finish(Status(status), reason)
        request = next_request(run, settings)
        if request is None:
            budget = settings.context.budget_tokens
            reason = f"the next request would not fit in {budget} tokens"
            return run.finish(Status.CONTEXT_OVERFLOW, reason)
        try:
            turn = model.complete(request)
        except ScriptExhausted as err:
            return run.finish(Status.SCRIPT_ENDED, str(err))
        run.turns += 1
        sizes = request_sizes(request)
        run.record("request", prefix=prefix_hash(request), **sizes)
        run.final_text = turn.text
        calls = [call.model_dump() for call in turn.calls]
        message = {"role": "assistant", "content": turn.text, "calls": calls}
        run.messages.append(message)
        run.record("turn", turn=run.turns, text=turn.text, calls=calls)
        if turn.calls:
            run_tools(run, turn.calls, settings)
        elif on_done(run, settings):
            return run
