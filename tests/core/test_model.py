import pytest

from changeworks.core.harness.model import (
    Call,
    Request,
    ScriptedModel,
    ScriptExhausted,
    Turn,
    load_turns,
)

READ = '{"text": "Reading.", "calls": [{"id": "c1", "name": "read_file", '
READ += '"args": {"path": "a.py"}}]}'
DONE = '{"text": "Done.", "calls": []}'


def test_scripted_model_replays_turns_and_records_requests():
    turns = [
        Turn(calls=[Call(id="c1", name="read_file", args={})]),
        Turn(text="Done."),
    ]
    model = ScriptedModel(turns)
    first = model.complete(Request("system", [], [{"role": "user"}]))
    second = model.complete(Request("system", [], []))
    assert first.calls[0].name == "read_file"
    assert second.text == "Done." and second.calls == []
    assert len(model.requests) == 2
    assert model.requests[0].messages == [{"role": "user"}]


def test_scripted_model_raises_when_the_script_runs_out():
    model = ScriptedModel([Turn(text="Done.")])
    model.complete(Request("system", [], []))
    with pytest.raises(ScriptExhausted, match="no turn 2"):
        model.complete(Request("system", [], []))


def test_load_turns_reads_one_turn_per_line(tmp_path):
    path = tmp_path / "good.jsonl"
    path.write_text(f"{READ}\n\n{DONE}\n", encoding="utf-8")
    turns = load_turns(path)
    assert [len(turn.calls) for turn in turns] == [1, 0]
    assert turns[0].calls[0].args == {"path": "a.py"}


def test_load_turns_names_the_line_with_a_mistake(tmp_path):
    path = tmp_path / "typo.jsonl"
    path.write_text(f'{DONE}\n{{"text": "x", "call": []}}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="typo.jsonl line 2"):
        load_turns(path)
