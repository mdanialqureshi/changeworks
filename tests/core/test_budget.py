from changeworks.core.harness.budget import Budget, Meter, measure, why_stop
from changeworks.core.harness.context import ContextSettings, offload_output
from changeworks.core.harness.tools import fail

PYTEST = {"name": "run_command", "args": {"command": "uv run -q pytest -q"}}


def turn(number: int, *calls: dict, text: str = "") -> dict:
    return {"kind": "turn", "turn": number, "text": text, "calls": list(calls)}


def result(call_id: str, content: str, ok: bool = True) -> dict:
    return {"kind": "tool_result", "call_id": call_id, "ok": ok} | {
        "name": "run_command",
        "content": content,
    }


def test_the_meter_counts_a_run_from_its_events():
    events = [
        {"kind": "request", "total": 1000},
        turn(1, {"id": "c1", **PYTEST}),
        result("c1", "exit_code: 0\n3 passed in 0.10s"),
        {"kind": "request", "total": 1500},
        turn(2, text="x" * 38),  # 38 characters and "[]": 10 tokens
    ]
    meter = measure(events)
    assert (meter.turns, meter.tool_calls) == (2, 1)
    assert meter.tokens_in == 2500
    assert meter.tokens_out == measure(events[:3]).tokens_out + 10
    assert measure([]) == Meter()


def test_cost_uses_the_prices_in_the_budget():
    meter = Meter(tokens_in=1_000_000, tokens_out=100_000)
    assert meter.cost(Budget()) == 4.5
    cheap = Budget(usd_per_mtok_in=1, usd_per_mtok_out=2)
    assert meter.cost(cheap) == 1.2


def test_the_same_call_with_the_same_result_counts_as_a_repeat():
    failing = "exit_code: 1\n1 failed, 15 passed in {}s"
    events = [
        turn(1, {"id": "c1", **PYTEST}),
        result("c1", failing.format("0.12")),
        turn(2, {"id": "c2", **PYTEST}),
        result("c2", failing.format("0.31")),  # only the time differs
    ]
    assert measure(events).repeats == 2
    events += [turn(3, {"id": "c3", **PYTEST}), result("c3", "exit_code: 0")]
    assert measure(events).repeats == 1


def test_why_stop_names_the_first_budget_that_is_used_up():
    limits = Budget(max_turns=5, max_tool_calls=10, max_tokens=1000)
    assert why_stop(limits, Meter(turns=4, tool_calls=9), 0) == ("", "")
    cases = [
        (Meter(turns=5), 0, "5 turns"),
        (Meter(tool_calls=12), 0, "10 tool calls"),
        (Meter(tokens_in=900, tokens_out=100), 0, "1000 tokens"),
        (Meter(), 600.5, "600 seconds"),
    ]
    for meter, seconds, limit in cases:
        status, reason = why_stop(limits, meter, seconds)
        assert status == "budget_exceeded"
        assert reason == f"used up the budget of {limit}"
    spent = Meter(tokens_out=40_000)  # 0.60 dollars at the example prices
    reason = why_stop(Budget(max_cost_usd=0.5), spent, 0)[1]
    assert reason == "used up the budget of 0.5 USD"


def test_a_stall_or_a_question_stops_the_run_before_any_budget():
    stuck = Meter(turns=99, repeats=3, last='["run_command", {}, ""]')
    reason = "run_command gave the same result 3 times in a row"
    assert why_stop(Budget(), stuck, 0) == ("stalled", reason)
    assert why_stop(Budget(stall_after=4), stuck, 0)[0] == "budget_exceeded"
    stuck.question = "Do digits count?"
    asked = ("needs_human", "the model asked: Do digits count?")
    assert why_stop(Budget(), stuck, 0) == asked


def test_a_question_is_read_from_the_failed_tool_result():
    answer = '{"error": "needs_human", "detail": "Do digits count?"}'
    ask = {"id": "c1", "name": "ask_human", "args": {"question": "?"}}
    meter = measure([turn(1, ask), result("c1", answer, ok=False)])
    assert meter.question == "Do digits count?"


def test_a_result_that_only_quotes_the_marker_is_not_a_question():
    # A reviewer's test (Day 16). No run found this: a file the model
    # reads may hold the text of a failed ask_human result.
    line = 'notes/errors.md:7: {"error": "needs_human", "detail": "?"}'
    search = {"id": "c1", "name": "search_text", "args": {"pattern": "?"}}
    events = [turn(1, search), result("c1", line)]  # ok: the search worked
    meter = measure(events)  # this raised json.JSONDecodeError
    assert meter.question == ""
    assert why_stop(Budget(), meter, 0) == ("", "")


def test_a_question_too_long_to_keep_whole_is_still_a_question(tmp_path):
    # A reviewer's test (Block 4). A failed result over 6,000 characters
    # is offloaded (Day 5), and what is kept of it is no longer JSON.
    ok, whole = fail("needs_human", "Which of these? " + "x" * 6000)
    kept = offload_output(whole, tmp_path, "c1", ContextSettings())
    ask = {"id": "c1", "name": "ask_human", "args": {"question": "?"}}
    meter = measure([turn(1, ask), result("c1", kept, ok=ok)])  # this raised
    assert meter.question.startswith("Which of these? xxx")
    assert "saved in artifacts/c1.txt" in meter.question


def test_what_a_subagent_spent_is_added_to_the_meter():
    spent = {"kind": "task", "tokens_in": 4000, "tokens_out": 100}
    events = [{"kind": "request", "total": 1000}, spent]
    meter = measure(events)
    assert (meter.tokens_in, meter.tokens_out) == (5000, 100)
    assert (meter.turns, meter.tool_calls) == (0, 0)  # only its tokens
    reason = why_stop(Budget(max_tokens=5000), meter, 0)[1]
    assert reason == "used up the budget of 5000 tokens"
