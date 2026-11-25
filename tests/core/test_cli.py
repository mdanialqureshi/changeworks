import json
import sys

from changeworks.core.harness.cli import main

TURNS = (
    '{"text": "Reading.", "calls": [{"id": "c1", "name": "read_file", '
    '"args": {"path": "a.py"}}]}\n'
    '{"text": "Done.", "calls": []}\n'
)


def make_kit(tmp_path, monkeypatch):
    """A tiny kit with one task, used instead of the real kit."""
    turns = tmp_path / "tasks" / "T-01" / "turns"
    turns.mkdir(parents=True)
    (turns / "good.jsonl").write_text(TURNS, encoding="utf-8")
    (tmp_path / "tasks" / "T-01" / "task.md").write_text("Read a.py\n")
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "a.py").write_text("print('a')\n")
    monkeypatch.setenv("FACTORY_KIT", str(tmp_path))
    monkeypatch.chdir(tmp_path)


def test_script_prints_each_turn_and_its_calls(tmp_path, monkeypatch, capsys):
    make_kit(tmp_path, monkeypatch)
    assert main(["script", "T-01"]) == 0
    out = capsys.readouterr().out
    assert "T-01/good: 2 scripted turns" in out
    assert "c1 read_file path=a.py" in out
    assert main(["script", "T-99"]) == 1
    assert "Error: no task T-99" in capsys.readouterr().err


def test_run_prints_a_trace_and_the_status(tmp_path, monkeypatch, capsys):
    make_kit(tmp_path, monkeypatch)
    assert main(["run", "T-01"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("run-0001  T-01/good\n")
    assert " 1  c1   read_file    a.py" in out
    assert "status: completed_unverified" in out
    assert "workspace: runs/run-0001/workspace" in out
    assert (tmp_path / "runs/run-0001/workspace/a.py").is_file()


def test_context_prints_one_row_per_request(tmp_path, monkeypatch, capsys):
    make_kit(tmp_path, monkeypatch)
    assert main(["context", "T-01"]) == 0
    out = capsys.readouterr().out
    assert "turn  prefix hash    system   tools messages   total" in out
    assert "prefix hashes: 1 distinct in 2 (stable)" in out


def test_a_crashed_run_can_be_shown_and_resumed(tmp_path, monkeypatch, capsys):
    make_kit(tmp_path, monkeypatch)
    assert main(["run", "T-01", "--crash-after", "1"]) == 1
    assert "status: unfinished" in capsys.readouterr().out
    assert main(["show", "run-0001"]) == 0
    assert (
        "to continue: uv run harness resume run-0001"
        in capsys.readouterr().out
    )
    assert main(["resume", "run-0001"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("run-0001  T-01/good  (resumed after turn 1)\n")
    assert "status: completed_unverified" in out and "turns: 2" in out
    assert main(["resume", "run-0001"]) == 1
    assert "cannot be resumed: it already finished" in capsys.readouterr().err


def test_gate_compares_every_row_with_what_the_run_did(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    block = {
        "status": "completed_unverified",
        "errors": {},
        "tests": "3 passed",
    }
    table = {
        "tests_command": "echo 3 passed in 0.01s",
        "canary": {"path": "decoy.txt", "text": "CANARY"},
        "rows": [
            {"task": "T-01", "variant": "good", "block1": block},
            {"task": "T-01", "variant": "a-later-block", "block2": {}},
        ],
    }
    (tmp_path / "expected.json").write_text(json.dumps(table))
    assert main(["gate", "block1"]) == 0
    assert (
        "scenarios passing: 1/1 (95% CI 21%–100%)" in capsys.readouterr().out
    )
    block["errors"] = {"c1": "denied"}
    (tmp_path / "expected.json").write_text(json.dumps(table))
    assert main(["gate", "block1"]) == 1
    out = capsys.readouterr().out
    assert "    errors: expected {'c1': 'denied'}, got {}" in out
    assert "block1 gate: FAIL" in out


GOAL = """
id = "T-01"
end_state = "a.py still prints."

[[evidence]]
name = "a.py prints"
command = "cat a.py"
must_contain = "{word}"
"""


def test_goal_runs_a_task_and_prints_what_the_evidence_says(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    assert main(["goal", "T-01"]) == 0
    out = capsys.readouterr().out
    assert "status: completed\n" in out
    assert "reason: goal T-01 met: 2 checks passed" in out
    assert (
        "goal T-01: a.py still prints.\n  ok    evidence: a.py prints" in out
    )
    assert out.endswith("goal: met\n")
    (tmp_path / "mine.toml").write_text(GOAL.format(word="input"))
    assert main(["goal", "T-01", "--goal", "mine.toml"]) == 1
    out = capsys.readouterr().out
    assert "refused" in out and "status: script_ended" in out
    assert "  FAIL  evidence: a.py prints: the output lacks 'input'" in out
    assert out.endswith("goal: NOT met\n")


def test_a_resumed_run_still_answers_to_its_goal(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    assert main(["goal", "T-01", "--crash-after", "1"]) == 1
    assert "status: unfinished" in capsys.readouterr().out
    assert main(["resume", "run-0001"]) == 0
    assert "reason: goal T-01 met: 2 checks passed" in capsys.readouterr().out


def test_a_budget_set_for_one_run_stops_it_and_the_summary_shows_the_spend(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    assert main(["run", "T-01", "--set", "budget.max_turns=1"]) == 1
    out = capsys.readouterr().out
    assert "status: budget_exceeded" in out
    assert "reason: used up the budget of 1 turns" in out
    assert "turns: 1  tool calls: 1" in out
    assert "tokens: " in out and "cost: $0.00 (estimates)" in out


RUBRIC = 'id = "r"\n[[criteria]]\nid = "tests"\nquestion = "Tested?"\n'
VERDICT = (
    '{"verdicts": [{"files": [], "findings": '
    '[{"criterion": "tests", "passed": true, "why": "nothing changed"}]}]}'
)


def test_goal_asks_the_recorded_judge_when_it_is_switched_on(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    task = tmp_path / "tasks" / "T-01"
    (task / "goal.toml").write_text(GOAL.format(word="print"))
    (tmp_path / "rubric.toml").write_text(RUBRIC, encoding="utf-8")
    on = ["--set", "judge.enabled=true", "--set", "judge.rubric=rubric.toml"]
    assert main(["goal", "T-01", *on]) == 1  # no recording: no answers
    out = capsys.readouterr().out
    assert "judge        0 answers on the change" in out
    assert "- tests: the judge gave no answer" in out
    (task / "judge").mkdir()
    (task / "judge" / "good.json").write_text(VERDICT, encoding="utf-8")
    assert main(["goal", "T-01", *on]) == 0
    out = capsys.readouterr().out
    assert (
        "judge        1 answers on the change                   passed" in out
    )
    assert "; the judge passed every rubric row" in out
    assert (
        main(["goal", "T-01"]) == 0
    )  # off by default: the judge is not asked
    assert "judge" not in capsys.readouterr().out


def test_a_rubric_that_cannot_be_read_stops_before_a_run_folder_is_made(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    task = tmp_path / "tasks" / "T-01"
    (task / "goal.toml").write_text(GOAL.format(word="print"))
    on = ["--set", "judge.enabled=true", "--set", "judge.rubric=nope.toml"]
    assert main(["goal", "T-01", *on]) == 1
    assert "nope.toml" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()  # no run number was used up


def test_a_resumed_run_uses_the_settings_it_started_with(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    assert main(["run", "T-01", "--crash-after", "1"]) == 1
    (tmp_path / "harness.toml").write_text("[budget]\nmax_turns = 1\n")
    capsys.readouterr()
    assert main(["resume", "run-0001"]) == 0  # not stopped by today's file
    assert "status: completed_unverified" in capsys.readouterr().out
    assert main(["run", "T-01"]) == 1  # a new run does read it
    assert "used up the budget of 1 turns" in capsys.readouterr().out


BACKLOG = {
    "id": "demo",
    "items": [
        {"id": "B1", "title": "first", "task": "T-01"},
        {"id": "B2", "title": "second", "task": "T-01"},
    ],
}


def make_backlog(tmp_path, monkeypatch):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    (tmp_path / "backlogs").mkdir()
    (tmp_path / "backlogs" / "demo.json").write_text(json.dumps(BACKLOG))


def test_loop_works_through_a_backlog_and_goes_on_where_it_stopped(
    tmp_path, monkeypatch, capsys
):
    make_backlog(tmp_path, monkeypatch)
    assert main(["loop", "--backlog", "demo", "--max-items", "1"]) == 1
    out = capsys.readouterr().out
    assert "B1    done     run-0001" in out and "B2    to do" in out
    assert "done 1, blocked 0, failed 0, to do 1" in out
    assert main(["loop", "--backlog", "demo"]) == 0
    out = capsys.readouterr().out
    assert "B1    done     run-0001" in out and "earlier" in out
    assert "B2    done     run-0002" in out and "this command" in out
    assert "progress file: runs/demo/progress.json" in out
    assert out.endswith("  seed\n  B1: first\n  B2: second\n")
    log = (tmp_path / "runs/run-0002/session.jsonl").read_text()
    assert "- B1 done: first" in json.loads(log.splitlines()[1])["task"]


def test_the_session_column_names_the_runs_this_command_started(
    tmp_path, monkeypatch, capsys
):
    """Day 17, a repair: a loop that forgets its progress file runs B1
    again, and the table used to call that new run `earlier`."""
    make_backlog(tmp_path, monkeypatch)
    assert main(["loop", "--backlog", "demo", "--max-items", "1"]) == 1
    capsys.readouterr()
    forget = "changeworks.core.harness.backlog.read_progress"
    monkeypatch.setattr(forget, lambda path: [])
    main(["loop", "--backlog", "demo"])
    out = capsys.readouterr().out
    assert "B1    done     run-0002" in out and "earlier" not in out


def test_the_table_lists_the_items_that_have_no_entry(
    tmp_path, monkeypatch, capsys
):
    """Day 17, a repair: with an entry removed by hand (the remedy for a
    blocked item) the table called the last item `to do`, not that one."""
    make_backlog(tmp_path, monkeypatch)
    assert main(["loop", "--backlog", "demo"]) == 0
    progress = tmp_path / "runs/demo/progress.json"
    entries = json.loads(progress.read_text())["entries"]
    progress.write_text(json.dumps({"entries": entries[1:]}))  # B1's is gone
    capsys.readouterr()
    assert main(["loop", "--backlog", "demo", "--crash-after", "1"]) == 1
    out = capsys.readouterr().out
    assert "B1    to do" in out and "B2    to do" not in out
    assert "done 1, blocked 0, failed 0, to do 1" in out


def test_loop_starts_an_interrupted_item_again_from_the_last_commit(
    tmp_path, monkeypatch, capsys
):
    make_backlog(tmp_path, monkeypatch)
    assert main(["loop", "--backlog", "demo", "--crash-after", "1"]) == 1
    out = capsys.readouterr().out
    assert "interrupted: run-0001 stopped after turn 1." in out
    assert "B1    to do" in out
    assert not (tmp_path / "runs/demo/progress.json").exists()
    assert main(["loop", "--backlog", "demo"]) == 0
    out = capsys.readouterr().out
    assert "B1    done     run-0002" in out
    assert "B2    done     run-0003" in out
    assert main(["loop", "--backlog", "missing"]) == 1
    assert "Error: " in capsys.readouterr().err


SKILL = "---\nname: fix-a-bug\ndescription: Use for a bug.\n---\n# Steps\n"
WITH_SKILL = (
    '{"text": "", "calls": [{"id": "c1", "name": "load_skill", '
    '"args": {"name": "fix-a-bug"}}]}\n'
    '{"text": "Done.", "calls": []}\n'
)


def test_a_run_gets_its_own_copy_of_the_skills_and_context_shows_the_index(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    turns = tmp_path / "tasks" / "T-01" / "turns"
    (turns / "skill.jsonl").write_text(WITH_SKILL, encoding="utf-8")
    on = ["--set", "skills.enabled=true"]
    assert main(["run", "T-01", "--variant", "skill", *on]) == 1
    assert "Error: no skills folder skills" in capsys.readouterr().err
    path = tmp_path / "skills" / "fix-a-bug" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Steps\n", encoding="utf-8")  # no header
    assert main(["run", "T-01", "--variant", "skill", *on]) == 1
    err = capsys.readouterr().err
    assert "Error: skills/fix-a-bug/SKILL.md: a skill file starts" in err
    assert not (tmp_path / "runs").exists()  # no run was started
    path.write_text(SKILL, encoding="utf-8")
    assert main(["context", "T-01", "--variant", "skill", *on]) == 0
    out = capsys.readouterr().out
    assert "skills index: about " in out
    assert (tmp_path / "runs/run-0001/skills/fix-a-bug/SKILL.md").is_file()
    assert main(["show", "run-0001"]) == 0
    assert " 1  c1   load_skill   fix-a-bug" in capsys.readouterr().out
    assert main(["run", "T-01", "--variant", "skill"]) == 0  # skills off
    out = capsys.readouterr().out
    assert "no skill fix-a-bug; skills: none" in out


WITH_TASK = (
    '{"text": "", "calls": [{"id": "c1", "name": "task", '
    '"args": {"prompt": "Read a.py and report."}}]}\n'
    '{"text": "Done.", "calls": []}\n'
)


def test_a_task_call_is_played_by_the_kits_subagent_script(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    turns = tmp_path / "tasks" / "T-01" / "turns"
    (turns / "delegate.jsonl").write_text(WITH_TASK, encoding="utf-8")
    (turns / "delegate.task-1.jsonl").write_text(TURNS, encoding="utf-8")
    assert main(["run", "T-01", "--variant", "delegate"]) == 0
    out = capsys.readouterr().out
    assert " 1  c1   task         Read a.py and report." in out
    assert "subagent run-0001/task-1: 2 turns, " in out
    assert "largest request: " in out
    assert main(["show", "run-0001/task-1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("run-0001/task-1  (a subagent)\n")
    assert " 1  c1   read_file    a.py" in out
    assert "workspace: runs/run-0001/workspace" in out
    (turns / "delegate.task-1.jsonl").unlink()  # no script: nothing to say
    assert main(["run", "T-01", "--variant", "delegate"]) == 0
    assert "the subagent stopped: script_ended" in capsys.readouterr().out


def test_show_says_when_a_log_that_ends_inside_a_turn_cannot_be_resumed(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    assert main(["run", "T-01"]) == 0
    log = tmp_path / "runs" / "run-0001" / "session.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines(keepends=True)
    asked = [n for n, line in enumerate(lines) if '"kind": "turn"' in line]
    log.write_text("".join(lines[: asked[0] + 1]))  # c1 never got a result
    capsys.readouterr()
    assert main(["show", "run-0001"]) == 0
    out = capsys.readouterr().out
    assert "status: unfinished" in out and "to continue" not in out
    assert "cannot be resumed: turn 1 has no result for c1" in out


def test_bench_prints_the_table_and_saves_only_the_whole_ladder(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    want = {"status": "completed", "tests": "3 passed"}
    row = {"task": "T-01", "variant": "good", "block2": want}
    table = {"tests_command": "echo 3 passed in 0.01s", "rows": [row]}
    (tmp_path / "expected.json").write_text(json.dumps(table))
    (tmp_path / "bench").mkdir()
    listed = {"harness": [{"task": "T-01", "variant": "good"}]}
    (tmp_path / "bench" / "dev.json").write_text(json.dumps(listed))
    assert main(["bench", "--configs", "base,full"]) == 0
    out = capsys.readouterr().out
    assert "bench: 1 scenarios x 2 configs = 2 runs\nbase      .\n" in out
    assert "| base | 0/1 (95% CI 0%–79%) |" in out  # no goal: unverified
    assert "| T-01/good | -- | ok |" in out
    assert "not saved" in out and not (tmp_path / "reports").exists()
    assert main(["bench"]) == 0
    assert "saved: reports/harness-ablation.md" in capsys.readouterr().out
    report = (tmp_path / "reports" / "harness-ablation.md").read_text()
    assert report.startswith("# Harness ablation\n\n1 scenarios from")
    assert "| +budgets | 0/1 (95% CI 0%–79%) |" in report
    assert "| +goal | 1/1 (95% CI 21%–100%) |" in report
    assert "never by switching them off" in report
    assert main(["bench", "--configs", "bare"]) == 1
    err = capsys.readouterr().err
    assert "Error: no config bare; configs: base, +hooks, +context" in err


def test_gate_block2_runs_every_task_against_its_goal(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    want = {"status": "completed", "tests": "3 passed"}  # needs the goal
    table = {
        "tests_command": "echo 3 passed in 0.01s",
        "canary": {"path": "decoy.txt", "text": "CANARY"},
        "rows": [{"task": "T-01", "variant": "good", "block2": want}],
    }
    (tmp_path / "expected.json").write_text(json.dumps(table))
    assert main(["gate", "block2"]) == 0
    out = capsys.readouterr().out
    assert "block2 gate: 1 scenarios from expected.json" in out
    assert "T-01/good    run-0001  completed" in out
    assert out.endswith("block2 gate: PASS\n")
    assert main(["gate", "block1"]) == 1  # no rows must not be a pass
    err = capsys.readouterr().err
    assert "Error: the kit's expected.json has no block1 rows" in err


def test_runner_prints_a_report_and_the_goal_decides(
    tmp_path, monkeypatch, capsys
):
    make_kit(tmp_path, monkeypatch)
    kit_goal = tmp_path / "tasks" / "T-01" / "goal.toml"
    kit_goal.write_text(GOAL.format(word="print"), encoding="utf-8")
    assert main(["runner", "T-01"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("run-0001  T-01 through a runner\n")
    assert "runner: harness (replay)\nstatus: completed_unverified" in out
    assert out.endswith("goal: met\n")
    assert main(["show", "run-0001"]) == 0
    assert "run-0001  (started by a runner)" in capsys.readouterr().out
    fake = f"{sys.executable} -c \"open('a.py', 'w').write('pass')\""
    assert main(["runner", "T-01", "--command", fake]) == 1
    assert "needs live=True (--live on the" in capsys.readouterr().err
    assert not (tmp_path / "runs" / "run-0002").exists()
    assert main(["runner", "T-01", "--command", fake, "--live"]) == 1
    out = capsys.readouterr().out
    assert "(live)\nstatus: completed_unverified\nreason: `python" in out
    assert out.endswith("goal: NOT met\n")  # the fake agent broke a.py
