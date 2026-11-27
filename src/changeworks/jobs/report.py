"""The ``report`` job: check the stage's output and call Step Functions.

DESIGN §2.1 "OIDC callback role" and §2.2 step 6. ``report`` is the only
job with ``id-token: write``; it holds no model credential and runs no
repo or patch code. It reads the artifacts of its run as data, checks
them, and calls ``SendTaskSuccess`` (a typed result) or
``SendTaskFailure`` (the stage could not produce one).

``python -m changeworks.jobs.report --dir DIR`` reads:

* env ``TASK_TOKEN``, ``STAGE`` (``implement`` | ``verify`` |
  ``think``), ``ITEM``, ``RUN_ID``, ``RUN_ATTEMPT``, and the upstream
  job results ``PREPARE_RESULT``, ``IMPLEMENT_RESULT``,
  ``VERIFY_RESULT``, ``REVIEW_RESULT``, ``THINK_RESULT`` (``success``,
  ``failure``, ``cancelled``, ``skipped``), and ``ENGINE``
  (``claude-code`` | ``scripted``: which mode the model steps ran);
* ``DIR/cw-report-<name>/`` for each downloaded artifact: ``inputs``
  (``spec.md``, ``spec.sha256``, ``readiness.json``), ``implement``
  (``changes.patch``, ``claude.json``), ``verify`` (``evidence.json``,
  ``spec.md``, ``spec.sha256``), ``review`` (``review.json``) and
  ``think`` (``think.json``).

The ``SendTaskSuccess`` output carries small keys at the top (schema,
stage, item, run, spec hash, base SHA, tree) for the state machine, and
one ``record`` object that a Lambda writes to ``RUN#`` (the patch, usage,
evidence, review), so state carries keys only (§2.1 MN-1).

Rules decided where the design is silent:

* The patch limit is 200,000 bytes (decimal KB, §2.1's "≤200 KB"); the
  whole output must also fit ``SendTaskSuccess``'s 262,144 bytes. The
  patch must be UTF-8 text (``git diff --binary`` of a UTF-8 tree);
  anything else fails rather than being re-encoded past the limit.
* An empty patch fails ``changeworks.implement.empty_patch``: there is
  nothing to verify.
* The spec hash is recomputed from the spec text the stage used and must
  equal the hash the fetch function returned; the state machine then
  compares it with Gate 1's (§2.2 step 5).
* A stage that produced a typed result reports success even when the
  result is "verify failed" or "refused": the state machine decides the
  next step. Only a missing or invalid result is a task failure.
* **A provider stop is a result, not a failure** (§2.2 step 6, MJ-6).
  When the implement job failed because Claude Code hit a plan limit, a
  rate limit or a spend limit (``throttled``, ``budget_exceeded``,
  ``monthly_budget`` by :func:`~changeworks.errors.map_provider_error`),
  report sends success with ``provider_stop`` and no patch: any partial
  patch is discarded, and the state machine waits for the reset and
  reruns from base, or stops the item with that reason. Error
  codes are ``changeworks.<stage>.<reason>``; the cause is a short JSON
  object without the token, patch or holdout text.
* From the Claude Code JSON result only metadata is kept (subtype,
  is_error, turns, durations, usage, per-model usage, session ID, and an
  error result's first 2000 characters for the error mapping of §2.2
  step 6); never ``total_cost_usd`` (§2.5).
* The task token is read from the environment, never printed, and never
  put in an output or error.
* A think run (a model stage: triage or the spec draft) returns only the
  model's structured output, re-serialised as compact JSON (``raw``, at
  most 64,000 bytes) and Claude Code's metadata. It carries no spec
  hash: the stage that asked checks the raw output itself.
* **Every output names its engine** (``engine``, a closed set:
  ``claude-code`` or ``scripted``; a think callback may also be
  ``api``, dispatch's own call). It comes from ``ENGINE`` (unset is
  ``claude-code``: a template from before scripted mode cannot run the
  scripted engine) and must agree with the stage's own result file:
  the scripted job writes ``"engine": "scripted"`` there and Claude
  Code writes no ``engine`` key, so a disagreement (the variable read
  differently by two jobs of one run, say) fails the stage
  (``engine_mismatch``) rather than mislabel it. ``engine`` is kept in
  the Claude Code metadata too.
* The ``*Callback`` models below are the typed outputs, one per stage
  (implement, verify, think). The ``store`` Lambda validates every
  callback against its stage's model before writing anything (§2.1
  MN-1), so a field this module adds must be added there too.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from changeworks.errors import map_provider_error
from changeworks.jobs import ITEM_RE, SHA_RE, JobError, require_env
from changeworks.untrusted import spec_hash

PATCH_MAX_BYTES = 200_000
OUTPUT_MAX_BYTES = 262_144
CAUSE_MAX_CHARS = 32_768
ERROR_MAX_CHARS = 256
CLAUDE_KEYS = (
    "type",
    "subtype",
    "is_error",
    "num_turns",
    "duration_ms",
    "duration_api_ms",
    "usage",
    "modelUsage",
    "session_id",
    "api_error_status",
    "engine",
)
SCHEMA = "changeworks.report/1"
THINK_MAX_BYTES = 64_000
STAGES = ("implement", "verify", "think")
#: The engines a GitHub Actions run can report (the workflow's two modes).
ENGINES = ("claude-code", "scripted")
DEFAULT_ENGINE = "claude-code"


class StepFunctions(Protocol):
    """The two calls ``report`` makes (a boto3 ``stepfunctions`` client)."""

    def send_task_success(self, **kwargs: Any) -> Any: ...

    def send_task_failure(self, **kwargs: Any) -> Any: ...


class StageFailed(JobError):
    """The stage produced no usable result; ``code`` is the reason.

    ``detail`` is the Claude Code metadata, if any, for the cause.
    """

    def __init__(self, code: str, message: str, detail: Any = None):
        super().__init__(code, message)
        self.detail = detail


# --- checks ------------------------------------------------------------------


def check_patch(path: Path) -> str:
    """The patch text, if it exists, is non-empty, ≤200 KB and UTF-8."""
    if not path.is_file():
        raise StageFailed("missing_patch", "no patch artifact")
    size = path.stat().st_size
    if size == 0:
        raise StageFailed("empty_patch", "the patch is empty")
    if size > PATCH_MAX_BYTES:
        raise StageFailed(
            "patch_too_large",
            f"the patch is {size} bytes; the limit is {PATCH_MAX_BYTES}",
        )
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StageFailed("patch_not_utf8", "the patch is not UTF-8") from exc


def check_spec(folder: Path) -> str:
    """Recompute the spec hash and compare it with the fetched one."""
    spec = folder / "spec.md"
    expected = folder / "spec.sha256"
    if not spec.is_file() or not expected.is_file():
        raise StageFailed("missing_spec", "no spec or spec hash artifact")
    want = expected.read_text(encoding="utf-8").strip()
    got = spec_hash(spec.read_text(encoding="utf-8"))
    if got != want:
        raise StageFailed("spec_mismatch", "the spec hash does not match")
    return got


def artifact(root: Path, name: str) -> Path:
    """Where one ``cw-report-*`` artifact's files are under ``root``.

    ``actions/download-artifact`` with ``pattern: cw-report-*`` puts each
    artifact in ``root/<name>/`` when several match, but extracts a
    single match straight into ``root``. A think run uploads only
    ``cw-report-think``, so its ``think.json`` lands at ``root`` (a live
    run failed ``think_no_output`` on exactly that). The artifacts' file
    names never overlap, so the flat layout cannot be misread.
    """
    folder = root / name
    if folder.is_dir():
        return folder
    if root.is_dir() and not any(root.glob("cw-report-*")):
        return root
    return folder


def claude_summary(path: Path) -> dict[str, Any] | None:
    """Metadata from Claude Code's ``--output-format json`` result."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError, UnicodeDecodeError:
        return {"unreadable": True}
    if not isinstance(raw, dict):
        return {"unreadable": True}
    summary = {key: raw[key] for key in CLAUDE_KEYS if key in raw}
    if raw.get("is_error") and isinstance(raw.get("result"), str):
        summary["error_result"] = raw["result"][:2000]
    if "structured_output" in raw:
        summary["structured_output"] = raw["structured_output"]
    return summary


def _read_json(path: Path) -> Any:
    if not path.is_file():
        raise StageFailed("missing_result", f"no {path.name} artifact")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StageFailed("bad_result", f"{path.name} is not JSON") from exc


# --- building the output -----------------------------------------------------


def _base_keys(stage: str, env: Mapping[str, str]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "stage": stage,
        "item": require_env(env, "ITEM"),
        "run_id": env.get("RUN_ID", ""),
        "run_attempt": env.get("RUN_ATTEMPT", ""),
        "engine": engine_of(env),
    }


def engine_of(env: Mapping[str, str]) -> str:
    """The engine the workflow says its model steps ran (``ENGINE``).

    Unset is ``claude-code`` (a template from before scripted mode);
    anything outside :data:`ENGINES` fails the stage.
    """
    engine = env.get("ENGINE") or DEFAULT_ENGINE
    if engine not in ENGINES:
        raise StageFailed("bad_engine", f"unknown engine {engine[:40]!r}")
    return engine


def check_engine(
    env: Mapping[str, str], claude: Mapping[str, Any] | None
) -> None:
    """The stage's own result must agree with ``ENGINE``.

    The scripted job writes ``"engine": "scripted"`` into its result;
    Claude Code writes no ``engine`` key. A result that says otherwise
    than the workflow fails the stage, so a run is never labelled with
    an engine that did not produce its output.
    """
    if not claude or claude.get("unreadable"):
        return
    said = claude.get("engine") or DEFAULT_ENGINE
    if said != engine_of(env):
        raise StageFailed(
            "engine_mismatch",
            f"the result says {str(said)[:40]!r}, the workflow "
            f"{engine_of(env)!r}",
        )


#: Provider errors that end the run as a result (MJ-6), not a failure.
PROVIDER_STOPS = ("throttled", "budget_exceeded", "monthly_budget")


def provider_stop(claude: Mapping[str, Any] | None) -> str | None:
    """The provider stop Claude Code's error result names, if any."""
    if not claude or not claude.get("is_error"):
        return None
    status = claude.get("api_error_status")
    stop = map_provider_error(
        status if isinstance(status, int) else 0,
        str(claude.get("error_result") or ""),
    )
    return stop if stop in PROVIDER_STOPS else None


def build_implement(root: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """The implement run's output, or StageFailed."""
    claude = claude_summary(
        artifact(root, "cw-report-implement") / "claude.json"
    )
    check_engine(env, claude)
    stop = None
    if env.get("PREPARE_RESULT") == "success":
        stop = provider_stop(claude)
    if stop is not None:
        output = _base_keys("implement", env)
        output.update(
            spec_sha256=check_spec(artifact(root, "cw-report-inputs")),
            base_sha=env.get("BASE_SHA", ""),
            provider_stop=stop,
            record={"claude": claude},
        )
        return output
    for job in ("PREPARE_RESULT", "IMPLEMENT_RESULT"):
        result = env.get(job, "")
        if result != "success":
            stage = job.removesuffix("_RESULT").lower()
            raise StageFailed(
                f"{stage}_{result or 'unknown'}",
                f"the {stage} job ended {result or 'without a result'}",
                claude,
            )
    inputs = artifact(root, "cw-report-inputs")
    spec = check_spec(inputs)
    patch = check_patch(
        artifact(root, "cw-report-implement") / "changes.patch"
    )
    readiness_path = inputs / "readiness.json"
    readiness = (
        _read_json(readiness_path) if readiness_path.is_file() else None
    )
    output = _base_keys("implement", env)
    output.update(
        spec_sha256=spec,
        base_sha=env.get("BASE_SHA", ""),
        record={
            "patch": patch,
            "patch_bytes": len(patch.encode("utf-8")),
            "patch_sha256": hashlib.sha256(patch.encode("utf-8")).hexdigest(),
            "claude": claude,
            "readiness": readiness,
        },
    )
    return output


def build_verify(root: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """The verify run's output (evidence and review), or StageFailed."""
    if env.get("VERIFY_RESULT") != "success":
        result = env.get("VERIFY_RESULT") or "unknown"
        raise StageFailed(f"verify_{result}", f"the verify job ended {result}")
    folder = artifact(root, "cw-report-verify")
    spec = check_spec(folder)
    evidence = _read_json(folder / "evidence.json")
    if not isinstance(evidence, dict) or "decision" not in evidence:
        raise StageFailed("bad_result", "evidence has no decision")
    review = None
    if evidence["decision"] == "pass":
        claude = claude_summary(
            artifact(root, "cw-report-review") / "review.json"
        )
        check_engine(env, claude)
        if env.get("REVIEW_RESULT") != "success":
            result = env.get("REVIEW_RESULT") or "unknown"
            raise StageFailed(
                f"review_{result}", f"the review job ended {result}", claude
            )
        if not claude or "structured_output" not in claude:
            raise StageFailed(
                "review_no_output", "the review gave no structured output"
            )
        review = claude
    policy = evidence.get("policy") or {}
    output = _base_keys("verify", env)
    output.update(
        spec_sha256=spec,
        base_sha=policy.get("base_sha", ""),
        tree=policy.get("tree"),
        decision=evidence["decision"],
        record={"evidence": evidence, "review": review},
    )
    return output


def build_think(root: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """A think run's output (the raw structured output), or StageFailed."""
    claude = claude_summary(artifact(root, "cw-report-think") / "think.json")
    check_engine(env, claude)
    result = env.get("THINK_RESULT", "")
    if result != "success":
        raise StageFailed(
            f"think_{result or 'unknown'}",
            f"the think job ended {result or 'without a result'}",
            claude,
        )
    if not claude or "structured_output" not in claude:
        raise StageFailed(
            "think_no_output", "the think run gave no structured output"
        )
    meta = {k: v for k, v in claude.items() if k != "structured_output"}
    raw = json.dumps(
        claude["structured_output"], separators=(",", ":"), sort_keys=True
    )
    if len(raw.encode("utf-8")) > THINK_MAX_BYTES:
        raise StageFailed(
            "think_too_large",
            f"the structured output is over {THINK_MAX_BYTES} bytes",
            meta,
        )
    output = _base_keys("think", env)
    output["record"] = {"raw": raw, "claude": meta}
    return output


# --- the typed outputs (what the store Lambda accepts) ------------------------


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Callback(_Out):
    schema_: Literal["changeworks.report/1"] = Field(alias="schema")
    item: str
    run_id: str = Field(default="", max_length=40)
    run_attempt: str = Field(default="", max_length=10)
    # absent in a callback from a template older than scripted mode
    engine: Literal["claude-code", "scripted"] = DEFAULT_ENGINE

    @model_validator(mode="after")
    def _item(self) -> _Callback:
        if not ITEM_RE.fullmatch(self.item):
            raise ValueError("item is not W-<repo>-<n>-<n>")
        return self


_HEX64 = r"^[0-9a-f]{64}$"


class ImplementRecord(_Out):
    # no patch only with a provider stop (see ImplementCallback)
    patch: str | None = Field(default=None, min_length=1)
    patch_bytes: int | None = Field(default=None, ge=1, le=PATCH_MAX_BYTES)
    patch_sha256: str | None = Field(default=None, pattern=_HEX64)
    claude: dict[str, Any] | None = None
    readiness: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _patch(self) -> ImplementRecord:
        if self.patch is None:
            if self.patch_bytes is not None or self.patch_sha256 is not None:
                raise ValueError("patch_bytes or patch_sha256 without a patch")
            return self
        data = self.patch.encode("utf-8")
        if len(data) != self.patch_bytes or len(data) > PATCH_MAX_BYTES:
            raise ValueError("patch_bytes does not match the patch")
        if hashlib.sha256(data).hexdigest() != self.patch_sha256:
            raise ValueError("patch_sha256 does not match the patch")
        return self


class ImplementCallback(_Callback):
    """What an implement run's ``report`` sends (:func:`build_implement`)."""

    stage: Literal["implement"]
    spec_sha256: str = Field(pattern=_HEX64)
    base_sha: str
    provider_stop: (
        Literal["throttled", "budget_exceeded", "monthly_budget"] | None
    ) = None
    record: ImplementRecord

    @model_validator(mode="after")
    def _base(self) -> ImplementCallback:
        if not SHA_RE.fullmatch(self.base_sha):
            raise ValueError("base_sha is not a 40-hex commit")
        if (self.record.patch is None) != (self.provider_stop is not None):
            raise ValueError("a patch, or a provider stop: exactly one")
        return self


class VerifyRecord(_Out):
    evidence: dict[str, Any]
    review: dict[str, Any] | None = None


class VerifyCallback(_Callback):
    """What a verify run's ``report`` sends (:func:`build_verify`)."""

    stage: Literal["verify"]
    spec_sha256: str = Field(pattern=_HEX64)
    base_sha: str = ""
    tree: str | None = None
    decision: Literal["pass", "fail", "refused"]
    record: VerifyRecord

    @model_validator(mode="after")
    def _shas(self) -> VerifyCallback:
        if self.decision == "pass":
            if not SHA_RE.fullmatch(self.base_sha):
                raise ValueError("a pass needs a 40-hex base_sha")
            if self.tree is None or not SHA_RE.fullmatch(self.tree):
                raise ValueError("a pass needs a 40-hex tree")
        return self


class ThinkRecord(_Out):
    raw: str = Field(min_length=1)
    claude: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _size(self) -> ThinkRecord:
        if len(self.raw.encode("utf-8")) > THINK_MAX_BYTES:
            raise ValueError(f"raw output is over {THINK_MAX_BYTES} bytes")
        return self


class ThinkCallback(_Callback):
    """What a think run sends (:func:`build_think`, or dispatch's API
    call on the api route)."""

    stage: Literal["think"]
    # "api": dispatch's own model call on the api route (no Actions run)
    engine: Literal["claude-code", "scripted", "api"] = DEFAULT_ENGINE
    record: ThinkRecord


CALLBACKS: dict[str, type[_Callback]] = {
    "implement": ImplementCallback,
    "verify": VerifyCallback,
    "think": ThinkCallback,
}


def encode(output: Mapping[str, Any]) -> str:
    """Compact JSON within SendTaskSuccess's size limit."""
    text = json.dumps(output, separators=(",", ":"), sort_keys=True)
    if len(text.encode("utf-8")) > OUTPUT_MAX_BYTES:
        raise StageFailed(
            "output_too_large",
            f"the report is over {OUTPUT_MAX_BYTES} bytes",
        )
    return text


def failure_fields(stage: str, failure: JobError) -> tuple[str, str]:
    """``(error, cause)`` for SendTaskFailure, within its limits."""
    error = f"changeworks.{stage}.{failure.code}"[:ERROR_MAX_CHARS]
    detail = getattr(failure, "detail", None)
    cause: dict[str, Any] = {"message": str(failure)}
    if detail:
        cause["claude"] = detail
    text = json.dumps(cause, sort_keys=True)
    if len(text) > CAUSE_MAX_CHARS:
        text = json.dumps({"message": str(failure)[:1000]})
    return error, text


# --- entry point ------------------------------------------------------------


def report(
    root: Path, env: Mapping[str, str], client: StepFunctions
) -> dict[str, str]:
    """Build the stage's result and send it; return what was sent.

    The returned summary never contains the token or the record.
    """
    token = require_env(env, "TASK_TOKEN")
    stage = require_env(env, "STAGE")
    if stage not in STAGES:
        raise JobError("bad-stage", f"unknown stage {stage!r}")
    builders = {
        "implement": build_implement,
        "verify": build_verify,
        "think": build_think,
    }
    try:
        output = encode(builders[stage](root, env))
    except JobError as failure:
        error, cause = failure_fields(stage, failure)
        client.send_task_failure(taskToken=token, error=error, cause=cause)
        return {"sent": "failure", "error": error}
    client.send_task_success(taskToken=token, output=output)
    return {"sent": "success", "bytes": str(len(output.encode("utf-8")))}


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    client: StepFunctions | None = None,
) -> int:
    """CLI entry point; returns the exit code."""
    parser = argparse.ArgumentParser(prog="changeworks.jobs.report")
    parser.add_argument("--dir", type=Path, required=True)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        if client is None:
            import boto3

            client = boto3.client("stepfunctions")
        sent = report(args.dir, env, client)
    except JobError as exc:
        print(f"::error::report {exc.code}: {exc}", file=sys.stderr)
        return 1
    # Any client error: print its class only, never its message, which
    # may quote the request (and so the task token).
    except Exception as exc:  # noqa: BLE001
        print(
            f"::error::report could not call Step Functions: "
            f"{type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(sent, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
