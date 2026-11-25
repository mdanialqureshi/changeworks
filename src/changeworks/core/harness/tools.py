"""Day 2: the tools the model may ask for, and one door to run them.

A tool takes the workspace folder and checked arguments and returns a
string. A failure is a result the model can read, never a crash.
Day 3 adds the path jail in locate(), write_file and run_command.
Day 4 adds list_files, search_text and SPECS (what the model is told).
Day 5 adds write_note. Day 9 adds ask_human. Day 12 adds load_skill and
task (the loop answers task itself when the run can start subagents).
"""

import json
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from changeworks.core.harness.context import Notes
from changeworks.core.harness.model import Call
from changeworks.core.harness.permissions import resolve_inside
from changeworks.core.harness.skills import discover_skills

SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}
MAX_MATCHES = 50
MAX_WRITE_CHARS = 100_000
MAX_OUTPUT_CHARS = 20_000
COMMAND_TIMEOUT_S = 60
KEEP_ENV = ("PATH", "HOME", "LANG", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR")


class ToolError(Exception):
    """A tool failed in a way the model should be told about."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class Args(BaseModel):
    """Base for tool arguments: unknown argument names are refused."""

    model_config = ConfigDict(extra="forbid")


class ReadArgs(Args):
    path: str
    offset: int = Field(default=1, ge=1)
    limit: int = Field(default=200, ge=1, le=200)


class EditArgs(Args):
    path: str
    old: str = Field(min_length=1)
    new: str


class WriteArgs(Args):
    path: str
    content: str


class ListArgs(Args):
    path: str = "."


class SearchArgs(Args):
    pattern: str = Field(min_length=1)
    path: str = "."


class CommandArgs(Args):
    command: str = Field(min_length=1, max_length=500)


class NoteArgs(Args):
    text: str = Field(min_length=1, max_length=500)


def locate(workspace: Path, path: str) -> Path:
    """Turn a path from the model into a real path inside the workspace."""
    target = resolve_inside(workspace, path)
    if target is None:
        detail = f"{path} is outside the workspace"
        raise ToolError("outside_workspace", detail)
    return target


def read_text(workspace: Path, path: str) -> str:
    """The text of one workspace file, or a ToolError the model can read."""
    target = locate(workspace, path)
    if not target.is_file():
        raise ToolError("not_found", f"no file {path}")
    return target.read_text(encoding="utf-8")


def read_file(workspace: Path, args: ReadArgs) -> str:
    """Read a text file. Lines come back numbered, at most `limit` of them."""
    lines = read_text(workspace, args.path).splitlines()
    last = min(len(lines), args.offset - 1 + args.limit)
    shown = [f"{n:>4}  {lines[n - 1]}" for n in range(args.offset, last + 1)]
    shown.append(f"({args.path}: lines {args.offset}-{last} of {len(lines)})")
    return "\n".join(shown)


def edit_file(workspace: Path, args: EditArgs) -> str:
    """Replace one exact piece of text. It must appear exactly once."""
    text = read_text(workspace, args.path)
    count = text.count(args.old)
    if count == 0:
        raise ToolError("no_match", f"old text not found in {args.path}")
    if count > 1:
        detail = f"old text appears {count} times in {args.path}"
        raise ToolError("ambiguous_match", detail)
    target = locate(workspace, args.path)
    target.write_text(text.replace(args.old, args.new), encoding="utf-8")
    return f"edited {args.path}"


def walk(workspace: Path, path: str) -> list[str]:
    """Every file under a workspace folder as a sorted workspace path."""
    start = locate(workspace, path)
    if not start.is_dir():
        raise ToolError("not_found", f"no folder {path}")
    names = []
    for found in sorted(start.rglob("*")):
        name = found.relative_to(workspace.resolve()).as_posix()
        hidden = SKIP_DIRS & set(name.split("/"))
        if found.is_file() and not found.is_symlink() and not hidden:
            names.append(name)
    return names


def list_files(workspace: Path, args: ListArgs) -> str:
    """List the files under a folder, one path per line."""
    names = walk(workspace, args.path)
    return "\n".join([*names, f"({len(names)} files)"])


def search_text(workspace: Path, args: SearchArgs) -> str:
    """Find lines that contain a plain piece of text (not a pattern)."""
    matches = []
    for name in walk(workspace, args.path):
        try:
            lines = (workspace / name).read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(lines, start=1):
            if args.pattern in line:
                matches.append(f"{name}:{number}: {line.strip()}")
    shown = matches[:MAX_MATCHES]
    shown.append(f"({len(matches)} matches, {len(shown)} shown)")
    return "\n".join(shown)


def write_file(workspace: Path, args: WriteArgs) -> str:
    """Create a text file, or replace all of an existing one."""
    if len(args.content) > MAX_WRITE_CHARS:
        detail = f"content is over {MAX_WRITE_CHARS} characters"
        raise ToolError("too_large", detail)
    target = locate(workspace, args.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(args.content, encoding="utf-8")
    return f"wrote {args.path}"


def execute(
    workspace: Path, command: str, timeout_s: float = COMMAND_TIMEOUT_S
) -> tuple[int, str]:
    """Run one command line in the workspace: no shell, a clean environment.

    TMPDIR: a folder of the command's own, removed afterwards (Day 18).
    """
    env = {name: os.environ[name] for name in KEEP_ENV if name in os.environ}
    env.update(UV_OFFLINE="1", PYTHONHASHSEED="0")  # same output every run
    env["TMPDIR"] = temp = tempfile.mkdtemp()  # the command's own folder
    try:
        done = subprocess.run(
            shlex.split(command),
            check=False,
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        detail = f"no result after {timeout_s} seconds"
        raise ToolError("timeout", detail) from None
    except (OSError, ValueError) as err:
        detail = f"could not start: {type(err).__name__}"
        raise ToolError("command_failed", detail) from None
    finally:
        shutil.rmtree(temp, ignore_errors=True)
    return done.returncode, done.stdout[-MAX_OUTPUT_CHARS:]


def run_command(workspace: Path, args: CommandArgs) -> str:
    """Run one command line in the workspace and return its output."""
    code, output = execute(workspace, args.command)
    return f"exit_code: {code}\n{output}"


def write_note(workspace: Path, args: NoteArgs) -> str:
    """Save one line to your notes. Notes survive when old turns are cut."""
    Notes(workspace.parent).add(args.text)
    return "noted"


class AskArgs(Args):
    question: str = Field(min_length=1)


def ask_human(workspace: Path, args: AskArgs) -> str:
    """Stop and ask a person one question the files cannot answer."""
    raise ToolError("needs_human", args.question)


class SkillArgs(Args):
    name: str


def load_skill(workspace: Path, args: SkillArgs) -> str:
    """Load the full instructions of one skill from the skills index."""
    found = discover_skills(workspace.parent / "skills")
    for skill in found:
        if skill.name == args.name:
            return skill.body
    names = ", ".join(skill.name for skill in found) or "none"
    raise ToolError("not_found", f"no skill {args.name}; skills: {names}")


class TaskArgs(Args):
    prompt: str = Field(min_length=1)


def task(workspace: Path, args: TaskArgs) -> str:
    """Give a subagent one question. It reads alone; you get its answer."""
    raise ToolError("denied", "this run cannot start a subagent")


TOOLS = {
    "read_file": (ReadArgs, read_file),
    "list_files": (ListArgs, list_files),
    "search_text": (SearchArgs, search_text),
    "edit_file": (EditArgs, edit_file),
    "write_file": (WriteArgs, write_file),
    "run_command": (CommandArgs, run_command),
    "write_note": (NoteArgs, write_note),
    "ask_human": (AskArgs, ask_human),
    "load_skill": (SkillArgs, load_skill),
    "task": (TaskArgs, task),
}


def spec(name: str) -> dict:
    """What the model is told about one tool: name, purpose, arguments."""
    args_model, function = TOOLS[name]
    schema = args_model.model_json_schema()
    parameters = {
        "type": "object",
        "properties": schema["properties"],
        "required": schema.get("required", []),
    }
    return {
        "name": name,
        "description": function.__doc__,
        "parameters": parameters,
    }


SPECS = [spec(name) for name in TOOLS]


def fail(code: str, detail: str) -> tuple[bool, str]:
    """A failed tool result: JSON the model can read and act on."""
    return False, json.dumps({"error": code, "detail": detail})


def run_tool(workspace: Path, call: Call) -> tuple[bool, str]:
    """Run one tool call and return (ok, text). A failure is a result."""
    if call.name not in TOOLS:
        names = ", ".join(TOOLS)
        return fail("unknown_tool", f"no tool {call.name}; tools: {names}")
    args_model, function = TOOLS[call.name]
    try:
        args = args_model.model_validate(call.args)
    except ValidationError as err:
        problem = err.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        return fail("bad_arguments", f"{where}: {problem['msg']}")
    try:
        return True, function(workspace, args)
    except ToolError as err:
        return fail(err.code, err.detail)
    except (OSError, UnicodeError) as err:
        return fail("not_found", f"cannot use that file: {type(err).__name__}")
