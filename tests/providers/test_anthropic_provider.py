"""AnthropicModel on recorded Messages API responses; no network, no key.

Fixtures are hand-made (tests/fixtures/providers/README.md).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from changeworks.core.harness.model import Call, Request, Turn
from changeworks.core.harness.prompt import build_request
from changeworks.providers.anthropic import (
    API_URL,
    API_VERSION,
    DEFAULT_MODEL,
    MAX_PROMPT_TOKENS,
    MAX_TOKENS,
    AnthropicModel,
    PromptTooLarge,
    ProviderError,
    Response,
    estimate_prompt_tokens,
    urllib_transport,
)
from changeworks.state.runs import Usage

FIXTURES = Path(__file__).parent.parent / "fixtures" / "providers"
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
KEY = "sk-ant-api03-not-a-real-key-0000"


def recorded(name):
    raw = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    body = json.dumps(raw["body"]).encode("utf-8")
    return Response(raw["status"], raw["headers"], body)


class Replay:
    """Answers from recorded responses in order; the last one repeats."""

    def __init__(self, *responses):
        self.responses = [
            recorded(r) if isinstance(r, str) else r for r in responses
        ]
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append(
            {"url": url, "headers": dict(headers), "body": json.loads(body)}
        )
        return self.responses[min(len(self.calls), len(self.responses)) - 1]


def model(*responses, **kwargs):
    slept = []
    transport = Replay(*responses)
    args = {
        "transport": transport,
        "sleep": slept.append,
        "clock": lambda: NOW,
    }
    args.update(kwargs)
    m = AnthropicModel(KEY, **args)
    return m, transport, slept


def task(text="Fix the empty-invoice total."):
    return build_request("", [{"role": "user", "content": text}])


# --- the request -------------------------------------------------------------


def test_defaults_are_haiku_5_5_and_8k_output():
    assert DEFAULT_MODEL == "claude-haiku-5-5"
    assert MAX_TOKENS == 8192
    assert MAX_PROMPT_TOKENS == 80_000
    m, transport, _ = model("success_end_turn")
    m.complete(task())
    body = transport.calls[0]["body"]
    assert body["model"] == "claude-haiku-5-5"
    assert body["max_tokens"] == 8192


def test_the_request_goes_to_the_messages_api_with_the_key_header():
    m, transport, _ = model("success_end_turn")
    m.complete(task())
    call = transport.calls[0]
    assert call["url"] == API_URL
    assert call["headers"]["x-api-key"] == KEY
    assert call["headers"]["anthropic-version"] == API_VERSION
    assert "authorization" not in {h.lower() for h in call["headers"]}


def test_tools_become_input_schema_tools():
    m, transport, _ = model("success_end_turn")
    request = task()
    m.complete(request)
    tools = transport.calls[0]["body"]["tools"]
    assert [t["name"] for t in tools] == [s["name"] for s in request.tools]
    first = request.tools[0]
    assert tools[0]["input_schema"] == first["parameters"]
    assert tools[0]["description"] == first["description"]


def test_the_system_text_and_cache_control_are_sent():
    m, transport, _ = model("success_end_turn")
    m.complete(task())
    body = transport.calls[0]["body"]
    assert body["system"].startswith("You are a coding agent")
    assert body["cache_control"] == {"type": "ephemeral"}


def test_caching_can_be_switched_off():
    m, transport, _ = model("success_end_turn", cache=False)
    m.complete(task())
    assert "cache_control" not in transport.calls[0]["body"]


# --- a successful turn -------------------------------------------------------


def test_a_tool_use_reply_becomes_a_turn_with_a_call():
    m, _, _ = model("success_tool_use")
    turn = m.complete(task())
    assert turn == Turn(
        text="I'll read the totals module.",
        calls=[
            Call(
                id="toolu_011CVRead0001",
                name="read_file",
                args={"path": "src/billing/totals.py"},
            )
        ],
    )


def test_an_end_turn_reply_has_no_calls():
    m, _, _ = model("success_end_turn")
    turn = m.complete(task())
    assert turn.calls == []
    assert turn.text == "The module sums line amounts; nothing to change."


def test_usage_keeps_cache_reads_out_of_input():
    m, _, _ = model("success_tool_use", "success_end_turn")
    m.complete(task())
    assert m.last_usage == Usage(
        input_tokens=412, output_tokens=96, cache_write_tokens=2150
    )
    m.complete(task())
    assert m.last_usage == Usage(
        input_tokens=180, output_tokens=40, cache_read_tokens=2150
    )
    assert m.usage == Usage(
        input_tokens=592,
        output_tokens=136,
        cache_read_tokens=2150,
        cache_write_tokens=2150,
    )


def conversation(turn, ok=True, extra_user=None):
    calls = [c.model_dump() for c in turn.calls]
    messages = [
        {"role": "user", "content": "Fix it."},
        {"role": "assistant", "content": turn.text, "calls": calls},
        {
            "role": "tool",
            "call_id": calls[0]["id"],
            "name": calls[0]["name"],
            "ok": ok,
            "content": "def total(lines): ...",
        },
    ]
    if extra_user:
        messages.append({"role": "user", "content": extra_user})
    return Request("system", [], messages)


def test_thinking_blocks_go_back_unchanged():
    m, transport, _ = model("success_tool_use", "success_end_turn")
    turn = m.complete(task())
    m.complete(conversation(turn))
    sent = transport.calls[1]["body"]["messages"][1]
    original = json.loads(recorded("success_tool_use").body)["content"]
    assert sent == {"role": "assistant", "content": original}
    assert sent["content"][0]["type"] == "thinking"


def test_an_unknown_assistant_turn_is_rebuilt_from_text_and_calls():
    m, transport, _ = model("success_end_turn")
    turn = Turn(
        text="Reading.", calls=[Call(id="x1", name="read_file", args={})]
    )
    m.complete(conversation(turn))
    sent = transport.calls[0]["body"]["messages"][1]["content"]
    assert sent == [
        {"type": "text", "text": "Reading."},
        {"type": "tool_use", "id": "x1", "name": "read_file", "input": {}},
    ]


def test_tool_results_and_a_following_note_share_one_user_message():
    m, transport, _ = model("success_end_turn")
    turn = Turn(text="", calls=[Call(id="x1", name="read_file", args={})])
    m.complete(conversation(turn, ok=False, extra_user="Checks failed."))
    messages = transport.calls[0]["body"]["messages"]
    assert [msg["role"] for msg in messages] == ["user", "assistant", "user"]
    result, note = messages[2]["content"]
    assert result == {
        "type": "tool_result",
        "tool_use_id": "x1",
        "content": "def total(lines): ...",
        "is_error": True,
    }
    assert note == {"type": "text", "text": "Checks failed."}


def test_a_successful_tool_result_is_not_marked_as_an_error():
    m, transport, _ = model("success_end_turn")
    turn = Turn(text="", calls=[Call(id="x1", name="read_file", args={})])
    m.complete(conversation(turn))
    result = transport.calls[0]["body"]["messages"][2]["content"][0]
    assert "is_error" not in result


def test_a_refusal_is_a_failed_stop():
    body = json.loads(recorded("success_end_turn").body)
    body["stop_reason"] = "refusal"
    m, _, _ = model(Response(200, {}, json.dumps(body).encode()))
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.stop == "failed"
    assert caught.value.code == "refusal"
    assert m.usage.output_tokens == 40  # a refused call is still paid for


def test_a_reply_over_100k_prompt_tokens_is_counted():
    body = json.loads(recorded("success_end_turn").body)
    body["usage"]["cache_read_input_tokens"] = 100_000
    m, _, _ = model(Response(200, {}, json.dumps(body).encode()))
    m.complete(task())
    assert m.long_context_turns == 1


def test_a_body_that_is_not_a_message_fails():
    m, _, _ = model(Response(200, {}, b"<html>oops</html>"))
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.code == "bad_response"


# --- errors ------------------------------------------------------------------


def test_a_429_is_throttled_with_the_retry_after_reset():
    m, transport, slept = model("rate_limit_429")
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    err = caught.value
    assert err.stop == "throttled"
    assert err.status == 429
    assert err.code == "rate_limit_error"
    assert err.reset_at == NOW + timedelta(seconds=30)
    assert len(transport.calls) == 1 and slept == []  # never retried here


def test_a_429_without_retry_after_uses_the_latest_reset_header():
    raw = recorded("rate_limit_429")
    headers = {k: v for k, v in raw.headers.items() if k != "retry-after"}
    m, _, _ = model(Response(429, headers, raw.body))
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.reset_at == datetime(
        2026, 11, 25, 12, 0, 45, tzinfo=UTC
    )


def test_a_400_spend_limit_is_budget_exceeded():
    m, _, _ = model("spend_limit_400")
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.stop == "budget_exceeded"
    assert caught.value.reset_at is None
    assert "specified API usage limits" in str(caught.value)


def test_a_low_credit_balance_is_monthly_budget():
    m, _, _ = model("credit_low_400")
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.stop == "monthly_budget"
    assert caught.value.code == "invalid_request_error"


def test_a_529_is_retried_then_fails():
    m, transport, slept = model("overloaded_529")
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.stop == "failed"
    assert caught.value.code == "overloaded_error"
    assert len(transport.calls) == 3
    assert slept == [1.0, 2.0]


def test_a_529_then_success_returns_the_turn():
    m, transport, slept = model("overloaded_529", "success_end_turn")
    assert m.complete(task()).text.startswith("The module")
    assert len(transport.calls) == 2 and slept == [1.0]


def test_retries_honour_retry_after():
    raw = recorded("overloaded_529")
    busy = Response(529, {"retry-after": "7"}, raw.body)
    m, _, slept = model(busy, "success_end_turn")
    m.complete(task())
    assert slept == [7.0]


def test_retries_can_be_switched_off():
    m, transport, _ = model("overloaded_529", max_retries=0)
    with pytest.raises(ProviderError):
        m.complete(task())
    assert len(transport.calls) == 1


def test_a_non_json_error_body_still_maps():
    m, _, _ = model(
        Response(502, {}, b"<html>Bad gateway</html>"), max_retries=0
    )
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert caught.value.stop == "failed"
    assert caught.value.code == "http_502"


# --- the 100K guard ----------------------------------------------------------


def test_an_oversized_prompt_is_refused_before_sending():
    m, transport, _ = model("success_end_turn")
    big = task("x" * (4 * MAX_PROMPT_TOKENS + 4))
    with pytest.raises(PromptTooLarge) as caught:
        m.complete(big)
    assert transport.calls == []
    assert caught.value.stop == "failed"
    assert caught.value.code == "prompt_too_large"
    assert caught.value.limit == MAX_PROMPT_TOKENS


def test_the_guard_is_configurable_and_exact_at_the_boundary():
    m, transport, _ = model("success_end_turn", max_prompt_tokens=1000)

    def padded(n):
        return Request("", [], [{"role": "user", "content": "y" * n}])

    n = 0
    while estimate_prompt_tokens(m.payload(padded(n + 1))) <= 1000:
        n += 1
    assert estimate_prompt_tokens(m.payload(padded(n))) == 1000
    m.complete(padded(n))  # exactly at the guard: sent
    with pytest.raises(PromptTooLarge):
        m.complete(padded(n + 1))  # one character over: refused
    assert len(transport.calls) == 1


def test_the_estimate_is_four_characters_a_token():
    payload = {"system": "", "tools": [], "messages": []}
    base = estimate_prompt_tokens(payload)
    payload["system"] = "a" * 400
    assert estimate_prompt_tokens(payload) == base + 100


# --- the key -----------------------------------------------------------------


def test_the_key_never_shows_in_repr():
    m, _, _ = model("success_end_turn")
    assert KEY not in repr(m)
    assert KEY not in str(vars(m).get("model"))


@pytest.mark.parametrize(
    "fixture",
    ["rate_limit_429", "spend_limit_400", "credit_low_400", "overloaded_529"],
)
def test_the_key_never_shows_in_errors(fixture):
    m, _, _ = model(fixture, max_retries=0)
    with pytest.raises(ProviderError) as caught:
        m.complete(task())
    assert KEY not in str(caught.value)
    assert KEY not in repr(caught.value.args)


@pytest.mark.parametrize("key", ["", "   "])
def test_an_empty_key_is_refused(key):
    with pytest.raises(ValueError, match="API key is required"):
        AnthropicModel(key)


def test_a_plan_oauth_token_is_refused():
    with pytest.raises(ValueError, match="plan"):
        AnthropicModel("sk-ant-oat01-abcdef")


def test_the_default_transport_is_urllib_and_is_not_called_here():
    m = AnthropicModel(KEY)
    assert m.transport is urllib_transport
