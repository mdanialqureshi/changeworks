from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_no_sum_command_left() -> None:
    assert "tally sum" not in (ROOT / "docs" / "usage.md").read_text()
