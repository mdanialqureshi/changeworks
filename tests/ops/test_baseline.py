"""`changeworks baseline record` (DESIGN §4 "Bought baseline", M7).

``gh`` is a fake runner. The artifact it serves is written by the
template's own labelling step, run here with bash on a hand-made
execution file, so the template and the reader are tested together.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from changeworks import cli
from changeworks.ops import baseline as bl
from changeworks.ops.history import read_labels
from changeworks.ops.metrics import from_file

TEMPLATE = Path(__file__).parents[2] / "templates" / "baseline.yml"
REPO = "someone/demo"
REPO_ID = 4242
RUN_ID = 19876543210
URL = f"https://github.com/{REPO}/actions/runs/{RUN_ID}"
HEAD = "a" * 39 + "b"
MODEL = "claude-haiku-5-5"
# Test values only (not list prices): USD per million tokens.
PRICES = {
    "as_of": "2026-11-24",
    "models": {
        MODEL: {
            "input": "1",
            "output": "5",
            "cache_read": "0.1",
            "cache_write": "1.25",
        }
    },
}
USAGE = {
    "input_tokens": 1000,
    "output_tokens": 2000,
    "cache_read_input_tokens": 10000,
    "cache_creation_input_tokens": 400,
}


def result_event(**changes: Any) -> dict[str, Any]:
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 12,
        "duration_ms": 185000,
        "duration_api_ms": 90000,
        "result": "Done: the fix and a test. Secret words stay out.",
        "total_cost_usd": 9.99,
        "usage": USAGE,
        "modelUsage": {MODEL: {"outputTokens": 2000}},
    }
    event.update(changes)
    return event


def label_step_script() -> tuple[str, dict[str, str]]:
    doc = yaml.safe_load(TEMPLATE.read_text())
    steps = doc["jobs"]["baseline"]["steps"]
    found = next(s for s in steps if s["name"].startswith("Label the run"))
    literal = {
        k: str(v) for k, v in found["env"].items() if "${{" not in str(v)
    }
    return found["run"], {
        **{k: str(v) for k, v in doc["env"].items()},
        **literal,
    }


def make_label(
    tmp: Path,
    *,
    messages: list[dict[str, Any]] | None,
    pr: str = "17",
    head: str = HEAD,
    conclusion: str = "success",
    run_id: int = RUN_ID,
    branch: str = "baseline/issue-5-20261126-1200",
) -> dict[str, Any]:
    """Run the template's labelling step with bash; return its JSON."""
    script, env = label_step_script()
    runner_temp = tmp / "runner"
    runner_temp.mkdir(parents=True)
    shim = tmp / "bin"
    shim.mkdir()
    (shim / "python3").symlink_to(sys.executable)
    execution = ""
    if messages is not None:
        execution = str(runner_temp / "claude-execution-output.json")
        Path(execution).write_text(json.dumps(messages, indent=2))
    summary = tmp / "summary.md"
    env.update(
        PATH=f"{shim}{os.pathsep}{os.environ['PATH']}",
        RUNNER_TEMP=str(runner_temp),
        GITHUB_STEP_SUMMARY=str(summary),
        EXECUTION_FILE=execution,
        CONCLUSION=conclusion,
        BRANCH=branch,
        PR=pr,
        HEAD_SHA=head,
        ISSUE="5",
        RUN_ID=str(run_id),
        RUN_ATTEMPT="1",
    )
    subprocess.run(["bash", "-e", "-c", script], env=env, check=True, cwd=tmp)
    assert "| billing_mode | `subscription` |" in summary.read_text()
    out = runner_temp / "changeworks-baseline" / "baseline-run.json"
    return json.loads(out.read_text())


def a_run(**changes: Any) -> dict[str, Any]:
    run = {
        "id": RUN_ID,
        "name": "changeworks-baseline",
        "event": "issues",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "run_started_at": "2026-11-26T12:00:00Z",
        "created_at": "2026-11-26T11:59:58Z",
        "updated_at": "2026-11-26T12:05:30Z",
        "repository": {"id": REPO_ID, "full_name": REPO},
    }
    run.update(changes)
    return run


class FakeGh:
    """``gh api`` answers the run; ``gh run download`` writes the label."""

    def __init__(
        self, run: dict[str, Any], label: dict[str, Any] | None
    ) -> None:
        self.run_json = run
        self.label = label
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> tuple[int, str]:
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["gh", "api"]:
            assert argv[2] == f"repos/{REPO}/actions/runs/{RUN_ID}"
            return 0, json.dumps(self.run_json)
        if argv[:3] == ["gh", "run", "download"]:
            assert argv[argv.index("--name") + 1] == "changeworks-baseline"
            assert argv[argv.index("--repo") + 1] == REPO
            if self.label is None:
                return 1, "no artifact matches"
            target = Path(argv[argv.index("--dir") + 1])
            (target / "baseline-run.json").write_text(json.dumps(self.label))
            return 0, ""
        raise AssertionError(f"unexpected command {argv}")


@pytest.fixture
def ok_label(tmp_path: Path) -> dict[str, Any]:
    messages = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"id": "m1"}},
        result_event(),
    ]
    return make_label(tmp_path / "label", messages=messages)


@pytest.fixture
def make(tmp_path: Path):
    count = iter(range(100))

    def build(**kwargs: Any) -> dict[str, Any]:
        where = tmp_path / f"label-{next(count)}"
        where.mkdir()
        return make_label(where, **kwargs)

    return build


# --- the template's label ------------------------------------------------


def test_template_label_has_numbers_and_names_only(
    ok_label: dict[str, Any],
) -> None:
    assert ok_label["billing_mode"] == "subscription"
    assert ok_label["engine"] == "claude-code-action"
    assert ok_label["model"] == MODEL
    assert ok_label["max_turns"] == 40
    assert ok_label["pr"] == 17
    assert ok_label["result"]["usage"] == USAGE
    text = json.dumps(ok_label)
    assert "Secret words" not in text  # the model's answer never leaves
    assert "total_cost_usd" not in text  # §2.5: never Claude Code's cost
    bl.Label.model_validate(ok_label)


def test_template_label_without_an_execution_file(make) -> None:
    label = make(messages=None, pr="", head="", conclusion="failure")
    assert label["result"] is None
    assert label["pr"] is None


# --- record --------------------------------------------------------------


def test_record_writes_ledger_and_history_metrics_can_read(
    ok_label: dict[str, Any], tmp_path: Path
) -> None:
    out = tmp_path / "out"
    found = bl.record(
        URL, bl.GhRuns(FakeGh(a_run(), ok_label)), out, prices=PRICES
    )
    execution = f"W-{REPO_ID}-5-{RUN_ID}"
    assert found.execution == execution
    assert (found.outcome, found.stop, found.would_merge) == (
        "ok",
        "pr-open",
        True,
    )
    # 1000*1 + 2000*5 + 10000*0.1 + 400*1.25 = 12500 per million
    assert found.list_usd == Decimal("0.0125")
    rows = bl.read_ledger(out / "ledger.jsonl")
    assert [r["sk"] for r in rows] == ["ATTEMPT#1", "RECORD", "TRIGGER"]
    attempt = rows[0]
    assert attempt["engine"] == "claude-code-action"
    assert attempt["billing_mode"] == "subscription"
    assert attempt["paid_usd"] == "0"
    assert attempt["price_table_as_of"] == "2026-11-24"
    assert attempt["usage"]["cache_read_tokens"] == 10000
    tags = read_labels(found.history)[execution]
    assert tags["engines"] == ["claude-code-action"]
    assert tags["billing_modes"] == ["subscription"]
    assert tags["models"] == [MODEL]
    assert tags["route"] == "plan"
    assert tags["would_merge"] is True
    assert (tags["pr"], tags["head_sha"]) == (17, HEAD)
    assert tags["job_minutes"] == 4  # 185 s rounds up, as for the factory
    metrics = from_file(found.history)
    assert metrics.runs == 1
    assert metrics.resolved_kind == "would-merge (scorer not run)"
    assert metrics.resolved.startswith("1/1")
    assert metrics.paid_usd == 0
    assert metrics.list_usd == Decimal("0.0125")


def test_history_events_are_live_and_end_in_would_merge(
    ok_label: dict[str, Any], tmp_path: Path
) -> None:
    from changeworks.core.factory.history import read

    found = bl.record(URL, bl.GhRuns(FakeGh(a_run(), ok_label)), tmp_path)
    events = read(found.history)
    assert [e.stage for e in events] == ["intake", "implement", "ship"]
    assert {e.route for e in events} == {"live"}
    assert events[1].outcome == "implemented"
    assert events[1].tokens == 3000
    assert events[2].outcome == "would-merge"
    assert events[2].at - events[0].at == 330  # 12:00:00 to 12:05:30


def test_recording_again_replaces_and_another_run_adds(
    ok_label: dict[str, Any], make, tmp_path: Path
) -> None:
    gh = bl.GhRuns(FakeGh(a_run(), ok_label))
    bl.record(URL, gh, tmp_path, task="T-01")
    again = bl.record(URL, gh, tmp_path, task="T-01")
    assert again.runs == 1
    other_id = RUN_ID + 1
    other = make(messages=[result_event()], run_id=other_id)
    fake = FakeGh(a_run(id=other_id), other)
    fake_url = URL.replace(str(RUN_ID), str(other_id))

    def answer(argv: Sequence[str]) -> tuple[int, str]:
        argv = [a.replace(str(other_id), str(RUN_ID)) for a in argv]
        return fake(argv)

    found = bl.record(fake_url, bl.GhRuns(answer), tmp_path, task="T-01")
    assert found.runs == 2
    tags = read_labels(found.history)
    assert {t["task"] for t in tags.values()} == {"T-01"}
    assert from_file(found.history).pass_k.startswith("n/a")  # 2 < k=3


def test_no_pr_is_no_change(make, tmp_path: Path) -> None:
    label = make(messages=[result_event()], pr="", head="")
    found = bl.record(URL, bl.GhRuns(FakeGh(a_run(), label)), tmp_path)
    assert (found.outcome, found.stop, found.would_merge) == (
        "ok",
        "no-change",
        False,
    )
    metrics = from_file(found.history)
    assert metrics.resolved.startswith("0/1")


@pytest.mark.parametrize(
    ("event", "outcome"),
    [
        (
            result_event(
                is_error=True,
                subtype="error_during_execution",
                result="Claude AI usage limit reached|1764172800",
            ),
            "throttled",
        ),
        (
            result_event(
                is_error=True,
                subtype="error_during_execution",
                api_error_status=500,
                result="API Error: 500 overloaded",
            ),
            "failed",
        ),
        (result_event(subtype="error_max_turns"), "stopped"),
    ],
)
def test_outcomes_as_the_factory_reads_them(
    event: dict[str, Any], outcome: str, make, tmp_path: Path
) -> None:
    label = make(messages=[event], pr="", head="", conclusion="failure")
    found = bl.record(URL, bl.GhRuns(FakeGh(a_run(), label)), tmp_path)
    assert (found.outcome, found.stop) == (outcome, outcome)
    metrics = from_file(found.history)
    assert metrics.throttles == (1 if outcome == "throttled" else 0)


def test_no_result_is_failed_and_unpriced(make, tmp_path: Path) -> None:
    label = make(messages=None, pr="", head="", conclusion="failure")
    found = bl.record(
        URL, bl.GhRuns(FakeGh(a_run(), label)), tmp_path, prices=PRICES
    )
    assert found.outcome == "failed"
    assert found.list_usd == Decimal(0)  # no usage at all


def test_without_prices_list_usd_is_left_empty(
    ok_label: dict[str, Any], tmp_path: Path
) -> None:
    found = bl.record(URL, bl.GhRuns(FakeGh(a_run(), ok_label)), tmp_path)
    assert found.list_usd is None
    assert "not priced" in bl.render(found)


# --- refusals ------------------------------------------------------------


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (a_run(name="changeworks"), "is not 'changeworks-baseline'"),
        (a_run(event="workflow_dispatch"), "is not 'issues'"),
        (a_run(status="in_progress"), "wait for it to end"),
        (a_run(id=1), "another run"),
        (a_run(run_attempt=2), "attempt 1"),
    ],
)
def test_refuses_runs_that_are_not_a_finished_baseline(
    run: dict[str, Any],
    message: str,
    ok_label: dict[str, Any],
    tmp_path: Path,
) -> None:
    with pytest.raises(bl.BaselineError, match=message):
        bl.record(URL, bl.GhRuns(FakeGh(run, ok_label)), tmp_path)
    assert not (tmp_path / "ledger.jsonl").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"billing_mode": "api"}, "billing_mode"),
        ({"engine": "claude-code"}, "engine"),
        ({"model": "haiku; rm -rf"}, "model"),
        ({"run_id": RUN_ID + 1}, "names run"),
        ({"branch": "x y"}, "branch"),
    ],
)
def test_refuses_a_label_not_as_the_template_writes_it(
    change: dict[str, Any],
    message: str,
    ok_label: dict[str, Any],
    tmp_path: Path,
) -> None:
    label = {**ok_label, **change}
    with pytest.raises(bl.BaselineError, match=message):
        bl.record(URL, bl.GhRuns(FakeGh(a_run(), label)), tmp_path)


def test_refuses_a_run_without_the_artifact(tmp_path: Path) -> None:
    with pytest.raises(bl.BaselineError, match="no changeworks-baseline"):
        bl.record(URL, bl.GhRuns(FakeGh(a_run(), None)), tmp_path)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/someone/demo/pull/3",
        "someone/demo#123",
        "https://example.com/someone/demo/actions/runs/1",
    ],
)
def test_refuses_what_is_not_a_run_url(url: str) -> None:
    with pytest.raises(bl.BaselineError, match="not an Actions run URL"):
        bl.parse_run_url(url)


def test_run_url_with_attempt_or_job_suffix() -> None:
    assert bl.parse_run_url(f"{URL}/attempts/1") == (REPO, RUN_ID)
    assert bl.parse_run_url(f"{URL}/job/77") == (REPO, RUN_ID)


# --- the command ---------------------------------------------------------


def test_cli_records_and_prints(
    ok_label: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_run_capture", FakeGh(a_run(), ok_label))
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps(PRICES))
    out = tmp_path / "out"
    code = cli.main(
        [
            "baseline",
            "record",
            "--run",
            URL,
            "--prices",
            str(prices),
            "--out",
            str(out),
        ]
    )
    printed = capsys.readouterr().out
    assert code == 0
    assert "PR #17 (would-merge)" in printed
    assert "billing_mode subscription, paid $0, list $0.0125" in printed
    assert f"changeworks metrics --from {out / 'history.jsonl'}" in printed
    assert cli.main(["metrics", "--from", str(out / "history.jsonl")]) == 0


def test_cli_refusal_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_run_capture", FakeGh(a_run(), None))
    code = cli.main(
        ["baseline", "record", "--run", URL, "--out", str(tmp_path)]
    )
    assert code == 1
    assert "baseline: run" in capsys.readouterr().err
