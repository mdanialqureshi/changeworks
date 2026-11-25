"""Day 7: the session log. Every event of a run, appended to one file.

The log is the durable record of a run: `harness show` prints it and
`harness resume` rebuilds a crashed run from it.
"""

import json
import time
from pathlib import Path

from changeworks.core.harness.model import Model, Request, Turn


class SessionLog:
    """An append-only JSON Lines file: one event per line, never rewritten."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, event: dict) -> None:
        stamped = {**event, "at": round(time.time(), 3)}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(stamped) + "\n")


def read_session(path: Path) -> list[dict]:
    """Every whole event in a log. A half-written last line is ignored."""
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            break
    return events


def resume(events: list[dict]) -> dict:
    """Replay a run's events into the state the run had reached."""
    messages, counts = [], {"tool_calls": 0, "compactions": 0, "refusals": 0}
    state = {"turns": 0, "final_text": "", "instructions": ""}
    state.update(status=None, reason="")
    for place, event in enumerate(events):
        kind = event["kind"]
        if kind == "run_started":
            messages.append({"role": "user", "content": event["task"]})
            state["instructions"] = event["instructions"]
        elif kind == "turn":
            state["turns"], state["final_text"] = event["turn"], event["text"]
            reply = {"content": event["text"], "calls": event["calls"]}
            messages.append({"role": "assistant", **reply})
        elif kind == "tool_result":
            keys = ("call_id", "name", "ok", "content")
            messages.append({"role": "tool", **{k: event[k] for k in keys}})
            counts["tool_calls"] += 1
        elif kind == "compaction":
            tail = messages[len(messages) - (event["after"] - 2) :]
            summary = {"role": "user", "content": event["summary"]}
            messages = [messages[0], summary, *tail]
            counts["compactions"] += 1
        elif kind == "stop" and not event["ok"]:
            messages.append({"role": "user", "content": event["message"]})
            counts["refusals"] += 1
        elif kind == "run_finished":
            state["status"], state["reason"] = event["status"], event["reason"]
            gave_up = event["status"] in ("checks_failing", "needs_human")
            last = events[place - 1]  # a failed stop that ended the run
            if gave_up and last["kind"] == "stop" and not last["ok"]:
                messages.pop()  # sent nobody back: it is not a refusal
                counts["refusals"] -= 1
    return {"messages": messages, **counts, **state}


def cut_off(events: list[dict]) -> str:
    """Why a log cannot be resumed safely, or "" when it ends between turns."""
    turns = [i for i, event in enumerate(events) if event["kind"] == "turn"]
    if not turns:
        return ""
    after = events[turns[-1] + 1 :]
    asked = {call["id"] for call in events[turns[-1]]["calls"]}
    answered = {e["call_id"] for e in after if e["kind"] == "tool_result"}
    number = events[turns[-1]]["turn"]
    if asked - answered:
        missing = ", ".join(sorted(asked - answered))
        return f"turn {number} has no result for {missing}"
    judged = [e for e in after if e["kind"] in ("stop", "run_finished")]
    if not asked and not judged:
        return f"turn {number} said done, but no check result was logged"
    return ""


class Crash(Exception):
    """A simulated crash: the process stops without finishing the run."""


class CrashAfter:
    """Wraps a model and raises Crash when asked for one turn too many."""

    def __init__(self, model: Model, turns: int) -> None:
        self.model = model
        self.left = turns

    def complete(self, request: Request) -> Turn:
        if self.left == 0:
            raise Crash("simulated crash")
        self.left -= 1
        return self.model.complete(request)
