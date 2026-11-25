from datetime import UTC, datetime, timedelta

import pytest

from changeworks.errors import RULES, map_provider_error, reset_at

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def api_error(kind: str, message: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": message}}


@pytest.mark.parametrize(
    ("status", "body", "stop"),
    [
        (
            429,
            api_error("rate_limit_error", "Number of requests"),
            "throttled",
        ),
        (429, "", "throttled"),
        (429, None, "throttled"),
        (0, "Claude AI usage limit reached|1795636800", "throttled"),
        (0, "5-hour limit reached ∙ resets 3pm", "throttled"),
        (0, "You've hit your limit · resets Dec 1", "throttled"),
        (
            400,
            api_error(
                "invalid_request_error",
                "You have reached your specified API usage limits. You will "
                "regain access on 2026-12-01 at 00:00 UTC.",
            ),
            "budget_exceeded",
        ),
        (400, "workspace spend limit reached", "budget_exceeded"),
        (
            400,
            api_error(
                "invalid_request_error",
                "Your credit balance is too low to access the Anthropic API.",
            ),
            "monthly_budget",
        ),
        (0, "Credit balance is too low", "monthly_budget"),
        (500, api_error("api_error", "Internal server error"), "failed"),
        (529, api_error("overloaded_error", "Overloaded"), "failed"),
        (400, api_error("invalid_request_error", "bad field"), "failed"),
        (401, "invalid x-api-key", "failed"),
        (0, "", "failed"),
    ],
)
def test_mapping(status, body, stop):
    assert map_provider_error(status, body) == stop


def test_spend_limit_needs_400():
    # Not a 400: the spend-limit row does not apply; "usage limit" does.
    body = "You have reached your specified API usage limits."
    assert map_provider_error(403, body) == "throttled"
    assert map_provider_error(400, body) == "budget_exceeded"


def test_every_rule_has_a_known_stop():
    stops = {"throttled", "budget_exceeded", "monthly_budget"}
    assert {stop for _, _, stop in RULES} <= stops
    assert all(needle == needle.lower() for _, needle, _ in RULES)


def test_reset_retry_after_seconds():
    assert reset_at({"Retry-After": "30"}, now=NOW) == NOW + timedelta(
        seconds=30
    )


def test_reset_retry_after_http_date():
    got = reset_at({"retry-after": "Wed, 25 Nov 2026 13:00:00 GMT"}, now=NOW)
    assert got == datetime(2026, 11, 25, 13, 0, tzinfo=UTC)


def test_reset_headers_take_latest():
    headers = {
        "anthropic-ratelimit-requests-reset": "2026-11-25T12:01:00Z",
        "anthropic-ratelimit-tokens-reset": "2026-11-25T12:05:00Z",
        "anthropic-ratelimit-unified-reset": "1795608000",
        "content-type": "application/json",
    }
    got = reset_at(headers, now=NOW)
    assert got == datetime(2026, 11, 25, 12, 5, tzinfo=UTC)


def test_retry_after_beats_reset_headers():
    headers = {
        "retry-after": "10",
        "anthropic-ratelimit-tokens-reset": "2026-11-25T18:00:00Z",
    }
    assert reset_at(headers, now=NOW) == NOW + timedelta(seconds=10)


def test_reset_from_claude_code_epoch():
    got = reset_at(body="Claude AI usage limit reached|1795636800")
    assert got == datetime.fromtimestamp(1795636800, UTC)


def test_reset_from_message_date():
    body = api_error(
        "invalid_request_error",
        "You will regain access on 2026-12-01 at 00:00 UTC.",
    )
    assert reset_at(body=body) == datetime(2026, 12, 1, tzinfo=UTC)


def test_reset_iso_with_offset():
    got = reset_at(body="resets at 2026-11-25T15:00:00+02:00")
    assert got == datetime(2026, 11, 25, 13, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        (None, None),
        ({"retry-after": "soon"}, "resets 3pm"),
        ({"anthropic-ratelimit-tokens-reset": "garbage"}, ""),
    ],
)
def test_no_reset_known(headers, body):
    assert reset_at(headers, body, now=NOW) is None
