"""What every handler shares: env, parameters, secrets, metrics, helpers."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from decimal import Decimal

import boto3
import pytest
from lambdakit import PREFIX, REGION, FakeSSM, params
from moto import mock_aws

from changeworks.lambdas import common
from changeworks.lambdas.common import (
    METRICS,
    SECRET_READERS,
    ConfigError,
    NeedModel,
    Params,
    SecretRefused,
    Secrets,
)
from changeworks.pipeline.asl import ROLES
from changeworks.state.table import Table

NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)


# --- environment ---------------------------------------------------------------


def test_require_fails_closed() -> None:
    assert common.require("TABLE", {"TABLE": "t"}) == "t"
    for env in ({}, {"TABLE": ""}):
        with pytest.raises(ConfigError, match="TABLE is not set"):
            common.require("TABLE", env)


def test_every_function_has_a_handler_and_a_pure_entry() -> None:
    names = list(ROLES) + ["ingress", "holdout", "monitor"]
    for name in names:
        module = importlib.import_module(f"changeworks.lambdas.{name}")
        assert callable(module.handler), name
        assert callable(module.run), name


def test_secret_readers_match_the_stack() -> None:
    stack = pytest.importorskip("infra.stack")
    assert {k: tuple(v) for k, v in stack.SECRET_READERS.items()} == (
        SECRET_READERS
    )


def test_handlers_fail_closed_without_their_environment(monkeypatch) -> None:
    from changeworks.lambdas import intake, ledger

    monkeypatch.delenv("TABLE", raising=False)
    monkeypatch.delenv("PARAMS", raising=False)
    monkeypatch.setattr(common, "_clients", {"ssm": FakeSSM()})
    item = {"repo_id": 501, "issue": 7, "execution": "W-501-7-1"}
    event = {"stage": "intake", "item": item, "asked": 0}
    with pytest.raises(ConfigError):
        intake.handler(event, None)
    with pytest.raises(ConfigError):
        ledger.handler({**event, "stage": "reserve"}, None)


# --- parameters ----------------------------------------------------------------


def test_params_are_cached_for_the_ttl() -> None:
    ssm = FakeSSM({f"{PREFIX}/pause": "false"})
    clock = [100.0]
    p = Params(ssm, PREFIX, ttl=10, clock=lambda: clock[0])
    assert p.get("pause") == "false"
    ssm.values[f"{PREFIX}/pause"] = "true"
    clock[0] = 109.9
    assert p.get("pause") == "false"
    clock[0] = 110.0
    assert p.get("pause") == "true"
    assert len(ssm.reads) == 2
    assert all(decrypt is False for _, decrypt in ssm.reads)


def test_missing_parameter_is_none_and_errors_are_config_errors() -> None:
    p = params()
    assert p.get("caps") is None
    assert p.json("caps", {"x": 1}) == {"x": 1}
    p.ssm.fail = RuntimeError("AccessDenied: secret stuff")
    p._cache.clear()
    with pytest.raises(ConfigError) as caught:
        p.get("caps")
    assert "secret stuff" not in str(caught.value)
    assert "RuntimeError" in str(caught.value)


def test_unreadable_pause_is_paused() -> None:
    p = params(pause=None)
    assert common.killswitch(p).is_paused()
    p = params(pause="false")
    assert not common.killswitch(p).is_paused()
    p.ssm.fail = RuntimeError("throttled")
    p._cache.clear()
    assert common.killswitch(p).is_paused()


def test_json_params_use_decimals_and_check_shapes() -> None:
    p = params(models={"route": "api", "prices": {"x": 0.25}})
    assert p.models()["prices"]["x"] == Decimal("0.25")
    assert params(approvers=[" alice ", "", "bob"]).approvers() == [
        "alice",
        "bob",
    ]
    bad = params()
    bad.ssm.values[f"{PREFIX}/approvers"] = '{"alice": true}'
    with pytest.raises(ConfigError, match="approvers"):
        bad.approvers()
    bad.ssm.values[f"{PREFIX}/models"] = "not json"
    with pytest.raises(ConfigError, match="not JSON"):
        bad.models()


# --- secrets ---------------------------------------------------------------------


def test_secrets_only_for_their_role_and_never_shown() -> None:
    ssm = FakeSSM({f"{PREFIX}/secret/app-key": "VALUE-123"})
    s = Secrets(ssm, PREFIX, "spec")
    assert s.get("app-key") == "VALUE-123"
    assert ssm.reads == [(f"{PREFIX}/secret/app-key", True)]
    assert "VALUE-123" not in repr(s)
    with pytest.raises(SecretRefused):
        s.get("api-key")
    with pytest.raises(SecretRefused):
        Secrets(ssm, PREFIX, "store").get("app-key")
    with pytest.raises(SecretRefused):
        Secrets(ssm, PREFIX, "holdout").get("app-key")
    with pytest.raises(ConfigError, match="not set"):
        Secrets(FakeSSM(), PREFIX, "spec").get("app-key")
    assert Secrets(FakeSSM(), PREFIX, "dispatch").optional("api-key") is None


def test_secure_string_through_moto_ssm(monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ssm = boto3.client("ssm", region_name=REGION)
        ssm.put_parameter(
            Name=f"{PREFIX}/secret/webhook-secret",
            Value="hook-secret",
            Type="SecureString",
        )
        ssm.put_parameter(Name=f"{PREFIX}/pause", Value="false", Type="String")
        s = Secrets(ssm, PREFIX, "ingress")
        assert s.get("webhook-secret") == "hook-secret"
        p = Params(ssm, PREFIX)
        assert p.get("pause") == "false"
        assert p.get("caps") is None
        assert not common.killswitch(p).is_paused()


def test_app_credentials_and_github_client_need_the_item_keys() -> None:
    secret = json.dumps({"app_id": 42, "private_key": "-----BEGIN"})
    assert common.app_credentials(secret) == ("42", b"-----BEGIN")
    for bad in ("pem only", "[]", json.dumps({"app_id": 1})):
        with pytest.raises(ConfigError) as caught:
            common.app_credentials(bad)
        assert "pem only" not in str(caught.value)
    s = Secrets(FakeSSM({f"{PREFIX}/secret/app-key": secret}), PREFIX, "spec")
    with pytest.raises(ConfigError, match="installation"):
        common.github({"repo_id": 1, "repo": "a/b"}, s)
    with pytest.raises(ConfigError, match="repo_id"):
        common.github({"repo": "a/b", "installation": 3}, s)
    client = common.github(
        {"repo_id": 1, "repo": "a/b", "installation": 3},
        s,
        transport=lambda *a: None,
    )
    assert client.repo == "a/b"


# --- table helpers -------------------------------------------------------------


def test_think_sk_and_stored_model() -> None:
    assert common.think_sk("triage", {"asked": 0}) == "TRIAGE#0"
    assert common.think_sk("draft", {"drafts": 2}) == "DRAFT#2"
    for bad in (None, -1, True, "1"):
        with pytest.raises(ValueError):
            common.think_sk("draft", {"drafts": bad})
    table = Table()
    call = common.stored_model(table, "RUN#W-1-2-3", "TRIAGE#0", lambda: NOW)
    with pytest.raises(NeedModel):
        call("the prompt", '{"type":"object"}')
    stored = table.get("RUN#W-1-2-3", "TRIAGE#0")
    assert stored["prompt"] == "the prompt"
    assert stored["schema"] == '{"type":"object"}'
    assert stored["prompt_sha256"] == common.sha256("the prompt")
    table.put({**stored, "raw": '{"verdict":"accept"}'})
    assert call("the prompt", "{}") == '{"verdict":"accept"}'


def test_dynamo_safe_and_plain() -> None:
    value = {"a": 0.5, "b": [1.25, True, None], "c": {"d": 2}}
    safe = common.dynamo_safe(value)
    assert safe == {
        "a": Decimal("0.5"),
        "b": [Decimal("1.25"), True, None],
        "c": {"d": 2},
    }
    assert common.plain({"x": Decimal(3), "y": [Decimal("0.10")]}) == {
        "x": 3,
        "y": ["0.10"],
    }


# --- metrics and logs ------------------------------------------------------------


def test_emit_writes_one_emf_line() -> None:
    lines: list[str] = []
    line = common.emit(
        {"RunsStarted": 1, "ListCostUsd": Decimal("0.041")},
        out=lines.append,
        now=lambda: 1_764_064_800.0,
    )
    assert lines == [line]
    data = json.loads(line)
    meta = data["_aws"]["CloudWatchMetrics"][0]
    assert data["_aws"]["Timestamp"] == 1_764_064_800_000
    assert meta["Namespace"] == "Changeworks"
    assert meta["Dimensions"] == [[]]
    assert {m["Name"] for m in meta["Metrics"]} == {
        "RunsStarted",
        "ListCostUsd",
    }
    assert data["RunsStarted"] == 1.0
    assert data["ListCostUsd"] == 0.041
    assert common.emit({}, out=lines.append) is None
    with pytest.raises(ValueError, match="unknown metrics"):
        common.emit({"Secrets": 1}, out=lines.append)


def test_the_ten_metrics_of_the_design() -> None:
    # §2.7's ten, then the escape monitor's two alarm metrics
    assert list(METRICS)[:10] == [
        "RunsStarted",
        "Merged",
        "NeedsHuman",
        "Failed",
        "Throttled",
        "ListCostUsd",
        "OutputTokens",
        "CacheReadRatio",
        "JobMinutes",
        "VerifyFailures",
    ]
    assert list(METRICS)[10:] == ["ApprovalsWaiting", "AutonomyRevoked"]


def test_stage_keys_carry_no_payload() -> None:
    event = {
        "stage": "implement",
        "item": {"execution": "W-1-2-3", "repo": "a/b"},
        "round": 0,
        "attempt": 1,
        "task_token": "secret-token",
        "callback": {"record": {"patch": "diff"}},
    }
    keys = common.stage_keys(event)
    assert keys == {
        "stage": "implement",
        "execution": "W-1-2-3",
        "round": 0,
        "attempt": 1,
    }


def test_a_handler_end_to_end_on_moto(monkeypatch) -> None:
    from lambdakit import create_table

    from changeworks.lambdas import ledger, review

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("TABLE", "changeworks")
    monkeypatch.setenv("PARAMS", PREFIX)
    monkeypatch.setattr(common, "_clients", {})
    with mock_aws():
        create_table(boto3.client("dynamodb", region_name=REGION))
        ssm = boto3.client("ssm", region_name=REGION)
        ssm.put_parameter(Name=f"{PREFIX}/pause", Value="false", Type="String")
        item = {"repo_id": 501, "issue": 7, "execution": "W-501-7-1"}
        event = {
            "stage": "reserve",
            "item": item,
            "round": 0,
            "attempt": 1,
            "asked": 0,
            "drafts": 0,
        }
        assert ledger.handler(event, None) == {
            "outcome": "ok",
            "route": "plan",
        }
        reviewed = review.handler({**event, "stage": "review"}, None)
        assert reviewed == {
            "outcome": "needs_human",
            "reason": "invalid_review",
        }
        json.dumps(reviewed)  # the runtime can serialise it
