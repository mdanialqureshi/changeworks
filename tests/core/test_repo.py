import pytest

from changeworks.core.harness.repo import (
    changed_lines,
    changes,
    clone,
    git,
    history,
    lost_tests,
    snapshot,
)

TESTS = (
    "def test_one():\n    assert True\n\n\ndef test_two():\n    assert True\n"
)


def make_repo(tmp_path):
    """A workspace with one module and two tests, committed as the seed."""
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(TESTS, encoding="utf-8")
    snapshot(tmp_path)
    return tmp_path


def test_snapshot_commits_the_workspace_as_the_harness(tmp_path):
    repo = make_repo(tmp_path)
    log = git(repo, "log", "--format=%an <%ae> %s")
    assert log == "harness <harness@example.invalid> seed\n"
    assert changed_lines(repo) == {}


def test_changed_lines_adds_up_added_and_removed_lines(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
    (repo / "new.txt").write_text("hello\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").unlink()
    assert changed_lines(repo) == {
        "app.py": 3,
        "new.txt": 1,
        "tests/test_app.py": 6,
    }


def test_looking_at_the_changes_stages_nothing(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "new.txt").write_text("hello\n", encoding="utf-8")
    assert "+x = 2" in changes(repo) and "+hello" in changes(repo)
    assert git(repo, "status", "--short") == " M app.py\n?? new.txt\n"


def test_lost_tests_names_a_removed_test_but_not_a_moved_one(tmp_path):
    repo = make_repo(tmp_path)
    one, two = TESTS.split("\n\n\n")
    (repo / "tests" / "test_app.py").write_text(one + "\n", encoding="utf-8")
    assert lost_tests(repo) == ["test_two"]
    (repo / "tests" / "test_more.py").write_text(two, encoding="utf-8")
    assert lost_tests(repo) == []


def test_git_never_climbs_to_a_repository_in_a_parent_folder(tmp_path):
    make_repo(tmp_path)
    inner = tmp_path / "inner"
    inner.mkdir()
    with pytest.raises(ValueError, match="git status failed"):
        git(inner, "status")


def test_a_clone_holds_what_was_committed_and_forgets_its_source(tmp_path):
    (tmp_path / "one").mkdir()
    one, two = make_repo(tmp_path / "one"), tmp_path / "two"
    (one / "app.py").write_text("x = 2\n", encoding="utf-8")
    snapshot(one, "second")
    (one / "app.py").write_text("x = 3\n", encoding="utf-8")  # not committed
    clone(one, two)
    assert (two / "app.py").read_text() == "x = 2\n"
    assert history(two) == ["seed", "second"]
    assert git(two, "remote") == ""
    with pytest.raises(ValueError, match="git clone failed"):
        clone(tmp_path / "missing", tmp_path / "three")


def test_changes_are_seen_in_a_worktree_too(tmp_path):
    """Day 20: in a worktree `.git` is a file, not a folder."""
    repo = make_repo(tmp_path / "repo")
    second = tmp_path / "second"
    git(repo, "worktree", "add", "-q", "--detach", str(second), "HEAD")
    (second / "app.py").write_text("x = 2\n", encoding="utf-8")
    assert changed_lines(second) == {"app.py": 2}
    assert changed_lines(repo) == {}
    assert git(second, "status", "--porcelain") == " M app.py\n"
