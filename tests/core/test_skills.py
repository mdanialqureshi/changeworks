import pytest

from changeworks.core.harness.skills import (
    Skill,
    discover_skills,
    read_skill,
    skill_index,
)

BODY = "# Fix a bug\n\n1. Write a failing test first.\n"


def make_skill(folder, name: str, description: str, body: str = BODY):
    """Write folder/<name>/SKILL.md and return its path."""
    path = folder / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    header = f"---\nname: {name}\ndescription: {description}\n---\n"
    path.write_text(header + body, encoding="utf-8")
    return path


def test_a_skill_file_is_a_header_and_a_body(tmp_path):
    path = make_skill(tmp_path, "fix-a-bug", "Use for a bug report.")
    skill = read_skill(path)
    assert skill == Skill("fix-a-bug", "Use for a bug report.", BODY)


def test_discover_finds_every_skill_in_name_order(tmp_path):
    make_skill(tmp_path, "write-docs", "Use for a README change.")
    make_skill(tmp_path, "fix-a-bug", "Use for a bug report.")
    (tmp_path / "notes.txt").write_text("not a skill\n", encoding="utf-8")
    names = [skill.name for skill in discover_skills(tmp_path)]
    assert names == ["fix-a-bug", "write-docs"]
    assert discover_skills(tmp_path / "missing") == []


def test_the_index_has_one_line_per_skill_and_never_a_body(tmp_path):
    make_skill(tmp_path, "write-docs", "Use for a README change.")
    make_skill(tmp_path, "fix-a-bug", "Use for a bug report.")
    index = skill_index(discover_skills(tmp_path))
    assert index.startswith("\n# Skills\n")
    assert "call\nload_skill with its name" in index
    assert index.endswith(
        "- fix-a-bug: Use for a bug report.\n"
        "- write-docs: Use for a README change.\n"
    )
    assert "failing test" not in index
    assert skill_index([]) == ""


def test_a_skill_file_without_its_header_is_an_error(tmp_path):
    path = make_skill(tmp_path, "fix-a-bug", "Use for a bug report.")
    path.write_text(BODY, encoding="utf-8")  # no header at all
    with pytest.raises(ValueError, match="a skill file starts with ---"):
        read_skill(path)
    path.write_text("---\nname: fix-a-bug\n---\n" + BODY, encoding="utf-8")
    with pytest.raises(ValueError, match=r"fix-a-bug/SKILL\.md"):
        discover_skills(tmp_path)
