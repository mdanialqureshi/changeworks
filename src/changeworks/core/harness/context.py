"""Day 5: keep the context small on purpose.

Three moves: offload a big tool result to a file, compact old turns into
a summary of facts, and keep notes in a file outside the context.
"""

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict

SUMMARY_HEADING = "[Summary of earlier turns, written by the harness]"


class ContextSettings(BaseModel):
    """The [context] section of harness.toml."""

    model_config = ConfigDict(extra="forbid")
    budget_tokens: int = 8000
    offload: bool = True
    offload_over_chars: int = 6000
    offload_keep_chars: int = 2000
    compact: bool = True
    keep_recent: int = 6


def offload_output(
    content: str, artifacts: Path, call_id: str, limits: ContextSettings
) -> str:
    """Save a big tool result to a file; return its start, end and location."""
    if not limits.offload or len(content) <= limits.offload_over_chars:
        return content
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / f"{call_id}.txt").write_text(content, encoding="utf-8")
    half = limits.offload_keep_chars // 2
    marker = (
        f"\n[... {len(content) - 2 * half} characters left out. All "
        f"{len(content)} are saved in artifacts/{call_id}.txt ...]\n"
    )
    return content[:half] + marker + content[-half:]


class Notes:
    """NOTES.md in the run folder: memory that lives outside the context."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "NOTES.md"

    def add(self, text: str) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(f"- {text.strip()}\n")

    def read(self) -> str:
        if not self.path.exists():
            return ""
        return self.path.read_text(encoding="utf-8")


def summarize(events: list[dict], notes: str) -> str:
    """Facts from the run's own events. No model writes this summary."""
    asked, read, changed, commands, problems = {}, [], [], [], []
    for event in events:
        if event["kind"] == "turn":
            asked.update({call["id"]: call for call in event["calls"]})
        if event["kind"] != "tool_result":
            continue
        call = asked[event["call_id"]]
        target = str(next(iter(call["args"].values()), ""))
        if not event["ok"]:
            code = json.loads(event["content"])["error"]
            problems.append(f"{call['name']} {target}: {code}")
        elif call["name"] == "read_file" and target not in read:
            read.append(target)
        elif call["name"] in ("edit_file", "write_file"):
            changed.append(target)
        elif call["name"] == "run_command":
            commands.append(f"{target} -> {event['content'].splitlines()[0]}")
    lines = [
        SUMMARY_HEADING,
        f"Files read: {', '.join(read) or 'none'}",
        f"Files changed: {', '.join(dict.fromkeys(changed)) or 'none'}",
        f"Commands: {'; '.join(commands) or 'none'}",
        f"Refused or failed calls: {'; '.join(problems) or 'none'}",
        f"Notes you wrote (NOTES.md):\n{notes.strip() or '(none)'}",
    ]
    return "\n".join(lines)


def compact(
    messages: list[dict], summary: str, keep_recent: int
) -> list[dict]:
    """Keep the task, replace old messages with a summary, keep the tail."""
    cut = len(messages) - keep_recent
    while cut > 1 and messages[cut]["role"] == "tool":
        cut -= 1  # never separate a tool result from the turn that asked
    if cut <= 1:
        return messages
    note = {"role": "user", "content": summary}
    return [messages[0], note, *messages[cut:]]
