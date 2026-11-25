from changeworks.core.harness.hooks import (
    HookSettings,
    post_tool,
    pre_tool,
    run_checks,
    stop,
)
from changeworks.core.harness.model import Call


def edit(path: str) -> Call:
    return Call(id="c1", name="edit_file", args={"path": path})


def test_pre_tool_blocks_edits_to_write_protected_files(tmp_path):
    hooks = HookSettings(write_protected=["pyproject.toml", "*.lock"])
    blocked = pre_tool(hooks, tmp_path, edit("./pyproject.toml"))
    assert not blocked.ok
    assert blocked.message == "a hook protects pyproject.toml from edits"
    assert not pre_tool(hooks, tmp_path, edit("uv.lock")).ok
    assert pre_tool(hooks, tmp_path, edit("src/app.py")).ok
    read = Call(id="c2", name="read_file", args={"path": "pyproject.toml"})
    assert pre_tool(hooks, tmp_path, read).ok


def test_post_tool_runs_the_fast_check_on_python_files_only(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    hooks = HookSettings(after_edit="test -f {path}")
    assert post_tool(hooks, tmp_path, edit("app.py")).ok
    missing = post_tool(hooks, tmp_path, edit("gone.py"))
    assert not missing.ok
    assert missing.message == "`test -f gone.py` failed (exit code 1):\n"
    assert post_tool(hooks, tmp_path, edit("gone.md")).ok
    assert post_tool(HookSettings(), tmp_path, edit("gone.py")).ok


def test_checks_stop_at_the_first_failure(tmp_path):
    passing = HookSettings(checks=["true", "echo fine"])
    assert run_checks(passing, tmp_path).message == (
        "checks passed: true; echo fine"
    )
    failing = HookSettings(checks=["true", "false", "no-such-program"])
    result = run_checks(failing, tmp_path)
    assert not result.ok and result.message.startswith("`false` failed")
    broken = run_checks(HookSettings(checks=["no-such-program"]), tmp_path)
    assert not broken.ok and "command_failed" in broken.message


def test_stop_refuses_done_and_says_why(tmp_path):
    hooks = HookSettings(checks=["test -f done.txt"])
    refused = stop(hooks, tmp_path)
    assert not refused.ok
    assert refused.message.startswith(
        "`test -f done.txt` failed (exit code 1)"
    )
    assert refused.message.endswith("this check fails. Fix it.")
    (tmp_path / "done.txt").write_text("yes\n", encoding="utf-8")
    assert stop(hooks, tmp_path).ok
