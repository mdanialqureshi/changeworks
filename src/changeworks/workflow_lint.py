"""Lint a Changeworks workflow file (DESIGN §2.4, §8 "Local tests").

``lint(path_or_text)`` returns every :class:`Finding`; an empty list
means the workflow may be installed. ``python -m
changeworks.workflow_lint <file>...`` prints the findings and exits 1
if there are any.

Rules (``Finding.rule``), each checked statically, nothing executed:

``parse-error``
    the file is not a YAML mapping.
``missing-permissions``
    no top-level ``permissions`` key.
``forbidden-trigger``
    ``pull_request_target``, or any trigger whose name ends in
    ``comment`` (``issue_comment``, ``pull_request_review_comment``,
    ``discussion_comment``, ``commit_comment``).
``id-token-outside-report``
    an ``id-token`` permission other than ``none`` at workflow level or
    in any job other than ``report``.
``broad-permissions``
    ``permissions: write-all`` or ``read-all`` anywhere (``write-all``
    includes ``id-token``).
``model-credential-scope``
    ``CLAUDE_CODE_OAUTH_TOKEN``, ``ANTHROPIC_API_KEY`` or
    ``ANTHROPIC_AUTH_TOKEN`` (as an env key or a ``secrets.`` reference)
    anywhere except the ``env:`` of a step whose ``run`` invokes
    ``claude``; also ``secrets: inherit`` and ``toJSON(secrets)``.
``both-credentials``
    one ``claude`` step that can see an API key and the plan token (an
    ``ANTHROPIC_API_KEY`` always wins in ``-p``; §2.4 "Credentials").
``claude-lockdown``
    a ``claude`` invocation without ``--setting-sources user``,
    ``--strict-mcp-config``, ``--permission-mode dontAsk``, an integer
    ``--max-turns``, a pinned ``--model`` (``claude-*``, not an alias,
    not ``*-latest``), or a ``--settings`` file or inline JSON with
    ``disableAllHooks: true``, ``sandbox.enabled: true``,
    ``sandbox.failIfUnavailable: true``,
    ``sandbox.allowUnsandboxedCommands: false`` and a
    ``sandbox.network.allowedDomains`` list; or one that has neither
    ``--allowedTools`` nor ``--tools ""``, has ``--tools ""`` without
    ``--json-schema``, or passes ``--dangerously-skip-permissions``,
    ``--allow-dangerously-skip-permissions``, ``--mcp-config`` or
    ``--plugin-dir``.
``web-tools``
    ``WebFetch`` or ``WebSearch`` in ``--allowedTools``, ``--tools`` or
    the settings' ``permissions.allow``.
``unpinned-action``
    a ``uses:`` that is not ``owner/repo[/path]@<40 hex>``, a local
    ``./`` action, or a ``docker://`` image without ``@sha256:``.
``placeholder-sha``
    a ``uses:`` pinned to an obviously fake SHA (one repeated
    character) or marked ``PLACEHOLDER`` in its line's comment.
``install-placeholder``
    an install-time token such as ``__FACTORY_COMMIT__`` left in a
    non-comment line (templates/README.md says what to fill in).
``unpinned-package``
    a ``git+https://...@<ref>`` whose ref is not a 40-hex commit.
``persist-credentials``
    an ``actions/checkout`` step without ``persist-credentials: false``.
``implement-timeout``
    a job ``implement`` without an integer ``timeout-minutes`` in 1-35.
``secrets-in-verify``
    any ``secrets`` reference in the ``verify`` job, or a non-model
    secret in workflow-level ``env`` (which ``verify`` inherits).
``expression-in-run``
    ``${{`` inside a ``run:`` script; values go through ``env:``
    (GitHub's script-injection guidance).
``think-lockdown``
    a job ``think`` (a model stage's tool-less run) that checks out the
    repository (any ``actions/checkout`` step), has ``permissions`` other
    than ``{}`` (so no ``id-token`` and no token scope), or runs a
    ``claude`` call that could use a tool: ``--tools`` must be given and
    be exactly ``""``, and every ``--allowedTools`` value must be ``""``.
``scripted-mode``
    a step that runs ``claude`` with a model credential in its ``env``
    and could run in scripted mode: neither its own ``if:`` nor its
    job's has ``vars.CHANGEWORKS_ENGINE != 'scripted'`` as a top-level
    ``&&`` term; or a step that runs the scripted engine
    (``-m changeworks.jobs.scripted``) without
    ``vars.CHANGEWORKS_ENGINE == 'scripted'`` the same way.

Baseline mode only (a workflow with a step that uses
``anthropics/claude-code-action``; DESIGN §4 "Bought baseline"):

``baseline-action``
    the action's step: pinned to another commit than the one whose
    ``action.yml`` gave :data:`BASELINE_INPUTS`; an input not in that
    list; no ``claude_code_oauth_token`` from
    ``secrets.CLAUDE_CODE_OAUTH_TOKEN``; a ``github_token`` that is not
    an earlier ``actions/create-github-app-token`` step's
    ``outputs.token``; ``use_commit_signing`` not ``true``; no
    ``label_trigger``; any of :data:`BASELINE_FORBIDDEN_INPUTS` (other
    credentials and clouds, non-write users and bots, plugins, custom
    executables, extra permissions); ``show_full_output`` true;
    ``restrict_untrusted_prs`` false.
``baseline-trigger``
    any trigger but ``issues`` with ``types: [labeled]``.
``baseline-permissions``
    the action's job without ``permissions``, or granting anything
    beyond ``contents: read``.
``baseline-app-token``
    no App token step before the action; or one that asks for other
    than ``permission-contents``, ``permission-issues`` and
    ``permission-pull-requests`` (each ``write``, all three), sets
    ``owner``, ``repositories`` or ``enterprise`` (so the token covers
    the current repository only), or sets ``skip-token-revoke: true``.
``baseline-label``
    no ``run-name`` naming ``billing_mode``, or no
    ``actions/upload-artifact`` step named ``changeworks-baseline``
    with ``if: always()`` (what ``changeworks baseline record`` reads).

In baseline mode ``claude-lockdown``, ``unscoped-bash`` and
``web-tools`` read the action's ``claude_args`` and ``settings``;
``implement-timeout`` also covers the action's job; every ``id-token``
is ``id-token-outside-report``.

Decisions where the design is silent:

* The checks above are the minimum the design names plus the cheap ones
  that close an obvious bypass of them (``write-all``, ``secrets:
  inherit``, ``toJSON(secrets)``, the unsandboxed retry, expressions in
  scripts). ``persist-credentials`` is required on every checkout, not
  only in ``implement``.
* Job identity is the job id: only the job named ``report`` may hold
  ``id-token``; only ``verify`` is checked for secrets; only ``think``
  is held to ``think-lockdown`` (its ``id-token`` is also
  ``id-token-outside-report``).
* A ``claude`` invocation is a shell command (split on ``;``, ``&&``,
  ``||``, ``|``, newlines, after joining ``\\`` continuations) whose
  command word is ``claude`` or ends in ``/claude``, after any leading
  ``VAR=value``, ``env``, ``exec``, ``command``, ``nice`` or
  ``timeout N``.
* ``$NAME`` and ``${NAME}`` in flag values resolve from the step, job
  and workflow ``env`` (literal values only); ``$GITHUB_WORKSPACE`` is
  the repo root. A relative ``--settings`` path resolves against the
  repo root: the workflow file's ``.github/workflows/..`` parent, or
  the ``repo_root`` argument. A settings value that cannot be resolved
  is a ``claude-lockdown`` finding: unchecked means unsafe.
* **Scripted mode is proven by the ``if:`` alone** (``scripted-mode``).
  A skipped step's ``env`` is never evaluated, so a guarded token step
  never puts the secret into any environment. The guard must be a
  top-level ``&&`` term of the step's or the job's ``if:`` (``${{ }}``
  optional; case, spaces and the operand order are ignored, since
  GitHub compares case-insensitively); an ``if:`` with a top-level
  ``||``, or none, proves nothing and fails. The rule holds for every
  workflow, with or without scripted steps: a credential step without
  the guard would run Claude Code when ``cloud-check`` asked for $0.
  A credential outside a ``claude`` step's ``env`` is already
  ``model-credential-scope`` and is not repeated here.
* ``lint`` takes a :class:`~pathlib.Path` (read as a file) or a ``str``
  (read as a file if it names an existing file and has no newline,
  otherwise linted as YAML text).

Rules decided here for the bought baseline (DESIGN §4 names the flags,
not the lint). The action builds its own ``claude`` command inside a
composite action, so a rule that reads a ``run: claude`` step cannot
see it; the same rule is applied to what the workflow does control.
Sources: the action's public files at the pinned commit, read on 26 Nov
2026 (``templates/baseline.yml`` lists them).

* **Baseline mode is on when any step uses the action** (``mode=
  "auto"``), and it adds rules: every factory rule still runs, so
  adding the action to ``changeworks.yml`` weakens nothing. The one
  widening is the credential slot: the plan token may be the action's
  ``claude_code_oauth_token`` input (the action never runs a ``claude``
  step of ours), and that step is held to every ``baseline-*`` rule.
* **claude-lockdown reads claude_args**: the same ``--setting-sources
  user`` (the action's default is user, project and local, so without
  it the repo's ``.claude/settings.json`` loads), ``--strict-mcp-config``,
  ``--permission-mode dontAsk`` (the action passes its own mode first;
  the last wins), integer ``--max-turns``, pinned ``--model`` and
  ``--allowedTools``; and the same settings keys, read from the
  ``settings`` input (or ``--settings``). ``${{ env.NAME }}`` resolves
  from literal ``env`` and ``${{ github.workspace }}`` is the repo root;
  anything else unresolved fails, as for the factory.
* **Not applied to the action's command**: ``--tools ""`` and
  ``--json-schema`` (the action needs its file and comment tools), and
  the factory's ``mcp__*`` deny: the action's own servers
  (``github_comment``, ``github_file_ops``) are how it comments and
  commits. ``--strict-mcp-config`` keeps every other server out, and an
  ``mcp__`` rule in ``--allowedTools`` must name one of those two
  servers. ``--mcp-config`` from the workflow stays forbidden (the
  action adds its own).
* **CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1 on the action's step env**: the
  action copies its environment to Claude Code, so the step env is
  where the flag reaches it.
* **Commits through the API** (``use_commit_signing: true``): Claude
  Code then gets no git push wrappers and the sandbox needs no route to
  github.com.
* **Inputs are checked against one release's action.yml**: GitHub only
  warns on an unknown input, so a misspelt lock-down input would be
  dropped silently. Moving the pin is a ``baseline-action`` finding
  until :data:`BASELINE_INPUTS` and :data:`BASELINE_SHA` are re-read.
* **Write power lives in the App token**, minted per run for this repo
  with three permissions; the job's ``GITHUB_TOKEN`` reads only. The
  baseline needs no ``id-token`` at all: with ``github_token`` given,
  the action never asks for an OIDC token.
* ``scripted-mode``, ``think-lockdown`` and ``secrets-in-verify`` read
  ``run: claude`` steps and the factory's job names; the baseline has
  neither, so they find nothing there.

Not checked here (cloud only, DESIGN §2.4 table): that the callback role
refuses a branch copy of ``changeworks.yml`` or the baseline workflow;
that the App is installed on selected repositories only.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

MODEL_KEYS = frozenset(
    {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}
)
PLAN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"
API_KEYS = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})
MODEL_ALIASES = frozenset(
    {"haiku", "sonnet", "opus", "fable", "default", "best", "opusplan"}
)
WEB_TOOLS = ("webfetch", "websearch")
FORBIDDEN_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--mcp-config",
    "--plugin-dir",
)
IMPLEMENT_MAX_MINUTES = 35
ENGINE_VAR = "vars.changeworks_engine"
LIVE_GUARD = f"{ENGINE_VAR}!='scripted'"
SCRIPTED_GUARD = f"{ENGINE_VAR}=='scripted'"
_SCRIPTED_JOB = re.compile(r"-m\s+changeworks\.jobs\.scripted\b")

Mode = Literal["auto", "factory", "baseline"]
BASELINE_ACTION = "anthropics/claude-code-action"
BASELINE_SHA = "4d75e5f390ee76b2e09c1980ecc99ff3a2e088c8"
"""v1.0.275, whose action.yml gave :data:`BASELINE_INPUTS` (26 Nov 2026)."""
BASELINE_INPUTS = frozenset(
    {
        "trigger_phrase",
        "assignee_trigger",
        "label_trigger",
        "base_branch",
        "branch_prefix",
        "branch_name_template",
        "allowed_bots",
        "allowed_non_write_users",
        "restrict_untrusted_prs",
        "include_comments_by_actor",
        "exclude_comments_by_actor",
        "prompt",
        "settings",
        "anthropic_api_key",
        "claude_code_oauth_token",
        "anthropic_federation_rule_id",
        "anthropic_organization_id",
        "anthropic_service_account_id",
        "anthropic_workspace_id",
        "anthropic_oidc_audience",
        "github_token",
        "use_bedrock",
        "use_vertex",
        "use_foundry",
        "claude_args",
        "additional_permissions",
        "use_sticky_comment",
        "classify_inline_comments",
        "use_commit_signing",
        "ssh_signing_key",
        "bot_id",
        "bot_name",
        "track_progress",
        "include_fix_links",
        "path_to_claude_code_executable",
        "path_to_bun_executable",
        "display_report",
        "show_full_output",
        "plugins",
        "plugin_marketplaces",
    }
)
BASELINE_FORBIDDEN_INPUTS = frozenset(
    {
        "anthropic_api_key",
        "anthropic_federation_rule_id",
        "anthropic_organization_id",
        "anthropic_service_account_id",
        "anthropic_workspace_id",
        "anthropic_oidc_audience",
        "use_bedrock",
        "use_vertex",
        "use_foundry",
        "allowed_bots",
        "allowed_non_write_users",
        "additional_permissions",
        "ssh_signing_key",
        "path_to_claude_code_executable",
        "path_to_bun_executable",
        "plugins",
        "plugin_marketplaces",
    }
)
"""Inputs the baseline never sets (a value of ``false`` or "" is unset)."""
APP_TOKEN_ACTION = "actions/create-github-app-token"
APP_TOKEN_PERMISSIONS = {
    "permission-contents": "write",
    "permission-issues": "write",
    "permission-pull-requests": "write",
}
APP_TOKEN_SCOPE_INPUTS = ("owner", "repositories", "enterprise")
BASELINE_MCP_SERVERS = ("mcp__github_comment__", "mcp__github_file_ops__")
BASELINE_ARTIFACT = "changeworks-baseline"
SCRUB = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
_ENV_EXPR = re.compile(r"\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_WORKSPACE_EXPR = re.compile(r"\$\{\{\s*github\.workspace\s*\}\}/?")
_STEP_TOKEN = re.compile(
    r"\$\{\{\s*steps\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.token\s*\}\}"
)

_SHA = re.compile(r"[0-9a-f]{40}")
_ACTION = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[^@\s]+)?@(\S+)")
_SECRET_REF = re.compile(r"secrets\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)")
_ANY_SECRET = re.compile(r"secrets\s*[.\[]", re.IGNORECASE)
_TOJSON_SECRETS = re.compile(r"tojson\s*\(\s*secrets\s*\)", re.IGNORECASE)
_INSTALL_TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")
_GIT_URL_REF = re.compile(r"git\+https?://[^\s\"'@]+@([^\s\"'#]+)")
_VAR = re.compile(
    r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"
)
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", "\n"})
_REDIRECTS = frozenset({"<", ">", ">>", "<<", "<<<", ">&", "<&", "2>"})
_PREFIX_WORDS = frozenset({"env", "exec", "command", "nice", "sudo"})


@dataclass(frozen=True)
class Finding:
    """One broken rule: its code, a message, and where it was found."""

    rule: str
    message: str
    where: str

    def __str__(self) -> str:
        return f"{self.where}: [{self.rule}] {self.message}"


# --- entry point ------------------------------------------------------------


def lint(
    path_or_text: str | Path,
    *,
    repo_root: Path | None = None,
    mode: Mode = "auto",
) -> list[Finding]:
    """Every finding for one workflow file or YAML text.

    ``mode="auto"`` lints in baseline mode when a step uses
    ``anthropics/claude-code-action``, else factory mode.
    """
    text, root = _load(path_or_text, repo_root)
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return [Finding("parse-error", f"not valid YAML: {exc}", "file")]
    if not isinstance(doc, dict):
        return [Finding("parse-error", "not a YAML mapping", "file")]
    linter = _Linter(doc, text, root)
    if mode == "baseline" or (mode == "auto" and linter.action_steps()):
        linter.baseline = True
    return linter.run()


def _load(
    path_or_text: str | Path, repo_root: Path | None
) -> tuple[str, Path | None]:
    path: Path | None = None
    if isinstance(path_or_text, Path):
        path = path_or_text
    elif "\n" not in path_or_text and Path(path_or_text).is_file():
        path = Path(path_or_text)
    if path is None:
        return str(path_or_text), repo_root
    text = path.read_text(encoding="utf-8")
    if repo_root is None:
        parent = path.resolve().parent
        is_installed = (
            parent.name == "workflows" and parent.parent.name == ".github"
        )
        repo_root = parent.parent.parent if is_installed else parent
    return text, repo_root


# --- the linter -------------------------------------------------------------


class _Linter:
    def __init__(self, doc: dict[Any, Any], text: str, root: Path | None):
        self.doc = doc
        self.text = text
        self.root = root
        self.findings: list[Finding] = []
        jobs = doc.get("jobs")
        self.jobs: dict[str, Any] = jobs if isinstance(jobs, dict) else {}
        self.baseline = False

    def action_steps(self) -> list[tuple[str, int, dict[str, Any]]]:
        """``(job, index, step)`` for every step that uses the action."""
        return [
            (str(name), index, step)
            for name, job in self.jobs.items()
            for index, step in _steps(job)
            if _uses(step, BASELINE_ACTION)
        ]

    def add(self, rule: str, message: str, where: str) -> None:
        finding = Finding(rule, message, where)
        if finding not in self.findings:
            self.findings.append(finding)

    def run(self) -> list[Finding]:
        self.permissions()
        self.triggers()
        self.credentials()
        self.claude_steps()
        self.actions()
        self.raw_text()
        self.checkouts()
        self.implement_timeout()
        self.verify_secrets()
        self.run_expressions()
        self.think_job()
        self.scripted_mode()
        if self.baseline:
            self.baseline_rules()
        return self.findings

    # -- permissions and triggers --------------------------------------------

    def permissions(self) -> None:
        if "permissions" not in self.doc:
            self.add(
                "missing-permissions",
                "set top-level permissions (use {} and grant per job)",
                "permissions",
            )
        places: list[tuple[str, str | None, Any]] = [
            ("permissions", None, self.doc.get("permissions"))
        ]
        for name, job in self.jobs.items():
            if isinstance(job, dict) and "permissions" in job:
                places.append(
                    (f"jobs.{name}.permissions", str(name), job["permissions"])
                )
        for where, job_name, perms in places:
            if perms in ("write-all", "read-all"):
                self.add(
                    "broad-permissions",
                    f"{perms} grants every scope; list scopes instead",
                    where,
                )
            if not isinstance(perms, dict):
                continue
            level = perms.get("id-token")
            if level is None or str(level) == "none":
                continue
            if self.baseline:
                self.add(
                    "id-token-outside-report",
                    "the baseline holds no id-token: with github_token "
                    "set the action never asks for an OIDC token",
                    f"{where}.id-token",
                )
            elif job_name != "report":
                self.add(
                    "id-token-outside-report",
                    "only the report job may hold id-token",
                    f"{where}.id-token",
                )

    def triggers(self) -> None:
        on = self.doc.get("on", self.doc.get(True))
        if isinstance(on, str):
            names = [on]
        elif isinstance(on, (list, dict)):
            names = [str(n) for n in on]
        else:
            names = []
        for name in names:
            if name == "pull_request_target" or name.endswith("comment"):
                self.add(
                    "forbidden-trigger",
                    f"{name} runs on others' input; use workflow_dispatch",
                    f"on.{name}",
                )

    # -- credentials ----------------------------------------------------------

    def credentials(self) -> None:
        for where, key, value in _walk(self.doc, ""):
            allowed = self._claude_env_slot(where)
            if key == "secrets" and value == "inherit":
                self.add(
                    "model-credential-scope",
                    "secrets: inherit hands every secret to the callee",
                    where,
                )
            if isinstance(value, str) and _TOJSON_SECRETS.search(value):
                self.add(
                    "model-credential-scope",
                    "toJSON(secrets) exposes every secret",
                    where,
                )
            named = isinstance(key, str) and key in MODEL_KEYS
            refs = (
                {m.upper() for m in _SECRET_REF.findall(value)}
                if isinstance(value, str)
                else set()
            )
            if (named or refs & MODEL_KEYS) and not allowed:
                self.add(
                    "model-credential-scope",
                    "the model credential may appear only in the env: of "
                    "the one step that runs claude",
                    where,
                )
        for name, job in self.jobs.items():
            for index, step in _steps(job):
                env = step.get("env")
                if not _invokes_claude(step) or not isinstance(env, dict):
                    continue
                keys = set(env) & MODEL_KEYS
                if PLAN_KEY in keys and keys & API_KEYS:
                    self.add(
                        "both-credentials",
                        "an API key always wins over the plan token in -p; "
                        "give the claude step one credential",
                        f"jobs.{name}.steps[{index}].env",
                    )

    def _claude_env_slot(self, where: str) -> bool:
        match = re.fullmatch(
            r"jobs\.([^.]+)\.steps\[(\d+)\]\.(env|with)\.([^.]+)", where
        )
        if not match:
            return False
        job = self.jobs.get(match.group(1))
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            return False
        step = steps[int(match.group(2))]
        if not isinstance(step, dict):
            return False
        if match.group(3) == "with":
            # Baseline mode: the action's plan-token input is the slot.
            return (
                self.baseline
                and match.group(4) == "claude_code_oauth_token"
                and _uses(step, BASELINE_ACTION)
            )
        return _invokes_claude(step)

    # -- claude invocations ---------------------------------------------------

    def claude_steps(self) -> None:
        workflow_env = _literal_env(self.doc.get("env"))
        for name, job in self.jobs.items():
            job_env = _literal_env(job.get("env"))
            for index, step in _steps(job):
                run = step.get("run")
                if not isinstance(run, str):
                    continue
                env = {
                    **workflow_env,
                    **job_env,
                    **_literal_env(step.get("env")),
                }
                where = f"jobs.{name}.steps[{index}]"
                for argv in claude_invocations(run):
                    self.check_claude(argv, env, where)

    def check_claude(
        self,
        argv: list[str],
        env: Mapping[str, str],
        where: str,
        *,
        action_settings: str | None = None,
    ) -> None:
        """Check one ``claude`` command line (``argv[0]`` is the command).

        ``action_settings`` marks the baseline action's ``claude_args``
        (its ``settings`` input, possibly ``""``): the action supplies
        its own tools, so ``--tools ""`` does not apply and ``mcp__``
        rules must name the action's servers.
        """
        flags = _parse_flags(argv[1:])
        action = action_settings is not None

        def lockdown(message: str) -> None:
            self.add("claude-lockdown", message, where)

        def value(flag: str) -> str | None:
            values = flags.get(flag)
            if not values:
                return None
            if action:  # GitHub expands no $NAME in a with: value
                return values[-1]
            return self._resolve(values[0], env)

        if value("--setting-sources") != "user":
            lockdown("claude must pass --setting-sources user")
        if "--strict-mcp-config" not in flags:
            lockdown("claude must pass --strict-mcp-config")
        if value("--permission-mode") != "dontAsk":
            lockdown("claude must pass --permission-mode dontAsk")
        turns = value("--max-turns")
        if turns is None or not turns.isdigit() or int(turns) < 1:
            lockdown("claude must pass an integer --max-turns")
        model = value("--model")
        if not _pinned_model(model):
            lockdown(f"claude must pass a pinned --model, not {model!r}")
        for flag in FORBIDDEN_FLAGS:
            if flag in flags:
                lockdown(f"claude must not pass {flag}")
        allowed = flags.get("--allowedTools", []) + flags.get(
            "--allowed-tools", []
        )
        tools = flags.get("--tools")
        toolless = tools is not None and tools[:1] == [""]
        if action:
            if not any(rule for rule in _tool_rules(allowed)):
                lockdown("claude_args must pass --allowedTools")
            for rule in _tool_rules(allowed):
                if rule.startswith("mcp__") and not rule.startswith(
                    BASELINE_MCP_SERVERS
                ):
                    lockdown(
                        "only the action's own MCP tools "
                        f"({', '.join(BASELINE_MCP_SERVERS)}) may be "
                        f"allowed, not {rule!r}"
                    )
        elif not allowed and not toolless:
            lockdown('claude must pass --allowedTools or --tools ""')
        if not action and toolless and "--json-schema" not in flags:
            lockdown("a tool-less claude call must pass --json-schema")
        for tool_value in allowed:
            if _unscoped_bash(tool_value):
                self.add(
                    "unscoped-bash",
                    "Bash must be scoped to commands, e.g. "
                    f"'Bash(uv run pytest *)', not {tool_value!r}",
                    where,
                )
        for tool_value in allowed + (tools or []):
            if _names_web_tool(tool_value):
                self.add(
                    "web-tools",
                    f"WebFetch/WebSearch are not allowed: {tool_value!r}",
                    where,
                )
        if action and "--settings" not in flags:
            raw = (action_settings or "").removeprefix("./") or None
            self.check_settings(raw, {"--settings": []} if raw else {}, where)
        else:
            self.check_settings(value("--settings"), flags, where)

    def check_settings(
        self, raw: str | None, flags: Mapping[str, list[str]], where: str
    ) -> None:
        if "--settings" not in flags:
            self.add(
                "claude-lockdown",
                "claude must pass --settings"
                + (
                    " (or the action's settings input)"
                    if self.baseline
                    else ""
                ),
                where,
            )
            return
        settings, problem = self._read_settings(raw)
        if settings is None:
            self.add("claude-lockdown", problem, where)
            return
        sandbox = settings.get("sandbox")
        sandbox = sandbox if isinstance(sandbox, dict) else {}
        network = sandbox.get("network")
        network = network if isinstance(network, dict) else {}
        required = (
            (settings.get("disableAllHooks") is True, "disableAllHooks: true"),
            (sandbox.get("enabled") is True, "sandbox.enabled: true"),
            (
                sandbox.get("failIfUnavailable") is True,
                "sandbox.failIfUnavailable: true",
            ),
            (
                sandbox.get("allowUnsandboxedCommands") is False,
                "sandbox.allowUnsandboxedCommands: false",
            ),
            (
                isinstance(network.get("allowedDomains"), list),
                "a sandbox.network.allowedDomains list",
            ),
        )
        for ok, what in required:
            if not ok:
                self.add(
                    "claude-lockdown", f"claude settings need {what}", where
                )
        perms = settings.get("permissions")
        allow = perms.get("allow") if isinstance(perms, dict) else None
        for rule in allow if isinstance(allow, list) else []:
            if isinstance(rule, str) and _names_web_tool(rule):
                self.add(
                    "web-tools",
                    f"settings allow a web tool: {rule!r}",
                    where,
                )

    def _read_settings(
        self, raw: str | None
    ) -> tuple[dict[str, Any] | None, str]:
        if raw is None:
            return None, "claude --settings value could not be resolved"
        if raw.lstrip().startswith("{"):
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError:
                return None, "claude --settings inline JSON is invalid"
            if not isinstance(loaded, dict):
                return None, "claude --settings must be a JSON object"
            return loaded, ""
        if self.root is None:
            return None, f"no repo root to resolve --settings {raw!r}"
        if Path(raw).is_absolute() or "$" in raw:
            return None, f"--settings {raw!r} is outside the repo"
        path = (self.root / raw).resolve()
        if not path.is_relative_to(self.root.resolve()):
            return None, f"--settings {raw!r} is outside the repo"
        if not path.is_file():
            return None, f"--settings file {raw!r} not found in the repo"
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return None, f"--settings file {raw!r} is not valid JSON"
        if not isinstance(loaded, dict):
            return None, f"--settings file {raw!r} is not a JSON object"
        return loaded, ""

    def _resolve(self, raw: str, env: Mapping[str, str]) -> str:
        def sub(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            if name == "GITHUB_WORKSPACE":
                return "."
            return env.get(name, match.group(0))

        resolved = raw
        for _ in range(3):  # env values may name other env values
            resolved = _VAR.sub(sub, resolved)
        resolved = resolved.removeprefix("./")
        return resolved

    # -- actions, raw text, checkouts -----------------------------------------

    def actions(self) -> None:
        marked = _placeholder_lines(self.text)
        for where, key, value in _walk(self.doc, ""):
            if key != "uses" or not isinstance(value, str):
                continue
            if value in marked:
                self.add(
                    "placeholder-sha",
                    f"{value} is pinned to a placeholder; resolve the tag "
                    "to its commit SHA",
                    where,
                )
                continue
            problem = _pin_problem(value)
            if problem == "placeholder":
                self.add(
                    "placeholder-sha",
                    f"{value} is pinned to a placeholder SHA",
                    where,
                )
            elif problem:
                self.add("unpinned-action", f"{value}: {problem}", where)

    def raw_text(self) -> None:
        for number, line in enumerate(self.text.splitlines(), start=1):
            code = _strip_comment(line)
            for token in _INSTALL_TOKEN.findall(code):
                self.add(
                    "install-placeholder",
                    f"{token} must be filled in at install",
                    f"line {number}",
                )
            for ref in _GIT_URL_REF.findall(code):
                if not _SHA.fullmatch(ref) and not _INSTALL_TOKEN.search(ref):
                    self.add(
                        "unpinned-package",
                        f"git+ URL pinned to {ref!r}, not a commit SHA",
                        f"line {number}",
                    )

    def checkouts(self) -> None:
        for name, job in self.jobs.items():
            for index, step in _steps(job):
                uses = step.get("uses")
                if not (
                    isinstance(uses, str)
                    and uses.startswith("actions/checkout@")
                ):
                    continue
                with_ = step.get("with")
                persist = (
                    with_.get("persist-credentials")
                    if isinstance(with_, dict)
                    else None
                )
                if persist is not False and str(persist).lower() != "false":
                    self.add(
                        "persist-credentials",
                        "actions/checkout must set persist-credentials: false",
                        f"jobs.{name}.steps[{index}]",
                    )

    def implement_timeout(self) -> None:
        job = self.jobs.get("implement")
        if not isinstance(job, dict):
            return
        minutes = job.get("timeout-minutes")
        ok = (
            isinstance(minutes, int)
            and not isinstance(minutes, bool)
            and 0 < minutes <= IMPLEMENT_MAX_MINUTES
        )
        if not ok:
            self.add(
                "implement-timeout",
                f"implement needs timeout-minutes of 1-"
                f"{IMPLEMENT_MAX_MINUTES}, got {minutes!r}",
                "jobs.implement.timeout-minutes",
            )

    def verify_secrets(self) -> None:
        job = self.jobs.get("verify")
        if isinstance(job, dict):
            for where, key, value in _walk(job, "jobs.verify"):
                if key == "secrets" or (
                    isinstance(value, str) and _ANY_SECRET.search(value)
                ):
                    self.add(
                        "secrets-in-verify",
                        "the verify job runs patch code and holds no secrets",
                        where,
                    )
        env = self.doc.get("env")
        for key, value in env.items() if isinstance(env, dict) else []:
            if key in MODEL_KEYS or not isinstance(value, str):
                continue
            refs = {m.upper() for m in _SECRET_REF.findall(value)}
            if _ANY_SECRET.search(value) and not refs & MODEL_KEYS:
                self.add(
                    "secrets-in-verify",
                    "a workflow-level secret reaches the verify job",
                    f"env.{key}",
                )

    def think_job(self) -> None:
        job = self.jobs.get("think")
        if not isinstance(job, dict):
            return

        def add(message: str, where: str) -> None:
            self.add("think-lockdown", message, where)

        if job.get("permissions") != {}:
            add(
                "the think job needs permissions: {} (no token scope, no "
                "id-token)",
                "jobs.think.permissions",
            )
        for index, step in _steps(job):
            uses = step.get("uses")
            where = f"jobs.think.steps[{index}]"
            if isinstance(uses, str) and uses.startswith("actions/checkout"):
                add("the think job must not check out the repository", where)
            run = step.get("run")
            for argv in claude_invocations(
                run if isinstance(run, str) else ""
            ):
                flags = _parse_flags(argv[1:])
                tools = flags.get("--tools")
                if tools != [""]:
                    add('a think claude call must pass --tools ""', where)
                allowed = flags.get("--allowedTools", []) + flags.get(
                    "--allowed-tools", []
                )
                if any(value != "" for value in allowed):
                    add(
                        "a think claude call may allow no tool: "
                        f"{[v for v in allowed if v]!r}",
                        where,
                    )

    def scripted_mode(self) -> None:
        for name, job in self.jobs.items():
            job_if = job.get("if") if isinstance(job, dict) else None
            for index, step in _steps(job):
                where = f"jobs.{name}.steps[{index}]"
                guards = (step.get("if"), job_if)
                live = any(_guarded(g, LIVE_GUARD) for g in guards)
                only_scripted = any(
                    _guarded(g, SCRIPTED_GUARD) for g in guards
                )
                secret = _holds_credential(step.get("env"))
                if _invokes_claude(step) and secret and not live:
                    self.add(
                        "scripted-mode",
                        "a claude step with a model credential must not run "
                        "in scripted mode: give it if: "
                        "vars.CHANGEWORKS_ENGINE != 'scripted'",
                        where,
                    )
                run = step.get("run")
                replays = isinstance(run, str) and _SCRIPTED_JOB.search(run)
                if replays and not only_scripted:
                    self.add(
                        "scripted-mode",
                        "the scripted engine must run only in scripted mode: "
                        "give it if: vars.CHANGEWORKS_ENGINE == 'scripted'",
                        where,
                    )

    # -- baseline mode ---------------------------------------------------------

    def baseline_rules(self) -> None:
        self.baseline_triggers()
        self.baseline_label()
        workflow_env = _literal_env(self.doc.get("env"))
        for name, index, step in self.action_steps():
            job = self.jobs[name]
            env = {
                **workflow_env,
                **_literal_env(job.get("env")),
                **_literal_env(step.get("env")),
            }
            where = f"jobs.{name}.steps[{index}]"
            self.baseline_action(step, env, where)
            self.baseline_app_token(name, job, index, step, where)
            self.baseline_job(name, job)

    def baseline_action(
        self, step: dict[str, Any], env: Mapping[str, str], where: str
    ) -> None:
        def add(message: str) -> None:
            self.add("baseline-action", message, where)

        ref = str(step["uses"]).partition("@")[2]
        if _SHA.fullmatch(ref) and ref != BASELINE_SHA:
            add(
                f"pinned to {ref[:12]}, but the inputs were checked against "
                f"{BASELINE_SHA[:12]}: read the new release's action.yml, "
                "then update BASELINE_INPUTS and BASELINE_SHA"
            )
        raw_with = step.get("with")
        with_: dict[str, Any] = raw_with if isinstance(raw_with, dict) else {}
        for key in with_:
            if key not in BASELINE_INPUTS:
                add(f"{key!r} is not an input of the pinned action")
        for key in sorted(BASELINE_FORBIDDEN_INPUTS & set(with_)):
            if str(with_[key]).strip().lower() not in ("", "false"):
                add(f"the baseline never sets {key}")
        for key, bad in (
            ("show_full_output", "true"),
            ("restrict_untrusted_prs", "false"),
        ):
            if str(with_.get(key, "")).strip().lower() == bad:
                add(f"{key} must not be {bad}")
        token = with_.get("claude_code_oauth_token")
        refs = (
            {m.upper() for m in _SECRET_REF.findall(token)}
            if isinstance(token, str)
            else set()
        )
        if refs != {PLAN_KEY}:
            add(
                "claude_code_oauth_token must be "
                "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }} (the plan route)"
            )
        if str(with_.get("use_commit_signing", "")).lower() != "true":
            add("use_commit_signing must be true (commits via the API)")
        trigger = with_.get("label_trigger")
        if not isinstance(trigger, str) or not trigger.strip():
            add("label_trigger must name the label that starts a run")
        if str(env.get(SCRUB, "")) != "1":
            self.add(
                "claude-lockdown",
                f"the action's step env must set {SCRUB}: '1'",
                where,
            )
        args = with_.get("claude_args")
        text = _expr(str(args) if isinstance(args, str) else "", env)
        try:
            argv = ["claude", *shlex.split(text)]
        except ValueError:
            self.add("claude-lockdown", "claude_args does not parse", where)
            return
        settings = with_.get("settings")
        self.check_claude(
            argv,
            env,
            where,
            action_settings=_expr(str(settings), env)
            if isinstance(settings, str)
            else "",
        )

    def baseline_app_token(
        self,
        name: str,
        job: Any,
        index: int,
        step: dict[str, Any],
        where: str,
    ) -> None:
        minted = {
            str(s["id"]): (i, s)
            for i, s in _steps(job)
            if i < index and _uses(s, APP_TOKEN_ACTION) and s.get("id")
        }
        raw_with = step.get("with")
        given = (
            raw_with.get("github_token") if isinstance(raw_with, dict) else ""
        )
        match = _STEP_TOKEN.fullmatch(str(given or "").strip())
        if not minted:
            self.add(
                "baseline-app-token",
                f"no {APP_TOKEN_ACTION} step (with an id) before the action",
                f"jobs.{name}",
            )
        if not match or match.group(1) not in minted:
            self.add(
                "baseline-action",
                "github_token must be ${{ steps.<id>.outputs.token }} of an "
                f"earlier {APP_TOKEN_ACTION} step",
                where,
            )
            return
        app_index, app = minted[match.group(1)]
        app_where = f"jobs.{name}.steps[{app_index}]"
        app_with = app.get("with") if isinstance(app.get("with"), dict) else {}
        asked = {
            str(k): str(v).strip().lower()
            for k, v in app_with.items()
            if str(k).startswith("permission-")
        }
        if asked != APP_TOKEN_PERMISSIONS:
            wanted = ", ".join(
                f"{k}: {v}" for k, v in APP_TOKEN_PERMISSIONS.items()
            )
            self.add(
                "baseline-app-token",
                f"the App token must ask for exactly {wanted}; got {asked}",
                app_where,
            )
        for key in APP_TOKEN_SCOPE_INPUTS:
            if str(app_with.get(key) or "").strip():
                self.add(
                    "baseline-app-token",
                    f"{key} widens the token beyond this repository",
                    app_where,
                )
        if str(app_with.get("skip-token-revoke", "")).lower() == "true":
            self.add(
                "baseline-app-token",
                "skip-token-revoke keeps the token alive after the job",
                app_where,
            )

    def baseline_job(self, name: str, job: Any) -> None:
        minutes = job.get("timeout-minutes")
        if not (
            isinstance(minutes, int)
            and not isinstance(minutes, bool)
            and 0 < minutes <= IMPLEMENT_MAX_MINUTES
        ):
            self.add(
                "implement-timeout",
                f"the action's job needs timeout-minutes of 1-"
                f"{IMPLEMENT_MAX_MINUTES}, got {minutes!r}",
                f"jobs.{name}.timeout-minutes",
            )
        perms = job.get("permissions")
        where = f"jobs.{name}.permissions"
        if not isinstance(perms, dict):
            self.add(
                "baseline-permissions",
                "the action's job needs its own permissions (at most "
                "contents: read); writes go through the App token",
                where,
            )
            return
        for scope, level in perms.items():
            if (str(scope), str(level)) != ("contents", "read") and str(
                level
            ) != "none":
                self.add(
                    "baseline-permissions",
                    f"{scope}: {level} is more than the job needs "
                    "(at most contents: read)",
                    f"{where}.{scope}",
                )

    def baseline_triggers(self) -> None:
        on = self.doc.get("on", self.doc.get(True))
        issues = on.get("issues") if isinstance(on, dict) else None
        types = issues.get("types") if isinstance(issues, dict) else None
        types = [types] if isinstance(types, str) else types
        if (
            not isinstance(on, dict)
            or list(on) != ["issues"]
            or types != ["labeled"]
        ):
            self.add(
                "baseline-trigger",
                "the baseline runs on issues: types: [labeled] only",
                "on",
            )

    def baseline_label(self) -> None:
        run_name = self.doc.get("run-name")
        if not isinstance(run_name, str) or "billing_mode" not in run_name:
            self.add(
                "baseline-label",
                "run-name must name the billing_mode (every run labelled)",
                "run-name",
            )
        jobs = {name for name, _, _ in self.action_steps()}
        for name in jobs:
            for _, step in _steps(self.jobs[name]):
                with_ = step.get("with")
                if (
                    _uses(step, "actions/upload-artifact")
                    and isinstance(with_, dict)
                    and with_.get("name") == BASELINE_ARTIFACT
                    and "always()" in str(step.get("if", ""))
                ):
                    break
            else:
                self.add(
                    "baseline-label",
                    "upload the run's labels as artifact "
                    f"{BASELINE_ARTIFACT!r} with if: always()",
                    f"jobs.{name}",
                )

    def run_expressions(self) -> None:
        for name, job in self.jobs.items():
            for index, step in _steps(job):
                run = step.get("run")
                if isinstance(run, str) and "${{" in run:
                    self.add(
                        "expression-in-run",
                        "pass ${{ }} values through env:, not into the script",
                        f"jobs.{name}.steps[{index}].run",
                    )


# --- claude command parsing -------------------------------------------------


def claude_invocations(script: str) -> list[list[str]]:
    """Every ``claude`` command in a shell script, as argv lists."""
    joined = re.sub(r"\\\r?\n", " ", script)
    found: list[list[str]] = []
    for command in _commands(joined):
        argv = _strip_prefix(command)
        if argv and (argv[0] == "claude" or argv[0].endswith("/claude")):
            found.append(argv)
    return found


def _commands(script: str) -> Iterator[list[str]]:
    for line in script.split("\n"):
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:  # unbalanced quotes: keep what can be read
            tokens = line.split()
        current: list[str] = []
        skip_next = False
        for token in tokens:
            if skip_next:
                skip_next = False
                continue
            if token in _SEPARATORS:
                if current:
                    yield current
                current = []
            elif token in _REDIRECTS:
                skip_next = True
            else:
                current.append(token)
        if current:
            yield current


def _strip_prefix(argv: list[str]) -> list[str]:
    index = 0
    while index < len(argv):
        word = argv[index]
        if (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word)
            or word in _PREFIX_WORDS
        ):
            index += 1
        elif word == "timeout":
            index += 2
        else:
            break
    return argv[index:]


def _parse_flags(args: list[str]) -> dict[str, list[str]]:
    """Map each ``--flag`` to the values after it (until the next flag).

    ``--flag=value`` is split. Short flags such as ``-p`` take no value.
    """
    flags: dict[str, list[str]] = {}
    current: str | None = None
    for arg in args:
        if arg.startswith("--"):
            name, eq, inline = arg.partition("=")
            current = name
            flags.setdefault(name, [])
            if eq:
                flags[name].append(inline)
        elif arg.startswith("-") and len(arg) > 1 and arg != "-":
            current = None
        elif current is not None:
            flags[current].append(arg)
    return flags


def _holds_credential(env: Any) -> bool:
    """True if a step ``env`` names or references a model credential."""
    if not isinstance(env, dict):
        return False
    for key, value in env.items():
        if isinstance(key, str) and key in MODEL_KEYS:
            return True
        if isinstance(value, str):
            refs = {m.upper() for m in _SECRET_REF.findall(value)}
            if refs & MODEL_KEYS:
                return True
    return False


def if_terms(condition: Any) -> list[str] | None:
    """The top-level ``&&`` terms of an ``if:``, normalised.

    Normalised: ``${{ }}`` and outer parentheses removed, lower case,
    no whitespace. ``None`` when nothing can be proven: no condition, a
    top-level ``||``, or unbalanced parentheses or quotes.
    """
    if not isinstance(condition, str):
        return None
    text = condition.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    text = "".join(text.split()).lower()
    while text.startswith("(") and _closes_at_end(text):
        text = text[1:-1]
    terms: list[str] = []
    depth, quoted, start, i = 0, False, 0, 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth < 0:
                return None
        elif not quoted and depth == 0 and text.startswith("||", i):
            return None
        elif not quoted and depth == 0 and text.startswith("&&", i):
            terms.append(text[start:i])
            start = i + 2
            i += 1
        i += 1
    if depth or quoted:
        return None
    terms.append(text[start:])
    return [_strip_parens(t) for t in terms]


def _closes_at_end(text: str) -> bool:
    """True if the ``(`` at 0 is closed by the last character."""
    depth = 0
    quoted = False
    for index, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                return index == len(text) - 1
    return False


def _strip_parens(term: str) -> str:
    while term.startswith("(") and _closes_at_end(term):
        term = term[1:-1]
    return term


def _guarded(condition: Any, guard: str) -> bool:
    """True if ``guard`` is a top-level ``&&`` term of ``condition``."""
    terms = if_terms(condition)
    if terms is None:
        return False
    left, op, right = guard.partition("!=" if "!=" in guard else "==")
    return any(t in (guard, f"{right}{op}{left}") for t in terms)


def _invokes_claude(step: Mapping[str, Any]) -> bool:
    run = step.get("run")
    return isinstance(run, str) and bool(claude_invocations(run))


def _pinned_model(model: str | None) -> bool:
    if not model or model.lower() in MODEL_ALIASES:
        return False
    return model.startswith("claude-") and not model.endswith("latest")


def _unscoped_bash(value: str) -> bool:
    """True if an ``--allowedTools`` value allows any shell command.

    A bare ``Bash`` (or ``Bash(*)``, ``Bash( )``) would let the agent run
    ``env`` or read ``/proc/*/environ``; only command-scoped rules pass,
    matching ``engines.claude_code.allowed_tools`` (DESIGN §2.4).
    """
    for part in re.split(r",(?![^(]*\))", value):
        rule = part.strip()
        if rule == "Bash" or re.fullmatch(r"Bash\(\s*\*?\s*\)", rule):
            return True
        if rule.startswith("Bash(*"):
            return True
    return False


def _tool_rules(values: list[str]) -> list[str]:
    """Each permission rule in ``--allowedTools`` values (commas split)."""
    return [
        rule.strip()
        for value in values
        for rule in re.split(r",(?![^(]*\))", value)
        if rule.strip()
    ]


def _uses(step: Mapping[str, Any], repo: str) -> bool:
    uses = step.get("uses")
    return isinstance(uses, str) and uses.startswith(f"{repo}@")


def _expr(text: str, env: Mapping[str, str]) -> str:
    """``${{ env.NAME }}`` from literal env; ``${{ github.workspace }}/``
    as the repo root. Other expressions are left as they are."""
    text = _ENV_EXPR.sub(lambda m: env.get(m.group(1), m.group(0)), text)
    return _WORKSPACE_EXPR.sub("", text)


def _names_web_tool(value: str) -> bool:
    lowered = value.lower()
    return any(tool in lowered for tool in WEB_TOOLS)


# --- helpers ---------------------------------------------------------------


def _walk(node: Any, where: str) -> Iterator[tuple[str, Any, Any]]:
    """Yield ``(path, key, value)`` for every mapping entry and item."""
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{where}.{key}" if where else str(key)
            yield path, key, value
            yield from _walk(value, path)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            path = f"{where}[{index}]"
            yield path, None, value
            yield from _walk(value, path)


def _steps(job: Any) -> Iterator[tuple[int, dict[str, Any]]]:
    steps = job.get("steps") if isinstance(job, dict) else None
    for index, step in enumerate(steps if isinstance(steps, list) else []):
        if isinstance(step, dict):
            yield index, step


def _literal_env(env: Any) -> dict[str, str]:
    if not isinstance(env, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in env.items()
        if isinstance(v, (str, int, float)) and "${{" not in str(v)
    }


def _pin_problem(uses: str) -> str | None:
    if uses.startswith(("./", "../")):
        return "local actions run code from the workspace; pin a repo"
    if uses.startswith("docker://"):
        if "@sha256:" in uses:
            return None
        return "docker images must be pinned by @sha256: digest"
    match = _ACTION.fullmatch(uses)
    if not match:
        return "not owner/repo@<sha>"
    ref = match.group(2)
    if not _SHA.fullmatch(ref):
        return f"pinned to {ref!r}, not a full 40-hex commit SHA"
    if len(set(ref)) == 1:
        return "placeholder"
    return None


def _placeholder_lines(text: str) -> set[str]:
    marked: set[str] = set()
    for line in text.splitlines():
        match = re.search(r"uses:\s*([^\s#]+)", line)
        if match and re.search(r"#.*placeholder", line, re.IGNORECASE):
            marked.add(match.group(1).strip("'\""))
    return marked


def _strip_comment(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return ""
    return re.split(r"\s#", line, maxsplit=1)[0]


def main(argv: list[str] | None = None) -> int:
    """Lint each file named on the command line."""
    paths = sys.argv[1:] if argv is None else argv
    if not paths:
        print("usage: python -m changeworks.workflow_lint FILE...")
        return 2
    failed = False
    for name in paths:
        for finding in lint(Path(name)):
            failed = True
            print(f"{name}: {finding}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
