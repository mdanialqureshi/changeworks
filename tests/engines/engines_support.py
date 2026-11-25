"""Constants shared by the engine tests (imported as a module)."""

from pathlib import Path

FIXTURES = Path(__file__).parent.parent / "fixtures"
SPEC = (
    "End state: total() of an invoice with no lines is Decimal('0').\n"
    "Evidence: a new test in tests/test_totals.py fails on base.\n"
    "Constraints: change only src/billing/totals.py and its test.\n"
    "Stop rule: stop after the checks pass.\n"
)
# Made-up prices for tests (USD per million tokens); not checked list prices.
PRICES = {
    "as_of": "2026-11-24",
    "models": {
        "claude-haiku-5-5": {
            "input": "0.10",
            "output": "0.50",
            "cache_read": "0.01",
            "cache_write": "0.125",
        }
    },
}
