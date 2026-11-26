"""The report job: checks, SendTaskSuccess output, failures (§2.2 step 6).

A fake Step Functions client records calls; nothing reaches AWS.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from jobhelpers import ITEM, SPEC, spec_fields

from changeworks.jobs.report import (
    OUTPUT_MAX_BYTES,
    PATCH_MAX_BYTES,
    ImplementCallback,
    main,
    report,
)

TOKEN = "AAAAtask-token-secret-value"
PATCH = (
    "diff --git a/src/pkg/totals.py b/src/pkg/totals.py\n"
    "--- a/src/pkg/totals.py\n+++ b/src/pkg/totals.py\n"
    "@@ -1,2 +1,2 @@\n def total(xs):\n"
    "-    return sum(xs) if xs else None\n+    return sum(xs)\n"
)
CLAUDE_OK = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 12,
    "duration_ms": 90000,
    "usage": {"input_tokens": 1000, "output_tokens": 200},
    "total_cost_usd": 0.5,
    "result": "Done. I fixed it.",
    "session_id": "s-1",
}


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def send_task_success(self, **kwargs: Any) -> None:
        self.calls.append(("success", kwargs))

    def send_task_failure(self, **kwargs: Any) -> None:
        self.calls.append(("failure", kwargs))


def env(stage: str = "implement", **extra: str) -> dict[str, str]:
    base = {
        "TASK_TOKEN": TOKEN,
        "STAGE": stage,
        "ITEM": ITEM,
        "RUN_ID": "99",
        "RUN_ATTEMPT": "1",
        "BASE_SHA": "a" * 40,
        "PREPARE_RESULT": "success",
        "IMPLEMENT_RESULT": "success",
        "VERIFY_RESULT": "skipped",
        "REVIEW_RESULT": "skipped",
    }
    if stage == "verify":
        base.update(
            PREPARE_RESULT="skipped",
            IMPLEMENT_RESULT="skipped",
            VERIFY_RESULT="success",
            REVIEW_RESULT="success",
        )
    return {**base, **extra}


def put(folder: Path, files: dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        if isinstance(content, (dict, list)):
            content = json.dumps(content)
        (folder / name).write_text(content)


def implement_dir(
    root: Path,
    patch: str = PATCH,
    claude: dict[str, Any] = CLAUDE_OK,
    spec: str = SPEC,
) -> Path:
    fields = spec_fields()
    put(
        root / "cw-report-inputs",
        {
            "spec.md": spec,
            "spec.sha256": fields["spec_sha256"] + "\n",
            "readiness.json": {"level": 2},
        },
    )
    put(
        root / "cw-report-implement",
        {"changes.patch": patch, "claude.json": claude},
    )
    return root


def evidence(decision: str = "pass") -> dict[str, Any]:
    return {
        "schema": "changeworks.verify/1",
        "item": ITEM,
        "decision": decision,
        "policy": {"base_sha": "b" * 40, "tree": "c" * 40},
        "reasons": [],
    }


def verify_dir(
    root: Path, decision: str = "pass", review: dict[str, Any] | None = None
) -> Path:
    fields = spec_fields()
    put(
        root / "cw-report-verify",
        {
            "evidence.json": evidence(decision),
            "spec.md": SPEC,
            "spec.sha256": fields["spec_sha256"],
        },
    )
    if review is not None:
        put(root / "cw-report-review", {"review.json": review})
    return root


def only_call(client: FakeClient) -> tuple[str, dict[str, Any]]:
    assert len(client.calls) == 1
    return client.calls[0]


# --- implement run -----------------------------------------------------------


def test_implement_success_output(tmp_path: Path) -> None:
    client = FakeClient()
    sent = report(implement_dir(tmp_path), env(), client)
    kind, call = only_call(client)
    assert kind == "success" and call["taskToken"] == TOKEN
    output = json.loads(call["output"])
    assert {k for k in output if k != "record"} == {
        "schema",
        "stage",
        "item",
        "run_id",
        "run_attempt",
        "spec_sha256",
        "base_sha",
        "engine",
    }
    assert output["stage"] == "implement"
    assert output["engine"] == "claude-code"  # no ENGINE: a live run
    assert output["spec_sha256"] == spec_fields()["spec_sha256"]
    record = output["record"]
    assert record["patch"] == PATCH
    assert record["patch_bytes"] == len(PATCH.encode())
    assert record["claude"]["num_turns"] == 12
    assert "total_cost_usd" not in record["claude"]
    assert "result" not in record["claude"]
    assert TOKEN not in call["output"]
    assert TOKEN not in json.dumps(sent)


@pytest.mark.parametrize(
    ("patch", "error"),
    [
        ("", "empty_patch"),
        ("x" * (PATCH_MAX_BYTES + 1), "patch_too_large"),
    ],
)
def test_patch_checks(tmp_path: Path, patch: str, error: str) -> None:
    client = FakeClient()
    report(implement_dir(tmp_path, patch=patch), env(), client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == f"changeworks.implement.{error}"
    assert TOKEN not in call["cause"]


def test_patch_at_the_limit_passes(tmp_path: Path) -> None:
    client = FakeClient()
    report(implement_dir(tmp_path, patch="y" * PATCH_MAX_BYTES), env(), client)
    assert only_call(client)[0] == "success"


def test_non_utf8_patch_fails(tmp_path: Path) -> None:
    root = implement_dir(tmp_path)
    (root / "cw-report-implement" / "changes.patch").write_bytes(b"\xff\xfe")
    client = FakeClient()
    report(root, env(), client)
    assert only_call(client)[1]["error"].endswith("patch_not_utf8")


def test_escaped_patch_over_the_output_limit(tmp_path: Path) -> None:
    patch = '"' * PATCH_MAX_BYTES  # JSON doubles every quote
    client = FakeClient()
    report(implement_dir(tmp_path, patch=patch), env(), client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == "changeworks.implement.output_too_large"
    assert 2 * PATCH_MAX_BYTES > OUTPUT_MAX_BYTES


def test_spec_hash_mismatch(tmp_path: Path) -> None:
    root = implement_dir(tmp_path, spec="A different spec.\n")
    client = FakeClient()
    report(root, env(), client)
    assert only_call(client)[1]["error"].endswith("spec_mismatch")


def test_a_plan_limit_is_a_result_not_a_failure(tmp_path: Path) -> None:
    # MJ-6: a throttled run reports success with the stop and no patch,
    # so the state machine waits for the reset and reruns from base
    throttled = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "api_error_status": 429,
        "result": "API Error: 429 rate limit; resets at 17:00",
    }
    root = implement_dir(tmp_path, claude=throttled)
    client = FakeClient()
    report(root, env(IMPLEMENT_RESULT="failure"), client)
    kind, call = only_call(client)
    assert kind == "success"
    output = json.loads(call["output"])
    assert output["provider_stop"] == "throttled"
    assert "patch" not in output["record"]  # a partial patch is discarded
    assert output["record"]["claude"]["api_error_status"] == 429
    ImplementCallback.model_validate(output)


def test_implement_job_failure_carries_claude_metadata(
    tmp_path: Path,
) -> None:
    crashed = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "api_error_status": 500,
        "result": "API Error: 500 internal server error",
    }
    root = implement_dir(tmp_path, claude=crashed)
    client = FakeClient()
    report(root, env(IMPLEMENT_RESULT="failure"), client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == "changeworks.implement.implement_failure"
    cause = json.loads(call["cause"])
    assert cause["claude"]["api_error_status"] == 500
    assert "500" in cause["claude"]["error_result"]
    assert "diff --git" not in call["cause"]


def test_prepare_failure_and_missing_artifacts(tmp_path: Path) -> None:
    client = FakeClient()
    report(tmp_path, env(PREPARE_RESULT="failure"), client)
    assert only_call(client)[1]["error"] == (
        "changeworks.implement.prepare_failure"
    )
    client = FakeClient()
    report(tmp_path, env(), client)
    assert only_call(client)[1]["error"] == (
        "changeworks.implement.missing_spec"
    )


# --- verify run --------------------------------------------------------------


def review_ok() -> dict[str, Any]:
    return {
        **CLAUDE_OK,
        "num_turns": 1,
        "structured_output": {"verdict": "approve", "findings": []},
    }


def test_verify_pass_with_review(tmp_path: Path) -> None:
    client = FakeClient()
    report(verify_dir(tmp_path, review=review_ok()), env("verify"), client)
    kind, call = only_call(client)
    assert kind == "success"
    output = json.loads(call["output"])
    assert output["decision"] == "pass"
    assert output["tree"] == "c" * 40
    assert output["base_sha"] == "b" * 40
    review = output["record"]["review"]
    assert review["structured_output"]["verdict"] == "approve"
    assert output["record"]["evidence"]["decision"] == "pass"


@pytest.mark.parametrize("decision", ["fail", "refused"])
def test_verify_fail_or_refused_is_still_a_result(
    tmp_path: Path, decision: str
) -> None:
    client = FakeClient()
    run_env = env("verify", REVIEW_RESULT="skipped")
    report(verify_dir(tmp_path, decision), run_env, client)
    kind, call = only_call(client)
    assert kind == "success"
    output = json.loads(call["output"])
    assert output["decision"] == decision
    assert output["record"]["review"] is None


@pytest.mark.parametrize(
    ("review", "review_result", "error"),
    [
        (CLAUDE_OK, "success", "review_no_output"),
        (None, "failure", "review_failure"),
    ],
)
def test_verify_pass_needs_a_review(
    tmp_path: Path,
    review: dict[str, Any] | None,
    review_result: str,
    error: str,
) -> None:
    client = FakeClient()
    run_env = env("verify", REVIEW_RESULT=review_result)
    report(verify_dir(tmp_path, review=review), run_env, client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == f"changeworks.verify.{error}"


def test_verify_job_failure(tmp_path: Path) -> None:
    client = FakeClient()
    report(tmp_path, env("verify", VERIFY_RESULT="cancelled"), client)
    assert only_call(client)[1]["error"] == (
        "changeworks.verify.verify_cancelled"
    )


# --- CLI ---------------------------------------------------------------------


def test_cli_success_prints_no_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient()
    root = implement_dir(tmp_path)
    assert main(["--dir", str(root)], env(), client) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["sent"] == "success"
    assert TOKEN not in out + err


def test_cli_missing_token_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient()
    run_env = {k: v for k, v in env().items() if k != "TASK_TOKEN"}
    assert main(["--dir", str(tmp_path)], run_env, client) == 1
    assert client.calls == []
    assert "TASK_TOKEN" in capsys.readouterr().err


def test_cli_client_error_names_only_the_class(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken(FakeClient):
        def send_task_success(self, **kwargs: Any) -> None:
            raise RuntimeError(f"denied for {kwargs['taskToken']}")

    root = implement_dir(tmp_path)
    assert main(["--dir", str(root)], env(), Broken()) == 1
    out, err = capsys.readouterr()
    assert "RuntimeError" in err
    assert TOKEN not in out + err


def test_unknown_stage(tmp_path: Path) -> None:
    client = FakeClient()
    assert main(["--dir", str(tmp_path)], env("deploy"), client) == 1
    assert client.calls == []


# --- the engine that ran (scripted mode, DESIGN §2.8) ------------------------

SCRIPTED_RESULT = {**CLAUDE_OK, "engine": "scripted", "usage": {}}


def test_a_scripted_implement_names_its_engine(tmp_path: Path) -> None:
    client = FakeClient()
    root = implement_dir(tmp_path, claude=SCRIPTED_RESULT)
    report(root, env(ENGINE="scripted"), client)
    kind, call = only_call(client)
    assert kind == "success"
    output = json.loads(call["output"])
    assert output["engine"] == "scripted"
    assert output["record"]["claude"]["engine"] == "scripted"
    assert ImplementCallback.model_validate(output).engine == "scripted"


def test_a_scripted_verify_names_its_engine(tmp_path: Path) -> None:
    client = FakeClient()
    review = {**review_ok(), "engine": "scripted"}
    root = verify_dir(tmp_path, review=review)
    report(root, env("verify", ENGINE="scripted"), client)
    kind, call = only_call(client)
    assert kind == "success"
    assert json.loads(call["output"])["engine"] == "scripted"


@pytest.mark.parametrize(
    ("engine", "claude"),
    [
        ("scripted", CLAUDE_OK),  # Claude Code ran, the workflow says not
        ("claude-code", SCRIPTED_RESULT),  # the replay ran, labelled live
    ],
)
def test_an_engine_that_disagrees_with_the_result_fails(
    tmp_path: Path, engine: str, claude: dict[str, Any]
) -> None:
    client = FakeClient()
    report(implement_dir(tmp_path, claude=claude), env(ENGINE=engine), client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == "changeworks.implement.engine_mismatch"


def test_an_unknown_engine_fails_the_stage(tmp_path: Path) -> None:
    client = FakeClient()
    report(implement_dir(tmp_path), env(ENGINE="harness"), client)
    kind, call = only_call(client)
    assert kind == "failure"
    assert call["error"] == "changeworks.implement.bad_engine"


def test_the_callback_engine_is_a_closed_set(tmp_path: Path) -> None:
    client = FakeClient()
    report(implement_dir(tmp_path), env(), client)
    output = json.loads(only_call(client)[1]["output"])
    output["engine"] = "api"  # only a think callback may say api
    with pytest.raises(ValueError):
        ImplementCallback.model_validate(output)
    del output["engine"]  # an older template: live
    assert ImplementCallback.model_validate(output).engine == "claude-code"
