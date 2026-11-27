"""The think run: fetch prompt and schema once, report the raw output.

Also the typed callbacks the ``store`` Lambda accepts, checked against
what ``report`` really builds for each stage.
"""

import hashlib
import io
import json
from pathlib import Path
from typing import Any, Self

import pytest
from jobhelpers import ITEM, NONCE
from pydantic import ValidationError

from changeworks.jobs import JobError, ThinkPayload
from changeworks.jobs.report import (
    CALLBACKS,
    THINK_MAX_BYTES,
    ImplementCallback,
    ThinkCallback,
    VerifyCallback,
    build_think,
    report,
)
from changeworks.jobs.think import fetch, main

URL = "https://fetch.example.test/"
ENV = {"FETCH_URL": URL, "ITEM": ITEM, "NONCE": NONCE}
SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}}}
TOKEN = "AAAAtask-token-secret-value"


class FakeResponse(io.BytesIO):
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def opener_for(payload: dict[str, Any], seen: list[Any] | None = None):
    def opener(request: Any, timeout: float) -> FakeResponse:
        if seen is not None:
            seen.append(json.loads(request.data))
        return FakeResponse(json.dumps(payload).encode())

    return opener


def payload(**over: Any) -> dict[str, Any]:
    data = {
        "item": ITEM,
        "prompt": "Triage this.\n[[fenced]]\n",
        "schema": json.dumps(SCHEMA),
    }
    data.update(over)
    return data


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def send_task_success(self, **kwargs: Any) -> None:
        self.calls.append(("success", kwargs))

    def send_task_failure(self, **kwargs: Any) -> None:
        self.calls.append(("failure", kwargs))


def think_env(result: str = "success") -> dict[str, str]:
    return {
        "TASK_TOKEN": TOKEN,
        "STAGE": "think",
        "ITEM": ITEM,
        "RUN_ID": "77",
        "RUN_ATTEMPT": "1",
        "THINK_RESULT": result,
    }


def think_dir(root: Path, claude: dict[str, Any] | None) -> Path:
    folder = root / "cw-report-think"
    folder.mkdir(parents=True)
    if claude is not None:
        (folder / "think.json").write_text(json.dumps(claude))
    return root


CLAUDE = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 1,
    "usage": {"input_tokens": 900, "output_tokens": 80},
    "total_cost_usd": 0.01,
    "result": "",
    "structured_output": {"verdict": "accept", "summary": "ok"},
}


# --- fetch ---------------------------------------------------------------


def test_fetch_writes_prompt_and_compact_schema(tmp_path: Path) -> None:
    seen: list[Any] = []
    fetch(tmp_path, ENV, opener_for(payload(), seen))
    assert seen == [{"item": ITEM, "stage": "think", "nonce": NONCE}]
    assert (tmp_path / "prompt.md").read_text() == payload()["prompt"]
    schema = (tmp_path / "schema.json").read_text()
    assert "\n" not in schema.rstrip("\n")
    assert json.loads(schema) == SCHEMA


@pytest.mark.parametrize(
    "bad",
    [
        payload(item="W-1-2-3"),  # another item
        payload(schema="not json"),
        payload(schema="[1, 2]"),
        payload(prompt=""),
        {**payload(), "spec": "extra keys are refused"},
    ],
)
def test_fetch_refuses_a_bad_payload(tmp_path: Path, bad: Any) -> None:
    with pytest.raises(JobError) as caught:
        fetch(tmp_path, ENV, opener_for(bad))
    assert caught.value.code == "bad-payload"
    assert not (tmp_path / "prompt.md").exists()


def test_main_exit_codes(tmp_path: Path) -> None:
    args = ["fetch", "--out", str(tmp_path)]
    assert main(args, ENV, opener_for(payload())) == 0
    bad = payload(schema="nope")
    assert main(["fetch", "--out", str(tmp_path)], ENV, opener_for(bad)) == 1


def test_think_payload_round_trips_by_alias() -> None:
    model = ThinkPayload.model_validate(payload())
    assert model.model_dump(by_alias=True)["schema"] == payload()["schema"]


# --- report --------------------------------------------------------------


def test_build_think_sends_only_the_raw_output_and_metadata(
    tmp_path: Path,
) -> None:
    out = build_think(think_dir(tmp_path, CLAUDE), think_env())
    assert out["stage"] == "think"
    assert set(out) == {
        "schema",
        "stage",
        "item",
        "run_id",
        "run_attempt",
        "engine",
        "record",
    }
    assert out["engine"] == "claude-code"
    record = out["record"]
    assert json.loads(record["raw"]) == CLAUDE["structured_output"]
    assert "structured_output" not in record["claude"]
    assert "total_cost_usd" not in record["claude"]
    assert "result" not in record["claude"]
    ThinkCallback.model_validate(out)


def test_report_sends_a_think_run(tmp_path: Path) -> None:
    client = FakeClient()
    sent = report(think_dir(tmp_path, CLAUDE), think_env(), client)
    assert sent["sent"] == "success"
    (kind, call) = client.calls[0]
    assert kind == "success" and call["taskToken"] == TOKEN
    assert TOKEN not in call["output"]
    ThinkCallback.model_validate(json.loads(call["output"]))


@pytest.mark.parametrize(
    ("claude", "result", "code"),
    [
        (CLAUDE, "failure", "changeworks.think.think_failure"),
        (None, "success", "changeworks.think.think_no_output"),
        (
            {k: v for k, v in CLAUDE.items() if k != "structured_output"},
            "success",
            "changeworks.think.think_no_output",
        ),
        (
            {**CLAUDE, "structured_output": {"x": "y" * THINK_MAX_BYTES}},
            "success",
            "changeworks.think.think_too_large",
        ),
    ],
)
def test_report_fails_a_think_run_without_usable_output(
    tmp_path: Path, claude: Any, result: str, code: str
) -> None:
    client = FakeClient()
    report(think_dir(tmp_path, claude), think_env(result), client)
    (kind, call) = client.calls[0]
    assert kind == "failure"
    assert call["error"] == code
    assert "y" * 100 not in call["cause"]


# --- the typed callbacks ---------------------------------------------------


PATCH = (
    "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
)


def implement_callback(**over: Any) -> dict[str, Any]:
    data = {
        "schema": "changeworks.report/1",
        "stage": "implement",
        "item": ITEM,
        "run_id": "5",
        "run_attempt": "1",
        "spec_sha256": "a" * 64,
        "base_sha": "b" * 40,
        "record": {
            "patch": PATCH,
            "patch_bytes": len(PATCH.encode()),
            "patch_sha256": hashlib.sha256(PATCH.encode()).hexdigest(),
            "claude": None,
            "readiness": {"level": 2},
        },
    }
    data.update(over)
    return data


def test_callbacks_cover_every_stage() -> None:
    assert set(CALLBACKS) == {"implement", "verify", "think"}


def test_implement_callback_checks_the_patch_hash() -> None:
    ImplementCallback.model_validate(implement_callback())
    bad = implement_callback()
    bad["record"] = {**bad["record"], "patch": PATCH + "+c\n"}
    with pytest.raises(ValidationError, match="patch"):
        ImplementCallback.model_validate(bad)
    with pytest.raises(ValidationError):
        ImplementCallback.model_validate(implement_callback(extra="no"))
    with pytest.raises(ValidationError):
        ImplementCallback.model_validate(implement_callback(base_sha=""))


def test_verify_callback_needs_shas_only_on_a_pass() -> None:
    base = {
        "schema": "changeworks.report/1",
        "stage": "verify",
        "item": ITEM,
        "spec_sha256": "a" * 64,
        "record": {"evidence": {"decision": "fail"}, "review": None},
    }
    VerifyCallback.model_validate({**base, "decision": "fail"})
    with pytest.raises(ValidationError, match="base_sha"):
        VerifyCallback.model_validate({**base, "decision": "pass"})
    VerifyCallback.model_validate(
        {**base, "decision": "pass", "base_sha": "b" * 40, "tree": "c" * 40}
    )


def test_default_opener_gets_the_timeout_by_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ``urlopen(url, data=None, timeout=...)``: the timeout must
    not land in ``data`` (a live run failed with ``TypeError: message_body
    should be a bytes-like object ... got <class 'int'>``)."""
    calls: list[tuple[Any, Any]] = []

    def urlopen(
        url: Any, data: Any = None, timeout: Any = None
    ) -> FakeResponse:
        calls.append((data, timeout))
        return FakeResponse(json.dumps(payload()).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    fetch(tmp_path, ENV)
    assert calls and calls[0][0] is None
    assert isinstance(calls[0][1], (int, float))


def test_build_think_reads_a_single_artifact_extracted_flat(
    tmp_path: Path,
) -> None:
    # download-artifact extracts a lone pattern match straight into the
    # path, with no cw-report-think/ folder: a live think run failed
    # think_no_output until report read this layout too.
    (tmp_path / "think.json").write_text(json.dumps(CLAUDE))
    out = build_think(tmp_path, think_env())
    assert json.loads(out["record"]["raw"]) == CLAUDE["structured_output"]


def test_a_flat_download_never_stands_in_for_another_artifact(
    tmp_path: Path,
) -> None:
    from changeworks.jobs.report import artifact

    (tmp_path / "cw-report-inputs").mkdir()
    assert (
        artifact(tmp_path, "cw-report-think") == tmp_path / "cw-report-think"
    )
    assert (
        artifact(tmp_path, "cw-report-inputs") == tmp_path / "cw-report-inputs"
    )
