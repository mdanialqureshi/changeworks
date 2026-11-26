from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_usage_names_add() -> None:
    assert "tally add 2 3" in (ROOT / "docs" / "usage.md").read_text()
