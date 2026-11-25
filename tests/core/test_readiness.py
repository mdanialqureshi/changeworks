from pathlib import Path

from changeworks.core.factory.readiness import MAP_LINES, SIGNS, audit

MAP = "Code is in src/, tests in tests/. Check: bash scripts/check.sh\n"


def ready(repo: Path) -> Path:
    """A folder that shows all eight signs."""
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "AGENTS.md").write_text(MAP, encoding="utf-8")
    (repo / "scripts" / "check.sh").write_text("echo ok\n")
    (repo / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (repo / "uv.lock").write_text("version = 1\n")
    (repo / ".gitignore").write_text(".venv\n.env\n")
    return repo


def missing(repo: Path) -> list[str]:
    signs = audit(repo)
    assert [sign.name for sign in signs] == [name for _, name, _ in SIGNS]
    return [key for sign, (key, _, _) in zip(signs, SIGNS) if not sign.ok]


def test_a_ready_repository_shows_all_eight_signs(tmp_path):
    assert len(SIGNS) == 8
    assert missing(ready(tmp_path / "repo")) == []


def test_an_empty_folder_shows_no_sign_at_all(tmp_path):
    assert missing(tmp_path) == [key for key, _, _ in SIGNS]


def test_every_missing_sign_says_what_to_do(tmp_path):
    assert all(sign.fix for sign in audit(tmp_path))


def test_a_map_must_name_the_places_and_the_check_command(tmp_path):
    repo = ready(tmp_path / "repo")
    (repo / "AGENTS.md").write_text("- Small changes only.\n")
    assert missing(repo) == ["places", "named"]
    (repo / "AGENTS.md").write_text("Code: src/. Run scripts/check.sh\n")
    assert missing(repo) == ["places"]  # one place of two is not a map


def test_a_check_script_must_exist_not_only_be_named(tmp_path):
    repo = ready(tmp_path / "repo")
    (repo / "scripts" / "check.sh").unlink()
    assert missing(repo) == ["check"]


def test_a_manual_is_not_a_map(tmp_path):
    repo = ready(tmp_path / "repo")
    (repo / "AGENTS.md").write_text(MAP * (MAP_LINES + 1))
    assert missing(repo) == ["short"]


def test_an_ignore_file_must_name_env_itself(tmp_path):
    repo = ready(tmp_path / "repo")
    (repo / ".gitignore").write_text(".venv\n.env.example\n")
    assert missing(repo) == ["secrets"]


def test_the_audit_changes_nothing(tmp_path):
    repo = ready(tmp_path / "repo")
    before = sorted(str(path) for path in repo.rglob("*"))
    audit(repo)
    assert sorted(str(path) for path in repo.rglob("*")) == before
