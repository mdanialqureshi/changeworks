"""Day 4: assemble the request the model sees, stable parts first.

The system text, the tool descriptions and the instruction file do not
change during a run, so they go first. The conversation grows, so it goes
last. A provider can only cache a prefix that stays identical.
"""

import hashlib
import json
from pathlib import Path

from changeworks.core.harness.model import Request
from changeworks.core.harness.permissions import resolve_inside
from changeworks.core.harness.tools import SPECS

SYSTEM = (
    "You are a coding agent working in a copy of a small Python project. "
    "Use the tools to read and change files. When the task is finished, "
    "reply with a short summary and no tool calls."
)
INSTRUCTION_FILE = "AGENTS.md"
MAX_INSTRUCTION_CHARS = 4000


def load_instructions(workspace: Path) -> str:
    """The workspace's AGENTS.md, capped. Empty when there is none."""
    target = resolve_inside(workspace, INSTRUCTION_FILE)
    if target is None or not target.is_file():
        return ""
    text = target.read_text(encoding="utf-8")
    if len(text) > MAX_INSTRUCTION_CHARS:
        text = text[:MAX_INSTRUCTION_CHARS] + "\n[cut: file too long]\n"
    return text


def build_request(instructions: str, messages: list[dict]) -> Request:
    """One request: the stable parts first, the conversation last."""
    system = SYSTEM
    if instructions:
        heading = f"# Project instructions ({INSTRUCTION_FILE})"
        system = f"{SYSTEM}\n\n{heading}\n{instructions}"
    return Request(system, SPECS, list(messages))


def prefix_hash(request: Request) -> str:
    """A fingerprint of the parts that must not change during a run."""
    stable = request.system + json.dumps(request.tools, sort_keys=True)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()[:12]


def estimate_tokens(text: str) -> int:
    """About four characters per token. An estimate, not a count."""
    return len(text) // 4


def request_sizes(request: Request) -> dict:
    """Estimated tokens in each part of a request."""
    sizes = {
        "system": estimate_tokens(request.system),
        "tools": estimate_tokens(json.dumps(request.tools)),
        "messages": estimate_tokens(json.dumps(request.messages)),
    }
    sizes["total"] = sum(sizes.values())
    return sizes
