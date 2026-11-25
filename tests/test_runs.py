"""Run records carry §2.5's labels; list_usd comes from the price table."""

from decimal import Decimal

import pytest

from changeworks.state.ledger import Route
from changeworks.state.runs import (
    RunRecord,
    Usage,
    billing_mode_for,
    list_usd,
)

D = Decimal
# Made-up prices for tests (USD per million tokens); not real list prices.
PRICES = {
    "as_of": "2026-11-24",
    "models": {
        "model-a": {
            "input": "1",
            "output": "5",
            "cache_read": "0.10",
            "cache_write": "1.25",
        },
        "model-b": {"input": 3, "output": 15, "cache_read": "0.3"},
    },
}
USAGE = Usage(
    input_tokens=100_000,
    output_tokens=25_000,
    cache_read_tokens=900_000,
)


def record(**overrides: object) -> RunRecord:
    args: dict[str, object] = {
        "run_id": "W-1-2-1#implement#1",
        "stage": "implement",
        "engine": "harness",
        "model": "model-a",
        "provider": "anthropic",
        "billing_mode": "api",
        "usage": USAGE,
        "price_table": PRICES,
    }
    args.update(overrides)
    return RunRecord.from_usage(**args)  # type: ignore[arg-type]


def test_list_usd_from_price_table() -> None:
    # 0.1 * 1 + 0.025 * 5 + 0.9 * 0.10 = 0.1 + 0.125 + 0.09
    assert list_usd(USAGE, PRICES, "model-a") == D("0.315")


def test_list_usd_cache_write() -> None:
    usage = Usage(cache_write_tokens=1_000_000)
    assert list_usd(usage, PRICES, "model-a") == D("1.25")


def test_list_usd_refuses_to_guess_cache_write_price() -> None:
    with pytest.raises(KeyError):
        list_usd(Usage(cache_write_tokens=1), PRICES, "model-b")
    # Without cache writes the model prices fine.
    assert list_usd(USAGE, PRICES, "model-b") == D("0.945")


def test_list_usd_unknown_model() -> None:
    with pytest.raises(KeyError):
        list_usd(USAGE, PRICES, "model-z")


def test_list_usd_rounds_to_micro_dollars() -> None:
    usage = Usage(input_tokens=1)
    assert list_usd(usage, PRICES, "model-a") == D("0.000001")
    assert list_usd(Usage(), PRICES, "model-a") == D(0)


def test_list_usd_refuses_float_prices() -> None:
    table = {"models": {"m": {"input": 1.0, "output": 1, "cache_read": 0}}}
    with pytest.raises(TypeError):
        list_usd(USAGE, table, "m")


def test_usage_rejects_negative_tokens() -> None:
    with pytest.raises(ValueError):
        Usage(input_tokens=-1)


def test_subscription_paid_is_zero_list_is_priced() -> None:
    rec = record(
        engine="claude-code",
        provider="claude-plan",
        billing_mode="subscription",
    )
    assert rec.paid_usd == D(0)
    assert rec.list_usd == D("0.315")
    assert rec.price_table_as_of == "2026-11-24"


def test_subscription_refuses_nonzero_paid() -> None:
    with pytest.raises(ValueError):
        record(billing_mode="subscription", paid_usd="0.01")
    with pytest.raises(ValueError):
        RunRecord(
            run_id="r",
            stage="s",
            engine="claude-code",
            model="model-a",
            provider="claude-plan",
            billing_mode="subscription",
            usage=USAGE,
            paid_usd=D("0.315"),
            list_usd=D("0.315"),
        )


def test_api_paid_defaults_to_list() -> None:
    rec = record()
    assert rec.paid_usd == rec.list_usd == D("0.315")


def test_api_paid_can_be_zero_inside_included_credits() -> None:
    rec = record(paid_usd=0)
    assert rec.paid_usd == D(0)
    assert rec.list_usd == D("0.315")


def test_labels_are_required_and_typed() -> None:
    with pytest.raises(ValueError):
        record(billing_mode="plan")
    with pytest.raises(ValueError):
        record(engine="")
    with pytest.raises(ValueError):
        record(paid_usd="-1")


def test_record_round_trips_through_json() -> None:
    rec = record()
    again = RunRecord.model_validate_json(rec.model_dump_json())
    assert again == rec
    dumped = rec.model_dump()
    for label in (
        "engine",
        "model",
        "provider",
        "billing_mode",
        "usage",
        "paid_usd",
        "list_usd",
    ):
        assert label in dumped


def test_billing_mode_for_route() -> None:
    assert billing_mode_for(Route.PLAN) == "subscription"
    assert billing_mode_for(Route.API) == "api"
    assert billing_mode_for("plan") == "subscription"  # type: ignore[arg-type]
