"""`changeworks baseline record`: one bought-baseline run into a ledger.

DESIGN §4 "Bought baseline" (M7 compares the factory with it on the same
model and caps), §2.5 "Results labelling". ``templates/baseline.yml``
runs Anthropic's Claude Code GitHub Action on an issue and uploads its
labels as the artifact ``changeworks-baseline`` (engine, model,
``billing_mode``, the result's usage and turns, branch, PR; no text).

``record`` reads one run through ``gh`` (the run, then that artifact),
turns it into ledger rows in the factory's own shapes, keeps them in
``<out>/ledger.jsonl`` and re-exports ``<out>/history.jsonl`` with its
``.labels.jsonl`` through :func:`changeworks.ops.history.export`, so
``changeworks metrics --from <out>/history.jsonl`` reads the baseline
exactly as it reads a factory export.

Rules decided here (the design is silent):

- **Engine** ``claude-code-action``: what ran is the action, which
  drives Claude Code through the Agent SDK with its own prompt, tools
  and comment; ``claude-code`` is the factory's unmodified ``claude -p``.
  Same model, turns and lock-down, different engine label.
- **Its own ledger file**, never the factory's table: ``metrics`` over
  the table would mix the two into one rate. M7 reads two exports.
- **One execution per Actions run**: ``W-<repoId>-<issue>-<runId>``.
  The item part matches the factory's for the same issue (paired
  comparisons); the run ID as ``n`` cannot collide with the factory's
  per-issue counter. Recording a run again replaces its rows.
- **Rows**: ``RUN#`` ``TRIGGER`` (when the run started), ``ATTEMPT#1``
  (engine, model, provider, ``billing_mode``, usage, ``paid_usd``,
  ``list_usd``, the result's numbers under ``claude``, outcome) and
  ``RECORD`` (stop, ``would_merge``, PR, branch, head SHA, task).
- **would-merge is "opened a PR"**: the baseline has no gates, so the
  PR is its proposed change; M7's scorer then judges the branch head,
  as it judges the factory's would-merges. No PR stops ``no-change``
  (the run ended well but pushed nothing) or with the outcome.
- **Outcome**, as the factory reads a Claude Code result: no result is
  ``failed``; ``is_error`` maps through ``errors.map_provider_error``
  (``throttled``, the budget stops, else ``failed``);
  ``error_max_turns`` is ``stopped``; otherwise ``ok``.
- **Model** is the one with the most output in ``modelUsage`` (as the
  store Lambda reads it), else the workflow's ``MODEL`` label.
- **list_usd** comes from ``--prices`` (the dated table of
  :mod:`changeworks.state.runs`); without it, or for a model the table
  lacks, it is left empty, as the store does without ``models.prices``,
  and the command says so. ``paid_usd`` is 0: the template runs on the
  plan only, and any other ``billing_mode`` is refused.
- **Checked before anything is written**: the run is a completed
  ``issues`` run of the workflow named ``changeworks-baseline``; the
  artifact names the same run ID and attempt; its fields have the
  expected types. A run still in progress is refused, not guessed.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from changeworks.errors import map_provider_error
from changeworks.lambdas.store import _list_usd, _model_name, _usage
from changeworks.ops.history import export, labels_path, write

ENGINE = "claude-code-action"
WORKFLOW = "changeworks-baseline"
ARTIFACT = "changeworks-baseline"
LABEL_FILE = "baseline-run.json"
LEDGER = "ledger.jsonl"
HISTORY = "history.jsonl"
RUN_URL = re.compile(
    r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/actions/runs/"
    r"(?P<id>\d+)(?:/.*)?"
)

#: run(argv) -> (exit code, stdout+stderr), like ``ops.cloudcheck.Runner``.
Runner = Callable[[Sequence[str]], tuple[int, str]]


class BaselineError(RuntimeError):
    """The run cannot be recorded; the message says why."""


class Result(BaseModel):
    """The numbers the workflow kept from the action's final result."""

    model_config = ConfigDict(extra="ignore")

    subtype: str = ""
    is_error: bool = False
    num_turns: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    duration_api_ms: int = Field(default=0, ge=0)
    usage: dict[str, Any] = Field(default_factory=dict)
    modelUsage: dict[str, Any] = Field(default_factory=dict)
    api_error_status: int | None = None
    error_text: str = Field(default="", max_length=500)


class Label(BaseModel):
    """``baseline-run.json``, as ``templates/baseline.yml`` writes it."""

    model_config = ConfigDict(extra="ignore")

    schema_: Literal[1] = Field(alias="schema")
    engine: Literal["claude-code-action"]
    action: str = Field(
        pattern=r"^anthropics/claude-code-action@[0-9a-f]{40}$"
    )
    claude_code: str = Field(default="", pattern=r"^[0-9.]*$")
    provider: Literal["anthropic"]
    billing_mode: Literal["subscription"]
    model: str = Field(pattern=r"^claude-[a-z0-9.-]+$")
    max_turns: int = Field(ge=1)
    issue: int = Field(ge=1)
    run_id: int = Field(ge=1)
    run_attempt: int = Field(ge=1)
    conclusion: str = Field(default="", pattern=r"^[a-z_]*$")
    branch: str = Field(
        default="", max_length=255, pattern=r"^[A-Za-z0-9_./-]*$"
    )
    pr: int | None = Field(default=None, ge=1)
    head_sha: str = Field(default="", pattern=r"^([0-9a-f]{40})?$")
    result: Result | None = None


@dataclass
class Recorded:
    execution: str
    outcome: str
    stop: str
    would_merge: bool
    pr: int | None
    list_usd: Decimal | None
    history: Path
    runs: int


def parse_run_url(url: str) -> tuple[str, int]:
    """``(owner/repo, run id)`` from an Actions run URL."""
    match = RUN_URL.fullmatch(url.strip())
    if not match:
        raise BaselineError(
            f"not an Actions run URL: {url!r} (want "
            "https://github.com/<owner>/<repo>/actions/runs/<id>)"
        )
    return match["repo"], int(match["id"])


class GhRuns:
    """The run and its artifact through ``gh`` (the operator's login)."""

    def __init__(self, run: Runner) -> None:
        self.run = run

    def get_run(self, repo: str, run_id: int) -> dict[str, Any]:
        code, text = self.run(
            ["gh", "api", f"repos/{repo}/actions/runs/{run_id}"]
        )
        if code != 0:
            raise BaselineError(f"gh api: run {run_id} not readable ({code})")
        data = json.loads(text)
        if not isinstance(data, dict):
            raise BaselineError("gh api: the run is not a JSON object")
        return data

    def label(self, repo: str, run_id: int) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = self.run(
                [
                    "gh",
                    "run",
                    "download",
                    str(run_id),
                    "--repo",
                    repo,
                    "--name",
                    ARTIFACT,
                    "--dir",
                    tmp,
                ]
            )
            path = Path(tmp) / LABEL_FILE
            if code != 0 or not path.is_file():
                raise BaselineError(
                    f"run {run_id} has no {ARTIFACT} artifact (expired "
                    "after 7 days, or not a baseline run)"
                )
            data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise BaselineError(f"{LABEL_FILE} is not a JSON object")
        return data


def check_run(run: dict[str, Any], run_id: int) -> None:
    """Refuse anything but a completed issues run of the baseline."""
    problems = []
    if run.get("id") != run_id:
        problems.append("the API answered for another run")
    if run.get("name") != WORKFLOW:
        problems.append(f"workflow {run.get('name')!r} is not {WORKFLOW!r}")
    if run.get("event") != "issues":
        problems.append(f"event {run.get('event')!r} is not 'issues'")
    if run.get("status") != "completed":
        problems.append(f"status {run.get('status')!r}: wait for it to end")
    repo = run.get("repository")
    if not isinstance(repo, dict) or not isinstance(repo.get("id"), int):
        problems.append("no repository id")
    if problems:
        raise BaselineError("; ".join(problems))


def outcome_of(result: Result | None) -> str:
    """The attempt's outcome, as the factory reads a Claude Code result."""
    if result is None:
        return "failed"
    if result.is_error:
        return map_provider_error(
            int(result.api_error_status or 0), result.error_text
        )
    if result.subtype == "error_max_turns":
        return "stopped"
    return "ok"


def rows_for(
    run: dict[str, Any],
    label: Label,
    *,
    prices: dict[str, Any] | None = None,
    task: str | None = None,
) -> list[dict[str, Any]]:
    """The run as ledger rows in the factory's shapes."""
    repo_id = int(run["repository"]["id"])
    execution = f"W-{repo_id}-{label.issue}-{label.run_id}"
    pk = f"RUN#{execution}"
    started = str(run.get("run_started_at") or run.get("created_at") or "")
    ended = str(run.get("updated_at") or started)
    result = label.result
    claude = result.model_dump(exclude={"error_text"}) if result else {}
    usage = _usage(result.usage if result else None)
    model = _model_name(claude) or label.model
    listed = _list_usd(usage, prices, model)
    outcome = outcome_of(result)
    would_merge = label.pr is not None
    if would_merge:
        stop = "pr-open"
    elif outcome == "ok":
        stop = "no-change"
    else:
        stop = outcome
    common = {"pk": pk, "execution": execution, "run_id": label.run_id}
    return [
        {
            **common,
            "sk": "TRIGGER",
            "event": "issues",
            "run_attempt": label.run_attempt,
            "created_at": _iso(started),
        },
        {
            **common,
            "sk": "ATTEMPT#1",
            "attempt": 1,
            "round": 1,
            "run_attempt": label.run_attempt,
            "engine": label.engine,
            "action": label.action,
            "claude_code": label.claude_code,
            "provider": label.provider,
            "model": model,
            "billing_mode": label.billing_mode,
            "max_turns": label.max_turns,
            "usage": usage.model_dump(),
            "paid_usd": "0",
            "list_usd": None if listed is None else str(listed),
            "price_table_as_of": (prices or {}).get("as_of")
            if listed is not None
            else None,
            "claude": claude,
            "outcome": outcome,
            "conclusion": label.conclusion,
            "stored_at": _iso(ended),
        },
        {
            **common,
            "sk": "RECORD",
            "stop": stop,
            "status": "done" if would_merge else "failed",
            "would_merge": would_merge,
            "pr": label.pr,
            "branch": label.branch,
            "head_sha": label.head_sha,
            "task": task,
            "recorded_at": _iso(ended),
        },
    ]


def _iso(value: str) -> str:
    """GitHub's ``...Z`` as an offset ISO string ``records.when`` reads."""
    return value.replace("Z", "+00:00") if value.endswith("Z") else value


def read_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BaselineError(f"{path}:{number} is not JSON") from exc
        if not isinstance(row, dict) or "pk" not in row or "sk" not in row:
            raise BaselineError(f"{path}:{number} is not a ledger row")
        rows.append(row)
    return rows


def write_ledger(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: (str(r["pk"]), str(r["sk"])))
    path.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in ordered),
        encoding="utf-8",
    )


def export_baseline(
    rows: list[dict[str, Any]],
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Day 22 events and labels, each label with its run's extras."""
    events, tags = export(rows)
    records = {str(r["execution"]): r for r in rows if r.get("sk") == "RECORD"}
    for tag in tags:
        record = records.get(tag["run"], {})
        tag["branch"] = record.get("branch") or ""
        tag["head_sha"] = record.get("head_sha") or ""
        if record.get("task"):
            tag["task"] = record["task"]
    return events, tags


def record(
    url: str,
    gh: GhRuns,
    out: Path,
    *,
    prices: dict[str, Any] | None = None,
    task: str | None = None,
) -> Recorded:
    """Read one baseline run and add it to ``out``'s ledger and history."""
    repo, run_id = parse_run_url(url)
    run = gh.get_run(repo, run_id)
    check_run(run, run_id)
    try:
        label = Label.model_validate(gh.label(repo, run_id))
    except ValidationError as exc:
        where = ".".join(str(p) for p in exc.errors()[0]["loc"])
        raise BaselineError(
            f"{LABEL_FILE}: {where} is not as expected"
        ) from None
    if label.run_id != run_id:
        raise BaselineError(f"{LABEL_FILE} names run {label.run_id}")
    if label.run_attempt != run.get("run_attempt", label.run_attempt):
        raise BaselineError(
            f"{LABEL_FILE} is from attempt {label.run_attempt}, the run is "
            f"at attempt {run.get('run_attempt')}"
        )
    new = rows_for(run, label, prices=prices, task=task)
    pk = new[0]["pk"]
    ledger = out / LEDGER
    rows = [r for r in read_ledger(ledger) if r["pk"] != pk] + new
    write_ledger(ledger, rows)
    events, tags = export_baseline(rows)
    history = out / HISTORY
    write(history, events, tags)
    attempt, final = new[1], new[2]
    listed = attempt["list_usd"]
    return Recorded(
        execution=str(final["execution"]),
        outcome=str(attempt["outcome"]),
        stop=str(final["stop"]),
        would_merge=bool(final["would_merge"]),
        pr=final["pr"],
        list_usd=None if listed is None else Decimal(listed),
        history=history,
        runs=len(tags),
    )


def render(found: Recorded) -> str:
    pr = f"PR #{found.pr} (would-merge)" if found.pr else "no PR"
    cost = (
        f"list ${found.list_usd:.4f}"
        if found.list_usd is not None
        else "list_usd not priced (pass --prices FILE)"
    )
    labels = labels_path(found.history).name
    lines = [
        f"recorded {found.execution}: {found.outcome}, {pr}, stop {found.stop}",
        f"  engine {ENGINE}, billing_mode subscription, paid $0, {cost}",
        f"  {found.runs} baseline run(s) in {found.history} (labels: {labels})",
        f"  compare: changeworks metrics --from {found.history}",
    ]
    return "\n".join(lines)
