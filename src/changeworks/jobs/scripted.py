"""The workflow's scripted mode: replay the cloud-check fixture, $0.

DESIGN §2.8 (``cloud-check``: a real dispatched run, ``ENGINE=scripted``,
$0) and §4 (the ``scripted`` engine). When the repo variable
``CHANGEWORKS_ENGINE`` is ``scripted``, ``changeworks.yml`` skips every
Claude Code step (the step that holds the plan token never runs, so the
secret is never put into an environment) and runs this module in its
place, from the factory's own pinned job code:

``python -m changeworks.jobs.scripted think --dir DIR --out FILE``
    ``DIR`` is what ``think fetch`` wrote (``prompt.md``,
    ``schema.json``). Writes the triage or spec-draft record.
``python -m changeworks.jobs.scripted implement --inputs DIR \\
--workspace W --out FILE``
    ``DIR`` is what ``prepare fetch`` wrote (``spec.md``,
    ``spec.sha256``). Applies the recorded patch to ``W``; the
    workflow's next step makes ``changes.patch`` with the pristine
    ``.git``, exactly as after a live run.
``python -m changeworks.jobs.scripted review --dir DIR --out FILE``
    ``DIR`` is the verify run's review input (``prompt.md``). Writes
    the review record.

``FILE`` has the shape of Claude Code's ``--output-format json`` result,
which is what ``report`` reads, plus ``"engine": "scripted"``.

Rules decided here (the design is silent):

- **The recorded answers ship in the package**, in
  ``changeworks/jobs/recorded/cloud-check/`` (``triage.json``,
  ``draft.json``, ``implement.json``, ``changes.patch``,
  ``review.json``), so they are pinned by the same commit as the job
  code (the workflow's ``CHANGEWORKS_PACKAGE``). Nothing in them comes
  from the target repo, the issue or the run's inputs. Each ``.json``
  is a :class:`~changeworks.engines.scripted.Recorded` result, replayed
  by :class:`~changeworks.engines.scripted.ScriptedEngine`.
- **Only the fixture.** The inputs are read to check that this run is
  cloud-check's fixture, never for content: a think prompt must contain
  the fixture issue's title (``ops.cloudcheck.FIXTURE_TITLE``); the
  implement spec and the review prompt must contain the recorded spec's
  heading (``## Spec: <draft title>``). Anything else exits 1
  (``not_the_fixture``), so scripted mode can never answer a real issue
  with the fixture's change.
- **Which think run** is told by the fetched schema: equal (as JSON) to
  ``stages.triage.TRIAGE_SCHEMA`` replays ``triage.json``, to
  ``stages.spec.SPEC_SCHEMA`` replays ``draft.json``; any other schema
  exits 1 (``unknown_schema``).
- **Checked before written**: each record is validated by the stage's
  own parser (``parse_triage``, ``parse_draft``, ``parse_review``), so
  a recorded answer the live stage would refuse never leaves the job.
- **The spec is hash-checked** like a live run: the implement job's
  :class:`~changeworks.engines.base.EngineJob` refuses a ``spec.md``
  that does not match ``spec.sha256``.
- **The patch is applied** with ``git apply --check`` then
  ``git apply`` (the engine's rule), with system and global git config
  off. A patch that does not apply, or a recorded status other than
  ``done``, exits 1, so the job fails and ``report`` sends a failure.
- **Zero usage**: no ``modelUsage``, ``num_turns`` 0, ``session_id``
  ``scripted``. ``model`` is the workflow's ``MODEL`` (the model a live
  run would have used); no model is called.
- The scripted job holds no credential; the most it could forge is a
  patch, which Verify and Review judge like any other.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from changeworks.engines.base import EngineJob, EngineResult
from changeworks.engines.scripted import ScriptedEngine
from changeworks.jobs import JobError, write_json
from changeworks.ops.cloudcheck import FIXTURE_TITLE
from changeworks.providers.anthropic import DEFAULT_MODEL
from changeworks.stages.review import parse_review
from changeworks.stages.spec import SPEC_SCHEMA, parse_draft
from changeworks.stages.triage import TRIAGE_SCHEMA, parse_triage
from changeworks.state.ledger import Route
from changeworks.untrusted import spec_hash

ENGINE = "scripted"
RECORDED = Path(__file__).resolve().parent / "recorded" / "cloud-check"
TRIAGE = "triage.json"
DRAFT = "draft.json"
IMPLEMENT = "implement.json"
PATCH = "changes.patch"
REVIEW = "review.json"
SESSION = "scripted"


def recorded(name: str, root: Path = RECORDED) -> Path:
    """The path of one recorded file; JobError if it is missing."""
    path = root / name
    if not path.is_file():
        raise JobError("no_recording", f"no recorded {name}")
    return path


def spec_heading(root: Path = RECORDED) -> str:
    """The heading the rendered fixture spec starts with."""
    data = json.loads(recorded(DRAFT, root).read_text(encoding="utf-8"))
    title = " ".join(str(data["structured_output"]["title"]).split())
    return f"## Spec: {title}"


def _model(env: Mapping[str, str]) -> str:
    return env.get("MODEL") or DEFAULT_MODEL


def _engine_job(
    workspace: Path, text: str, env: Mapping[str, str], digest: str = ""
) -> EngineJob:
    return EngineJob(
        workspace=workspace,
        spec_text=text,
        spec_hash=digest or spec_hash(text),
        max_turns=1,
        minutes=1,
        model=_model(env),
        route=Route.PLAN,
    )


def claude_shaped(result: EngineResult) -> dict[str, Any]:
    """What ``report`` reads: Claude Code's JSON result, $0, scripted."""
    done = result.status == "done"
    out: dict[str, Any] = {
        "type": "result",
        "subtype": "success" if done else "error",
        "is_error": not done,
        "num_turns": result.turns,
        "duration_ms": 0,
        "duration_api_ms": 0,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        "session_id": SESSION,
        "engine": ENGINE,
        "result": result.final_text if done else result.reason,
    }
    if result.structured_output is not None:
        out["structured_output"] = result.structured_output
    return out


def _require_fixture(text: str, mark: str, where: str) -> None:
    if mark not in text:
        raise JobError(
            "not_the_fixture",
            f"{where} is not cloud-check's fixture; scripted mode replays "
            "only that",
        )


def _replay(
    name: str, job: EngineJob, root: Path, patch: Path | None = None
) -> EngineResult:
    result = ScriptedEngine(recorded(name, root), patch, runner=_git).run(job)
    if result.status != "done":
        raise JobError(
            result.error_code or "not_done",
            f"recorded {name}: {result.status} {result.reason}".strip(),
        )
    return result


def _git(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """``git apply`` with system and global config off."""
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    check = bool(kwargs.pop("check", False))
    return subprocess.run(list(argv), env=env, check=check, **kwargs)


def _schema(path: Path) -> Any:
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(schema, str):  # a schema written as a JSON string
            schema = json.loads(schema)
    except (OSError, json.JSONDecodeError) as exc:
        raise JobError("unknown_schema", "schema.json is not JSON") from exc
    return schema


def think(
    folder: Path, out: Path, env: Mapping[str, str], root: Path = RECORDED
) -> dict[str, Any]:
    """Replay the triage or spec-draft record for a think run."""
    prompt = (folder / "prompt.md").read_text(encoding="utf-8")
    _require_fixture(prompt, FIXTURE_TITLE, "the think prompt")
    schema = _schema(folder / "schema.json")
    if schema == json.loads(TRIAGE_SCHEMA):
        name = TRIAGE
    elif schema == json.loads(SPEC_SCHEMA):
        name = DRAFT
    else:
        raise JobError("unknown_schema", "neither triage nor spec draft")
    result = _replay(name, _engine_job(folder, prompt, env), root)
    raw = json.dumps(result.structured_output)
    if name == TRIAGE:
        if parse_triage(raw) is None:
            raise JobError("bad_recording", "triage.json does not fit")
    else:
        try:
            parse_draft(raw)
        except ValueError as exc:
            raise JobError("bad_recording", "draft.json does not fit") from exc
    shaped = claude_shaped(result)
    write_json(out, shaped)
    return shaped


def implement(
    inputs: Path,
    workspace: Path,
    out: Path,
    env: Mapping[str, str],
    root: Path = RECORDED,
) -> dict[str, Any]:
    """Apply the recorded patch for the approved fixture spec."""
    spec = (inputs / "spec.md").read_text(encoding="utf-8")
    digest = (inputs / "spec.sha256").read_text(encoding="utf-8").strip()
    _require_fixture(spec, spec_heading(root), "the approved spec")
    try:
        job = _engine_job(workspace, spec, env, digest)
    except ValueError as exc:
        raise JobError("spec_mismatch", "spec.md does not match") from exc
    result = _replay(IMPLEMENT, job, root, recorded(PATCH, root))
    shaped = claude_shaped(result)
    write_json(out, shaped)
    return shaped


def review(
    folder: Path, out: Path, env: Mapping[str, str], root: Path = RECORDED
) -> dict[str, Any]:
    """Replay the review record for the fixture's diff."""
    prompt = (folder / "prompt.md").read_text(encoding="utf-8")
    _require_fixture(prompt, spec_heading(root), "the review prompt")
    result = _replay(REVIEW, _engine_job(folder, prompt, env), root)
    if parse_review(json.dumps(result.structured_output)) is None:
        raise JobError("bad_recording", "review.json does not fit")
    shaped = claude_shaped(result)
    write_json(out, shaped)
    return shaped


def main(
    argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None
) -> int:
    """CLI entry point; returns the exit code."""
    parser = argparse.ArgumentParser(prog="changeworks.jobs.scripted")
    sub = parser.add_subparsers(dest="command", required=True)
    think_cmd = sub.add_parser("think")
    think_cmd.add_argument("--dir", type=Path, required=True)
    think_cmd.add_argument("--out", type=Path, required=True)
    impl_cmd = sub.add_parser("implement")
    impl_cmd.add_argument("--inputs", type=Path, required=True)
    impl_cmd.add_argument("--workspace", type=Path, required=True)
    impl_cmd.add_argument("--out", type=Path, required=True)
    review_cmd = sub.add_parser("review")
    review_cmd.add_argument("--dir", type=Path, required=True)
    review_cmd.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        if args.command == "think":
            think(args.dir, args.out, env)
        elif args.command == "implement":
            implement(args.inputs, args.workspace, args.out, env)
        else:
            review(args.dir, args.out, env)
    except (JobError, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(f"::error::scripted {code}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"engine": ENGINE, "replayed": args.command}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
