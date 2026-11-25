"""stream-json output becomes an EngineResult; the engine runs no claude.

Fixtures are hand-made (tests/fixtures/claude_code/README.md).
"""

import json
import subprocess
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from engines_support import FIXTURES, PRICES

from changeworks.engines.claude_code import (
    API_CREDENTIAL,
    PLAN_CREDENTIAL,
    SCRUB,
    ClaudeCodeEngine,
    CredentialError,
    env_for,
    parse_stream,
)
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage, list_usd

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MODEL = "claude-haiku-5-5"


def lines(name):
    path = FIXTURES / "claude_code" / f"{name}.jsonl"
    return path.read_text(encoding="utf-8").splitlines()


def parsed(name, **kwargs):
    args = {"model": MODEL, "route": Route.PLAN, "price_table": PRICES}
    args.update(kwargs)
    return parse_stream(lines(name), now=NOW, **args)


# --- parse_stream on the recorded fixtures ----------------------------------


def test_a_successful_run_is_done_not_verified():
    result = parsed("success")
    assert result.status == "done"
    assert result.turns == 4
    assert result.final_text.startswith("Fixed the empty-invoice total")
    assert result.error_code is None and result.reset_at is None


def test_usage_comes_from_the_result_event():
    result = parsed("success")
    assert result.usage == Usage(
        input_tokens=14,
        output_tokens=250,
        cache_read_tokens=28100,
        cache_write_tokens=9700,
    )


def test_list_usd_is_priced_from_usage_never_total_cost_usd():
    result = parsed("success")
    assert result.list_usd == list_usd(result.usage, PRICES, MODEL)
    assert result.list_usd == Decimal("0.001620")
    final = json.loads(lines("success")[-1])
    assert result.list_usd != Decimal(str(final["total_cost_usd"]))


def test_the_transcript_keeps_every_line():
    assert parsed("success").transcript == tuple(lines("success"))


def test_a_plan_limit_is_throttled_with_its_reset_time():
    result = parsed("plan_limit")
    assert result.status == "throttled"
    assert result.reset_at == datetime(2026, 11, 25, 18, 0, tzinfo=UTC)


def test_a_spend_limit_400_is_budget_exceeded():
    result = parsed("spend_limit_400", route=Route.API)
    assert result.status == "budget_exceeded"
    assert result.error_code == "invalid_request_error"
    assert result.reset_at is None


def test_a_low_credit_balance_is_monthly_budget():
    result = parsed("credit_low", route=Route.API)
    assert result.status == "monthly_budget"
    assert result.error_code == "invalid_request_error"


def test_max_turns_is_an_ordinary_stop_not_a_budget():
    result = parsed("max_turns")
    assert result.status == "stopped"
    assert result.error_code == "error_max_turns"
    assert result.usage.cache_write_tokens == 9200


def event(**fields):
    return json.dumps(fields)


def result_line(**fields):
    base = {"type": "result", "subtype": "success", "is_error": False}
    base.update(fields)
    return event(**base)


def test_max_budget_usd_is_budget_exceeded():
    out = [result_line(subtype="error_max_budget_usd", is_error=True)]
    result = parse_stream(
        out, model=MODEL, route=Route.API, price_table=PRICES
    )
    assert result.status == "budget_exceeded"


def test_a_429_in_the_result_is_throttled():
    out = [
        result_line(
            is_error=True,
            api_error_status=429,
            result='API Error: 429 {"type":"error","error":'
            '{"type":"rate_limit_error","message":"slow down"}}',
        )
    ]
    result = parse_stream(
        out, model=MODEL, route=Route.API, price_table=PRICES, now=NOW
    )
    assert result.status == "throttled"
    assert result.error_code == "rate_limit_error"
    assert result.reset_at is None  # nothing said when


def test_an_unknown_error_is_failed():
    out = [result_line(subtype="error_during_execution", is_error=True)]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.status == "failed"
    assert result.error_code == "error_during_execution"


def test_an_api_retry_category_names_the_error():
    out = [
        event(type="system", subtype="api_retry", error="overloaded"),
        result_line(subtype="error_during_execution", is_error=True),
    ]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.error_code == "overloaded"


def test_an_empty_stream_is_failed_without_a_result():
    result = parse_stream(
        [], model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.status == "failed"
    assert result.error_code == "no_result"
    assert result.usage == Usage()


def test_without_a_result_usage_is_summed_once_per_message():
    usage = {
        "input_tokens": 2,
        "output_tokens": 5,
        "cache_read_input_tokens": 7,
    }
    out = [
        event(type="assistant", message={"id": "m1", "usage": usage}),
        event(type="assistant", message={"id": "m1", "usage": usage}),
        event(type="assistant", message={"id": "m2", "usage": usage}),
    ]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.usage == Usage(
        input_tokens=4, output_tokens=10, cache_read_tokens=14
    )


def test_stray_lines_are_kept_but_never_parsed_as_events():
    out = ["not json", "", result_line(result="ok")]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.status == "done"
    assert result.transcript == ("not json", result_line(result="ok"))


def test_the_last_result_event_wins():
    out = [
        result_line(subtype="error_max_turns", is_error=True),
        result_line(result="second turn done"),
    ]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.status == "done"


def test_structured_output_is_kept_for_model_stages():
    record = {"outcome": "accept", "risk": "medium"}
    out = [result_line(structured_output=record)]
    result = parse_stream(
        out, model=MODEL, route=Route.PLAN, price_table=PRICES
    )
    assert result.structured_output == record


def test_a_model_missing_from_the_price_table_is_refused():
    with pytest.raises(KeyError):
        parse_stream(
            [result_line()],
            model="claude-unknown-1",
            route=Route.PLAN,
            price_table=PRICES,
        )


# --- env_for ----------------------------------------------------------------

PARENT = {
    "PATH": "/usr/bin",
    "HOME": "/home/runner",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "GITHUB_TOKEN": "ghs_x",
    "ANTHROPIC_BASE_URL": "https://proxy.example",
    "CLAUDE_CODE_RETRY_WATCHDOG": "1",
}


def test_the_plan_route_gets_only_the_plan_token(make_job):
    job = make_job(route=Route.PLAN)
    env = env_for(job, True, {**PARENT, PLAN_CREDENTIAL: "plan-token"})
    assert env[PLAN_CREDENTIAL] == "plan-token"
    assert API_CREDENTIAL not in env


def test_the_api_route_gets_only_the_api_key(make_job):
    env = env_for(make_job(), False, {**PARENT, API_CREDENTIAL: "api-key"})
    assert env[API_CREDENTIAL] == "api-key"
    assert PLAN_CREDENTIAL not in env


@pytest.mark.parametrize(
    ("route", "plan"), [(Route.API, False), (Route.PLAN, True)]
)
def test_the_subprocess_scrub_is_always_on(make_job, route, plan):
    creds = {PLAN_CREDENTIAL: "t"} if plan else {API_CREDENTIAL: "k"}
    env = env_for(make_job(route=route), plan, {**PARENT, **creds})
    assert env[SCRUB] == "1"


@pytest.mark.parametrize(
    ("route", "plan"), [(Route.API, False), (Route.PLAN, True)]
)
def test_both_credentials_in_the_parent_are_refused(make_job, route, plan):
    both = {**PARENT, PLAN_CREDENTIAL: "t", API_CREDENTIAL: "k"}
    with pytest.raises(CredentialError, match="both"):
        env_for(make_job(route=route), plan, both)


@pytest.mark.parametrize(
    ("route", "plan"), [(Route.API, False), (Route.PLAN, True)]
)
def test_a_missing_credential_is_refused(make_job, route, plan):
    wrong = {PLAN_CREDENTIAL: ""} if plan else {PLAN_CREDENTIAL: "t"}
    with pytest.raises(CredentialError, match="not set"):
        env_for(make_job(route=route), plan, {**PARENT, **wrong})


def test_everything_else_in_the_parent_is_dropped(make_job):
    env = env_for(make_job(), False, {**PARENT, API_CREDENTIAL: "k"})
    assert set(env) == {"PATH", "HOME", SCRUB, API_CREDENTIAL}
    assert "CLAUDE_CODE_RETRY_WATCHDOG" not in env


def test_env_for_refuses_a_route_that_disagrees(make_job):
    with pytest.raises(ValueError, match="disagrees"):
        env_for(make_job(route=Route.API), True, {PLAN_CREDENTIAL: "t"})


# --- ClaudeCodeEngine.run with an injected runner ----------------------------


class FakeRunner:
    def __init__(self, stdout="", stderr="", returncode=0, raises=None):
        self.stdout, self.stderr = stdout, stderr
        self.returncode, self.raises = returncode, raises
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(
            argv, self.returncode, self.stdout, self.stderr
        )


def engine(runner, **kwargs):
    env = {"PATH": "/usr/bin", PLAN_CREDENTIAL: "plan-token"}
    args = {"price_table": PRICES, "parent_env": env, "runner": runner}
    args.update(kwargs)
    return ClaudeCodeEngine(**args)


def test_the_default_runner_is_subprocess_run():
    assert ClaudeCodeEngine(price_table=PRICES).runner is subprocess.run


def test_run_feeds_the_prompt_on_stdin_in_the_workspace(make_job):
    job = make_job(route=Route.PLAN)
    runner = FakeRunner(stdout="\n".join(lines("success")))
    result = engine(runner).run(job)
    argv, kwargs = runner.calls[0]
    assert argv[:2] == ["claude", "-p"]
    assert job.spec_text in kwargs["input"]
    assert job.spec_hash in kwargs["input"]
    assert kwargs["cwd"] == job.workspace
    assert kwargs["timeout"] == job.minutes * 60
    assert kwargs["env"][SCRUB] == "1"
    assert result.status == "done"
    assert result.engine == "claude-code"
    assert result.spec_hash == job.spec_hash
    assert result.route is Route.PLAN


def test_the_implement_prompt_names_the_allowed_paths_and_checks(make_job):
    job = make_job(route=Route.PLAN)
    runner = FakeRunner(stdout="\n".join(lines("success")))
    engine(runner).run(job)
    prompt = runner.calls[0][1]["input"]
    assert "- src/billing/totals.py" in prompt
    assert "- uv run pytest" in prompt


def test_a_model_stage_sends_the_job_text_as_the_whole_prompt(make_job):
    job = make_job(route=Route.PLAN)
    runner = FakeRunner(stdout=result_line(structured_output={"a": 1}))
    result = engine(runner, stage="triage", schema={"type": "object"}).run(job)
    argv, kwargs = runner.calls[0]
    assert kwargs["input"] == job.spec_text
    assert "--json-schema" in argv
    assert result.structured_output == {"a": 1}


def test_a_throttle_uses_the_engines_clock(make_job):
    job = make_job(route=Route.PLAN)
    out = [
        result_line(
            is_error=True,
            api_error_status=429,
            result="rate limit hit; resets 2026-11-25T13:30:00Z",
        )
    ]
    runner = FakeRunner(stdout="\n".join(out))
    result = engine(runner, clock=lambda: NOW).run(job)
    assert result.status == "throttled"
    assert result.reset_at == datetime(2026, 11, 25, 13, 30, tzinfo=UTC)


def test_a_run_past_its_minutes_is_stopped(make_job):
    job = make_job(route=Route.PLAN)
    partial = "\n".join(lines("success")[:3])
    timeout = subprocess.TimeoutExpired(["claude"], 1800, output=partial)
    result = engine(FakeRunner(raises=timeout)).run(job)
    assert result.status == "stopped"
    assert result.error_code == "timeout"
    assert result.usage.cache_write_tokens == 9000  # what was spent


def test_a_crash_with_no_output_reports_stderr(make_job):
    job = make_job(route=Route.PLAN)
    runner = FakeRunner(stderr="Error: sandbox unavailable", returncode=1)
    result = engine(runner).run(job)
    assert result.status == "failed"
    assert "sandbox unavailable" in result.reason


def test_run_refuses_both_credentials_before_starting(make_job):
    job = make_job(route=Route.PLAN)
    runner = FakeRunner()
    env = {PLAN_CREDENTIAL: "t", API_CREDENTIAL: "k"}
    with pytest.raises(CredentialError):
        engine(runner, parent_env=env).run(job)
    assert runner.calls == []


def test_the_api_route_runs_bare_with_the_api_key(make_job):
    job = make_job(route=Route.API)
    runner = FakeRunner(stdout="\n".join(lines("success")))
    env = {"PATH": "/usr/bin", API_CREDENTIAL: "api-key"}
    engine(runner, parent_env=env).run(job)
    argv, kwargs = runner.calls[0]
    assert "--bare" in argv
    assert kwargs["env"][API_CREDENTIAL] == "api-key"
