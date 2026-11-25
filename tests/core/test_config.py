import pytest
from pydantic import ValidationError

from changeworks.core.harness.config import load_settings, task_dir


def test_kit_path_comes_from_the_file_unless_the_variable_is_set(
    tmp_path, monkeypatch
):
    path = tmp_path / "harness.toml"
    path.write_text('kit = "../my-kit"\n', encoding="utf-8")
    monkeypatch.delenv("FACTORY_KIT", raising=False)
    assert load_settings(path).kit == "../my-kit"
    monkeypatch.setenv("FACTORY_KIT", "/somewhere/else")
    assert load_settings(path).kit == "/somewhere/else"


def test_a_misspelled_setting_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "harness.toml"
    path.write_text('kti = "../factory-kit-v1"\n', encoding="utf-8")
    monkeypatch.delenv("FACTORY_KIT", raising=False)
    with pytest.raises(ValidationError):
        load_settings(path)


def test_a_missing_task_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_KIT", str(tmp_path))
    settings = load_settings(tmp_path / "harness.toml")
    with pytest.raises(FileNotFoundError, match="no task T-99"):
        task_dir(settings, "T-99")


def test_set_overrides_change_one_value_in_a_section(tmp_path, monkeypatch):
    path = tmp_path / "harness.toml"
    path.write_text("[hooks]\nenabled = true\n", encoding="utf-8")
    monkeypatch.delenv("FACTORY_KIT", raising=False)
    overrides = ["hooks.enabled=false", "context.budget_tokens=500", "kit=x"]
    settings = load_settings(path, overrides)
    assert settings.hooks.enabled is False
    assert (settings.context.budget_tokens, settings.kit) == (500, "x")
    with pytest.raises(ValueError, match="needs name=value"):
        load_settings(path, ["hooks.enabled"])


def test_budget_limits_come_from_the_file_and_from_set(tmp_path, monkeypatch):
    path = tmp_path / "harness.toml"
    path.write_text("[budget]\nmax_turns = 12\n", encoding="utf-8")
    monkeypatch.delenv("FACTORY_KIT", raising=False)
    budget = load_settings(path, ["budget.max_cost_usd=0.25"]).budget
    assert (budget.max_turns, budget.max_cost_usd) == (12, 0.25)
    assert budget.max_tool_calls == 60  # not in the file: the default
    with pytest.raises(ValidationError):
        load_settings(path, ["budget.max_turn=3"])


def test_skills_are_off_until_the_file_switches_them_on(tmp_path, monkeypatch):
    path = tmp_path / "harness.toml"
    monkeypatch.delenv("FACTORY_KIT", raising=False)
    assert load_settings(path).skills.enabled is False
    path.write_text("[skills]\nenabled = true\n", encoding="utf-8")
    skills = load_settings(path).skills
    assert (skills.enabled, skills.folder) == (True, "skills")
    with pytest.raises(ValidationError):
        load_settings(path, ["skills.folders=x"])
