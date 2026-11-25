import pytest

from changeworks.core.harness.model import Request, ScriptedModel, Turn
from changeworks.core.harness.session import (
    Crash,
    CrashAfter,
    SessionLog,
    cut_off,
    read_session,
    resume,
)

CALLS = [{"id": "c1", "name": "read_file", "args": {"path": "a.txt"}}]
RESULT = {"call_id": "c1", "name": "read_file", "ok": True, "content": "alpha"}
EVENTS = [
    {"kind": "scenario", "task": "T-01", "variant": "good", "overrides": []},
    {"kind": "run_started", "task": "Read a.txt", "instructions": "Be brief."},
    {"kind": "turn", "turn": 1, "text": "Reading.", "calls": CALLS},
    {"kind": "tool_result", **RESULT},
    {"kind": "turn", "turn": 2, "text": "Done.", "calls": []},
    {"kind": "stop", "ok": False, "message": "`false` failed"},
]


def test_log_appends_one_stamped_line_per_event(tmp_path):
    log = SessionLog(tmp_path / "session.jsonl")
    log.append({"kind": "turn", "turn": 1})
    log.append({"kind": "run_finished", "status": "completed"})
    with log.path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "tur')  # the process died while writing
    events = read_session(log.path)
    assert [event["kind"] for event in events] == ["turn", "run_finished"]
    assert events[0]["at"] > 0


def test_resume_replays_events_into_the_transcript_and_the_counters():
    state = resume(EVENTS)
    assert [m["role"] for m in state["messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert state["messages"][2] == {"role": "tool", **RESULT}
    assert state["messages"][4]["content"] == "`false` failed"
    assert (state["turns"], state["tool_calls"], state["refusals"]) == (
        2,
        1,
        1,
    )
    assert (state["instructions"], state["status"]) == ("Be brief.", None)
    finished = {"kind": "run_finished", "status": "completed", "reason": "ok"}
    assert resume([*EVENTS, finished])["status"] == "completed"


def test_resume_replays_a_compaction_the_same_way_the_loop_did():
    compaction = {
        "kind": "compaction",
        "before": 3,
        "after": 3,
        "summary": "S",
    }
    state = resume([*EVENTS[:4], compaction])
    assert [m["content"] for m in state["messages"]] == [
        "Read a.txt",
        "S",
        "alpha",
    ]
    assert state["compactions"] == 1


def test_a_log_that_stops_inside_a_turn_is_reported():
    assert cut_off(EVENTS) == ""
    assert cut_off(EVENTS[:3]) == "turn 1 has no result for c1"
    unjudged = "turn 2 said done, but no check result was logged"
    assert cut_off(EVENTS[:5]) == unjudged


def test_crash_after_lets_n_turns_through_then_raises():
    model = CrashAfter(ScriptedModel([Turn(text="one"), Turn(text="two")]), 1)
    assert model.complete(Request("", [], [])).text == "one"
    with pytest.raises(Crash):
        model.complete(Request("", [], []))
