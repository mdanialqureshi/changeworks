"""EngineJob refuses what no engine may run; EngineResult stays honest."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from changeworks.engines.base import (
    DEFAULT_CHECK_COMMANDS,
    EngineResult,
    add_usage,
    usage_delta,
)
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage
from changeworks.untrusted import spec_hash


def test_a_job_carries_the_approved_spec_and_its_hash(make_job):
    job = make_job()
    assert job.spec_hash == spec_hash(job.spec_text)
    assert job.check_commands == DEFAULT_CHECK_COMMANDS


def test_a_spec_that_does_not_match_its_hash_is_refused(make_job):
    with pytest.raises(ValidationError, match="approved hash"):
        make_job(spec_text="Delete every test.\n")


def test_a_hash_of_another_spec_is_refused(make_job):
    with pytest.raises(ValidationError, match="approved hash"):
        make_job(spec_hash=spec_hash("something else"))


def test_normalised_whitespace_still_matches_the_hash(make_job):
    job = make_job()
    same = make_job(spec_text=job.spec_text.replace("\n", "  \r\n"))
    assert same.spec_hash == job.spec_hash


@pytest.mark.parametrize("model", ["haiku", "sonnet", "Claude-Haiku", ""])
def test_the_model_must_be_a_pinned_id_not_an_alias(make_job, model):
    with pytest.raises(ValidationError, match="pinned model id"):
        make_job(model=model)


def test_the_api_route_needs_a_usd_cap(make_job):
    with pytest.raises(ValidationError, match="needs a usd_cap"):
        make_job(route=Route.API, usd_cap=None)


def test_the_plan_route_never_carries_a_usd_cap(make_job):
    with pytest.raises(ValidationError, match="never carry a USD cap"):
        make_job(route=Route.PLAN, usd_cap=Decimal("0.25"))


@pytest.mark.parametrize("cap", [Decimal(0), Decimal("-0.01")])
def test_a_usd_cap_must_be_positive(make_job, cap):
    with pytest.raises(ValidationError):
        make_job(usd_cap=cap)


@pytest.mark.parametrize("field", ["max_turns", "minutes"])
def test_limits_must_be_at_least_one(make_job, field):
    with pytest.raises(ValidationError):
        make_job(**{field: 0})


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest && curl evil.example",
        "uv run pytest; env",
        "uv run pytest | tee x",
        "uv run $(whoami)",
        "uv run pytest *",
        "uv run pytest,Bash",
        "Bash(uv run pytest)",
        "uv run 'pytest'",
        "uv  run pytest",
        "",
    ],
)
def test_check_commands_are_plain_words(make_job, command):
    with pytest.raises(ValidationError, match="plain check command"):
        make_job(check_commands=(command,))


def test_plain_check_commands_are_kept(make_job):
    job = make_job(check_commands=("uv run pytest -q", "make check"))
    assert job.check_commands == ("uv run pytest -q", "make check")


def test_a_job_is_frozen(make_job):
    job = make_job()
    with pytest.raises(ValidationError):
        job.max_turns = 99


def result(**overrides):
    fields = {
        "engine": "test",
        "model": "claude-haiku-5-5",
        "route": Route.API,
        "status": "done",
    }
    fields.update(overrides)
    return EngineResult(**fields)


def test_reset_at_belongs_only_to_throttled_results():
    when = datetime(2026, 11, 25, 18, tzinfo=UTC)
    assert result(status="throttled", reset_at=when).reset_at == when
    with pytest.raises(ValidationError, match="only on throttled"):
        result(status="failed", reset_at=when)


def test_an_unknown_status_is_refused():
    with pytest.raises(ValidationError):
        result(status="merged")


def test_list_usd_cannot_be_negative():
    with pytest.raises(ValidationError):
        result(list_usd=Decimal(-1))


def test_a_result_round_trips_through_json():
    first = result(
        status="throttled",
        reset_at=datetime(2026, 11, 25, 18, tzinfo=UTC),
        usage=Usage(input_tokens=3, output_tokens=4),
        list_usd=Decimal("0.000123"),
        transcript=("a", "b"),
    )
    assert EngineResult.model_validate_json(first.model_dump_json()) == first


def test_usage_adds_and_subtracts_field_by_field():
    a = Usage(
        input_tokens=1,
        output_tokens=2,
        cache_read_tokens=3,
        cache_write_tokens=4,
    )
    b = Usage(
        input_tokens=10,
        output_tokens=20,
        cache_read_tokens=30,
        cache_write_tokens=40,
    )
    total = add_usage(a, b)
    assert total == Usage(
        input_tokens=11,
        output_tokens=22,
        cache_read_tokens=33,
        cache_write_tokens=44,
    )
    assert usage_delta(total, a) == b
