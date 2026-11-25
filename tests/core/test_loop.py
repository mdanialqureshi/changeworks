from changeworks.core.harness import tools
from changeworks.core.harness.budget import Budget
from changeworks.core.harness.config import Settings
from changeworks.core.harness.context import SUMMARY_HEADING, ContextSettings
from changeworks.core.harness.goal import Check, Constraints, Goal
from changeworks.core.harness.hooks import HookSettings
from changeworks.core.harness.judge import (
    Criterion,
    Finding,
    RecordedJudge,
    Rubric,
    Verdict,
)
from changeworks.core.harness.loop import Status, run_loop, start_run
from changeworks.core.harness.model import Call, ScriptedModel, Turn
from changeworks.core.harness.repo import changed_lines, history, snapshot
from changeworks.core.harness.session import read_session, resume

READ = Turn(calls=[Call(id="c1", name="read_file", args={"path": "a.txt"})])
DONE = Turn(text="Done.")


def make_kit(tmp_path):
    """A tiny kit: a seed folder with one file and a folder to skip."""
    seed = tmp_path / "kit" / "seed"
    (seed / ".venv").mkdir(parents=True)
    (seed / "a.txt").write_text("alpha\n", encoding="utf-8")
    return tmp_path / "kit"


def test_start_run_numbers_runs_and_copies_the_seed(tmp_path):
    kit, runs = make_kit(tmp_path), tmp_path / "runs"
    first, second = start_run(kit, runs), start_run(kit, runs)
    assert [first.run_id, second.run_id] == ["run-0001", "run-0002"]
    assert (first.workspace / "a.txt").read_text() == "alpha\n"
    assert not (first.workspace / ".venv").exists()


def test_loop_feeds_tool_results_back_to_the_model(tmp_path):
    model = ScriptedModel([READ, DONE])
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(model, "Read a.txt", run, Settings())
    assert run.status == Status.COMPLETED_UNVERIFIED
    assert (run.turns, run.tool_calls, run.final_text) == (2, 1, "Done.")
    assert [m["role"] for m in model.requests[0].messages] == ["user"]
    seen = model.requests[1].messages
    assert [m["role"] for m in seen] == ["user", "assistant", "tool"]
    assert seen[2]["ok"] and "   1  alpha" in seen[2]["content"]


def test_every_request_has_the_same_prefix_and_a_measured_size(tmp_path):
    kit = make_kit(tmp_path)
    (kit / "seed" / "AGENTS.md").write_text("Be brief.\n", encoding="utf-8")
    model = ScriptedModel([READ, DONE])
    run = run_loop(
        model, "Read", start_run(kit, tmp_path / "runs"), Settings()
    )
    assert model.requests[0].system.endswith("Be brief.\n")
    requests = [e for e in run.events if e["kind"] == "request"]
    assert len(requests) == 2
    assert requests[0]["prefix"] == requests[1]["prefix"]
    assert requests[0]["messages"] < requests[1]["messages"]


def test_a_script_that_stops_early_is_reported(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(ScriptedModel([READ]), "Read a.txt", run, Settings())
    assert run.status == Status.SCRIPT_ENDED
    assert run.reason == "the script has no turn 2"


def test_the_loop_stops_when_a_budget_is_used_up(tmp_path):
    limits = Budget(max_turns=3, stall_after=99)
    model = ScriptedModel([READ] * 5)
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(model, "Read a.txt", run, Settings(budget=limits))
    assert (run.status, run.turns) == (Status.BUDGET_EXCEEDED, 3)
    assert run.reason == "used up the budget of 3 turns"
    assert len(model.requests) == 3  # the model was not asked a fourth time


def test_a_run_that_repeats_itself_is_stopped_as_stalled(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(ScriptedModel([READ] * 5), "Read a.txt", run, Settings())
    assert (run.status, run.turns) == (Status.STALLED, 3)
    assert run.reason == "read_file gave the same result 3 times in a row"


def test_a_question_for_a_person_ends_the_run_as_needs_human(tmp_path):
    question = {"question": "Which file do you mean?"}
    ask = Turn(calls=[Call(id="c1", name="ask_human", args=question)])
    model = ScriptedModel([ask, DONE])
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(model, "Fix the file", run, Settings())
    assert (run.status, run.turns) == (Status.NEEDS_HUMAN, 1)
    assert run.reason == "the model asked: Which file do you mean?"
    assert len(model.requests) == 1  # nobody answered, so no second turn


def test_a_denied_call_is_answered_without_running_anything(
    tmp_path, monkeypatch
):
    def never(*args, **kwargs):
        raise AssertionError("a denied command must not be executed")

    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    monkeypatch.setattr(tools.subprocess, "run", never)
    wipe = Call(id="c1", name="run_command", args={"command": "rm -rf ."})
    run_loop(
        ScriptedModel([Turn(calls=[wipe]), DONE]), "Tidy", run, Settings()
    )
    result = run.messages[2]
    assert result["role"] == "tool" and not result["ok"]
    assert '"error": "denied"' in result["content"]
    assert (run.workspace / "a.txt").exists()


def page(n: int) -> dict:
    """Arguments that differ from read to read, so the run is no stall."""
    return {"path": "a.txt", "limit": 200 - n}


def long_script() -> list[Turn]:
    """Write a note, then read the same file five times, then finish."""
    note = Call(id="n1", name="write_note", args={"text": "alpha is in a.txt"})
    reads = [
        Turn(calls=[Call(id=f"r{n}", name="read_file", args=page(n))])
        for n in range(5)
    ]
    return [Turn(calls=[note]), *reads, DONE]


def test_compaction_keeps_a_long_run_under_the_budget(tmp_path):
    kit = make_kit(tmp_path)
    (kit / "seed" / "a.txt").write_text("alpha " * 400, encoding="utf-8")
    limits = ContextSettings(budget_tokens=3000, keep_recent=2)
    model = ScriptedModel(long_script())
    run = start_run(kit, tmp_path / "runs")
    run_loop(model, "Read a.txt", run, Settings(context=limits))
    assert run.status == Status.COMPLETED_UNVERIFIED and run.compactions >= 1
    requests = [e for e in run.events if e["kind"] == "request"]
    assert max(e["total"] for e in requests) <= 3000
    summary = model.requests[-1].messages[1]["content"]
    assert summary.startswith(SUMMARY_HEADING)
    assert "- alpha is in a.txt" in summary


def test_without_compaction_the_same_run_overflows(tmp_path):
    kit = make_kit(tmp_path)
    (kit / "seed" / "a.txt").write_text("alpha " * 400, encoding="utf-8")
    off = ContextSettings(budget_tokens=3000, compact=False)
    nothing_to_cut = ContextSettings(budget_tokens=3000, keep_recent=50)
    for limits in (off, nothing_to_cut):
        run = start_run(kit, tmp_path / "runs")
        model = ScriptedModel(long_script())
        run_loop(model, "Read", run, Settings(context=limits))
        assert run.status == Status.CONTEXT_OVERFLOW and run.compactions == 0
        assert run.reason == "the next request would not fit in 3000 tokens"


CLAIM = Turn(text="Done.")
WRITE = Call(
    id="w1", name="write_file", args={"path": "done.txt", "content": "x"}
)
CHECKED = Settings(
    hooks=HookSettings(enabled=True, checks=["test -f done.txt"])
)


def test_done_is_refused_until_the_checks_pass(tmp_path):
    model = ScriptedModel([CLAIM, Turn(calls=[WRITE]), CLAIM])
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(model, "Create done.txt", run, CHECKED)
    assert (run.status, run.refusals, run.turns) == (Status.COMPLETED, 1, 3)
    refusal = model.requests[1].messages[-1]
    assert (
        refusal["role"] == "user" and "this check fails" in refusal["content"]
    )


def test_a_model_that_keeps_claiming_done_ends_checks_failing(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(ScriptedModel([CLAIM] * 5), "Create done.txt", run, CHECKED)
    assert (run.status, run.refusals, run.turns) == (
        Status.CHECKS_FAILING,
        2,
        3,
    )
    assert run.reason == "checks still fail after 2 refusals"


def test_the_stop_that_ends_a_run_is_not_one_more_refusal(tmp_path):
    """Day 17, a repair: `harness show` printed `refusals: 3` under the
    reason "checks still fail after 2 refusals". The stop that ends a run
    sends nobody back to work. The loop does not count it; `resume` did.
    """
    kit, runs = make_kit(tmp_path), tmp_path / "runs"
    run = start_run(kit, runs)
    run_loop(ScriptedModel([CLAIM] * 5), "Create done.txt", run, CHECKED)
    state = resume(run.events)
    assert (state["refusals"], state["messages"]) == (2, run.messages)
    run = start_run(kit, runs)  # refused twice, then the script ends
    run_loop(ScriptedModel([CLAIM] * 2), "Create done.txt", run, CHECKED)
    state = resume(run.events)
    assert run.status == Status.SCRIPT_ENDED
    assert (state["refusals"], state["messages"]) == (2, run.messages)


def test_without_hooks_the_claim_is_taken_at_its_word(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(ScriptedModel([CLAIM]), "Create done.txt", run, Settings())
    assert run.status == Status.COMPLETED_UNVERIFIED


def test_every_event_is_also_written_to_the_session_log(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run_loop(ScriptedModel([READ, DONE]), "Read a.txt", run, Settings())
    logged = read_session(run.folder / "session.jsonl")
    assert [e["kind"] for e in logged] == [e["kind"] for e in run.events]
    assert logged[0]["kind"] == "run_started"
    assert logged[-1]["status"] == "completed_unverified"


def test_start_run_commits_the_seed_so_changes_can_be_seen(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    assert changed_lines(run.workspace) == {}
    (run.workspace / "a.txt").write_text("beta\n", encoding="utf-8")
    assert changed_lines(run.workspace) == {"a.txt": 2}


def test_a_run_can_start_from_what_an_earlier_run_committed(tmp_path):
    kit, runs = make_kit(tmp_path), tmp_path / "runs"
    first = start_run(kit, runs)
    (first.workspace / "kept.txt").write_text("committed\n")
    snapshot(first.workspace, "B1: first")
    (first.workspace / "left.txt").write_text("never committed\n")
    second = start_run(kit, runs, base=first.workspace)
    assert second.run_id == "run-0002"
    assert (second.workspace / "kept.txt").exists()
    assert not (second.workspace / "left.txt").exists()
    assert history(second.workspace) == ["seed", "B1: first"]
    assert changed_lines(second.workspace) == {}


SKILL = "---\nname: fix-a-bug\ndescription: Use for a bug.\n---\nBODY TEXT\n"


def test_the_skills_index_is_in_a_runs_requests_and_the_body_is_not(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    path = run.folder / "skills" / "fix-a-bug" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(SKILL, encoding="utf-8")
    load = Call(id="c1", name="load_skill", args={"name": "fix-a-bug"})
    model = ScriptedModel([READ, Turn(calls=[load]), DONE])
    run_loop(model, "Fix it", run, Settings())
    for request in model.requests:
        assert "- fix-a-bug: Use for a bug." in request.system
        assert "BODY TEXT" not in request.system
    assert "BODY TEXT" not in str(model.requests[1].messages)
    assert model.requests[2].messages[-1]["content"] == "BODY TEXT\n"
    hashes = {e["prefix"] for e in run.events if e["kind"] == "request"}
    assert len(hashes) == 1


def test_a_run_that_cannot_start_subagents_refuses_a_task_call(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    ask = Call(id="c1", name="task", args={"prompt": "Read everything"})
    run_loop(ScriptedModel([Turn(calls=[ask]), DONE]), "Go", run, Settings())
    assert '"error": "denied"' in run.messages[2]["content"]
    assert not (run.folder / "task-1").exists()


def edit(call_id: str, old: str, new: str) -> Turn:
    args = {"path": "a.txt", "old": old, "new": new}
    return Turn(calls=[Call(id=call_id, name="edit_file", args=args)])


DONE_FILE = Goal(
    id="G-1",
    end_state="done.txt exists and nothing else changed.",
    evidence=[Check(name="done.txt exists", command="test -f done.txt")],
    constraints=Constraints(only_touch=["done.txt"]),
)


def test_a_goal_refuses_done_until_evidence_and_constraints_agree(tmp_path):
    turns = [
        edit("c1", "alpha", "beta"),
        CLAIM,  # refused: no done.txt, and a.txt was changed
        Turn(calls=[WRITE]),
        CLAIM,  # refused: the evidence is there, a.txt is still changed
        edit("c2", "beta", "alpha"),
        CLAIM,
    ]
    model = ScriptedModel(turns)
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run.goal = DONE_FILE
    run_loop(model, "Create done.txt", run, Settings())
    assert (run.status, run.refusals) == (Status.COMPLETED, 2)
    assert run.reason == "goal G-1 met: 2 checks passed"
    first, second = (model.requests[n].messages[-1]["content"] for n in (2, 4))
    assert "- evidence: done.txt exists: exit code 1" in first
    assert "- constraint: only_touch: a.txt is not an allowed" in first
    assert "evidence" not in second and "only_touch: a.txt" in second


def test_the_checks_and_the_goal_must_both_pass(tmp_path):
    hooks = HookSettings(enabled=True, checks=["test -f checked.txt"])
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run.goal = DONE_FILE
    model = ScriptedModel([Turn(calls=[WRITE]), CLAIM])
    run_loop(model, "Create done.txt", run, Settings(hooks=hooks))
    assert run.status == Status.SCRIPT_ENDED and run.refusals == 1
    assert "`test -f checked.txt` failed" in run.messages[-1]["content"]


ONE_ROW = Rubric(id="r", criteria=[Criterion(id="tests", question="Tested?")])


def answer(passed: bool, *files: str) -> Verdict:
    finding = Finding(criterion="tests", passed=passed, why="no test yet")
    return Verdict(findings=[finding], files=list(files))


def test_done_needs_both_keys_and_the_judge_never_sees_the_worker(tmp_path):
    test = {"path": "test_done.py", "content": "def test_done(): pass\n"}
    turns = [
        Turn(text="MY PRIVATE PLAN", calls=[WRITE]),
        CLAIM,  # the goal is met; the judge objects
        Turn(calls=[Call(id="c2", name="write_file", args=test)]),
        CLAIM,
    ]
    model = ScriptedModel(turns)
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run.goal = Goal(id="G-2", end_state="x", evidence=DONE_FILE.evidence)
    recorded = [
        answer(False, "done.txt"),
        answer(True, "done.txt", test["path"]),
    ]
    run.judge = RecordedJudge(ONE_ROW, recorded)
    run_loop(model, "Create done.txt", run, Settings())
    assert (run.status, run.refusals) == (Status.COMPLETED, 1)
    assert run.reason.endswith("; the judge passed every rubric row")
    told = model.requests[2].messages[-1]["content"]
    assert told.startswith("the judge objects:\n- tests: no test yet\n")
    shown = run.judge.requests[0]
    assert "MY PRIVATE PLAN" not in shown.system + str(shown.messages)
    assert "<task>\nCreate done.txt\n</task>" in shown.messages[0]["content"]
    assert "+++ b/done.txt" in shown.messages[0]["content"]
    assert [e["ok"] for e in run.events if e["kind"] == "judge"] == [
        False,
        True,
    ]


def test_a_judge_that_still_objects_hands_the_run_to_a_person(tmp_path):
    hooks = HookSettings(max_refusals=0)
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run.goal = Goal(id="G-2", end_state="x", evidence=DONE_FILE.evidence)
    run.judge = RecordedJudge(ONE_ROW, [answer(False, "done.txt")])
    model = ScriptedModel([Turn(calls=[WRITE]), CLAIM])
    run_loop(model, "Create done.txt", run, Settings(hooks=hooks))
    assert run.status == Status.NEEDS_HUMAN
    assert run.reason == "the checks pass, but the judge still objects"
    assert resume(run.events)["refusals"] == run.refusals == 0


def test_the_judge_is_not_asked_while_a_check_fails(tmp_path):
    run = start_run(make_kit(tmp_path), tmp_path / "runs")
    run.goal = DONE_FILE
    run.judge = RecordedJudge(ONE_ROW, [answer(True)])
    run_loop(ScriptedModel([CLAIM, CLAIM]), "Create done.txt", run, Settings())
    assert run.refusals == 2 and run.judge.requests == []
