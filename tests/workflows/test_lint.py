"""Workflow lint (DESIGN §2.4, §8 "Local tests").

Each fixture in ``fixtures/`` is ``clean.yml`` with one defect and must
fail with exactly that rule. The cloud-only check of §2.4's table (the
callback role refuses a branch copy of ``changeworks.yml`` and the
baseline workflow) is the M4 checkpoint, not a local test.
"""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from changeworks.workflow_lint import Finding, claude_invocations, lint, main

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
TEMPLATES = HERE.parents[1] / "templates"
SHA = "0123456789abcdef0123456789abcdef01234567"

RULE_FIXTURES = sorted(
    p.stem for p in FIXTURES.glob("*.yml") if p.stem != "clean"
)


def rules(path: Path) -> list[str]:
    return [f.rule for f in lint(path, repo_root=FIXTURES)]


def install(tmp_path: Path) -> Path:
    """Copy the templates into a repo layout with placeholders filled."""
    text = (TEMPLATES / "changeworks.yml").read_text()
    text = text.replace("__FACTORY_OWNER__", "someone").replace(
        "__FACTORY_COMMIT__", SHA
    )
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "changeworks.yml").write_text(text)
    settings = tmp_path / ".github" / "changeworks"
    settings.mkdir()
    shutil.copy(TEMPLATES / "claude-settings.json", settings)
    return workflows / "changeworks.yml"


# --- the template ------------------------------------------------------------


def test_installed_template_lints_clean(tmp_path: Path) -> None:
    assert lint(install(tmp_path)) == []


def test_raw_template_flags_only_its_install_placeholders() -> None:
    root = TEMPLATES.parent / "_no_such_repo_"
    found = lint(TEMPLATES / "changeworks.yml", repo_root=root)
    placeholders = [f for f in found if f.rule == "install-placeholder"]
    assert {f.message.split()[0] for f in placeholders} == {
        "__FACTORY_OWNER__",
        "__FACTORY_COMMIT__",
    }
    # the settings file is not at .github/changeworks/ until installed
    others = [f for f in found if f.rule != "install-placeholder"]
    assert [f.rule for f in others] == ["claude-lockdown"]


def test_template_shape() -> None:
    doc = yaml.safe_load((TEMPLATES / "changeworks.yml").read_text())
    on = doc.get("on", doc.get(True))
    assert list(on) == ["workflow_dispatch"]
    assert list(on["workflow_dispatch"]["inputs"]) == [
        "stage",
        "item",
        "task_token",
        "nonce",
    ]
    stage = on["workflow_dispatch"]["inputs"]["stage"]
    assert stage["options"] == ["implement", "verify", "think"]
    assert doc["permissions"] == {}
    assert doc["concurrency"]["cancel-in-progress"] is False
    jobs = doc["jobs"]
    assert list(jobs) == [
        "prepare",
        "implement",
        "verify",
        "review",
        "think",
        "report",
    ]
    assert jobs["implement"]["permissions"] == {}
    assert jobs["think"]["permissions"] == {}
    assert "think" in jobs["report"]["needs"]
    assert jobs["implement"]["timeout-minutes"] == 35
    assert jobs["review"]["permissions"] == {}
    assert jobs["report"]["permissions"] == {
        "contents": "read",
        "id-token": "write",
    }
    for name in ("prepare", "verify"):
        assert "id-token" not in jobs[name]["permissions"]


def test_template_token_only_on_the_claude_steps() -> None:
    doc = yaml.safe_load((TEMPLATES / "changeworks.yml").read_text())
    holders = []
    for name, job in doc["jobs"].items():
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in (job.get("env") or {})
        for step in job["steps"]:
            env = step.get("env") or {}
            if "CLAUDE_CODE_OAUTH_TOKEN" in env:
                holders.append(name)
                assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
                assert claude_invocations(step["run"])
    assert holders == ["implement", "review", "think"]


def test_the_callback_role_arn_is_a_masked_secret() -> None:
    # The ARN holds the account ID and the demo repo's logs are public
    text = (TEMPLATES / "changeworks.yml").read_text()
    assert "vars.CHANGEWORKS_CALLBACK_ROLE_ARN" not in text
    assert (
        "role-to-assume: ${{ secrets.CHANGEWORKS_CALLBACK_ROLE_ARN }}" in text
    )
    assert "mask-aws-account-id: true" in text


def test_uv_sync_runs_before_the_claude_step() -> None:
    doc = yaml.safe_load((TEMPLATES / "changeworks.yml").read_text())
    runs = [s.get("run", "") for s in doc["jobs"]["implement"]["steps"]]
    sync = next(i for i, r in enumerate(runs) if "uv sync --frozen" in r)
    claude = next(i for i, r in enumerate(runs) if claude_invocations(r))
    assert sync < claude


def test_think_job_is_toolless_and_checkout_free() -> None:
    doc = yaml.safe_load((TEMPLATES / "changeworks.yml").read_text())
    think = doc["jobs"]["think"]
    assert think["if"] == "inputs.stage == 'think'"
    uses = [s.get("uses", "") for s in think["steps"]]
    assert not any(u.startswith("actions/checkout") for u in uses)
    calls = [
        argv
        for step in think["steps"]
        for argv in claude_invocations(step.get("run", ""))
    ]
    assert len(calls) == 1
    argv = calls[0]
    for flag in ("--tools", "--allowedTools"):
        assert argv[argv.index(flag) + 1] == ""
    assert "--json-schema" in argv
    settings = json.loads(think["env"]["CLAUDE_SETTINGS"])
    assert settings["sandbox"]["network"]["allowedDomains"] == []
    report = doc["jobs"]["report"]["steps"][-1]["env"]
    assert report["THINK_RESULT"] == "${{ needs.think.result }}"


def test_template_settings_file() -> None:
    settings = json.loads((TEMPLATES / "claude-settings.json").read_text())
    assert settings["disableAllHooks"] is True
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["network"]["allowedDomains"] == [
        "pypi.org",
        "files.pythonhosted.org",
    ]
    assert {"WebFetch", "WebSearch"} <= set(settings["permissions"]["deny"])


def test_issue_form_is_valid_yaml_with_required_repro() -> None:
    form = yaml.safe_load(
        (TEMPLATES / "ISSUE_TEMPLATE" / "factory-bug.yml").read_text()
    )
    assert "labels" not in form
    required = {
        item["id"]
        for item in form["body"]
        if item.get("validations", {}).get("required")
    }
    assert {"reproduce", "expected", "actual"} <= required


# --- one fixture per rule ----------------------------------------------------


def test_clean_fixture_passes() -> None:
    assert rules(FIXTURES / "clean.yml") == []


@pytest.mark.parametrize("name", RULE_FIXTURES)
def test_each_fixture_fails_with_exactly_its_rule(name: str) -> None:
    expected = name.removesuffix("-comment").removesuffix("-settings")
    assert rules(FIXTURES / f"{name}.yml") == [expected]


def test_every_rule_has_a_fixture() -> None:
    named = {
        n.removesuffix("-comment").removesuffix("-settings")
        for n in RULE_FIXTURES
    }
    assert named == {
        "unscoped-bash",
        "parse-error",
        "missing-permissions",
        "forbidden-trigger",
        "id-token-outside-report",
        "broad-permissions",
        "model-credential-scope",
        "both-credentials",
        "claude-lockdown",
        "web-tools",
        "unpinned-action",
        "placeholder-sha",
        "install-placeholder",
        "unpinned-package",
        "persist-credentials",
        "implement-timeout",
        "secrets-in-verify",
        "expression-in-run",
        "think-lockdown",
        "scripted-mode",
    }


# --- details -----------------------------------------------------------------

CLEAN = (FIXTURES / "clean.yml").read_text()


def variant(old: str, new: str) -> list[Finding]:
    assert CLEAN.count(old) == 1, old
    return lint(CLEAN.replace(old, new), repo_root=FIXTURES)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("--setting-sources user", "--setting-sources user,project", "user"),
        ("--permission-mode dontAsk", "--permission-mode acceptEdits", "dont"),
        ("--max-turns 40", "--max-turns many", "max-turns"),
        ('--model "$MODEL"', "--model haiku", "pinned"),
        ("MODEL: claude-haiku-5-5", "MODEL: claude-haiku-latest", "pinned"),
        (
            "--settings claude-settings.json",
            "--settings missing.json",
            "found",
        ),
        (
            "--settings claude-settings.json",
            "--settings /etc/x.json",
            "outside",
        ),
        ("--settings claude-settings.json", "--settings ../x.json", "outside"),
        (
            "--strict-mcp-config",
            "--strict-mcp-config --mcp-config m.json",
            "mcp",
        ),
        ("-p \\", "-p --dangerously-skip-permissions \\", "dangerously"),
        (
            '--allowedTools "Read" "Edit" "Bash(uv run pytest *)"',
            "",
            "--allowedTools",
        ),
        (
            '--allowedTools "Read" "Edit" "Bash(uv run pytest *)"',
            '--tools ""',
            "json-schema",
        ),
    ],
)
def test_claude_lockdown_variants(old: str, new: str, message: str) -> None:
    found = variant(old, new)
    assert [f.rule for f in found] == ["claude-lockdown"]
    assert message.lower() in found[0].message.lower()


def test_toolless_call_with_schema_and_inline_settings_passes() -> None:
    inline = json.dumps(
        {
            "disableAllHooks": True,
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "allowUnsandboxedCommands": False,
                "network": {"allowedDomains": []},
            },
        }
    )
    found = variant(
        "--settings claude-settings.json \\\n"
        "            --permission-mode dontAsk \\\n"
        '            --allowedTools "Read" "Edit" "Bash(uv run pytest *)"',
        f"--settings '{inline}' \\\n"
        "            --permission-mode dontAsk \\\n"
        '            --tools "" --json-schema "$schema"',
    )
    assert found == []


def test_inline_settings_missing_sandbox_keys() -> None:
    found = variant(
        "--settings claude-settings.json",
        """--settings '{"disableAllHooks": true}'""",
    )
    messages = " ".join(f.message for f in found)
    assert {f.rule for f in found} == {"claude-lockdown"}
    for key in (
        "sandbox.enabled",
        "failIfUnavailable",
        "allowUnsandboxedCommands",
        "allowedDomains",
    ):
        assert key in messages


def test_web_tool_in_settings_allow_list(tmp_path: Path) -> None:
    settings = json.loads((FIXTURES / "claude-settings.json").read_text())
    settings["permissions"]["allow"] = ["WebSearch"]
    (tmp_path / "claude-settings.json").write_text(json.dumps(settings))
    found = lint(CLEAN, repo_root=tmp_path)
    assert [f.rule for f in found] == ["web-tools"]


def test_websearch_in_tools_flag() -> None:
    found = variant(
        '--allowedTools "Read" "Edit" "Bash(uv run pytest *)"',
        '--allowedTools "Read" --tools "Read,WebSearch"',
    )
    assert [f.rule for f in found] == ["web-tools"]


def test_disallowed_web_tools_are_fine() -> None:
    found = variant(
        '--allowedTools "Read" "Edit" "Bash(uv run pytest *)"',
        '--allowedTools "Read" --disallowedTools "WebFetch" "WebSearch"',
    )
    assert found == []


def test_token_in_with_input_of_another_step() -> None:
    found = variant(
        "      - run: uv sync --frozen\n",
        "      - uses: x/y@" + SHA + "\n"
        "        with:\n"
        "          claude_code_oauth_token: "
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}\n",
    )
    assert [f.rule for f in found] == ["model-credential-scope"]


def test_api_key_at_workflow_level() -> None:
    found = variant(
        "  MODEL: claude-haiku-5-5\n",
        "  MODEL: claude-haiku-5-5\n"
        "  ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}\n",
    )
    assert [f.rule for f in found] == ["model-credential-scope"]


def test_secrets_inherit_and_tojson() -> None:
    found = variant(
        "      - run: echo report\n",
        "      - run: echo report\n"
        "        env:\n"
        "          ALL: ${{ toJSON(secrets) }}\n",
    )
    assert [f.rule for f in found] == ["model-credential-scope"]


def test_workflow_level_secret_reaches_verify() -> None:
    found = variant(
        "  MODEL: claude-haiku-5-5\n",
        "  MODEL: claude-haiku-5-5\n  NPM: ${{ secrets.NPM_TOKEN }}\n",
    )
    assert [f.rule for f in found] == ["secrets-in-verify"]


def test_write_all_at_top_level() -> None:
    found = variant("permissions: {}\nenv:", "permissions: write-all\nenv:")
    assert [f.rule for f in found] == ["broad-permissions"]


def test_id_token_none_is_fine_anywhere() -> None:
    found = variant(
        "    timeout-minutes: 35\n    permissions: {}\n",
        "    timeout-minutes: 35\n    permissions:\n      id-token: none\n",
    )
    assert found == []


def test_local_and_docker_actions() -> None:
    action = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    local = variant(action, "./.github/actions/mine")
    assert [f.rule for f in local] == ["unpinned-action"]
    tag = variant(action, "docker://alpine:3")
    assert "unpinned-action" in [f.rule for f in tag]
    digest = variant(action, "docker://alpine@sha256:" + "a" * 64)
    assert "unpinned-action" not in [f.rule for f in digest]


def test_repeated_character_sha_is_a_placeholder() -> None:
    found = variant(
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
        "actions/checkout@" + "f" * 40,
    )
    assert [f.rule for f in found] == ["placeholder-sha"]


THINK = (FIXTURES / "think-lockdown.yml").read_text()
THINK_OK = THINK.replace('--allowedTools "Read" \\', '--allowedTools "" \\')


def think_variant(old: str, new: str) -> list[str]:
    assert THINK_OK.count(old) == 1, old
    found = lint(THINK_OK.replace(old, new), repo_root=FIXTURES)
    return sorted(f.rule for f in found)


def test_a_toolless_think_job_passes() -> None:
    assert lint(THINK_OK, repo_root=FIXTURES) == []
    without = THINK_OK.replace('            --allowedTools "" \\\n', "")
    assert without != THINK_OK
    assert lint(without, repo_root=FIXTURES) == []


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            '--tools "" \\',
            '--tools "Read" \\',
            None,
        ),
        (
            '--allowedTools "" \\',
            '--allowedTools "" "Bash(ls *)" \\',
            None,
        ),
        (
            "    permissions: {}\n    steps:\n      - name: Think",
            (
                "    permissions:\n      id-token: write\n    steps:\n"
                "      - name: Think"
            ),
            ["id-token-outside-report", "think-lockdown"],
        ),
        (
            "    permissions: {}\n    steps:\n      - name: Think",
            (
                "    permissions:\n      contents: read\n    steps:\n"
                "      - name: Think"
            ),
            None,
        ),
        (
            "    steps:\n      - name: Think",
            (
                "    steps:\n"
                "      - uses: actions/checkout@"
                "3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                "        with:\n"
                "          persist-credentials: false\n"
                "      - name: Think"
            ),
            None,
        ),
    ],
)
def test_think_lockdown_variants(
    old: str, new: str, expected: list[str] | None
) -> None:
    assert think_variant(old, new) == (expected or ["think-lockdown"])


def test_list_and_string_triggers() -> None:
    as_list = variant(
        "on:\n  workflow_dispatch: {}\n", "on: [workflow_dispatch, push]\n"
    )
    assert as_list == []
    as_string = variant(
        "on:\n  workflow_dispatch: {}\n", "on: pull_request_target\n"
    )
    assert [f.rule for f in as_string] == ["forbidden-trigger"]


def test_missing_implement_timeout() -> None:
    found = variant("    timeout-minutes: 35\n", "")
    assert [f.rule for f in found] == ["implement-timeout"]


def test_lint_accepts_text_and_path_strings(tmp_path: Path) -> None:
    assert lint(CLEAN, repo_root=FIXTURES) == []
    copy = tmp_path / "w.yml"
    copy.write_text(CLEAN)
    (tmp_path / "claude-settings.json").write_text(
        (FIXTURES / "claude-settings.json").read_text()
    )
    assert lint(str(copy)) == []
    assert [f.rule for f in lint("- just a list")] == ["parse-error"]


@pytest.mark.parametrize(
    ("script", "count"),
    [
        ("claude -p --model x", 1),
        ("set -e; /usr/local/bin/claude -p && echo ok", 1),
        ("FOO=1 timeout 30 claude -p", 1),
        ("echo claude -p", 0),
        ("# claude -p in a comment", 0),
        ("claude-code --version", 0),
        ("claude -p \\\n  --model x | tee out", 1),
    ],
)
def test_claude_invocations(script: str, count: int) -> None:
    assert len(claude_invocations(script)) == count


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURES / "unpinned-action.yml")]) == 1
    assert "unpinned-action" in capsys.readouterr().out
    assert main([str(FIXTURES / "clean.yml")]) == 0
    assert main([]) == 2


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        ("Bash", True),
        ("Bash(*)", True),
        ("Bash( * )", True),
        ("Read,Bash", True),
        ("Bash(* --version)", True),
        ("Bash(uv run pytest *)", False),
        ("Read,Bash(git diff *),Edit", False),
        ("Read", False),
    ],
)
def test_unscoped_bash_values(value: str, bad: bool) -> None:
    from changeworks.workflow_lint import _unscoped_bash

    assert _unscoped_bash(value) is bad


# --- scripted mode (cloud-check's $0 run, DESIGN §2.8) ---------------------

LIVE_IF = "        if: vars.CHANGEWORKS_ENGINE != 'scripted'\n"
SCRIPTED_IF = "        if: vars.CHANGEWORKS_ENGINE == 'scripted'\n"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"


@pytest.mark.parametrize(
    ("condition", "ok"),
    [
        ("vars.CHANGEWORKS_ENGINE != 'scripted'", True),
        ("${{ vars.CHANGEWORKS_ENGINE != 'scripted' }}", True),
        ("success() && vars.CHANGEWORKS_ENGINE != 'scripted'", True),
        ("'scripted' != vars.CHANGEWORKS_ENGINE", True),
        ("(vars.CHANGEWORKS_ENGINE != 'Scripted')", True),
        ("vars.CHANGEWORKS_ENGINE != 'scripted' || always()", False),
        ("always() || vars.CHANGEWORKS_ENGINE != 'scripted'", False),
        ("!(vars.CHANGEWORKS_ENGINE == 'scripted')", False),
        ("vars.CHANGEWORKS_ENGINE != 'scripted-ish'", False),
        ("vars.OTHER != 'scripted'", False),
        ("(vars.CHANGEWORKS_ENGINE != 'scripted'", False),
    ],
)
def test_live_guard_variants(condition: str, ok: bool) -> None:
    found = variant(LIVE_IF, f'        if: "{condition}"\n')
    assert [f.rule for f in found] == ([] if ok else ["scripted-mode"])


def test_an_unguarded_api_key_step_is_refused_too() -> None:
    text = CLEAN.replace(LIVE_IF, "").replace(
        TOKEN_ENV, "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}"
    )
    found = lint(text, repo_root=FIXTURES)
    assert [f.rule for f in found] == ["scripted-mode"]
    assert "model credential" in found[0].message


def test_a_job_level_live_guard_covers_its_steps() -> None:
    text = CLEAN.replace(LIVE_IF, "").replace(
        "    timeout-minutes: 35\n",
        "    timeout-minutes: 35\n"
        "    if: inputs.stage == 'implement' && "
        "vars.CHANGEWORKS_ENGINE != 'scripted'\n",
    )
    found = lint(text, repo_root=FIXTURES)
    # the scripted step keeps its own guard, so only credentials matter
    assert found == []


def test_the_scripted_step_needs_the_scripted_guard() -> None:
    assert [f.rule for f in variant(SCRIPTED_IF, "")] == ["scripted-mode"]
    found = variant(SCRIPTED_IF, LIVE_IF)
    assert [f.rule for f in found] == ["scripted-mode"]
    assert "only in scripted mode" in found[0].message


def test_a_guard_on_another_step_does_not_count() -> None:
    text = CLEAN.replace(LIVE_IF, "").replace(
        "      - run: uv sync --frozen\n",
        "      - run: uv sync --frozen\n" + LIVE_IF,
    )
    assert [f.rule for f in lint(text, repo_root=FIXTURES)] == [
        "scripted-mode"
    ]


# --- the template's scripted path ------------------------------------------


def _template() -> dict:
    return yaml.safe_load((TEMPLATES / "changeworks.yml").read_text())


def _mode_of(step: dict) -> str:
    """Which mode a template step runs in: live, scripted or both."""
    condition = step.get("if")
    if condition is None:
        return "both"
    if condition == "vars.CHANGEWORKS_ENGINE != 'scripted'":
        return "live"
    if condition == "vars.CHANGEWORKS_ENGINE == 'scripted'":
        return "scripted"
    return "both"  # any other condition may run in either mode


def _runs_in(job: dict, mode: str) -> list[dict]:
    return [s for s in job["steps"] if _mode_of(s) in (mode, "both")]


def _mentions_secret(step: dict) -> bool:
    return "secrets." in json.dumps(step)


MODEL_JOBS = {
    "implement": (
        "implement",
        "$RUNNER_TEMP/out/claude.json",
        "cw-report-implement",
    ),
    "think": ("think", "$RUNNER_TEMP/think-out/think.json", "cw-report-think"),
    "review": (
        "review",
        "$RUNNER_TEMP/review-out/review.json",
        "cw-report-review",
    ),
}


@pytest.mark.parametrize("name", sorted(MODEL_JOBS))
def test_scripted_mode_runs_no_claude_and_sees_no_secret(name: str) -> None:
    job = _template()["jobs"][name]
    assert "secrets." not in json.dumps(job.get("env") or {})
    steps = _runs_in(job, "scripted")
    for step in steps:
        assert not _mentions_secret(step), step.get("name")
        assert not claude_invocations(step.get("run", "")), step.get("name")
        assert "@anthropic-ai/claude-code" not in step.get("run", "")
        assert "CLAUDE_CODE" not in json.dumps(step.get("env") or {})
    command, out, artifact = MODEL_JOBS[name]
    scripted = [
        s for s in steps if "changeworks.jobs.scripted" in s.get("run", "")
    ]
    [step] = scripted
    assert _mode_of(step) == "scripted"
    argv = " ".join(step["run"].replace("\\\n", " ").split())
    assert (
        f'"$RUNNER_TEMP/cw/bin/python" -m changeworks.jobs.scripted {command} '
        in argv
    )
    assert f'--out "{out}"' in argv
    # the job code it runs is the factory's pinned package, installed in
    # this job before the scripted step, in scripted mode
    installs = [
        i
        for i, s in enumerate(steps)
        if '"$CHANGEWORKS_PACKAGE"' in s.get("run", "")
    ]
    assert installs and installs[0] < steps.index(step)
    # what the step writes is what the job uploads for report
    [upload] = [s for s in steps if s.get("with", {}).get("name") == artifact]
    assert upload["with"]["path"].startswith("${{ runner.temp }}/")
    folder = out.removeprefix("$RUNNER_TEMP/").rsplit("/", 1)[0]
    assert upload["with"]["path"].rstrip("/").endswith(folder)


@pytest.mark.parametrize("name", sorted(MODEL_JOBS))
def test_live_mode_runs_claude_with_one_credential_and_no_replay(
    name: str,
) -> None:
    job = _template()["jobs"][name]
    steps = _runs_in(job, "live")
    assert not [
        s for s in steps if "changeworks.jobs.scripted" in s.get("run", "")
    ]
    holders = [s for s in steps if _mentions_secret(s)]
    [holder] = holders
    assert _mode_of(holder) == "live"
    assert set(holder["env"]) & {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    } == {"CLAUDE_CODE_OAUTH_TOKEN"}
    assert claude_invocations(holder["run"])
    # the live-only steps are exactly Claude Code's own
    live_only = [s["name"] for s in job["steps"] if _mode_of(s) == "live"]
    assert all(
        "Claude Code" in n or "token" in n or "settings" in n
        for n in live_only
    ), live_only


def test_report_names_the_engine_by_the_same_test() -> None:
    env = _template()["jobs"]["report"]["steps"][-1]["env"]
    assert env["ENGINE"] == (
        "${{ vars.CHANGEWORKS_ENGINE == 'scripted' && 'scripted' "
        "|| 'claude-code' }}"
    )


@pytest.mark.parametrize(
    "token_step",
    [
        "      - name: Implement the spec (the only step with the plan token)\n",
        "      - name: Think (the only step with the plan token; no tools)\n",
        (
            "      - name: Review the diff against the spec (the only step "
            "with the token)\n"
        ),
    ],
)
def test_removing_a_template_guard_fails_lint(
    tmp_path: Path, token_step: str
) -> None:
    path = install(tmp_path)
    text = path.read_text()
    guarded = token_step + LIVE_IF
    assert text.count(guarded) == 1
    path.write_text(text.replace(guarded, token_step))
    assert [f.rule for f in lint(path)] == ["scripted-mode"]
