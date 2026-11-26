"""The bought baseline's workflow and its lint (DESIGN §4, M1).

``templates/baseline.yml`` installed with its settings file lints clean
in baseline mode; each defect below, made on that installed copy, fails
with exactly the rules listed. The live checks (a PR opens, the token's
scope, the run's label) are rows in ``notes/build-tests.md``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from changeworks.workflow_lint import (
    APP_TOKEN_PERMISSIONS,
    BASELINE_ACTION,
    BASELINE_FORBIDDEN_INPUTS,
    BASELINE_INPUTS,
    BASELINE_SHA,
    lint,
)

TEMPLATES = Path(__file__).parents[2] / "templates"
BASELINE = TEMPLATES / "baseline.yml"
OTHER_SHA = "0123456789abcdef0123456789abcdef01234567"


def install(root: Path, text: str | None = None) -> Path:
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    path = workflows / "baseline.yml"
    path.write_text(text if text is not None else BASELINE.read_text())
    settings = root / ".github" / "changeworks"
    settings.mkdir(exist_ok=True)
    shutil.copy(TEMPLATES / "baseline-settings.json", settings)
    return path


def load() -> dict[str, Any]:
    return yaml.safe_load(BASELINE.read_text())


def job(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["jobs"]["baseline"]


def step(doc: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in job(doc)["steps"] if s.get("id") == step_id)


def action(doc: dict[str, Any]) -> dict[str, Any]:
    return step(doc, "claude")


def rules(found: list[Any]) -> set[str]:
    return {f.rule for f in found}


# --- the template --------------------------------------------------------


def test_installed_template_lints_clean(tmp_path: Path) -> None:
    path = install(tmp_path)
    assert lint(path) == []
    assert lint(path, mode="baseline") == []


def test_raw_template_lacks_only_its_installed_settings_file() -> None:
    found = lint(BASELINE, repo_root=TEMPLATES / "_no_such_repo_")
    assert [(f.rule, f.where) for f in found] == [
        ("claude-lockdown", "jobs.baseline.steps[6]")
    ]
    assert "not found in the repo" in found[0].message


def test_template_shape() -> None:
    doc = load()
    on = doc.get("on", doc.get(True))
    assert on == {"issues": {"types": ["labeled"]}}
    assert doc["permissions"] == {}
    assert "billing_mode=subscription" in doc["run-name"]
    assert job(doc)["permissions"] == {"contents": "read"}
    assert job(doc)["timeout-minutes"] == 35
    assert doc["concurrency"]["cancel-in-progress"] is False


def test_action_pinned_to_the_release_read_and_labelled_with_it() -> None:
    doc = load()
    uses = action(doc)["uses"]
    assert uses == f"{BASELINE_ACTION}@{BASELINE_SHA}"
    assert doc["env"]["BASELINE_ACTION"] == uses
    assert f"uses: {uses} # v1.0.275" in BASELINE.read_text()


def test_every_input_exists_in_the_pinned_action_yml() -> None:
    given = set(action(load())["with"])
    assert given <= BASELINE_INPUTS
    assert not given & BASELINE_FORBIDDEN_INPUTS


def test_the_label_trigger_matches_the_jobs_if() -> None:
    doc = load()
    label = action(doc)["with"]["label_trigger"]
    assert job(doc)["if"] == f"github.event.label.name == '{label}'"


def test_shared_actions_use_the_factory_templates_pins() -> None:
    factory = (TEMPLATES / "changeworks.yml").read_text()
    for s in job(load())["steps"]:
        uses = s.get("uses", "")
        if uses.startswith(("actions/checkout", "astral-sh/", "actions/up")):
            assert uses in factory


def test_app_token_asks_for_three_permissions_on_this_repo_only() -> None:
    app = step(load(), "app")
    assert app["uses"].startswith("actions/create-github-app-token@")
    perms = {k: v for k, v in app["with"].items() if k.startswith("perm")}
    assert perms == APP_TOKEN_PERMISSIONS
    assert not {"owner", "repositories", "enterprise"} & set(app["with"])


def test_settings_file_keeps_the_factory_lockdown() -> None:
    baseline = json.loads((TEMPLATES / "baseline-settings.json").read_text())
    factory = json.loads((TEMPLATES / "claude-settings.json").read_text())
    assert baseline["disableAllHooks"] is True
    box = baseline["sandbox"]
    assert box["enabled"] and box["failIfUnavailable"]
    assert box["allowUnsandboxedCommands"] is False
    assert box["network"] == factory["sandbox"]["network"]
    deny = set(baseline["permissions"]["deny"])
    # everything the factory denies but mcp__* (the action's own tools)
    assert set(factory["permissions"]["deny"]) - deny == {"mcp__*"}
    assert {"Read(./.git/**)", "WebFetch", "WebSearch"} <= deny
    hidden = {v["name"] for v in box["credentials"]["envVars"]}
    assert {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "OVERRIDE_GITHUB_TOKEN",
    } <= hidden


def test_factory_template_is_not_linted_as_a_baseline(tmp_path: Path) -> None:
    text = (TEMPLATES / "changeworks.yml").read_text()
    found = lint(text, repo_root=tmp_path)
    assert not {r for r in rules(found) if r.startswith("baseline-")}


# --- the L08 defect ------------------------------------------------------


def test_dropping_strict_mcp_config_fails_with_its_rule(
    tmp_path: Path,
) -> None:
    text = BASELINE.read_text().replace(
        "            --strict-mcp-config\n", ""
    )
    found = lint(install(tmp_path, text))
    assert [(f.rule, f.message) for f in found] == [
        ("claude-lockdown", "claude must pass --strict-mcp-config")
    ]


# --- defects on the installed copy --------------------------------------

Edit = Callable[[dict[str, Any]], None]


def args_replace(old: str, new: str) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        with_ = action(doc)["with"]
        assert old in with_["claude_args"]
        with_["claude_args"] = with_["claude_args"].replace(old, new)

    return edit


def set_input(key: str, value: Any) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        action(doc)["with"][key] = value

    return edit


def set_app(key: str, value: Any) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        step(doc, "app")["with"][key] = value

    return edit


def set_job(key: str, value: Any) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        job(doc)[key] = value

    return edit


def set_on(value: Any) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        doc.pop(True, None)
        doc["on"] = value

    return edit


def drop_step(name_start: str) -> Edit:
    def edit(doc: dict[str, Any]) -> None:
        job(doc)["steps"] = [
            s
            for s in job(doc)["steps"]
            if not s.get("name", "").startswith(name_start)
        ]

    return edit


def token_in_step_env(doc: dict[str, Any]) -> None:
    claude = action(doc)
    token = claude["with"].pop("claude_code_oauth_token")
    claude["env"]["CLAUDE_CODE_OAUTH_TOKEN"] = token


def no_scrub(doc: dict[str, Any]) -> None:
    del action(doc)["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"]


def no_persist(doc: dict[str, Any]) -> None:
    del job(doc)["steps"][0]["with"]["persist-credentials"]


def expression_in_pr_step(doc: dict[str, Any]) -> None:
    pr = step(doc, "pr")
    pr["run"] = 'echo "${{ github.event.issue.title }}"\n' + pr["run"]


def report_job_with_id_token(doc: dict[str, Any]) -> None:
    doc["jobs"]["report"] = {
        "runs-on": "ubuntu-24.04",
        "permissions": {"id-token": "write"},
        "steps": [{"run": "true"}],
    }


CASES: dict[str, tuple[Edit, set[str]]] = {
    "setting-sources dropped": (
        args_replace("--setting-sources user", ""),
        {"claude-lockdown"},
    ),
    "permission mode acceptEdits": (
        args_replace(
            "--permission-mode dontAsk", "--permission-mode acceptEdits"
        ),
        {"claude-lockdown"},
    ),
    "model alias": (
        args_replace("--model ${{ env.MODEL }}", "--model haiku"),
        {"claude-lockdown"},
    ),
    "model from an unknown expression": (
        args_replace("${{ env.MODEL }}", "${{ vars.MODEL }}"),
        {"claude-lockdown"},
    ),
    "max turns not a number": (
        args_replace("--max-turns ${{ env.MAX_TURNS }}", "--max-turns many"),
        {"claude-lockdown"},
    ),
    "no allowedTools": (
        args_replace("--allowedTools", "--add-dir"),
        {"claude-lockdown"},
    ),
    "web tool allowed": (
        args_replace('"Read,', '"Read,WebFetch,'),
        {"web-tools"},
    ),
    "bare Bash": (args_replace('"Read,', '"Read,Bash,'), {"unscoped-bash"}),
    "another MCP server's tool": (
        args_replace('"Read,', '"Read,mcp__evil__run,'),
        {"claude-lockdown"},
    ),
    "extra --mcp-config": (
        args_replace(
            "--strict-mcp-config", "--strict-mcp-config --mcp-config x.json"
        ),
        {"claude-lockdown"},
    ),
    "settings input missing": (
        lambda doc: action(doc)["with"].pop("settings"),
        {"claude-lockdown"},
    ),
    "settings outside the repo": (
        set_input("settings", "/etc/claude.json"),
        {"claude-lockdown"},
    ),
    "inline settings without the sandbox": (
        set_input("settings", '{"disableAllHooks": true}'),
        {"claude-lockdown"},
    ),
    "no env scrub": (no_scrub, {"claude-lockdown"}),
    "API key input": (
        set_input("anthropic_api_key", "${{ secrets.ANTHROPIC_API_KEY }}"),
        {"baseline-action", "model-credential-scope"},
    ),
    "plan token from another secret": (
        set_input("claude_code_oauth_token", "${{ secrets.MY_TOKEN }}"),
        {"baseline-action"},
    ),
    "plan token in the step env": (
        token_in_step_env,
        {"baseline-action", "model-credential-scope"},
    ),
    "workflow GITHUB_TOKEN": (
        set_input("github_token", "${{ secrets.GITHUB_TOKEN }}"),
        {"baseline-action"},
    ),
    "commits through git": (
        set_input("use_commit_signing", False),
        {"baseline-action"},
    ),
    "no label trigger": (set_input("label_trigger", ""), {"baseline-action"}),
    "input not in action.yml": (
        set_input("max_turns", "40"),
        {"baseline-action"},
    ),
    "non-write users": (
        set_input("allowed_non_write_users", "*"),
        {"baseline-action"},
    ),
    "plugins": (set_input("plugins", "x"), {"baseline-action"}),
    "full output": (set_input("show_full_output", True), {"baseline-action"}),
    "input not in this release": (
        set_input("allow_fork_prs", True),
        {"baseline-action"},
    ),
    "custom executable": (
        set_input("path_to_claude_code_executable", "/tmp/claude"),
        {"baseline-action"},
    ),
    "moved pin": (
        lambda doc: action(doc).update(uses=f"{BASELINE_ACTION}@{OTHER_SHA}"),
        {"baseline-action"},
    ),
    "tag, not a commit": (
        lambda doc: action(doc).update(uses=f"{BASELINE_ACTION}@v1"),
        {"unpinned-action"},
    ),
    "comment trigger": (
        set_on({"issues": {"types": ["labeled"]}, "issue_comment": None}),
        {"forbidden-trigger", "baseline-trigger"},
    ),
    "every issue event": (
        set_on({"issues": {"types": ["opened", "labeled"]}}),
        {"baseline-trigger"},
    ),
    "workflow_dispatch": (
        set_on({"workflow_dispatch": None}),
        {"baseline-trigger"},
    ),
    "job can write PRs": (
        set_job("permissions", {"contents": "read", "pull-requests": "write"}),
        {"baseline-permissions"},
    ),
    "job without permissions": (
        lambda doc: job(doc).pop("permissions"),
        {"baseline-permissions"},
    ),
    "job with id-token": (
        set_job("permissions", {"contents": "read", "id-token": "write"}),
        {"baseline-permissions", "id-token-outside-report"},
    ),
    "a report job with id-token": (
        report_job_with_id_token,
        {"id-token-outside-report"},
    ),
    "no timeout": (
        lambda doc: job(doc).pop("timeout-minutes"),
        {"implement-timeout"},
    ),
    "long timeout": (set_job("timeout-minutes", 60), {"implement-timeout"}),
    "App token may edit workflows": (
        set_app("permission-workflows", "write"),
        {"baseline-app-token"},
    ),
    "App token reads only": (
        set_app("permission-contents", "read"),
        {"baseline-app-token"},
    ),
    "App token on other repos": (
        set_app("repositories", "other-repo"),
        {"baseline-app-token"},
    ),
    "App token outlives the job": (
        set_app("skip-token-revoke", True),
        {"baseline-app-token"},
    ),
    "no App token step": (
        drop_step("Mint the App token"),
        {"baseline-app-token", "baseline-action"},
    ),
    "run-name without billing_mode": (
        lambda doc: doc.update({"run-name": "baseline"}),
        {"baseline-label"},
    ),
    "labels not uploaded": (
        drop_step("Upload the run's labels"),
        {"baseline-label"},
    ),
    "checkout keeps credentials": (no_persist, {"persist-credentials"}),
    "expression in a script": (expression_in_pr_step, {"expression-in-run"}),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_defect_fails_with_its_rules(case: str, tmp_path: Path) -> None:
    edit, expected = CASES[case]
    doc = load()
    edit(doc)
    text = yaml.safe_dump(doc, sort_keys=False, width=1000)
    found = lint(install(tmp_path, text))
    assert rules(found) == expected, [str(f) for f in found]


def test_settings_file_without_the_sandbox_fails(tmp_path: Path) -> None:
    path = install(tmp_path)
    settings = tmp_path / ".github" / "changeworks" / "baseline-settings.json"
    data = json.loads(settings.read_text())
    del data["sandbox"]
    settings.write_text(json.dumps(data))
    found = lint(path)
    assert rules(found) == {"claude-lockdown"}
    assert any("sandbox.enabled" in f.message for f in found)


def test_mode_factory_keeps_the_action_input_out_of_the_slot(
    tmp_path: Path,
) -> None:
    found = lint(install(tmp_path), mode="factory")
    assert "model-credential-scope" in rules(found)
    assert not {r for r in rules(found) if r.startswith("baseline-")}
