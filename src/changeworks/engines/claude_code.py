"""The ``claude-code`` engine: an unmodified ``claude -p`` (DESIGN §4, §2.4).

The command builder is the security boundary of this engine. Every call
it builds carries, always (§2.4 "Claude Code on a plan token", [BL-1]):

- ``--setting-sources user``: the repository's ``.claude/settings*.json``
  (hooks, permissions, env) never load; ``--settings`` merges with the
  files it reads, so the repo's files are kept out by this flag.
- ``--strict-mcp-config``: no MCP server from ``.mcp.json`` or a plugin.
- ``--settings <json>`` with ``"disableAllHooks": true``; for implement
  also the sandbox (§2.4 token containment 2, [BL-2]):
  ``sandbox.enabled``, ``sandbox.failIfUnavailable`` and
  ``sandbox.network.allowedDomains`` = pypi.org, files.pythonhosted.org
  plus only the extras the target's checks need.
- ``--permission-mode dontAsk``, ``--allowedTools <stage list>``,
  ``--max-turns <n>``, ``--model <pinned id>``,
  ``--output-format stream-json --verbose``.
- Model stages (triage, spec, review) also pass ``--tools ""`` and
  ``--json-schema <schema>``: tool-less and typed (§2.4 "Injection").
- ``--bare`` only on the api-key route; bare mode never reads OAuth
  credentials, so the plan route must not use it.
- No ``WebFetch`` or ``WebSearch`` in any stage list; asking for one
  raises :class:`ForbiddenTool`.

Docs read on 2026-11-25 (code.claude.com/docs/en/...):

- ``cli-reference``: flag names and values used here; ``--tools ""``
  disables all built-in tools; the default tool set leaves out Glob and
  Grep on macOS and Linux; ``--max-budget-usd`` exists (print mode).
- ``headless``: ``--allowedTools "Bash(git diff *),Bash(git log *)"``
  (comma-separated rules in one argument); a trailing `` *`` with a space
  before it matches the bare command and only whole words after it; bare
  mode never reads OAuth, so an API key is needed; ``structured_output``
  in the result; ``system/api_retry`` events.
- ``permissions``: Bash rules match the whole command; ``&&``, ``||``,
  ``;``, ``|``, ``|&``, ``&`` and newlines split a command and every part
  must be allowed; ``dontAsk`` denies anything that would prompt.
- ``sandboxing``: with the sandbox on, auto-allow approves sandboxed
  commands "independently of your permission mode"; the unsandboxed
  retry is turned off with ``allowUnsandboxedCommands: false``.
- ``env-vars``: ``CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`` strips credentials
  from Bash, hooks and MCP subprocesses; ``ANTHROPIC_API_KEY`` "is always
  used when present" in ``-p``; ``CLAUDE_CODE_OAUTH_TOKEN`` is the plan
  token from ``claude setup-token``.

Rules decided here (DESIGN is silent):

- **Auto-allow off.** Because sandbox auto-allow would approve any
  sandboxed command whatever ``--allowedTools`` says, implement's
  settings set ``sandbox.autoAllowBashIfSandboxed: false`` and
  ``sandbox.allowUnsandboxedCommands: false``: the Bash allow-list is
  the check commands and nothing else, and nothing runs unsandboxed.
- **Implement's tools are named twice**: ``--tools`` (the only built-in
  tools present: Read, Edit, Write, Glob, Grep, Bash) and
  ``--allowedTools`` (what runs without asking: the same file tools and
  one ``Bash(<check command> *)`` rule per check command). WebFetch and
  WebSearch are also passed in ``--disallowedTools`` and in the
  settings' ``permissions.deny`` (defence in depth).
- **Model stages** pass ``--allowedTools ""`` (an empty stage list), so
  the flag is present on every call as §2.4 says.
- **Extra tools** may be added to implement only, and only scoped rules:
  bare ``Bash``, ``Bash(*)``, any ``mcp__`` tool, WebFetch and WebSearch
  are refused. Model stages take no extra tools.
- **The prompt goes on stdin**, never in argv: the spec stays out of the
  process list and cannot be read as a flag.
- **The api route also passes** ``--max-budget-usd <usd_cap>``, Claude
  Code's own client-side cap, under the ledger's reservation (§2.6).
- **Environment** (:func:`env_for`): a short allow-list of the parent's
  variables (PATH, HOME, locale, temp, uv caches), plus
  ``CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`` and exactly one credential:
  ``CLAUDE_CODE_OAUTH_TOKEN`` on the plan route, ``ANTHROPIC_API_KEY``
  on api. Both present in the parent raises (§2.4 [MN-3]); the one
  needed missing raises. ``CLAUDE_CODE_RETRY_WATCHDOG`` is never passed
  (§2.2 step 6: it burns runner minutes).
- **Usage** comes from the final ``result`` event's ``usage``, never
  ``total_cost_usd`` (§2.5). With no ``result`` event (a killed run), the
  ``assistant`` events' usage is summed once per message id.
- **Status**: ``success`` and not ``is_error`` is ``done``;
  ``error_max_turns`` is ``stopped``; ``error_max_budget_usd`` is
  ``budget_exceeded``; anything else is mapped by
  ``errors.map_provider_error`` with the HTTP status from
  ``api_error_status`` or an ``API Error: <status>`` prefix (0 if none).
  A throttle's ``reset_at`` comes from ``errors.reset_at`` on the text.
- A run past the job's minutes is ``stopped`` (``error_code`` timeout).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any, Literal

from changeworks.engines.base import EngineJob, EngineResult, EngineStatus
from changeworks.errors import map_provider_error, reset_at
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage, list_usd

Stage = Literal["triage", "spec", "implement", "review"]
MODEL_STAGES: frozenset[str] = frozenset({"triage", "spec", "review"})

CLAUDE = "claude"
PERMISSION_MODE = "dontAsk"
FORBIDDEN_TOOLS: tuple[str, ...] = ("WebFetch", "WebSearch")
IMPLEMENT_TOOLS: tuple[str, ...] = ("Read", "Edit", "Write", "Glob", "Grep")
"""Implement's file tools; Bash is added scoped to the check commands."""

STAGE_TOOLS: dict[str, tuple[str, ...]] = {
    "implement": IMPLEMENT_TOOLS,
    "triage": (),
    "spec": (),
    "review": (),
}
"""Each stage's ``--allowedTools`` list before the Bash rules."""

SANDBOX_DOMAINS: tuple[str, ...] = ("pypi.org", "files.pythonhosted.org")
"""The implement sandbox's egress allow-list (§2.4 containment 2)."""

PLAN_CREDENTIAL = "CLAUDE_CODE_OAUTH_TOKEN"
API_CREDENTIAL = "ANTHROPIC_API_KEY"
SCRUB = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
KEEP_ENV: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "UV_CACHE_DIR",
    "UV_PYTHON_INSTALL_DIR",
)
"""Parent variables the ``claude`` process keeps; everything else goes."""

DOMAIN = re.compile(
    r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
SCOPED_RULE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*\([^()]+\)$")
API_ERROR = re.compile(r"API Error:\s*(\d{3})")

Runner = Callable[..., subprocess.CompletedProcess]


class ForbiddenTool(ValueError):
    """A stage asked for a tool no stage may have (§2.4)."""


class CredentialError(ValueError):
    """The environment holds the wrong credentials for the route (§2.4)."""


def bash_rules(check_commands: Iterable[str]) -> tuple[str, ...]:
    """One ``Bash(<command> *)`` rule per check command."""
    return tuple(f"Bash({command} *)" for command in check_commands)


def allowed_tools(
    job: EngineJob, stage: Stage, extra_tools: Iterable[str] = ()
) -> tuple[str, ...]:
    """The stage's ``--allowedTools`` list, refusing forbidden tools."""
    if stage not in STAGE_TOOLS:
        raise ValueError(f"unknown stage: {stage!r}")
    extra = tuple(extra_tools)
    for tool in extra:
        _check_extra(tool)
    if stage in MODEL_STAGES:
        if extra:
            raise ForbiddenTool(f"{stage} is tool-less; got {extra}")
        return ()
    tools = (*STAGE_TOOLS[stage], *bash_rules(job.check_commands), *extra)
    for tool in tools:
        if _forbidden(tool):
            raise ForbiddenTool(f"{tool} is in no stage's list")
        if "," in tool:
            raise ValueError(f"a rule cannot contain a comma: {tool}")
    return tools


def stage_settings(
    stage: Stage, extra_domains: Iterable[str] = ()
) -> dict[str, Any]:
    """The ``--settings`` JSON object for one stage."""
    settings: dict[str, Any] = {
        "disableAllHooks": True,
        "permissions": {"deny": list(FORBIDDEN_TOOLS)},
    }
    if stage == "implement":
        domains = list(SANDBOX_DOMAINS)
        for domain in extra_domains:
            if not DOMAIN.fullmatch(domain):
                raise ValueError(f"not a plain domain: {domain!r}")
            if domain not in domains:
                domains.append(domain)
        settings["sandbox"] = {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": False,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": domains},
        }
    elif tuple(extra_domains):
        raise ValueError(f"{stage} has no shell; it takes no domains")
    return settings


def build_command(
    job: EngineJob,
    *,
    stage: Stage,
    plan_route: bool,
    schema: dict | None,
    extra_tools: Iterable[str] = (),
    extra_domains: Iterable[str] = (),
) -> list[str]:
    """The full ``claude -p`` argv for one stage (prompt goes on stdin)."""
    _check_route(job, plan_route)
    tools = allowed_tools(job, stage, extra_tools)
    is_model_stage = stage in MODEL_STAGES
    if is_model_stage and not schema:
        raise ValueError(f"{stage} needs a --json-schema record schema")
    if not is_model_stage and schema is not None:
        raise ValueError("implement takes no --json-schema")
    settings = stage_settings(stage, extra_domains)
    argv = [
        CLAUDE,
        "-p",
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--settings",
        _json(settings),
        "--permission-mode",
        PERMISSION_MODE,
        "--tools",
        "" if is_model_stage else _builtin_tools(tools),
        "--allowedTools",
        ",".join(tools),
        "--disallowedTools",
        ",".join(FORBIDDEN_TOOLS),
        "--max-turns",
        str(job.max_turns),
        "--model",
        job.model,
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if is_model_stage:
        argv += ["--json-schema", _json(schema)]
    if not plan_route:
        argv.append("--bare")
        argv += ["--max-budget-usd", str(job.usd_cap)]
    return argv


def env_for(
    job: EngineJob, plan_route: bool, parent_env: Mapping[str, str]
) -> dict[str, str]:
    """The environment for the ``claude`` subprocess (§2.4 [BL-2])."""
    _check_route(job, plan_route)
    has_plan = bool(parent_env.get(PLAN_CREDENTIAL))
    has_api = bool(parent_env.get(API_CREDENTIAL))
    if has_plan and has_api:
        raise CredentialError(
            f"both {PLAN_CREDENTIAL} and {API_CREDENTIAL} are set; "
            "an API key always wins in -p, so one step holds one"
        )
    needed = PLAN_CREDENTIAL if plan_route else API_CREDENTIAL
    if not parent_env.get(needed):
        raise CredentialError(f"{needed} is not set for this route")
    env = {name: parent_env[name] for name in KEEP_ENV if name in parent_env}
    env[SCRUB] = "1"
    env[needed] = parent_env[needed]
    return env


def implement_prompt(job: EngineJob) -> str:
    """Implement's prompt: the approved spec and the job's limits only."""
    paths = "\n".join(f"- {path}" for path in job.allowed_paths) or "- any"
    checks = "\n".join(f"- {command}" for command in job.check_commands)
    return (
        "Implement the approved spec below in this repository.\n"
        f"Change only files matching:\n{paths}\n"
        f"You may run these checks:\n{checks}\n"
        "Do not commit. When you are finished, reply with a short "
        "summary.\n\n"
        f"<approved_spec sha256={job.spec_hash}>\n"
        f"{job.spec_text}\n"
        "</approved_spec>\n"
    )


def parse_stream(
    lines: Iterable[str],
    *,
    engine: str = "claude-code",
    model: str,
    route: Route,
    price_table: Mapping[str, Any],
    spec_hash: str = "",
    now: datetime | None = None,
) -> EngineResult:
    """Read ``stream-json`` output into an EngineResult."""
    kept: list[str] = []
    events: list[dict] = []
    for line in lines:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        kept.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # a stray non-JSON line is kept, never trusted
        if isinstance(event, dict):
            events.append(event)
    results = [e for e in events if e.get("type") == "result"]
    final = results[-1] if results else None
    usage = (
        _usage(final.get("usage") or {})
        if final is not None
        else _summed_assistant_usage(events)
    )
    priced = list_usd(usage, price_table, model)
    base = {
        "engine": engine,
        "model": model,
        "route": route,
        "spec_hash": spec_hash,
        "usage": usage,
        "list_usd": priced,
        "transcript": tuple(kept),
    }
    if final is None:
        return EngineResult(
            **base,
            status="failed",
            reason="the stream ended without a result event",
            error_code="no_result",
        )
    subtype = str(final.get("subtype", ""))
    text = str(final.get("result", "") or "")
    turns = int(final.get("num_turns", 0) or 0)
    structured = final.get("structured_output")
    base.update(
        turns=turns,
        final_text=text,
        structured_output=structured if isinstance(structured, dict) else None,
    )
    is_error = bool(final.get("is_error"))
    if subtype == "success" and not is_error:
        return EngineResult(**base, status="done", reason="the run ended")
    if subtype == "error_max_turns":
        return EngineResult(
            **base,
            status="stopped",
            reason=f"reached --max-turns after {turns} turns",
            error_code=subtype,
        )
    if subtype == "error_max_budget_usd":
        return EngineResult(
            **base,
            status="budget_exceeded",
            reason="reached --max-budget-usd",
            error_code=subtype,
        )
    errors = " ".join(str(e) for e in final.get("errors", []) or [])
    said = " ".join(part for part in (text, errors) if part)
    status_code = _http_status(final, said)
    stop = map_provider_error(status_code, said)
    status: EngineStatus = stop
    reset = reset_at(None, said, now=now) if stop == "throttled" else None
    return EngineResult(
        **base,
        status=status,
        reason=said[:500] or subtype or "the run reported an error",
        reset_at=reset,
        error_code=_error_code(said, status_code, subtype, events),
    )


class ClaudeCodeEngine:
    """Runs one stage as an unmodified ``claude -p`` subprocess.

    ``runner`` is ``subprocess.run`` by default and is injected in tests;
    no test starts ``claude``. For implement the prompt is built from the
    approved spec; for model stages the job's ``spec_text`` is the whole
    prompt (the caller puts the record to judge in it).
    """

    name = "claude-code"

    def __init__(
        self,
        *,
        price_table: Mapping[str, Any],
        stage: Stage = "implement",
        schema: dict | None = None,
        extra_tools: Iterable[str] = (),
        extra_domains: Iterable[str] = (),
        parent_env: Mapping[str, str] | None = None,
        runner: Runner = subprocess.run,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.price_table = price_table
        self.stage = stage
        self.schema = schema
        self.extra_tools = tuple(extra_tools)
        self.extra_domains = tuple(extra_domains)
        self.parent_env = parent_env
        self.runner = runner
        self.clock = clock

    def run(self, job: EngineJob) -> EngineResult:
        plan_route = job.route is Route.PLAN
        argv = build_command(
            job,
            stage=self.stage,
            plan_route=plan_route,
            schema=self.schema,
            extra_tools=self.extra_tools,
            extra_domains=self.extra_domains,
        )
        parent = os.environ if self.parent_env is None else self.parent_env
        env = env_for(job, plan_route, parent)
        prompt = (
            implement_prompt(job)
            if self.stage == "implement"
            else job.spec_text
        )
        now = self.clock() if self.clock else None
        parse = {
            "engine": self.name,
            "model": job.model,
            "route": job.route,
            "price_table": self.price_table,
            "spec_hash": job.spec_hash,
            "now": now,
        }
        try:
            done = self.runner(
                argv,
                input=prompt,
                cwd=job.workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=job.minutes * 60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            partial = _text(exc.stdout).splitlines()
            result = parse_stream(partial, **parse)
            return result.model_copy(
                update={
                    "status": "stopped",
                    "reason": f"no end after {job.minutes} minutes",
                    "error_code": "timeout",
                    "reset_at": None,
                }
            )
        result = parse_stream(_text(done.stdout).splitlines(), **parse)
        if result.error_code == "no_result":
            tail = _text(done.stderr).strip()[-300:]
            reason = f"claude exited {done.returncode}; {tail}".strip()
            result = result.model_copy(update={"reason": reason})
        return result


# --- helpers ---------------------------------------------------------------


def _check_route(job: EngineJob, plan_route: bool) -> None:
    if plan_route != (job.route is Route.PLAN):
        raise ValueError(
            f"plan_route={plan_route} disagrees with the job's route "
            f"{job.route.value}"
        )


def _forbidden(tool: str) -> bool:
    name = tool.split("(", 1)[0].strip().lower()
    return name in {t.lower() for t in FORBIDDEN_TOOLS}


def _check_extra(tool: str) -> None:
    if _forbidden(tool):
        raise ForbiddenTool(f"{tool} is in no stage's list")
    if tool.lower().startswith("mcp__"):
        raise ForbiddenTool(f"{tool}: no MCP tools (--strict-mcp-config)")
    inner = tool.split("(", 1)[-1].rstrip(")").strip()
    if not SCOPED_RULE.fullmatch(tool) or inner.startswith("*"):
        raise ForbiddenTool(f"{tool}: extra tools must be scoped rules")


def _builtin_tools(tools: Iterable[str]) -> str:
    names: list[str] = []
    for tool in tools:
        name = tool.split("(", 1)[0]
        if name not in names:
            names.append(name)
    return ",".join(names)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _usage(raw: Mapping[str, Any]) -> Usage:
    return Usage(
        input_tokens=int(raw.get("input_tokens", 0) or 0),
        output_tokens=int(raw.get("output_tokens", 0) or 0),
        cache_read_tokens=int(raw.get("cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(raw.get("cache_creation_input_tokens", 0) or 0),
    )


def _summed_assistant_usage(events: list[dict]) -> Usage:
    seen: dict[str, Usage] = {}
    for event in events:
        if event.get("type") != "assistant":
            continue
        message = event.get("message") or {}
        key = str(message.get("id") or len(seen))
        if message.get("usage"):
            seen[key] = _usage(message["usage"])
    total = Usage()
    for usage in seen.values():
        total = Usage(
            input_tokens=total.input_tokens + usage.input_tokens,
            output_tokens=total.output_tokens + usage.output_tokens,
            cache_read_tokens=total.cache_read_tokens
            + usage.cache_read_tokens,
            cache_write_tokens=total.cache_write_tokens
            + usage.cache_write_tokens,
        )
    return total


def _http_status(final: Mapping[str, Any], text: str) -> int:
    status = final.get("api_error_status")
    if isinstance(status, int):
        return status
    match = API_ERROR.search(text)
    return int(match.group(1)) if match else 0


def _error_code(
    text: str, status: int, subtype: str, events: list[dict]
) -> str:
    start = text.find("{")
    if start != -1:
        try:
            body = json.loads(text[start:])
        except json.JSONDecodeError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            kind = body["error"].get("type")
            if kind:
                return str(kind)
    retries = [
        e.get("error")
        for e in events
        if e.get("type") == "system" and e.get("subtype") == "api_retry"
    ]
    if retries and retries[-1]:
        return str(retries[-1])
    if status:
        return f"http_{status}"
    return subtype or "is_error"
