"""Day 11: a backlog loop. Long work is many short sessions.

Every item gets a fresh run: a new context that starts from the last
commit and a short handoff. What the loop remembers is in files: the
backlog, the progress file and the workspace's git history.
"""

import json
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.loop import Run, Status
from changeworks.core.harness.repo import snapshot

OUTCOMES = {Status.COMPLETED: "done", Status.NEEDS_HUMAN: "blocked"}
RunItem = Callable[["Item", Path | None, str], Run]


class Item(BaseModel):
    """One piece of work: a kit task and the script that plays the model."""

    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    task: str
    variant: str = "good"


class Backlog(BaseModel):
    """The work to do, in order."""

    model_config = ConfigDict(extra="forbid")
    id: str
    items: list[Item]


def load_backlog(path: Path) -> Backlog:
    """Read a backlog file (JSON). A misspelled key is an error."""
    return Backlog.model_validate_json(path.read_text(encoding="utf-8"))


def progress_file(runs: Path, backlog: Backlog) -> Path:
    return runs / backlog.id / "progress.json"


def read_progress(path: Path) -> list[dict]:
    """One entry per item that was tried, oldest first. No file: none."""
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["entries"]


def write_progress(path: Path, entries: list[dict]) -> None:
    """Replace the file in one step: a kill never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(".tmp")
    text = json.dumps({"entries": entries}, indent=2)
    scratch.write_text(text + "\n", encoding="utf-8")
    scratch.replace(path)


def last_commit(runs: Path, entries: list[dict]) -> Path | None:
    """The workspace of the last item that was committed, or None."""
    done = [entry["run"] for entry in entries if entry["status"] == "done"]
    return runs / done[-1] / "workspace" if done else None


def handoff(backlog: Backlog, entries: list[dict], item: Item) -> str:
    """What a fresh session is told about the sessions before it."""
    place = f"item {backlog.items.index(item) + 1} of {len(backlog.items)}"
    lines = [
        f"You are one session of a longer job ({backlog.id}, {place}).",
        "Sessions before you left this, and the repository has their commits:",
    ]
    for entry in entries:
        lines.append(f"- {entry['id']} {entry['status']}: {entry['title']}")
    if not entries:
        lines.append("- nothing yet: you are the first")
    return "\n".join([*lines, "Do only the task below.", "", ""])


def run_backlog(
    backlog: Backlog, runs: Path, run_item: RunItem, max_items: int = 0
) -> list[dict]:
    """Run each item that has no entry yet, each in a fresh session.

    An item that ends `completed` is committed, and only then written to
    the progress file. Any other ending leaves no commit: the next item
    starts from the last commit, not from the failed attempt.
    """
    path = progress_file(runs, backlog)
    entries, started = read_progress(path), 0
    for item in backlog.items:
        if any(entry["id"] == item.id for entry in entries):
            continue  # tried in an earlier session; the file remembers
        if max_items and started == max_items:
            break
        started += 1
        base = last_commit(runs, entries)
        run = run_item(item, base, handoff(backlog, entries, item))
        if run.status is None:  # the process died inside this item
            break
        status = OUTCOMES.get(run.status, "failed")
        if status == "done":
            snapshot(run.workspace, f"{item.id}: {item.title}")
        entry = {"id": item.id, "title": item.title, "status": status}
        entries.append({**entry, "run": run.run_id, "reason": run.reason})
        write_progress(path, entries)
    return entries
