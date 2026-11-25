import pytest

from changeworks.core.stats import fmt_rate, wilson


def test_wilson_interval_matches_hand_checked_values():
    assert wilson(0, 0) == (0.0, 1.0)
    low, high = wilson(13, 16)
    assert (low, high) == (
        pytest.approx(0.570, abs=0.001),
        pytest.approx(0.934, abs=0.001),
    )


def test_rates_print_like_months_2_and_3():
    assert fmt_rate(13, 16) == "13/16 (95% CI 57%–93%)"
    assert fmt_rate(8, 8) == "8/8 (95% CI 68%–100%)"
    assert fmt_rate(0, 8) == "0/8 (95% CI 0%–32%)"
