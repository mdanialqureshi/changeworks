import json
import tempfile
from pathlib import Path

import pytest

from changeworks.core.harness.model import Call
from changeworks.core.harness.tools import (
    SPECS,
    TOOLS,
    ToolError,
    execute,
    run_tool,
)


def call(name: str, **args) -> Call:
    return Call(id="c1", name=name, args=args)


def make_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    return workspace


def error_code(content: str) -> str:
    return json.loads(content)["error"]


def test_read_file_numbers_lines_and_pages(tmp_path):
    workspace = make_workspace(tmp_path)
    ok, content = run_tool(workspace, call("read_file", path="notes.txt"))
    assert ok and content.splitlines()[0] == "   1  one"
    assert content.endswith("(notes.txt: lines 1-3 of 3)")
    page = call("read_file", path="notes.txt", offset=2, limit=1)
    assert run_tool(workspace, page)[1].splitlines()[0] == "   2  two"


def test_edit_file_replaces_text_that_appears_exactly_once(tmp_path):
    workspace = make_workspace(tmp_path)
    edit = call("edit_file", path="notes.txt", old="two", new="2")
    assert run_tool(workspace, edit) == (True, "edited notes.txt")
    assert (workspace / "notes.txt").read_text() == "one\n2\nthree\n"
    ok, content = run_tool(workspace, edit)
    assert not ok and error_code(content) == "no_match"
    vague = call("edit_file", path="notes.txt", old="e", new="E")
    assert error_code(run_tool(workspace, vague)[1]) == "ambiguous_match"


def test_list_and_search_skip_junk_folders_and_cap_matches(tmp_path):
    workspace = make_workspace(tmp_path)
    (workspace / ".venv").mkdir()
    (workspace / ".venv" / "big.txt").write_text("two\n", encoding="utf-8")
    listed = run_tool(workspace, call("list_files"))[1]
    assert listed == "notes.txt\n(1 files)"
    found = run_tool(workspace, call("search_text", pattern="t"))[1]
    assert (
        found == "notes.txt:2: two\nnotes.txt:3: three\n(2 matches, 2 shown)"
    )
    many = "\n".join(["same"] * 60)
    (workspace / "many.txt").write_text(many, encoding="utf-8")
    capped = run_tool(workspace, call("search_text", pattern="same"))[1]
    assert capped.endswith("(60 matches, 50 shown)")


def test_every_tool_has_a_spec_the_model_can_read():
    specs = {tool["name"]: tool for tool in SPECS}
    assert list(specs) == list(TOOLS)
    edit = specs["edit_file"]
    assert edit["description"].startswith("Replace one exact piece of text")
    assert edit["parameters"]["required"] == ["path", "old", "new"]


def test_failures_are_results_with_an_error_code(tmp_path):
    workspace = make_workspace(tmp_path)
    cases = {
        "unknown_tool": call("delete_everything"),
        "bad_arguments": call("read_file", file="notes.txt"),
        "not_found": call("read_file", path="missing.txt"),
    }
    for code, case in cases.items():
        ok, content = run_tool(workspace, case)
        assert not ok and error_code(content) == code


def test_a_path_cannot_leave_the_workspace(tmp_path):
    workspace = make_workspace(tmp_path)
    (tmp_path / "secret.txt").write_text("outside\n", encoding="utf-8")
    ok, content = run_tool(workspace, call("read_file", path="../secret.txt"))
    assert not ok and error_code(content) == "outside_workspace"
    escape = call("write_file", path="../escaped.txt", content="x")
    assert error_code(run_tool(workspace, escape)[1]) == "outside_workspace"
    assert not (tmp_path / "escaped.txt").exists()


def test_write_file_creates_folders_inside_the_workspace(tmp_path):
    workspace = make_workspace(tmp_path)
    new = call("write_file", path="docs/new.txt", content="hello\n")
    assert run_tool(workspace, new) == (True, "wrote docs/new.txt")
    assert (workspace / "docs" / "new.txt").read_text() == "hello\n"


def test_run_command_reports_the_exit_code_and_the_output(tmp_path):
    workspace = make_workspace(tmp_path)
    ok, content = run_tool(workspace, call("run_command", command="echo hi"))
    assert (ok, content) == (True, "exit_code: 0\nhi\n")
    ok, content = run_tool(workspace, call("run_command", command="false"))
    assert (ok, content) == (True, "exit_code: 1\n")
    missing = call("run_command", command="no-such-program --version")
    assert error_code(run_tool(workspace, missing)[1]) == "command_failed"


def test_commands_get_a_clean_environment_and_a_time_limit(
    tmp_path, monkeypatch
):
    workspace = make_workspace(tmp_path)
    monkeypatch.setenv("PRETEND_API_KEY", "canary-123")
    code, output = execute(workspace, "env")
    assert code == 0 and "canary-123" not in output
    assert "UV_OFFLINE=1" in output and "PYTHONHASHSEED=0" in output
    with pytest.raises(ToolError, match="timeout"):
        execute(workspace, "sleep 5", timeout_s=0.2)


def temp_folder(workspace) -> Path:
    """The TMPDIR a command is given, read from the output of `env`."""
    lines = execute(workspace, "env")[1].splitlines()
    named = [line for line in lines if line.startswith("TMPDIR=")]
    assert named, "the command was given no TMPDIR"
    return Path(named[0].removeprefix("TMPDIR="))


def test_every_command_gets_a_temp_folder_of_its_own(tmp_path, monkeypatch):
    workspace = make_workspace(tmp_path)
    ours = tmp_path / "temp"
    ours.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(ours))
    first, second = temp_folder(workspace), temp_folder(workspace)
    assert first != second  # two test sessions at once share nothing
    assert first.parent == ours
    there = "sh -c 'test -d \"$TMPDIR\" && echo there'"
    assert execute(workspace, there) == (0, "there\n")
    with pytest.raises(ToolError, match="timeout"):
        execute(workspace, "sleep 5", timeout_s=0.2)
    assert list(ours.iterdir()) == []  # and nothing is left behind


def test_ask_human_is_a_tool_whose_result_carries_the_question(tmp_path):
    ok, content = run_tool(tmp_path, call("ask_human", question="Which one?"))
    assert not ok
    assert json.loads(content) == {
        "error": "needs_human",
        "detail": "Which one?",
    }
    assert "ask_human" in [tool["name"] for tool in SPECS]


SKILL = "---\nname: fix-a-bug\ndescription: Use for a bug.\n---\n# Steps\n"


def test_load_skill_reads_a_body_from_the_run_folder(tmp_path):
    workspace = make_workspace(tmp_path)
    load = Call(id="c1", name="load_skill", args={"name": "fix-a-bug"})
    ok, content = run_tool(workspace, load)
    assert not ok and "no skill fix-a-bug; skills: none" in content
    path = tmp_path / "skills" / "fix-a-bug" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(SKILL, encoding="utf-8")
    assert run_tool(workspace, load) == (True, "# Steps\n")
    other = Call(id="c2", name="load_skill", args={"name": "other"})
    ok, content = run_tool(workspace, other)
    assert not ok and "no skill other; skills: fix-a-bug" in content


def test_task_is_listed_but_a_plain_tool_call_cannot_start_a_subagent(
    tmp_path,
):
    ok, content = run_tool(tmp_path, call("task", prompt="Read it all"))
    assert not ok and error_code(content) == "denied"
    names = [tool["name"] for tool in SPECS]
    assert names[-2:] == ["load_skill", "task"]
