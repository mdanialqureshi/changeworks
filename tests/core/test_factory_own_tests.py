"""Day 28: `factory own-tests`, the tests pytest finds that the kit did
not give, run. A small project: one test file, and a kit whose list of
given test ids names one of its tests."""

from test_factory_cli import make_factory

from changeworks.core.factory.cli import main

TESTS = """\
import pytest


def test_given_by_the_kit():
    assert True


def test_mine_one():
    assert 1 + 1 == 2


@pytest.mark.parametrize("n", [1, 2])
def test_mine_two(n):
    assert n > 0


def test_mine_three():
    assert "a".upper() == "A"
"""
GIVEN = "tests/test_a.py::test_given_by_the_kit\n"


def make_project(tmp_path, monkeypatch, tests: str = TESTS) -> None:
    make_factory(tmp_path, monkeypatch)
    (tmp_path / "kit/given").mkdir()
    (tmp_path / "kit/given/test-ids.txt").write_text(GIVEN)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text(tests)


def test_the_tests_the_kit_did_not_give_are_listed_and_run(
    tmp_path, monkeypatch, capsys
):
    make_project(tmp_path, monkeypatch)
    assert main(["own-tests"]) == 0
    assert capsys.readouterr().out == (
        "collected: 5 tests; given by the kit: 1 (test-ids.txt); yours: 4\n"
        "  PASSED tests/test_a.py::test_mine_one\n"
        "  PASSED tests/test_a.py::test_mine_two[1]\n"
        "  PASSED tests/test_a.py::test_mine_two[2]\n"
        "  PASSED tests/test_a.py::test_mine_three\n"
        "own tests: 4 of 4 pass (the gate row needs at least 3, all "
        "passing)\n"
    )


def test_a_failing_test_of_yours_fails_the_command(
    tmp_path, monkeypatch, capsys
):
    make_project(tmp_path, monkeypatch, TESTS.replace("== 2", "== 3"))
    assert main(["own-tests"]) == 1
    out = capsys.readouterr().out
    assert "  FAILED tests/test_a.py::test_mine_one\n" in out
    assert "own tests: 3 of 4 pass" in out


def test_fewer_than_three_is_not_enough(tmp_path, monkeypatch, capsys):
    two = TESTS.split("\n\n\n@pytest")[0] + "\n"
    make_project(tmp_path, monkeypatch, two)
    assert main(["own-tests"]) == 1
    assert "own tests: 1 of 1 pass" in capsys.readouterr().out


def test_with_no_test_of_yours_the_command_says_so(
    tmp_path, monkeypatch, capsys
):
    make_project(tmp_path, monkeypatch, TESTS.split("\n\n\ndef test_mine")[0])
    assert main(["own-tests"]) == 1
    assert capsys.readouterr().out.endswith(
        "own tests: none yet; the gate row needs at least 3\n"
    )


def test_a_kit_without_the_list_is_an_error(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch)
    (tmp_path / "kit/given/test-ids.txt").unlink()
    assert main(["own-tests"]) == 1
    assert "Error: no kit/given/test-ids.txt" in capsys.readouterr().err
