"""The harness engine: core's loop on a provider, API key only (§4).

Models are scripted, or AnthropicModel on recorded responses; no test
reaches the network or runs a check command.
"""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from engines_support import FIXTURES, PRICES

from changeworks.core.harness.config import Settings
from changeworks.core.harness.model import Call, Turn
from changeworks.core.harness.session import read_session
from changeworks.engines.harness import (
    HARNESS_PROTECTED,
    HarnessEngine,
    PlanTokenRefused,
)
from changeworks.providers.anthropic import AnthropicModel, Response
from changeworks.providers.scripted import ScriptedProvider
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage, list_usd

API_ENV = {"PATH": "/usr/bin"}
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
WRITE = Call(
    id="c1", name="write_file", args={"path": "b.txt", "content": "b"}
)


def scripted(*turns):
    return ScriptedProvider(list(turns))


def engine(model, tmp_path, **kwargs):
    args = {"price_table": PRICES, "env": API_ENV, "folder": tmp_path / "log"}
    args.update(kwargs)
    return HarnessEngine(model, **args)


def recorded(name):
    raw = json.loads((FIXTURES / "providers" / f"{name}.json").read_text())
    body = json.dumps(raw["body"]).encode("utf-8")
    return Response(raw["status"], raw["headers"], body)


class Replay:
    """A transport that answers from recorded responses, in order."""

    def __init__(self, *names):
        self.responses = [recorded(name) for name in names]
        self.sent = []

    def __call__(self, url, headers, body, timeout):
        self.sent.append(json.loads(body))
        return self.responses[min(len(self.sent), len(self.responses)) - 1]


def anthropic(transport, **kwargs):
    return AnthropicModel(
        "sk-ant-api03-test",
        transport=transport,
        sleep=lambda s: None,
        clock=lambda: NOW,
        **kwargs,
    )


# --- the plan token is never used --------------------------------------------


def test_a_plan_route_job_is_refused(make_job, tmp_path):
    job = make_job(route=Route.PLAN)
    with pytest.raises(PlanTokenRefused, match="api route only"):
        engine(scripted(Turn(text="done")), tmp_path).run(job)


def test_a_plan_token_without_an_api_key_is_refused(make_job, tmp_path):
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x"}
    with pytest.raises(PlanTokenRefused, match="no API key"):
        engine(scripted(Turn(text="done")), tmp_path, env=env).run(make_job())


def test_a_plan_token_beside_an_api_key_is_refused_too(make_job, tmp_path):
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_API_KEY": "k"}
    with pytest.raises(PlanTokenRefused, match="beside an API key"):
        engine(scripted(Turn(text="done")), tmp_path, env=env).run(make_job())


def test_nothing_runs_when_the_plan_token_is_refused(make_job, tmp_path):
    model = scripted(Turn(text="done"))
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "t"}
    with pytest.raises(PlanTokenRefused):
        engine(model, tmp_path, env=env).run(make_job())
    assert model.requests == []


def test_an_api_key_in_the_env_is_fine(make_job, tmp_path):
    env = {"ANTHROPIC_API_KEY": "k"}
    result = engine(scripted(Turn(text="done")), tmp_path, env=env).run(
        make_job()
    )
    assert result.status == "done"


# --- a scripted run ----------------------------------------------------------


def test_a_scripted_run_works_in_the_jobs_workspace(make_job, tmp_path):
    job = make_job()
    model = scripted(Turn(text="Writing.", calls=[WRITE]), Turn(text="Done."))
    result = engine(model, tmp_path).run(job)
    assert (job.workspace / "b.txt").read_text() == "b"
    assert result.status == "done"
    assert result.engine == "harness"
    assert result.turns == 2
    assert result.final_text == "Done."
    assert result.spec_hash == job.spec_hash
    assert result.usage == Usage() and result.list_usd == 0


def test_the_task_is_the_approved_spec(make_job, tmp_path):
    job = make_job()
    model = scripted(Turn(text="Done."))
    engine(model, tmp_path).run(job)
    task = model.requests[0].messages[0]["content"]
    assert job.spec_text in task and job.spec_hash in task


def test_the_session_log_lives_outside_the_workspace(make_job, tmp_path):
    job = make_job()
    result = engine(scripted(Turn(text="Done.")), tmp_path).run(job)
    log = tmp_path / "log" / "session.jsonl"
    assert result.transcript_path == str(log)
    assert read_session(log)[-1]["kind"] == "run_finished"
    assert list(job.workspace.iterdir()) == []


def test_max_turns_from_the_job_stops_the_run(make_job, tmp_path):
    job = make_job(max_turns=2)
    looping = [
        Turn(
            text="again",
            calls=[
                Call(id=f"c{i}", name="list_files", args={"path": f"d{i}"})
            ],
        )
        for i in range(5)
    ]
    result = engine(scripted(*looping), tmp_path).run(job)
    assert result.status == "stopped"
    assert result.turns == 2
    assert "2 turns" in result.reason


def test_a_script_that_ends_early_is_stopped(make_job, tmp_path):
    model = scripted(Turn(text="Working.", calls=[WRITE]))
    result = engine(model, tmp_path).run(make_job())
    assert result.status == "stopped"
    assert result.error_code == "script_ended"


def test_the_jobs_limits_and_checks_reach_the_harness(make_job, tmp_path):
    job = make_job(max_turns=7, minutes=12)
    settings = engine(scripted(), tmp_path)._settings(job)
    assert settings.budget.max_turns == 7
    assert settings.budget.max_seconds == 720
    assert settings.budget.max_cost_usd == float("inf")
    assert set(job.check_commands) <= set(settings.permissions.allow_commands)
    assert set(HARNESS_PROTECTED) <= set(settings.permissions.protected)


def test_given_settings_are_kept_alongside_the_jobs(make_job, tmp_path):
    base = Settings()
    base.permissions.allow_commands.append("make docs")
    settings = engine(scripted(), tmp_path, settings=base)._settings(
        make_job()
    )
    assert settings.permissions.allow_commands[0] == "make docs"
    assert ".env" in settings.permissions.protected


def test_a_protected_path_is_refused_inside_the_run(make_job, tmp_path):
    job = make_job()
    bad = Call(
        id="c1",
        name="write_file",
        args={"path": ".github/workflows/x.yml", "content": "on: push"},
    )
    model = scripted(Turn(text="", calls=[bad]), Turn(text="Done."))
    engine(model, tmp_path).run(job)
    assert not (job.workspace / ".github").exists()


def test_the_context_budget_drops_to_the_providers_guard(make_job, tmp_path):
    model = anthropic(Replay("success_end_turn"), max_prompt_tokens=100)
    settings = engine(model, tmp_path)._settings(make_job())
    assert settings.context.budget_tokens == 100


def test_the_harness_compacts_or_stops_before_the_guard_refuses(
    make_job, tmp_path
):
    transport = Replay("success_end_turn")
    model = anthropic(transport, max_prompt_tokens=100)
    result = engine(model, tmp_path).run(make_job())
    assert result.status == "stopped"
    assert result.error_code == "context_overflow"
    assert transport.sent == []


def test_a_model_missing_from_the_price_table_is_refused(make_job, tmp_path):
    job = make_job(model="claude-sonnet-5-5")
    with pytest.raises(KeyError, match="no price"):
        engine(scripted(Turn(text="Done.")), tmp_path).run(job)


# --- on the Claude API (recorded) --------------------------------------------


def test_usage_and_list_cost_come_from_the_provider(make_job, tmp_path):
    transport = Replay("success_tool_use", "success_end_turn")
    model = anthropic(transport)
    result = engine(model, tmp_path).run(make_job())
    assert result.status == "done"
    assert result.usage == Usage(
        input_tokens=412 + 180,
        output_tokens=96 + 40,
        cache_read_tokens=2150,
        cache_write_tokens=2150,
    )
    assert result.list_usd == list_usd(
        result.usage, PRICES, "claude-haiku-5-5"
    )


def test_usage_counts_only_this_run_on_a_reused_model(make_job, tmp_path):
    model = anthropic(Replay("success_end_turn"))
    engine(model, tmp_path).run(make_job())
    second = engine(model, tmp_path / "two").run(make_job())
    assert second.usage == Usage(
        input_tokens=180, output_tokens=40, cache_read_tokens=2150
    )


def test_the_usd_cap_stops_the_next_call(make_job, tmp_path):
    transport = Replay("success_tool_use")  # it keeps asking for a tool
    job = make_job(usd_cap=Decimal("0.000001"))
    result = engine(anthropic(transport), tmp_path).run(job)
    assert result.status == "budget_exceeded"
    assert result.error_code == "usd_cap"
    assert len(transport.sent) == 1
    assert result.list_usd >= job.usd_cap


def test_under_the_cap_the_run_goes_on(make_job, tmp_path):
    transport = Replay("success_tool_use", "success_end_turn")
    job = make_job(usd_cap=Decimal("0.25"))
    result = engine(anthropic(transport), tmp_path).run(job)
    assert result.status == "done"
    assert len(transport.sent) == 2


def test_a_429_is_throttled_with_its_reset(make_job, tmp_path):
    model = anthropic(Replay("rate_limit_429"))
    result = engine(model, tmp_path).run(make_job())
    assert result.status == "throttled"
    assert result.reset_at == datetime(2026, 11, 25, 12, 0, 30, tzinfo=UTC)
    assert result.error_code == "rate_limit_error"


@pytest.mark.parametrize(
    ("fixture", "status"),
    [
        ("spend_limit_400", "budget_exceeded"),
        ("credit_low_400", "monthly_budget"),
        ("overloaded_529", "failed"),
    ],
)
def test_provider_errors_map_to_run_stops(make_job, tmp_path, fixture, status):
    model = anthropic(Replay(fixture))
    result = engine(model, tmp_path).run(make_job())
    assert result.status == status
    assert result.reset_at is None


def test_a_provider_stop_is_logged(make_job, tmp_path):
    engine(anthropic(Replay("credit_low_400")), tmp_path).run(make_job())
    events = read_session(tmp_path / "log" / "session.jsonl")
    assert events[-1]["kind"] == "engine_stopped"
    assert events[-1]["status"] == "monthly_budget"
