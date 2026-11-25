"""Ledger and in-memory table: reservations are all-or-nothing."""

from decimal import Decimal

import pytest

from changeworks.state.ledger import (
    RUNS_PK,
    SETTLED_PK,
    USD_PK,
    BudgetExceeded,
    Caps,
    Route,
    day_key,
    month_key,
    open_period,
    remaining,
    reserve,
    settle,
)
from changeworks.state.table import (
    IF_ABSENT,
    ConditionFailed,
    Decrement,
    Table,
    TableLike,
)

DAY = "2026-11-25"
MONTH = "2026-11"
D = Decimal


def usd_day(table: Table, day: str = DAY) -> Decimal | None:
    return remaining(table, USD_PK, day_key(day))


def usd_month(table: Table, month: str = MONTH) -> Decimal | None:
    return remaining(table, USD_PK, month_key(month))


def runs_day(table: Table, day: str = DAY) -> Decimal | None:
    return remaining(table, RUNS_PK, day_key(day))


def snapshot(table: Table) -> dict:
    return {k: dict(v) for k, v in table._items.items()}


# --- table -------------------------------------------------------------


def test_table_satisfies_protocol() -> None:
    table: TableLike = Table()
    assert table.get("x", "y") is None


def test_put_and_get_copy_values() -> None:
    table = Table()
    item = {"pk": "A", "sk": "B", "remaining": D(1)}
    table.put(item)
    item["remaining"] = D(99)
    got = table.get("A", "B")
    assert got == {"pk": "A", "sk": "B", "remaining": D(1)}
    got["remaining"] = D(7)
    assert table.get("A", "B")["remaining"] == D(1)


def test_put_if_absent_refuses_existing() -> None:
    table = Table()
    table.put({"pk": "A", "sk": "B", "v": 1}, condition=IF_ABSENT)
    with pytest.raises(ConditionFailed):
        table.put({"pk": "A", "sk": "B", "v": 2}, condition=IF_ABSENT)
    assert table.get("A", "B")["v"] == 1


def test_put_rejects_unknown_condition_float_and_bad_keys() -> None:
    table = Table()
    with pytest.raises(ValueError):
        table.put({"pk": "A", "sk": "B"}, condition="remaining > 0")
    with pytest.raises(TypeError):
        table.put({"pk": "A", "sk": "B", "remaining": 0.1})
    with pytest.raises(ValueError):
        table.put({"pk": "A"})


def test_decrement_refuses_floats() -> None:
    with pytest.raises(TypeError):
        Decrement("A", "B", 0.25)


def test_transact_is_all_or_nothing() -> None:
    table = Table()
    table.put({"pk": "A", "sk": "1", "remaining": D(5)})
    table.put({"pk": "A", "sk": "2", "remaining": D(1)})
    with pytest.raises(ConditionFailed) as info:
        table.transact([Decrement("A", "1", D(2)), Decrement("A", "2", D(2))])
    assert info.value.index == 1
    assert table.get("A", "1")["remaining"] == D(5)
    assert table.get("A", "2")["remaining"] == D(1)


def test_transact_missing_item_fails_even_unconditional() -> None:
    table = Table()
    table.put({"pk": "A", "sk": "1", "remaining": D(5)})
    with pytest.raises(ConditionFailed) as info:
        table.transact(
            [
                Decrement("A", "1", D(1)),
                Decrement("A", "nope", D(-1), conditional=False),
            ]
        )
    assert info.value.index == 1
    assert table.get("A", "1")["remaining"] == D(5)


def test_transact_rejects_empty_and_duplicate_keys() -> None:
    table = Table()
    table.put({"pk": "A", "sk": "1", "remaining": D(5)})
    with pytest.raises(ValueError):
        table.transact([])
    with pytest.raises(ValueError):
        table.transact([Decrement("A", "1", D(1)), Decrement("A", "1", D(1))])


def test_unconditional_decrement_may_go_negative() -> None:
    table = Table()
    table.put({"pk": "A", "sk": "1", "remaining": D(1)})
    table.transact([Decrement("A", "1", D(3), conditional=False)])
    assert table.get("A", "1")["remaining"] == D(-2)


# --- caps and periods --------------------------------------------------


def test_caps_defaults_match_design() -> None:
    caps = Caps()
    assert caps.task_usd == D("0.25")
    assert caps.day_usd == D(2)
    assert caps.month_usd == D(5)
    assert caps.plan_runs_per_day == 40
    assert caps.plan_turns == 40
    assert caps.plan_minutes == 30


def test_open_period_creates_once_and_never_resets() -> None:
    table = Table()
    assert open_period(table, Route.API, "day", DAY) is True
    assert usd_day(table) == D(2)
    reserve(table, Route.API, DAY, MONTH)
    assert open_period(table, Route.API, "day", DAY) is False
    assert usd_day(table) == D("1.75")


def test_open_period_starting_values() -> None:
    table = Table()
    open_period(table, Route.API, "month", MONTH)
    open_period(table, Route.PLAN, "day", DAY)
    assert usd_month(table) == D(5)
    assert runs_day(table) == D(40)


def test_open_period_validates() -> None:
    table = Table()
    with pytest.raises(ValueError):
        open_period(table, Route.PLAN, "month", MONTH)
    with pytest.raises(ValueError):
        open_period(table, Route.API, "day", "2026-13-40")
    with pytest.raises(ValueError):
        open_period(table, Route.API, "week", DAY)  # type: ignore[arg-type]


# --- api route ---------------------------------------------------------


def test_reserve_api_debits_day_and_month_by_task_cap() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    assert res.amount == D("0.25")
    assert res.route is Route.API
    assert usd_day(table) == D("1.75")
    assert usd_month(table) == D("4.75")


def test_reserve_exactly_at_day_limit_succeeds_then_cent_fails() -> None:
    table = Table()
    for _ in range(8):  # 8 x 0.25 = 2.00, the day cap exactly
        reserve(table, Route.API, DAY, MONTH)
    assert usd_day(table) == D(0)
    before = snapshot(table)
    with pytest.raises(BudgetExceeded) as info:
        reserve(table, Route.API, DAY, MONTH, D("0.01"))
    assert info.value.stop == "budget_exceeded"
    assert snapshot(table) == before  # month untouched too


def test_one_cent_over_on_day_writes_nothing() -> None:
    table = Table()
    for _ in range(7):
        reserve(table, Route.API, DAY, MONTH)
    reserve(table, Route.API, DAY, MONTH, D("0.24"))
    assert usd_day(table) == D("0.01")
    before = snapshot(table)
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH, D("0.02"))
    assert snapshot(table) == before
    reserve(table, Route.API, DAY, MONTH, D("0.01"))
    assert usd_day(table) == D(0)


def test_month_cap_blocks_and_leaves_fresh_day_untouched() -> None:
    table = Table()
    days = ["2026-11-01", "2026-11-02", "2026-11-03"]
    for day in days[:2]:
        for _ in range(8):
            reserve(table, Route.API, day, MONTH)
    for _ in range(4):  # 16 + 4 = 20 x 0.25 = 5.00, the month cap
        reserve(table, Route.API, days[2], MONTH)
    assert usd_month(table) == D(0)
    new_day = "2026-11-04"
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, new_day, MONTH, D("0.01"))
    # The day item was opened at its cap, but not debited.
    assert usd_day(table, new_day) == D(2)
    assert usd_month(table) == D(0)


def test_month_one_cent_short_refuses_without_touching_day() -> None:
    table = Table()
    open_period(table, Route.API, "month", MONTH)
    table.transact(
        [Decrement(USD_PK, month_key(MONTH), D("4.76"))]
    )  # month remaining 0.24
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH)
    assert usd_day(table) == D(2)
    assert usd_month(table) == D("0.24")
    reserve(table, Route.API, DAY, MONTH, D("0.24"))
    assert usd_month(table) == D(0)


def test_new_month_starts_fresh() -> None:
    table = Table()
    open_period(table, Route.API, "month", MONTH)
    table.transact([Decrement(USD_PK, month_key(MONTH), D(5))])
    reserve(table, Route.API, "2026-12-01", "2026-12")
    assert usd_month(table, "2026-12") == D("4.75")


def test_amount_above_task_cap_refused_before_any_write() -> None:
    table = Table()
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH, D("0.26"))
    assert snapshot(table) == {}


def test_custom_caps() -> None:
    table = Table()
    caps = Caps(task_usd=D("1"), day_usd=D("1"), month_usd=D("10"))
    reserve(table, Route.API, DAY, MONTH, caps=caps)
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH, D("0.01"), caps=caps)


def test_reserve_validates_inputs() -> None:
    table = Table()
    with pytest.raises(ValueError):
        reserve(table, Route.API, DAY, "2026-12")
    with pytest.raises(ValueError):
        reserve(table, Route.API, "25-11-2026", MONTH)
    with pytest.raises(ValueError):
        reserve(table, Route.API, DAY, MONTH, D(0))
    with pytest.raises(TypeError):
        reserve(table, Route.API, DAY, MONTH, 0.25)  # type: ignore[arg-type]


def test_settle_refunds_difference_on_day_and_month() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    result = settle(table, res, D("0.05"))
    assert result.refunded == D("0.20")
    assert result.overage == D(0)
    assert usd_day(table) == D("1.95")
    assert usd_month(table) == D("4.95")


def test_settle_zero_refunds_everything_and_never_more() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    assert settle(table, res, 0).refunded == D("0.25")
    assert usd_day(table) == D(2)
    assert usd_month(table) == D(5)


def test_settle_is_idempotent() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    settle(table, res, D("0.05"))
    again = settle(table, res, D("0.05"))
    assert again.duplicate is True
    assert again.refunded == D(0)
    assert usd_day(table) == D("1.95")
    assert table.get(SETTLED_PK, res.id)["actual"] == D("0.05")


def test_settle_overrun_debits_overage_unconditionally() -> None:
    table = Table()
    for _ in range(7):
        reserve(table, Route.API, DAY, MONTH)
    res = reserve(table, Route.API, DAY, MONTH)
    result = settle(table, res, D("0.30"))
    assert result.refunded == D(0)
    assert result.overage == D("0.05")
    assert usd_day(table) == D("-0.05")
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH, D("0.01"))


def test_settle_exact_is_a_noop_on_balances() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    result = settle(table, res, D("0.25"))
    assert (result.refunded, result.overage) == (D(0), D(0))
    assert usd_day(table) == D("1.75")


def test_settle_rejects_negative_actual() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH)
    with pytest.raises(ValueError):
        settle(table, res, D("-0.01"))


def test_reservation_id_can_be_given() -> None:
    table = Table()
    res = reserve(table, Route.API, DAY, MONTH, reservation_id="W-1-2-1")
    assert res.id == "W-1-2-1"


# --- plan route --------------------------------------------------------


def test_plan_route_never_touches_usd_items() -> None:
    table = Table()
    res = reserve(table, Route.PLAN, DAY, MONTH)
    assert res.amount == D(1)
    assert res.keys == ((RUNS_PK, day_key(DAY)),)
    assert runs_day(table) == D(39)
    assert usd_day(table) is None
    assert usd_month(table) is None
    settle(table, res, 1)
    assert usd_day(table) is None
    assert usd_month(table) is None


def test_plan_route_ignores_exhausted_usd_caps() -> None:
    table = Table()
    open_period(table, Route.API, "day", DAY)
    open_period(table, Route.API, "month", MONTH)
    table.transact(
        [
            Decrement(USD_PK, day_key(DAY), D(2)),
            Decrement(USD_PK, month_key(MONTH), D(5)),
        ]
    )
    reserve(table, Route.PLAN, DAY, MONTH)
    assert runs_day(table) == D(39)
    assert usd_day(table) == D(0)
    assert usd_month(table) == D(0)


def test_plan_runs_per_day_exactly_40_then_refused() -> None:
    table = Table()
    for _ in range(40):
        reserve(table, Route.PLAN, DAY, MONTH)
    assert runs_day(table) == D(0)
    before = snapshot(table)
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.PLAN, DAY, MONTH)
    assert snapshot(table) == before
    reserve(table, Route.PLAN, "2026-11-26", MONTH)  # a new day


def test_plan_settle_refunds_a_run_that_never_started() -> None:
    table = Table()
    res = reserve(table, Route.PLAN, DAY, MONTH)
    assert settle(table, res, 0).refunded == D(1)
    assert runs_day(table) == D(40)


def test_plan_amount_must_be_one_run() -> None:
    table = Table()
    with pytest.raises(ValueError):
        reserve(table, Route.PLAN, DAY, MONTH, 2)
    reserve(table, Route.PLAN, DAY, MONTH, 1)


def test_api_and_plan_budgets_are_independent() -> None:
    table = Table()
    for _ in range(8):
        reserve(table, Route.API, DAY, MONTH)
    with pytest.raises(BudgetExceeded):
        reserve(table, Route.API, DAY, MONTH)
    reserve(table, Route.PLAN, DAY, MONTH)
    assert runs_day(table) == D(39)
