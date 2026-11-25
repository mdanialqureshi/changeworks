"""Day 27: `factory autonomy`, and `ship` deciding with the level's row.

W-01 is the reviewed item of test_factory_cli.py, at medium risk. The
table here lets medium ship on evidence (`person = ["high"]`) and
`[autonomy] earn = 2`: until two merges nobody regretted, the level puts
medium back under a person. The merges of other items are events written
into the history by hand, as the history would hold them.
"""

from test_factory_cli import make_reviewed, practice

from changeworks.core.factory.cli import HISTORY, main
from changeworks.core.factory.history import Event, record

TABLE = '{ name = "ship", by = "code", person = ["medium", "high"] }'
MINE = '{ name = "ship", by = "code", person = ["high"] }'


def make_earning(tmp_path, monkeypatch, capsys, earn: int = 2) -> str:
    """W-01 reviewed at medium risk under a table that lets medium ship."""
    before = make_reviewed(tmp_path, monkeypatch, capsys, risk="medium")
    path = tmp_path / "factory.toml"
    text = path.read_text().replace(TABLE, MINE)
    path.write_text(text + f"\n[autonomy]\nearn = {earn}\n")
    return before


def happened(item: str, stage: str, outcome: str) -> None:
    record(HISTORY, Event(at=1, item=item, request="REQ-09", stage=stage,
                          outcome=outcome, by="Ana"))  # fmt: skip


def test_medium_waits_for_a_person_until_the_level_is_earned(
    tmp_path, monkeypatch, capsys
):
    before = make_earning(tmp_path, monkeypatch, capsys)
    assert main(["ship", "W-01"]) == 3
    out = capsys.readouterr().out
    assert (
        "autonomy: level 1, 0 of 2 merges since a regret: medium put back "
        "under a person\n"
        "release: wait: medium risk: a person decides this release\n"
    ) in out
    assert practice(tmp_path, "rev-parse", "main") == before
    happened("W-08", "ship", "merged")
    happened("W-09", "ship", "merged")
    assert main(["ship", "W-01"]) == 0
    out = capsys.readouterr().out
    assert (
        "autonomy: level 2, 2 of 2 merges since a regret\n"
        "release: merge: medium risk: green evidence is enough\n"
    ) in out
    assert practice(tmp_path, "rev-parse", "main") != before


def test_a_regret_puts_medium_back_under_a_person(
    tmp_path, monkeypatch, capsys
):
    before = make_earning(tmp_path, monkeypatch, capsys)
    happened("W-08", "ship", "merged")
    happened("W-09", "ship", "merged")
    happened("W-08", "regret", "regretted for S-01")
    assert main(["ship", "W-01"]) == 3
    assert "autonomy: level 1, 0 of 2 merges since a regret" in (
        capsys.readouterr().out
    )
    assert practice(tmp_path, "rev-parse", "main") == before


def test_autonomy_says_the_level_the_count_and_who_decides_each_risk(
    tmp_path, monkeypatch, capsys
):
    make_earning(tmp_path, monkeypatch, capsys)
    happened("W-08", "ship", "merged")
    happened("W-08", "regret", "regretted for S-01")
    happened("W-09", "ship", "merged")
    assert main(["autonomy"]) == 0
    assert capsys.readouterr().out == (
        "autonomy: level 1 of 2\n"
        "merges since the last regret: 1 (level 2 needs 2:\n"
        "  `earn` in [autonomy] of factory.toml)\n"
        "last regret: W-08, regretted for S-01, by Ana\n"
        "a release now, by risk:\n"
        "  low     green evidence is enough\n"
        "  medium  a person decides (level 1 has not earned it)\n"
        "  high    a person decides (the stage table)\n"
        "earned at level 2: low, medium; high never is\n"
        "counted from history/runs.jsonl: a file nobody signs\n"
    )


def test_without_autonomy_the_table_decides_alone_and_ship_says_nothing(
    tmp_path, monkeypatch, capsys
):
    make_reviewed(tmp_path, monkeypatch, capsys, risk="medium")
    assert main(["autonomy"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(
        "autonomy: no [autonomy] earn in factory.toml: the stage table "
        "decides alone\n"
    )
    assert "  medium  a person decides (the stage table)\n" in out
    assert main(["ship", "W-01"]) == 3
    assert "autonomy:" not in capsys.readouterr().out


def test_an_earn_below_zero_is_refused_before_anything_ships(
    tmp_path, monkeypatch, capsys
):
    before = make_earning(tmp_path, monkeypatch, capsys, earn=-1)
    assert main(["ship", "W-01"]) == 1
    assert "autonomy.earn" in capsys.readouterr().err
    assert practice(tmp_path, "rev-parse", "main") == before
