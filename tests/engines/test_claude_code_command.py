"""The claude -p command builder: every lock-down flag, every stage (§2.4).

The checker below is written from DESIGN §2.4 and §4, not from the
builder: it fails if any element of the built argv is removed.
"""

import json
from decimal import Decimal

import pytest

from changeworks.engines.claude_code import (
    FORBIDDEN_TOOLS,
    IMPLEMENT_TOOLS,
    MODEL_STAGES,
    SANDBOX_DOMAINS,
    STAGE_TOOLS,
    ForbiddenTool,
    allowed_tools,
    bash_rules,
    build_command,
    stage_settings,
)
from changeworks.state.ledger import Route

SCHEMA = {
    "type": "object",
    "properties": {"outcome": {"enum": ["accept", "needs-info", "reject"]}},
    "required": ["outcome"],
}
ALL_STAGES = ("triage", "spec", "implement", "review")
ROUTES = ((Route.PLAN, True), (Route.API, False))
FILE_TOOLS = "Read,Edit,Write,Glob,Grep"
CHECK_RULES = (
    "Bash(uv run pytest *),Bash(uv run ruff check *),"
    "Bash(uv run ruff format *)"
)
VALUED = {
    "--setting-sources",
    "--settings",
    "--permission-mode",
    "--tools",
    "--allowedTools",
    "--disallowedTools",
    "--max-turns",
    "--model",
    "--output-format",
    "--json-schema",
    "--max-budget-usd",
}
SWITCHES = {"-p", "--strict-mcp-config", "--verbose", "--bare"}


def build(make_job, stage="implement", route=Route.API, **kwargs):
    job = make_job(route=route)
    schema = None if stage == "implement" else SCHEMA
    plan = route is Route.PLAN
    return job, build_command(
        job, stage=stage, plan_route=plan, schema=schema, **kwargs
    )


def parse(argv):
    """argv -> {flag: value or True}; raises on anything unexpected."""
    assert argv[0] == "claude", "not a claude call"
    flags, i = {}, 1
    while i < len(argv):
        word = argv[i]
        if word in SWITCHES:
            flags[word] = True
            i += 1
        elif word in VALUED:
            assert i + 1 < len(argv), f"{word} has no value"
            value = argv[i + 1]
            assert value not in VALUED | SWITCHES, f"{word} lost its value"
            flags[word] = value
            i += 2
        else:
            raise AssertionError(f"unexpected argument {word!r}")
    return flags


def lockdown_problems(argv, *, stage, plan_route, job):
    """Every rule §2.4 sets for one call; [] when all hold."""
    try:
        flags = parse(argv)
    except AssertionError as err:
        return [str(err)]
    problems = []

    def want(flag, value=True):
        if flags.get(flag) != value:
            problems.append(f"{flag} should be {value!r}")

    want("-p")
    want("--setting-sources", "user")
    want("--strict-mcp-config")
    want("--permission-mode", "dontAsk")
    want("--max-turns", str(job.max_turns))
    want("--model", job.model)
    want("--output-format", "stream-json")
    want("--verbose")
    want("--disallowedTools", "WebFetch,WebSearch")
    try:
        settings = json.loads(flags.get("--settings", "null"))
    except json.JSONDecodeError:
        settings = None
    if not isinstance(settings, dict):
        return [*problems, "--settings is not a JSON object"]
    if settings.get("disableAllHooks") is not True:
        problems.append("disableAllHooks is not true")
    if settings.get("permissions", {}).get("deny") != list(FORBIDDEN_TOOLS):
        problems.append("WebFetch/WebSearch are not denied in settings")
    if stage in MODEL_STAGES:
        want("--tools", "")
        want("--allowedTools", "")
        want(
            "--json-schema",
            json.dumps(SCHEMA, sort_keys=True, separators=(",", ":")),
        )
        if "sandbox" in settings:
            problems.append("a tool-less stage has no sandbox")
    else:
        want("--tools", FILE_TOOLS + ",Bash")
        want("--allowedTools", FILE_TOOLS + "," + CHECK_RULES)
        if "--json-schema" in flags:
            problems.append("implement takes no schema")
        sandbox = settings.get("sandbox", {})
        expected = {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": False,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": list(SANDBOX_DOMAINS)},
        }
        if sandbox != expected:
            problems.append(f"sandbox settings are {sandbox!r}")
    if plan_route:
        if "--bare" in flags:
            problems.append("--bare on the plan route")
        if "--max-budget-usd" in flags:
            problems.append("a $ cap on the plan route")
    else:
        want("--bare")
        want("--max-budget-usd", str(job.usd_cap))
    return problems


# --- the whole call --------------------------------------------------------


@pytest.mark.parametrize("stage", ALL_STAGES)
@pytest.mark.parametrize(("route", "plan"), ROUTES)
def test_every_call_passes_the_whole_lockdown(make_job, stage, route, plan):
    job, argv = build(make_job, stage, route)
    assert lockdown_problems(argv, stage=stage, plan_route=plan, job=job) == []


@pytest.mark.parametrize("stage", ALL_STAGES)
@pytest.mark.parametrize(("route", "plan"), ROUTES)
def test_removing_any_argument_breaks_the_lockdown(
    make_job, stage, route, plan
):
    job, argv = build(make_job, stage, route)
    for index in range(len(argv)):
        cut = argv[:index] + argv[index + 1 :]
        problems = lockdown_problems(
            cut, stage=stage, plan_route=plan, job=job
        )
        assert problems, f"removing {argv[index]!r} went unnoticed"


def test_the_prompt_is_never_in_argv(make_job):
    job, argv = build(make_job)
    assert not any(job.spec_text.strip()[:20] in word for word in argv)


# --- one test per required flag --------------------------------------------


def flag_value(argv, flag):
    return argv[argv.index(flag) + 1]


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_setting_sources_is_user_only(make_job, stage):
    _, argv = build(make_job, stage)
    assert flag_value(argv, "--setting-sources") == "user"


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_strict_mcp_config_is_always_passed(make_job, stage):
    _, argv = build(make_job, stage)
    assert "--strict-mcp-config" in argv
    assert "--mcp-config" not in argv


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_settings_disable_all_hooks(make_job, stage):
    _, argv = build(make_job, stage)
    settings = json.loads(flag_value(argv, "--settings"))
    assert settings["disableAllHooks"] is True


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_permission_mode_is_dont_ask(make_job, stage):
    _, argv = build(make_job, stage)
    assert flag_value(argv, "--permission-mode") == "dontAsk"


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_allowed_tools_is_always_passed(make_job, stage):
    _, argv = build(make_job, stage)
    assert argv.count("--allowedTools") == 1


@pytest.mark.parametrize("turns", [1, 7, 40])
def test_max_turns_comes_from_the_job(make_job, turns):
    job = make_job(max_turns=turns)
    argv = build_command(job, stage="implement", plan_route=False, schema=None)
    assert flag_value(argv, "--max-turns") == str(turns)


def test_the_model_is_the_jobs_pinned_id(make_job):
    job = make_job(model="claude-sonnet-5-5")
    argv = build_command(job, stage="implement", plan_route=False, schema=None)
    assert flag_value(argv, "--model") == "claude-sonnet-5-5"


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_output_is_verbose_stream_json(make_job, stage):
    _, argv = build(make_job, stage)
    assert flag_value(argv, "--output-format") == "stream-json"
    assert "--verbose" in argv


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_web_tools_are_disallowed_on_every_call(make_job, stage):
    _, argv = build(make_job, stage)
    assert flag_value(argv, "--disallowedTools") == "WebFetch,WebSearch"
    settings = json.loads(flag_value(argv, "--settings"))
    assert settings["permissions"]["deny"] == ["WebFetch", "WebSearch"]


# --- implement vs model stages ---------------------------------------------


def test_implement_runs_in_a_fail_closed_sandbox(make_job):
    _, argv = build(make_job)
    sandbox = json.loads(flag_value(argv, "--settings"))["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True


def test_implement_egress_is_pypi_only_by_default(make_job):
    _, argv = build(make_job)
    sandbox = json.loads(flag_value(argv, "--settings"))["sandbox"]
    assert sandbox["network"]["allowedDomains"] == [
        "pypi.org",
        "files.pythonhosted.org",
    ]


def test_extra_domains_are_appended_once(make_job):
    _, argv = build(
        make_job, extra_domains=("registry.example.org", "pypi.org")
    )
    sandbox = json.loads(flag_value(argv, "--settings"))["sandbox"]
    assert sandbox["network"]["allowedDomains"] == [
        "pypi.org",
        "files.pythonhosted.org",
        "registry.example.org",
    ]


@pytest.mark.parametrize(
    "domain",
    ["*", "https://evil.example", "evil.example/path", "localhost", "a b.c"],
)
def test_extra_domains_must_be_plain_hostnames(make_job, domain):
    with pytest.raises(ValueError, match="plain domain"):
        build(make_job, extra_domains=(domain,))


def test_sandbox_auto_allow_and_unsandboxed_retry_are_off(make_job):
    _, argv = build(make_job)
    sandbox = json.loads(flag_value(argv, "--settings"))["sandbox"]
    assert sandbox["autoAllowBashIfSandboxed"] is False
    assert sandbox["allowUnsandboxedCommands"] is False


def test_implement_bash_is_scoped_to_the_check_commands(make_job):
    job = make_job(check_commands=("uv run pytest -q", "make check"))
    argv = build_command(job, stage="implement", plan_route=False, schema=None)
    allowed = flag_value(argv, "--allowedTools").split(",")
    assert allowed == [
        *IMPLEMENT_TOOLS,
        "Bash(uv run pytest -q *)",
        "Bash(make check *)",
    ]
    assert "Bash" not in allowed


def test_implement_tools_flag_names_only_the_needed_builtins(make_job):
    _, argv = build(make_job)
    assert flag_value(argv, "--tools") == "Read,Edit,Write,Glob,Grep,Bash"


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_model_stages_are_tool_less(make_job, stage):
    _, argv = build(make_job, stage)
    assert flag_value(argv, "--tools") == ""
    assert flag_value(argv, "--allowedTools") == ""


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_model_stages_pass_the_record_schema(make_job, stage):
    _, argv = build(make_job, stage)
    assert json.loads(flag_value(argv, "--json-schema")) == SCHEMA


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_model_stages_have_no_sandbox_settings(make_job, stage):
    _, argv = build(make_job, stage)
    assert "sandbox" not in json.loads(flag_value(argv, "--settings"))


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_a_model_stage_without_a_schema_is_refused(make_job, stage):
    job = make_job()
    with pytest.raises(ValueError, match="json-schema"):
        build_command(job, stage=stage, plan_route=False, schema=None)


def test_implement_with_a_schema_is_refused(make_job):
    job = make_job()
    with pytest.raises(ValueError, match="no --json-schema"):
        build_command(job, stage="implement", plan_route=False, schema=SCHEMA)


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_model_stages_take_no_domains(make_job, stage):
    with pytest.raises(ValueError, match="no shell"):
        build(make_job, stage, extra_domains=("example.org",))


def test_an_unknown_stage_is_refused(make_job):
    job = make_job()
    with pytest.raises(ValueError, match="unknown stage"):
        build_command(job, stage="verify", plan_route=False, schema=None)


# --- routes ----------------------------------------------------------------


@pytest.mark.parametrize("stage", ALL_STAGES)
def test_bare_only_on_the_api_route(make_job, stage):
    _, api = build(make_job, stage, Route.API)
    _, plan = build(make_job, stage, Route.PLAN)
    assert "--bare" in api
    assert "--bare" not in plan


def test_the_api_route_passes_the_task_usd_cap(make_job):
    job = make_job(usd_cap=Decimal("0.25"))
    argv = build_command(job, stage="implement", plan_route=False, schema=None)
    assert flag_value(argv, "--max-budget-usd") == "0.25"


def test_the_plan_route_has_no_usd_cap(make_job):
    _, argv = build(make_job, route=Route.PLAN)
    assert "--max-budget-usd" not in argv


@pytest.mark.parametrize(
    ("route", "plan"), [(Route.API, True), (Route.PLAN, False)]
)
def test_plan_route_must_agree_with_the_job(make_job, route, plan):
    job = make_job(route=route)
    with pytest.raises(ValueError, match="disagrees"):
        build_command(job, stage="implement", plan_route=plan, schema=None)


# --- forbidden tools -------------------------------------------------------


def test_no_stage_list_names_a_web_tool():
    for stage, tools in STAGE_TOOLS.items():
        for tool in tools:
            assert tool not in FORBIDDEN_TOOLS, stage


@pytest.mark.parametrize(
    "tool",
    [
        "WebFetch",
        "WebSearch",
        "webfetch",
        "WEBSEARCH",
        "WebFetch(domain:pypi.org)",
        "WebSearch(*)",
    ],
)
@pytest.mark.parametrize("stage", ALL_STAGES)
def test_asking_for_a_web_tool_raises(make_job, tool, stage):
    with pytest.raises(ForbiddenTool):
        build(make_job, stage, extra_tools=(tool,))


@pytest.mark.parametrize(
    "tool",
    ["Bash", "Bash(*)", "Bash( * )", "Bash(* --version)", "Edit", "mcp__x__y"],
)
def test_unscoped_or_mcp_extra_tools_raise(make_job, tool):
    with pytest.raises(ForbiddenTool):
        build(make_job, extra_tools=(tool,))


def test_a_scoped_extra_rule_is_added_to_implement(make_job):
    _, argv = build(make_job, extra_tools=("Bash(uv run mypy *)",))
    allowed = flag_value(argv, "--allowedTools").split(",")
    assert allowed[-1] == "Bash(uv run mypy *)"


@pytest.mark.parametrize("stage", sorted(MODEL_STAGES))
def test_model_stages_take_no_extra_tools(make_job, stage):
    with pytest.raises(ForbiddenTool, match="tool-less"):
        build(make_job, stage, extra_tools=("Read(./src/x.py)",))


def test_bash_rules_keep_the_space_before_the_star():
    assert bash_rules(["uv run pytest"]) == ("Bash(uv run pytest *)",)


def test_allowed_tools_for_implement_holds_no_web_tool(make_job):
    tools = allowed_tools(make_job(), "implement")
    assert not {t.split("(")[0] for t in tools} & set(FORBIDDEN_TOOLS)


def test_settings_are_compact_sorted_json(make_job):
    _, argv = build(make_job)
    raw = flag_value(argv, "--settings")
    assert raw == json.dumps(
        stage_settings("implement"), sort_keys=True, separators=(",", ":")
    )
