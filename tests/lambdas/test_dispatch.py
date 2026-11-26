"""Dispatch: a nonce and a workflow_dispatch, or the API call itself."""

from __future__ import annotations

import json
from typing import Any

import pytest
from lambdakit import NONCE, TOKEN, FakeSfn, params

from changeworks.core.harness.model import Call, Request, Turn
from changeworks.jobs import NONCE_RE
from changeworks.jobs.report import ThinkCallback
from changeworks.lambdas import common, dispatch
from changeworks.providers.anthropic import ProviderError, Response
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import (
    EXECUTION,
    ITEM,
    NOW,
    RUN,
    FakeGitHub,
    seed_accepted,
)

SCHEMA = json.dumps(
    {"type": "object", "properties": {"v": {"type": "string"}}}
)


class DispatchingGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.dispatched: list[tuple[str, str, dict[str, str]]] = []

    def dispatch_workflow(
        self, workflow: str, ref: str, inputs: dict[str, str]
    ) -> None:
        self._log("dispatch_workflow", workflow, ref)
        self.dispatched.append((workflow, ref, dict(inputs)))


class FakeModel:
    def __init__(self, turn: Turn | Exception) -> None:
        self.turn = turn
        self.seen: list[Request] = []
        self.requests = 0
        self.usage = _Usage()

    def complete(self, request: Request) -> Turn:
        self.seen.append(request)
        self.requests += 1
        if isinstance(self.turn, Exception):
            raise self.turn
        return self.turn


class _Usage:
    def model_dump(self) -> dict[str, int]:
        return {"input_tokens": 10, "output_tokens": 5}


def event(stage: str, **extra: Any) -> dict[str, Any]:
    return {
        "stage": stage,
        "item": dict(ITEM, installation=99),
        "round": 0,
        "attempt": 1,
        "asked": 0,
        "drafts": 0,
        "task_token": TOKEN,
        **extra,
    }


def run(table, ev, *, p=None, gh=None, sfn=None, model=None, key="sk-ant-x"):
    gh = gh or DispatchingGitHub()
    sfn = sfn or FakeSfn()
    result = dispatch.run(
        ev,
        table=table,
        gh=lambda: gh,
        sfn=sfn,
        params=p or params(),
        api_key=lambda: key,
        model=(lambda k, n: model) if model else None,
        now=lambda: NOW,
        clock=lambda: 1_000_000.0,
        mint=lambda: NONCE,
    )
    return result, gh, sfn


def ask(table: TableLike, sk: str = "TRIAGE#0") -> None:
    table.put(
        {"pk": RUN, "sk": sk, "prompt": "Triage this.", "schema": SCHEMA}
    )


def test_plan_route_think_dispatches_with_a_hashed_nonce(
    any_table: TableLike,
) -> None:
    result, gh, sfn = run(any_table, event("triage"))
    assert result == {"dispatched": "actions", "stage": "think"}
    [(workflow, ref, inputs)] = gh.dispatched
    assert workflow == "changeworks.yml"
    assert ref == "main"
    assert inputs == {
        "stage": "think",
        "item": EXECUTION,
        "task_token": TOKEN,
        "nonce": NONCE,
    }
    held = any_table.get(f"HOLDOUT#{EXECUTION}", dispatch.nonce_sk(NONCE))
    assert held["stage"] == "think"
    assert held["think_sk"] == "TRIAGE#0"
    assert held["ttl"] == 1_000_000 + dispatch.NONCE_TTL_S
    assert NONCE not in json.dumps(held, default=str)
    marker = any_table.get(RUN, f"DISPATCHED#{common.sha256(TOKEN)}")
    assert TOKEN not in json.dumps(marker, default=str)
    assert sfn.success == []
    assert TOKEN not in json.dumps(result)


def test_a_retry_with_the_same_token_starts_nothing() -> None:
    table = Table()
    _, gh, _ = run(table, event("implement"))
    result, gh2, _ = run(table, event("implement"))
    assert result == {"dispatched": "already"}
    assert gh2.dispatched == []
    assert len(gh.dispatched) == 1


def test_verify_records_the_base_now() -> None:
    table = Table()
    seed_accepted(table)
    gh = DispatchingGitHub()
    gh.branches["main"] = "d" * 40
    run(table, event("verify", round=1), gh=gh)
    held = table.get(f"HOLDOUT#{EXECUTION}", dispatch.nonce_sk(NONCE))
    assert held["stage"] == "verify"
    assert held["base_sha"] == "d" * 40
    assert (held["attempt"], held["round"]) == (1, 1)
    assert gh.dispatched[0][2]["stage"] == "verify"
    assert held.get("think_sk") is None


def test_paused_dispatch_answers_paused() -> None:
    table = Table()
    result, gh, sfn = run(table, event("implement"), p=params(pause="true"))
    assert result == {"dispatched": "paused"}
    assert sfn.success == [(TOKEN, {"outcome": "paused"})]
    assert gh.dispatched == []


def test_minted_nonces_fit_the_jobs_rule() -> None:
    table = Table()
    gh = DispatchingGitHub()
    dispatch.run(
        event("implement"),
        table=table,
        gh=lambda: gh,
        sfn=FakeSfn(),
        params=params(),
        api_key=lambda: None,
    )
    assert NONCE_RE.fullmatch(gh.dispatched[0][2]["nonce"])


def test_unknown_stage_or_missing_token_is_an_error() -> None:
    with pytest.raises(ValueError):
        run(Table(), event("review"))
    with pytest.raises(ValueError):
        run(Table(), event("implement", task_token=None))


# --- api route ---------------------------------------------------------------------


API = {"route": "api", "default": "claude-haiku-5-5"}


def test_api_route_think_calls_the_model_and_calls_back() -> None:
    table = Table()
    ask(table)
    model = FakeModel(
        Turn(calls=[Call(id="1", name="answer", args={"v": "x"})])
    )
    result, gh, sfn = run(
        table, event("triage"), p=params(models=API), model=model
    )
    assert result == {"dispatched": "api", "result": "ok"}
    assert gh.dispatched == []
    [(token, output)] = sfn.success
    assert token == TOKEN
    parsed = ThinkCallback.model_validate(output)
    assert parsed.record.raw == '{"v":"x"}'
    assert parsed.item == EXECUTION
    assert parsed.engine == "api"
    [request] = model.seen
    assert request.tools[0]["parameters"] == json.loads(SCHEMA)
    assert request.messages == [{"role": "user", "content": "Triage this."}]


def test_api_route_implement_still_goes_to_actions() -> None:
    table = Table()
    result, gh, _ = run(table, event("implement"), p=params(models=API))
    assert result["dispatched"] == "actions"
    assert len(gh.dispatched) == 1


@pytest.mark.parametrize(
    ("model", "key", "asked", "error"),
    [
        (FakeModel(Turn(text="no tool")), "k", True, "no_output"),
        (
            FakeModel(ProviderError("x", stop="throttled", code="rate")),
            "k",
            True,
            "throttled",
        ),
        (FakeModel(Turn()), None, True, "no_api_key"),
        (FakeModel(Turn()), "k", False, "no_prompt"),
    ],
)
def test_api_route_failures_fail_the_task(model, key, asked, error) -> None:
    table = Table()
    if asked:
        ask(table, "DRAFT#0")
    result, _, sfn = run(
        table, event("draft"), p=params(models=API), model=model, key=key
    )
    assert result["result"] == error
    [(token, code, cause)] = sfn.failure
    assert token == TOKEN
    assert code == f"changeworks.think.{error}"
    assert "Triage this." not in cause


def test_forced_tool_model_sets_tool_choice() -> None:
    sent: list[dict[str, Any]] = []

    def transport(url, headers, body, timeout):
        sent.append(json.loads(body))
        reply = {
            "content": [
                {"type": "tool_use", "id": "t1", "name": "answer", "input": {}}
            ],
            "usage": {"input_tokens": 3, "output_tokens": 2},
            "stop_reason": "tool_use",
        }
        return Response(200, {}, json.dumps(reply).encode())

    model = dispatch.ForcedToolModel("sk-ant-api-x", transport=transport)
    turn = model.complete(
        Request(
            system="s",
            tools=[{"name": "answer", "parameters": {"type": "object"}}],
            messages=[{"role": "user", "content": "p"}],
        )
    )
    assert sent[0]["tool_choice"] == {"type": "tool", "name": "answer"}
    assert turn.calls[0].name == "answer"
    assert sent[0]["model"] == "claude-haiku-5-5"
