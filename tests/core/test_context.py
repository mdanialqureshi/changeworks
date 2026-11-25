from changeworks.core.harness.context import (
    SUMMARY_HEADING,
    ContextSettings,
    Notes,
    compact,
    offload_output,
    summarize,
)

LIMITS = ContextSettings(offload_over_chars=20, offload_keep_chars=8)


def test_a_big_result_is_saved_whole_and_shortened_in_the_context(tmp_path):
    artifacts = tmp_path / "artifacts"
    assert offload_output("short", artifacts, "c1", LIMITS) == "short"
    big = "A" * 30 + "Z" * 30
    kept = offload_output(big, artifacts, "c2", LIMITS)
    assert kept.startswith("AAAA\n[... 52 characters left out.")
    assert kept.endswith("saved in artifacts/c2.txt ...]\nZZZZ")
    assert (artifacts / "c2.txt").read_text() == big
    off = ContextSettings(offload=False, offload_over_chars=20)
    assert offload_output(big, artifacts, "c3", off) == big


def test_notes_are_appended_to_a_file_in_the_run_folder(tmp_path):
    notes = Notes(tmp_path)
    assert notes.read() == ""
    notes.add("cause: raw ids")
    notes.add("plan: strip both")
    assert notes.read() == "- cause: raw ids\n- plan: strip both\n"


def call(call_id: str, name: str, **args) -> dict:
    return {"id": call_id, "name": name, "args": args}


def result(call_id: str, ok: bool, content: str) -> dict:
    return {
        "kind": "tool_result",
        "call_id": call_id,
        "ok": ok,
        "content": content,
    }


def test_summary_lists_facts_from_the_events_and_the_notes():
    calls = [
        call("c1", "read_file", path="a.py"),
        call("c2", "edit_file", path="a.py", old="x", new="y"),
        call("c3", "run_command", command="pytest -q"),
        call("c4", "read_file", path=".env"),
    ]
    events = [
        {"kind": "turn", "turn": 1, "text": "", "calls": calls},
        result("c1", True, "   1  x"),
        result("c2", True, "edited a.py"),
        result("c3", True, "exit_code: 1\n1 failed"),
        result("c4", False, '{"error": "denied", "detail": "protected"}'),
    ]
    assert summarize(events, "- cause: raw ids\n").splitlines() == [
        SUMMARY_HEADING,
        "Files read: a.py",
        "Files changed: a.py",
        "Commands: pytest -q -> exit_code: 1",
        "Refused or failed calls: read_file .env: denied",
        "Notes you wrote (NOTES.md):",
        "- cause: raw ids",
    ]


def test_compact_keeps_the_task_and_never_splits_a_call_from_its_result():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "", "calls": [{"id": "c1"}]},
        {"role": "tool", "call_id": "c1", "content": "one"},
        {
            "role": "assistant",
            "content": "",
            "calls": [{"id": "c2"}, {"id": "c3"}],
        },
        {"role": "tool", "call_id": "c2", "content": "two"},
        {"role": "tool", "call_id": "c3", "content": "three"},
    ]
    smaller = compact(messages, "SUMMARY", keep_recent=2)
    assert smaller[0] == messages[0]
    assert smaller[1] == {"role": "user", "content": "SUMMARY"}
    assert smaller[2:] == messages[3:]
    assert compact(messages, "SUMMARY", keep_recent=5) == messages
