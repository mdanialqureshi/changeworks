"""The workflow's scripted mode: cloud-check's recorded fixture, $0.

Real git in temporary repos. Each recorded answer is checked against the
stage code that will judge it on AWS (triage, spec, diff policy, review),
then replayed through ``report`` and ``store`` to show a scripted run is
recorded as ``scripted``.
"""

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jobhelpers import ITEM, head, run_git

from changeworks.contract import Risk, TaskClass
from changeworks.github.client import Issue
from changeworks.jobs import JobError, VerifyPayload, scripted
from changeworks.jobs.report import report
from changeworks.jobs.think import fetch as think_fetch
from changeworks.jobs.verify import run_policy, write_review_input
from changeworks.lambdas import store
from changeworks.ops.cloudcheck import FIXTURE_BODY, FIXTURE_TITLE
from changeworks.stages import RESERVATION, SPEC, ItemRef, attempt_sk
from changeworks.stages.intake import (
    ClassBudget,
    Policy,
    code_floor,
    missing_sections,
)
from changeworks.stages.review import parse_review, review_outcome
from changeworks.stages.spec import (
    SPEC_SCHEMA,
    draft_problems,
    parse_draft,
    render_spec,
    spec_prompt,
)
from changeworks.stages.triage import (
    TRIAGE_SCHEMA,
    decide,
    parse_triage,
    triage_prompt,
)
from changeworks.state.table import Table
from changeworks.untrusted import spec_hash
from tests.lambdas.lambdakit import params

REF = ItemRef.from_event({"repo_id": 123, "issue": 45, "execution": ITEM})
ENV = {"MODEL": "claude-haiku-5-5"}
TOKEN = "task-token-not-printed"
NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)


def answer(name: str) -> dict[str, Any]:
    data = json.loads(scripted.recorded(name).read_text(encoding="utf-8"))
    return data["structured_output"]


def fixture_issue() -> Issue:
    return Issue(
        number=45,
        title=FIXTURE_TITLE,
        body=FIXTURE_BODY,
        state="open",
        author="operator",
        updated_at=NOW,
        labels=("factory:candidate",),
    )


def fixture_spec() -> str:
    """The spec the spec stage renders from the recorded draft."""
    return render_spec(
        REF,
        parse_draft(json.dumps(answer(scripted.DRAFT))),
        task_class="docs",
        risk="low",
        version=1,
        check_script="scripts/check.sh",
        protected_paths=[],
        budget=ClassBudget(),
    )


def think_dir(tmp_path: Path, prompt: str, schema: str) -> Path:
    """What ``think fetch`` writes, through the real fetch."""
    data = {"item": ITEM, "prompt": prompt, "schema": schema}

    def opener(request: Any, timeout: float) -> Any:
        return io.BytesIO(json.dumps(data).encode())

    folder = tmp_path / "think"
    think_fetch(
        folder,
        {"FETCH_URL": "https://f.invalid/", "ITEM": ITEM, "NONCE": "n" * 22},
        opener,
    )
    return folder


# --- the recorded answers fit the live stages ---------------------------------


def test_the_recorded_triage_is_accepted_as_a_low_risk_docs_task() -> None:
    record = parse_triage(json.dumps(answer(scripted.TRIAGE)))
    assert record is not None
    text = f"{FIXTURE_TITLE}\n{FIXTURE_BODY}"
    floor = code_floor(text, Policy())
    assert floor is Risk.LOW
    decision = decide(
        record,
        code_floor=floor,
        readiness_level=2,
        missing_sections=missing_sections(TaskClass.DOCS, FIXTURE_BODY, []),
        reentry=False,
    )
    assert (decision.outcome, decision.task_class) == ("accept", "docs")


def test_the_recorded_draft_is_a_spec_the_factory_runs() -> None:
    draft = parse_draft(json.dumps(answer(scripted.DRAFT)))
    problems = draft_problems(
        draft,
        TaskClass.DOCS,
        check_script="scripts/check.sh",
        protected_paths=[],
        budget=ClassBudget(files=1, lines=20),
    )
    assert problems == []
    assert fixture_spec().startswith(scripted.spec_heading() + "\n")


def test_the_recorded_review_passes() -> None:
    record = parse_review(json.dumps(answer(scripted.REVIEW)))
    assert record is not None
    assert review_outcome(record, 0) == ("pass", "no_blocking_findings")


def test_the_recorded_patch_passes_diff_policy_on_any_base(
    repo: Path, tmp_path: Path
) -> None:
    patch = scripted.recorded(scripted.PATCH).read_text(encoding="utf-8")
    assert "new file mode" in patch  # a new file: applies to any tree
    spec = fixture_spec()
    payload = VerifyPayload.model_validate(
        {
            "item": ITEM,
            "task_class": "docs",
            "base_sha": head(repo),
            "patch": patch,
            "holdouts": {"test_h.py": "def test_h():\n    pass\n"},
            "holdout_ids": ["test_h.py::test_h"],
            "spec": spec,
            "spec_sha256": spec_hash(spec),
        }
    )
    patch_file = tmp_path / "changes.patch"
    patch_file.write_text(patch)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    policy = run_policy(repo, payload, patch_file, scratch)
    assert policy.decision == "check", policy.violations
    assert [c.path for c in policy.changed] == ["docs/cloud-check.md"]


# --- think ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "name"),
    [(TRIAGE_SCHEMA, scripted.TRIAGE), (SPEC_SCHEMA, scripted.DRAFT)],
)
def test_think_replays_the_record_its_schema_asks_for(
    tmp_path: Path, schema: str, name: str
) -> None:
    prompts = {
        TRIAGE_SCHEMA: triage_prompt(FIXTURE_TITLE, FIXTURE_BODY),
        SPEC_SCHEMA: spec_prompt("docs", fixture_issue(), "summary"),
    }
    folder = think_dir(tmp_path, prompts[schema], schema)
    out = tmp_path / "think-out" / "think.json"
    shaped = scripted.think(folder, out, ENV)
    assert json.loads(out.read_text()) == shaped
    assert shaped["engine"] == "scripted"
    assert shaped["structured_output"] == answer(name)
    assert shaped["is_error"] is False
    assert shaped["usage"]["output_tokens"] == 0
    assert "modelUsage" not in shaped


def test_think_refuses_any_issue_but_the_fixture(tmp_path: Path) -> None:
    prompt = triage_prompt("Please add a feature", "### Files\n\nx.md\n")
    folder = think_dir(tmp_path, prompt, TRIAGE_SCHEMA)
    out = tmp_path / "out.json"
    with pytest.raises(JobError) as caught:
        scripted.think(folder, out, ENV)
    assert caught.value.code == "not_the_fixture"
    assert not out.exists()


def test_think_refuses_an_unknown_schema(tmp_path: Path) -> None:
    prompt = triage_prompt(FIXTURE_TITLE, FIXTURE_BODY)
    folder = think_dir(tmp_path, prompt, '{"type": "object"}')
    with pytest.raises(JobError) as caught:
        scripted.think(folder, tmp_path / "out.json", ENV)
    assert caught.value.code == "unknown_schema"


# --- implement ------------------------------------------------------------------


def implement_inputs(tmp_path: Path, spec: str) -> Path:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "spec.md").write_text(spec)
    (inputs / "spec.sha256").write_text(spec_hash(spec) + "\n")
    (inputs / "readiness.json").write_text('{"level": 2}')
    return inputs


def test_implement_applies_the_recorded_patch(
    repo: Path, tmp_path: Path
) -> None:
    inputs = implement_inputs(tmp_path, fixture_spec())
    out = tmp_path / "out" / "claude.json"
    shaped = scripted.implement(inputs, repo, out, ENV)
    page = (repo / "docs" / "cloud-check.md").read_text()
    assert page.startswith("# Cloud check\n")
    assert shaped["engine"] == "scripted" and shaped["subtype"] == "success"
    status = run_git(repo, "status", "--porcelain", "--untracked-files=all")
    assert status.strip() == "?? docs/cloud-check.md"


def test_implement_refuses_another_spec_and_leaves_the_tree(
    repo: Path, tmp_path: Path
) -> None:
    inputs = implement_inputs(tmp_path, "## Spec: something else\n")
    with pytest.raises(JobError) as caught:
        scripted.implement(inputs, repo, tmp_path / "c.json", ENV)
    assert caught.value.code == "not_the_fixture"
    assert run_git(repo, "status", "--porcelain") == ""


def test_implement_checks_the_spec_hash(repo: Path, tmp_path: Path) -> None:
    inputs = implement_inputs(tmp_path, fixture_spec())
    (inputs / "spec.sha256").write_text("0" * 64 + "\n")
    with pytest.raises(JobError) as caught:
        scripted.implement(inputs, repo, tmp_path / "c.json", ENV)
    assert caught.value.code == "spec_mismatch"
    assert run_git(repo, "status", "--porcelain") == ""


def test_implement_fails_when_the_patch_does_not_apply(
    repo: Path, tmp_path: Path
) -> None:
    (repo / "docs").mkdir()
    (repo / "docs" / "cloud-check.md").write_text("already here\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "page exists")
    inputs = implement_inputs(tmp_path, fixture_spec())
    with pytest.raises(JobError) as caught:
        scripted.implement(inputs, repo, tmp_path / "c.json", ENV)
    assert caught.value.code == "patch_failed"


# --- review ---------------------------------------------------------------------


def test_review_replays_the_record_for_the_fixture_diff(
    tmp_path: Path,
) -> None:
    patch = scripted.recorded(scripted.PATCH).read_text(encoding="utf-8")
    folder = tmp_path / "review"
    write_review_input(folder, fixture_spec(), patch)
    out = tmp_path / "review-out" / "review.json"
    shaped = scripted.review(folder, out, ENV)
    assert shaped["structured_output"] == answer(scripted.REVIEW)
    assert shaped["engine"] == "scripted"


def test_review_refuses_another_spec(tmp_path: Path) -> None:
    folder = tmp_path / "review"
    write_review_input(folder, "## Spec: another change\n", "diff")
    with pytest.raises(JobError) as caught:
        scripted.review(folder, tmp_path / "r.json", ENV)
    assert caught.value.code == "not_the_fixture"


# --- the CLI the workflow runs --------------------------------------------------


def test_cli_needs_no_credential_and_exits_1_on_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    patch = scripted.recorded(scripted.PATCH).read_text(encoding="utf-8")
    folder = tmp_path / "review"
    write_review_input(folder, fixture_spec(), patch)
    out = tmp_path / "review.json"
    argv = ["review", "--dir", str(folder), "--out", str(out)]
    assert scripted.main(argv, env={}) == 0
    assert json.loads(capsys.readouterr().out) == {
        "engine": "scripted",
        "replayed": "review",
    }
    write_review_input(folder, "## Spec: other\n", "diff")
    assert scripted.main(argv, env={}) == 1
    assert "not_the_fixture" in capsys.readouterr().err


# --- report and store record the run as scripted ----------------------------------


class FakeSfn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def send_task_success(self, **kwargs: Any) -> None:
        self.calls.append(("success", kwargs))

    def send_task_failure(self, **kwargs: Any) -> None:
        self.calls.append(("failure", kwargs))


def scripted_implement_report(
    repo: Path, tmp_path: Path, engine: str = "scripted"
) -> FakeSfn:
    """A scripted implement run's artifacts, through the real report."""
    base = head(repo)
    root = tmp_path / "report"
    inputs = implement_inputs(tmp_path, fixture_spec())
    (root / "cw-report-inputs").mkdir(parents=True)
    for name in ("spec.md", "spec.sha256", "readiness.json"):
        (root / "cw-report-inputs" / name).write_text(
            (inputs / name).read_text()
        )
    folder = root / "cw-report-implement"
    scripted.implement(inputs, repo, folder / "claude.json", ENV)
    run_git(repo, "add", "--all")
    (folder / "changes.patch").write_text(
        run_git(repo, "diff", "--cached", "--binary", base)
    )
    sfn = FakeSfn()
    env = {
        "TASK_TOKEN": TOKEN,
        "STAGE": "implement",
        "ITEM": ITEM,
        "RUN_ID": "1",
        "RUN_ATTEMPT": "1",
        "BASE_SHA": base,
        "PREPARE_RESULT": "success",
        "IMPLEMENT_RESULT": "success",
        "ENGINE": engine,
    }
    report(root, env, sfn)
    return sfn


@pytest.mark.parametrize("route", ["plan", "api"])
def test_a_scripted_implement_is_stored_as_scripted_and_unpaid(
    repo: Path, tmp_path: Path, route: str
) -> None:
    sfn = scripted_implement_report(repo, tmp_path)
    [(kind, call)] = sfn.calls
    assert kind == "success"
    output = json.loads(call["output"])
    assert output["engine"] == "scripted"
    table = Table()
    table.put(
        {
            "pk": REF.pk,
            "sk": SPEC,
            "execution": ITEM,
            "spec_hash": output["spec_sha256"],
        }
    )
    table.put({"pk": REF.run, "sk": RESERVATION, "route": route})
    prices = {
        "as_of": "2026-11-01",
        "models": {
            "claude-haiku-5-5": {
                "input": "1",
                "output": "5",
                "cache_read": "0.1",
                "cache_write": "1.25",
            }
        },
    }
    result = store.run(
        {
            "stage": "implement",
            "item": {"repo_id": 123, "issue": 45, "execution": ITEM},
            "round": 0,
            "attempt": 1,
            "callback": output,
        },
        table=table,
        params=params(
            models={"default": "claude-haiku-5-5", "prices": prices}
        ),
        now=lambda: NOW,
        jitter=lambda lo, hi: lo,
        metric=lambda values: None,
    )
    assert result == {"outcome": "ok"}
    held = table.get(REF.run, attempt_sk(1))
    assert held["engine"] == "scripted"
    assert held["paid_usd"] == 0
    assert "docs/cloud-check.md" in held["patch"]


def test_report_refuses_a_scripted_result_under_a_live_engine(
    repo: Path, tmp_path: Path
) -> None:
    sfn = scripted_implement_report(repo, tmp_path, engine="claude-code")
    [(kind, call)] = sfn.calls
    assert kind == "failure"
    assert call["error"] == "changeworks.implement.engine_mismatch"
    assert TOKEN not in call["cause"]
