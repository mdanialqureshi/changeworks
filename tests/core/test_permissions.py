from changeworks.core.harness.model import Call
from changeworks.core.harness.permissions import (
    Policy,
    check_call,
    resolve_inside,
)

POLICY = Policy(allow_commands=["echo", "uv run -q pytest"])


def decide(workspace, name: str, policy: Policy = POLICY, **args):
    decision = check_call(
        policy, workspace, Call(id="c1", name=name, args=args)
    )
    return decision.action, decision.code, decision.reason


def test_resolve_inside_refuses_dots_absolute_paths_and_links(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "up").symlink_to(tmp_path)
    inside = resolve_inside(workspace, "src/app.py")
    assert inside == workspace.resolve() / "src" / "app.py"
    for path in ("../secret.txt", "/etc/hosts", "up/secret.txt", "src/../.."):
        assert resolve_inside(workspace, path) is None


def test_paths_outside_or_protected_are_denied_with_a_code(tmp_path):
    outside = decide(tmp_path, "read_file", path="../secret.txt")
    assert outside[:2] == ("deny", "outside_workspace")
    for path in (".env", "config/.env", ".git/config", "deploy.pem"):
        action, code, reason = decide(tmp_path, "read_file", path=path)
        assert (action, code) == ("deny", "denied")
        assert reason.startswith("protected path")
    assert decide(tmp_path, "read_file", path="src/app.py")[0] == "allow"


def test_commands_need_an_allow_rule_and_deny_rules_win(tmp_path):
    def reason(command: str) -> str:
        return decide(tmp_path, "run_command", command=command)[2]

    assert decide(tmp_path, "run_command", command="echo hi")[0] == "allow"
    assert reason("echo hi && rm -rf tests") == "deny rule: rm"
    assert reason("rm -rf tests") == "deny rule: rm"
    asked = "not on the allow-list: ls -la; a headless run cannot ask"
    assert reason("ls -la") == asked
    assert reason("echo ../../x") == "argument outside the workspace: ../../x"
    assert reason("uv run -q pytest -q /tmp") == (
        "argument outside the workspace: /tmp"
    )


def test_read_only_mode_refuses_every_tool_that_changes_things(tmp_path):
    policy = Policy(mode="read_only", allow_commands=["echo"])
    for name in ("edit_file", "write_file", "run_command"):
        action, _, reason = decide(tmp_path, name, policy, path="a.txt")
        assert action == "deny" and reason.startswith("read_only mode")
    assert decide(tmp_path, "read_file", policy, path="a.txt")[0] == "allow"


def test_an_agent_with_a_tool_list_can_use_nothing_else(tmp_path):
    readers = Policy(tools=["read_file", "search_text"])
    assert decide(tmp_path, "read_file", readers, path="a.txt")[0] == "allow"
    for name in ("write_note", "ask_human", "task", "list_files"):
        action, code, reason = decide(tmp_path, name, readers)
        assert (action, code) == ("deny", "denied")
        assert reason == f"{name} is not on this agent's tool list"
    outside = decide(tmp_path, "read_file", readers, path="../x")
    assert outside[:2] == ("deny", "outside_workspace")  # the jail still holds
    assert decide(tmp_path, "write_note", POLICY, text="x")[0] == "allow"
