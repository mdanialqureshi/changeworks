"""The GitHub Actions runs of a replay, played by the job code itself.

``changeworks.yml`` runs ``think``, ``prepare`` + the engine, or
``verify`` + the review, then ``report``. :class:`LocalActions` does the
same in-process for one ``workflow_dispatch`` the World recorded:

- **fetch** goes through the real job modules (``think.fetch``,
  ``prepare.fetch``, ``verify.fetch``) with an opener that calls the
  holdout Lambda's ``run`` directly instead of its function URL;
- **think** and **review** answer through ``ScriptedModel`` with one
  forced tool call, whose arguments are the script's structured output;
- **implement** runs the ``scripted`` engine in a clone of the World's
  repository at ``main``, then takes ``git diff`` as the patch;
- **verify** runs ``run_policy`` for real (git), and ``run_checks``
  with a stand-in for ``docker run`` that answers from the script;
- **report** is the real ``report.report`` with the replay's Step
  Functions recorder as its client.

Rules decided here (the design is silent):

- The artifacts a run would upload are written where ``report`` would
  download them (``<run>/artifacts/cw-report-<name>/``).
- The stand-in container counts collected tests statically
  (:func:`verify.count_tests_in_source`), answers the check command and
  the ``bug`` repro (base, then head) from the script, and writes an
  xunit1 JUnit file for the holdouts it finds on disk; it runs nothing.
- A throttled engine result becomes Claude Code's error result,
  ``Claude AI usage limit reached|<reset epoch>``, the text
  :func:`~changeworks.errors.map_provider_error` maps to ``throttled``.
- Run IDs count up from 1001 in dispatch order; ``RUN_ATTEMPT`` is 1.
- **Scripted mode** (a script with ``engine = "scripted"``): think,
  implement and review call :mod:`changeworks.jobs.scripted`, the code
  the workflow's scripted steps run, and ``report`` gets ``ENGINE``
  ``scripted``, as the template's report step would.
"""

from __future__ import annotations

import ast
import io
import json
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from changeworks.contract import is_test_path
from changeworks.core.harness.model import Call, Request, ScriptedModel, Turn
from changeworks.engines.base import EngineJob
from changeworks.engines.scripted import ScriptedEngine
from changeworks.jobs import (
    RunResult,
    load_factory,
    prepare,
    report,
    scripted,
    think,
    verify,
    write_json,
)
from changeworks.lambdas import holdout
from changeworks.providers.anthropic import DEFAULT_MODEL
from changeworks.replay.script import ImplementRun, Script, VerifyRun
from changeworks.replay.world import World, run_git
from changeworks.stages.review import REVIEW_SCHEMA
from changeworks.stages.spec import SPEC_SCHEMA
from changeworks.stages.triage import TRIAGE_SCHEMA
from changeworks.state.ledger import Route
from changeworks.state.table import TableLike

FETCH_URL = "https://holdout.replay.invalid/"
FIRST_RUN_ID = 1001
TOOL = "answer"
SYSTEM = "Answer by calling the `answer` tool once, as its schema asks."


class ReplayError(RuntimeError):
    """The script did not say what the replay was asked."""


@dataclass
class Answers:
    """The script's lists, consumed in order."""

    script: Script
    used: dict[str, int] = field(default_factory=dict)

    def next(self, name: str) -> Any:
        items = getattr(self.script, name)
        n = self.used.get(name, 0)
        if n >= len(items):
            raise ReplayError(
                f"{self.script.id}: the script has no {name} answer #{n + 1}"
            )
        self.used[name] = n + 1
        return items[n]


@dataclass
class LocalActions:
    """Plays every Actions run the state machine dispatches."""

    world: World
    table: TableLike
    params: Any
    sfn: Any
    answers: Answers
    work: Path
    now: Callable[[], datetime]
    clock: Callable[[], float]
    runs: int = 0

    def run(self, inputs: dict[str, str]) -> dict[str, str]:
        """One dispatched run, start to ``report``; what report sent."""
        run_id = FIRST_RUN_ID + self.runs
        self.runs += 1
        root = self.work / f"run-{run_id}"
        artifacts = root / "artifacts"
        stage = inputs["stage"]
        env = {
            "FETCH_URL": FETCH_URL,
            "ITEM": inputs["item"],
            "NONCE": inputs["nonce"],
            "TASK_TOKEN": inputs["task_token"],
            "STAGE": stage,
            "RUN_ID": str(run_id),
            "RUN_ATTEMPT": "1",
        }
        if self.scripted:
            env["ENGINE"] = scripted.ENGINE
        if stage == "think":
            env.update(self._think(root, artifacts, env))
        elif stage == "implement":
            env.update(self._implement(root, artifacts, env))
        elif stage == "verify":
            env.update(self._verify(root, artifacts, env))
        else:
            raise ReplayError(f"a run for stage {stage!r}")
        return report.report(artifacts, env, self.sfn)

    @property
    def scripted(self) -> bool:
        """Play the workflow's scripted mode (the script says so)."""
        return self.answers.script.engine == scripted.ENGINE

    # --- the fetch function, in-process ---------------------------------

    def opener(self, request: Any, timeout: float) -> io.BytesIO:
        reply = holdout.run(
            {"body": request.data.decode("utf-8")},
            table=self.table,
            params=self.params,
            now=self.now,
            clock=self.clock,
        )
        if reply["statusCode"] != 200:
            raise OSError(f"the fetch function answered {reply['statusCode']}")
        return io.BytesIO(str(reply["body"]).encode("utf-8"))

    # --- think ----------------------------------------------------------

    def _think(
        self, root: Path, artifacts: Path, env: dict[str, str]
    ) -> dict[str, str]:
        payload = think.fetch(root / "think", env, self.opener)
        if self.scripted:
            out = artifacts / "cw-report-think" / "think.json"
            scripted.think(root / "think", out, {"MODEL": DEFAULT_MODEL})
            return {"THINK_RESULT": "success"}
        schema = json.loads(payload.schema_)
        if schema == json.loads(TRIAGE_SCHEMA):
            kind = "triage"
        elif schema == json.loads(SPEC_SCHEMA):
            kind = "draft"
        else:
            raise ReplayError("a think run with an unknown schema")
        output = self._model(self.answers.next(kind), payload.prompt, schema)
        write_json(artifacts / "cw-report-think" / "think.json", output)
        return {"THINK_RESULT": "success"}

    def _model(
        self, answer: dict[str, Any], prompt: str, schema: dict[str, Any]
    ) -> dict[str, Any]:
        """Claude Code's JSON result for one tool-less structured call."""
        call = Call(id="replay-call", name=TOOL, args=answer)
        model = ScriptedModel([Turn(calls=[call])])
        turn = model.complete(
            Request(
                system=SYSTEM,
                tools=[
                    {
                        "name": TOOL,
                        "description": "Your answer.",
                        "parameters": schema,
                    }
                ],
                messages=[{"role": "user", "content": prompt}],
            )
        )
        return {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 1,
            "duration_ms": 4000,
            "usage": {
                "input_tokens": len(prompt) // 4,
                "output_tokens": len(json.dumps(answer)) // 4,
            },
            "modelUsage": {DEFAULT_MODEL: {"outputTokens": 1}},
            "structured_output": turn.calls[0].args,
        }

    # --- implement ------------------------------------------------------

    def _implement(
        self, root: Path, artifacts: Path, env: dict[str, str]
    ) -> dict[str, str]:
        inputs = artifacts / "cw-report-inputs"
        payload = prepare.fetch(inputs, env, self.opener)
        workspace = clone(self.world.repo, root / "workspace", "main")
        base = run_git(workspace, "rev-parse", "HEAD").decode().strip()
        signs = {n: True for n in range(9, 17)}
        write_json(
            inputs / "readiness.json", prepare.readiness(workspace, signs)
        )
        folder = artifacts / "cw-report-implement"
        if self.scripted:
            scripted.implement(inputs, workspace, folder / "claude.json", {})
            run_git(workspace, "add", "--all")
            diff = run_git(workspace, "diff", "--cached", "--binary", base)
            (folder / "changes.patch").write_bytes(diff)
            return {
                "PREPARE_RESULT": "success",
                "IMPLEMENT_RESULT": "success",
                "BASE_SHA": base,
            }
        run: ImplementRun = self.answers.next("implement")
        result_path = root / "engine" / "result.json"
        patch_path = None
        if run.patch:
            patch_path = root / "engine" / "recorded.patch"
            patch_path.parent.mkdir(parents=True, exist_ok=True)
            patch_path.write_text(run.patch, encoding="utf-8")
        write_json(result_path, self._recorded(run))
        budget = load_factory(workspace).budget(payload.task_class)
        result = ScriptedEngine(result_path, patch_path).run(
            EngineJob(
                workspace=workspace,
                spec_text=payload.spec,
                spec_hash=payload.spec_sha256,
                max_turns=budget.turns,
                minutes=budget.minutes,
                model=DEFAULT_MODEL,
                route=Route.PLAN,
            )
        )
        write_json(folder / "claude.json", claude_result(result, run))
        if result.status == "done":
            run_git(workspace, "add", "--all")
            diff = run_git(workspace, "diff", "--cached", "--binary", base)
            (folder / "changes.patch").write_bytes(diff)
        return {
            "PREPARE_RESULT": "success",
            "IMPLEMENT_RESULT": (
                "success" if result.status == "done" else "failure"
            ),
            "BASE_SHA": base,
        }

    def _recorded(self, run: ImplementRun) -> dict[str, Any]:
        usage = {
            "input_tokens": run.input_tokens,
            "output_tokens": run.output_tokens,
            "cache_read_tokens": run.cache_read_tokens,
        }
        recorded: dict[str, Any] = {
            "status": run.status,
            "usage": usage,
            "turns": run.turns,
        }
        if run.status == "throttled":
            reset = self.now() + timedelta(seconds=run.reset_in)
            recorded["reset_at"] = reset.astimezone(UTC).isoformat()
            recorded["reason"] = "usage limit reached"
        if run.status == "failed":
            recorded["reason"] = "the engine stopped"
            recorded["error_code"] = "engine_failed"
        return recorded

    # --- verify (and the review it runs) --------------------------------

    def _verify(
        self, root: Path, artifacts: Path, env: dict[str, str]
    ) -> dict[str, str]:
        work = root / "verify"
        payload = verify.fetch(work, env, self.opener)
        workspace = clone(self.world.repo, root / "workspace", "main")
        run_git(workspace, "checkout", "--quiet", "--detach", payload.base_sha)
        patch = work / "changes.patch"
        policy = verify.run_policy(workspace, payload, patch, work)
        if policy.decision != "check":
            evidence = verify._evidence_from_policy(payload, policy)
        else:
            run: VerifyRun = self.answers.next("verify")
            evidence = verify.run_checks(
                workspace,
                payload,
                policy,
                patch,
                tools=root / "tools",
                results=work / "results",
                runner=Container(run, load_factory(workspace)),
            )
        verify._write_evidence(work, evidence)
        shutil.copytree(work / "report", artifacts / "cw-report-verify")
        out = {"VERIFY_RESULT": "success"}
        if evidence.decision == "pass":
            verify.write_review_input(
                work / "review-input", payload.spec, payload.patch
            )
            review_out = artifacts / "cw-report-review" / "review.json"
            if self.scripted:
                scripted.review(work / "review-input", review_out, {})
            else:
                prompt = (work / "review-input" / "prompt.md").read_text()
                output = self._model(
                    self.answers.next("review"),
                    prompt,
                    json.loads(REVIEW_SCHEMA),
                )
                write_json(review_out, output)
            out["REVIEW_RESULT"] = "success"
        return out


def claude_result(result: Any, run: ImplementRun) -> dict[str, Any]:
    """Claude Code's ``--output-format json`` result for an engine run."""
    usage = {
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "cache_read_input_tokens": result.usage.cache_read_tokens,
    }
    out: dict[str, Any] = {
        "type": "result",
        "subtype": "success" if result.status == "done" else "error",
        "is_error": result.status != "done",
        "num_turns": result.turns,
        "duration_ms": 60000 * max(1, run.turns // 4),
        "usage": usage,
        "modelUsage": {
            result.model: {"outputTokens": result.usage.output_tokens}
        },
        "result": result.final_text or "done",
    }
    if result.status == "throttled" and result.reset_at is not None:
        epoch = int(result.reset_at.timestamp())
        out["result"] = f"Claude AI usage limit reached|{epoch}"
    elif result.status != "done":
        out["result"] = result.reason or "the engine stopped"
    return out


def clone(source: Path, target: Path, ref: str) -> Path:
    """A local clone of ``source`` at ``ref`` (no network)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    run_git(
        target.parent,
        "clone",
        "--quiet",
        "--no-hardlinks",
        "--branch",
        ref,
        str(source),
        str(target),
    )
    return target


# --- the offline container, answered from the script ------------------------


@dataclass
class Container:
    """A stand-in for ``docker run``: see the module docstring."""

    run: VerifyRun
    config: Any
    repro_calls: int = 0
    seen: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: Sequence[str]) -> RunResult:
        args = list(argv)
        workspace = Path(args[args.index("-w") + 1])
        command = args[args.index(verify.CHECK_IMAGE) + 1 :]
        self.seen.append(command)
        if "--collect-only" in command:
            count = collected(workspace)
            return RunResult(0, f"{count} tests collected in 0.01s\n")
        junit = [a for a in command if a.startswith("--junitxml=")]
        if junit:
            return self._holdouts(workspace, Path(junit[0].split("=", 1)[1]))
        if command == list(self.config.repo.check_command):
            code = self.run.checks
            return RunResult(code, "checks passed\n" if code == 0 else "")
        self.repro_calls += 1
        code = (
            self.run.repro_base
            if self.repro_calls == 1
            else (self.run.repro_head)
        )
        return RunResult(code, f"repro exited {code}\n")

    def _holdouts(self, workspace: Path, junit: Path) -> RunResult:
        root = workspace / verify.HOLDOUT_DIR
        failed = self.run.holdouts == "fail"
        cases = []
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(workspace).as_posix()
            module = path.stem
            for name in names_of_tests(path.read_bytes()):
                body = '<failure message="assert"/>' if failed else ""
                cases.append(
                    f"<testcase classname={quoteattr(module)} "
                    f"name={quoteattr(name)} file={quoteattr(rel)}>"
                    f"{body}</testcase>"
                )
        junit.parent.mkdir(parents=True, exist_ok=True)
        junit.write_text(
            '<?xml version="1.0"?><testsuites><testsuite name="pytest">'
            + "".join(cases)
            + "</testsuite></testsuites>",
            encoding="utf-8",
        )
        return RunResult(1 if failed else 0, "")


def names_of_tests(source: bytes) -> list[str]:
    """Top-level ``test*`` functions in one file (holdouts are flat)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test")
    ]


def collected(workspace: Path) -> int:
    """What ``pytest --collect-only`` would count, statically."""
    total = 0
    for path in sorted(workspace.rglob("*.py")):
        rel = path.relative_to(workspace).as_posix()
        if rel.startswith((".git/", verify.HOLDOUT_DIR + "/")):
            continue
        if is_test_path(rel):
            total += verify.count_tests_in_source(path.read_bytes())
    return total
