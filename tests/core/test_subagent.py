import json

from changeworks.core.harness.budget import measure
from changeworks.core.harness.config import Settings
from changeworks.core.harness.hooks import HookSettings
from changeworks.core.harness.loop import Status, run_loop, start_run
from changeworks.core.harness.model import Call, ScriptedModel, Turn
from changeworks.core.harness.session import read_session
from changeworks.core.harness.subagent import (
    CHILD_TOOLS,
    child_settings,
    delegate,
)

QUESTION = "What does a.txt say? Report one sentence."
ASK = Turn(calls=[Call(id="c1", name="task", args={"prompt": QUESTION})])
DONE = Turn(text="Done.")
READ = Turn(calls=[Call(id="s1", name="read_file", args={"path": "a.txt"})])
REPORT = Turn(text="a.txt has one line with one word in it.")


def run_parent(tmp_path, child_turns, parent_turns=(ASK, DONE)):
    """Run a parent whose `task` calls are answered by scripted children.

    Returns the parent run and the child models, in the order they ran.
    """
    seed = tmp_path / "kit" / "seed"
    seed.mkdir(parents=True)
    (seed / "a.txt").write_text("alpha\n", encoding="utf-8")
    run, children = start_run(tmp_path / "kit", tmp_path / "runs"), []

    def models(number: int) -> ScriptedModel:
        children.append(ScriptedModel(list(child_turns)))
        return children[-1]

    def spawn(parent, call, settings):
        return delegate(parent, call, settings, models)

    run.spawn = spawn
    task = "PARENT TASK: tidy the project."
    run_loop(ScriptedModel(list(parent_turns)), task, run, Settings())
    return run, children


def test_only_the_childs_last_words_come_back_to_the_parent(tmp_path):
    run, _ = run_parent(tmp_path, [READ, REPORT])
    result = run.messages[2]
    assert (result["name"], result["ok"]) == ("task", True)
    assert result["content"] == "a.txt has one line with one word in it."
    assert "alpha" not in json.dumps(run.messages)  # what the child read
    log = read_session(run.folder / "task-1" / "session.jsonl")
    assert "alpha" in json.dumps(log)  # is in the child's own log
    assert run.status is Status.COMPLETED_UNVERIFIED and run.turns == 2


def test_a_child_starts_with_the_question_and_nothing_else(tmp_path):
    _, children = run_parent(tmp_path, [READ, REPORT])
    first = children[0].requests[0]
    assert first.messages == [{"role": "user", "content": QUESTION}]
    assert "PARENT TASK" not in json.dumps(children[0].requests[-1].messages)


def test_a_child_has_three_read_tools_and_nothing_else(tmp_path):
    calls = [
        Call(id="s1", name="write_file", args={"path": "b", "content": "x"}),
        Call(id="s2", name="run_command", args={"command": "echo hi"}),
        Call(id="s3", name="write_note", args={"text": "remember me"}),
        Call(id="s4", name="task", args={"prompt": "go deeper"}),
        Call(id="s5", name="search_text", args={"pattern": "alpha"}),
    ]
    run, _ = run_parent(tmp_path, [Turn(calls=calls), REPORT])
    log = read_session(run.folder / "task-1" / "session.jsonl")
    results = [e for e in log if e["kind"] == "tool_result"]
    assert [e["ok"] for e in results] == [False, False, False, False, True]
    assert (
        "write_file is not on this agent's tool list" in results[0]["content"]
    )
    assert not (run.workspace / "b").exists()
    assert not (run.folder / "NOTES.md").exists()
    assert not (run.folder / "task-1" / "task-1").exists()  # no grandchild


def test_child_settings_cut_the_parents_down_and_leave_them_alone():
    settings = Settings(hooks=HookSettings(enabled=True, checks=["true"]))
    cut = child_settings(settings)
    assert cut.permissions.tools == CHILD_TOOLS
    assert cut.permissions.mode == "read_only" and not cut.hooks.enabled
    assert cut.budget == settings.budget
    assert settings.permissions.tools == [] and settings.hooks.enabled


def test_what_a_child_spends_is_counted_in_the_parents_meter(tmp_path):
    run, _ = run_parent(tmp_path, [READ, REPORT])
    event = next(e for e in run.events if e["kind"] == "task")
    assert (event["run"], event["turns"]) == ("run-0001/task-1", 2)
    assert event["status"] == "completed_unverified"
    own = sum(e["total"] for e in run.events if e["kind"] == "request")
    assert event["tokens_in"] > 0
    assert measure(run.events).tokens_in == own + event["tokens_in"]


def test_a_child_that_does_not_finish_is_a_failed_result(tmp_path):
    run, _ = run_parent(tmp_path, [READ])  # the script ends: no report
    result = json.loads(run.messages[2]["content"])
    assert result["error"] == "task_failed"
    assert result["detail"].startswith("the subagent stopped: script_ended")


def test_each_task_call_gets_a_child_of_its_own(tmp_path):
    again = Turn(calls=[Call(id="c2", name="task", args={"prompt": "Next"})])
    empty = Turn(calls=[Call(id="c3", name="task", args={"prompt": " "})])
    turns = (ASK, again, empty, DONE)
    run, children = run_parent(tmp_path, [REPORT], turns)
    assert len(children) == 2
    assert (run.folder / "task-2" / "session.jsonl").is_file()
    assert children[1].requests[0].messages[0]["content"] == "Next"
    assert json.loads(run.messages[-2]["content"])["error"] == "bad_arguments"
