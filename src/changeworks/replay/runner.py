"""Run one replay script: the state machine, the Lambdas, GitHub, people.

:func:`replay` builds a World from the script, starts the item the way
GitHub does (a signed ``issues`` ``labeled`` webhook through ingress),
and walks ``pipeline/asl.py``'s definition with the local interpreter.
Every Task calls the real Lambda handler's ``run``. A waiting task then
calls the outside world: a run's ``workflow_dispatch`` is played by
:class:`~changeworks.replay.jobs.LocalActions`; a gate is answered by
the next ``needs_info`` / ``gate1`` / ``ci`` / ``gate2`` entry, acted out
on the World and delivered as the webhook GitHub would send.

Nothing leaves the process: an in-memory table, an in-memory parameter
store, a Step Functions recorder and the World. No AWS credential and
no network are used or needed.

Rules decided here (the design is silent):

- **Time** starts at 2026-11-25 10:00 UTC and moves 1 second per task,
  an hour per person's answer, 5 minutes per CI result and by each
  Wait's seconds (which are recorded, never slept).
- **Determinism.** Task tokens, nonces, run IDs, jitter (always its
  minimum, 30 s) and git SHAs are fixed, so a script gives the same
  path and output on every machine.
- **Parameters**: pause ``false``, approvers ``["maintainer"]``, the
  plan route on ``claude-haiku-5-5``; caps are the design's defaults.
- **Seeds**: readiness L3 at ``READY#<repoId>`` / ``LATEST``, and the
  script's holdout set at ``HOLDOUT#<repoId>`` / ``SET#LATEST``.
- **A webhook that resumes nothing** (ingress ignored it) is an error:
  the script's answer did not reach the wait it was meant for.
- Lambda log lines are kept off the replay's output.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from changeworks.github.client import GitHubClient, StaticToken
from changeworks.lambdas import (
    dispatch,
    gate,
    ingress,
    intake,
    ledger,
    merge,
    publish,
    record,
    review,
    spec,
    store,
)
from changeworks.lambdas.common import Params
from changeworks.pipeline.asl import ROLES, definition
from changeworks.replay import world as w
from changeworks.replay.interpreter import (
    Interpreter,
    TaskFailed,
    Visit,
)
from changeworks.replay.jobs import Answers, LocalActions, ReplayError
from changeworks.replay.script import HOLDOUTS, Script
from changeworks.stages import META, SPEC, item_pk, ready_pk
from changeworks.state.table import Table
from changeworks.untrusted import spec8

START = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
PREFIX = "/changeworks"
SECRET = b"replay-webhook-secret"  # signs the replay's own deliveries
ARN = "arn:aws:lambda:us-east-1:000000000000:function:changeworks-{}"
MACHINE = "arn:aws:states:us-east-1:000000000000:stateMachine:replay"
PERSON_S = 3600
CI_S = 300
MAINTAINER = "maintainer"
MODELS: dict[str, Any] = {"default": "claude-haiku-5-5", "route": "plan"}


# --- clock, parameters, Step Functions --------------------------------------


@dataclass
class Clock:
    at: datetime = START

    def now(self) -> datetime:
        return self.at

    def time(self) -> float:
        return self.at.timestamp()

    def iso(self) -> str:
        return self.at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def tick(self, seconds: int) -> None:
        self.at += timedelta(seconds=seconds)


class ParameterNotFound(Exception):
    pass


@dataclass
class MemorySSM:
    """``get_parameter`` over a dict (no secrets are ever stored)."""

    values: dict[str, str]
    exceptions: Any = field(
        default_factory=lambda: SimpleNamespace(
            ParameterNotFound=ParameterNotFound
        )
    )

    def get_parameter(self, Name: str, WithDecryption: bool = False) -> Any:
        if Name not in self.values:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Name": Name, "Value": self.values[Name]}}


class TokenGone(Exception):
    """Step Functions' answer to a token used twice."""

    def __init__(self) -> None:
        super().__init__("InvalidToken")
        self.response = {"Error": {"Code": "InvalidToken", "Message": ""}}


@dataclass
class Recorder:
    """Step Functions as the Lambdas and jobs call it."""

    answers: dict[str, tuple[str, Any]] = field(default_factory=dict)
    started: list[dict[str, Any]] = field(default_factory=list)

    def send_task_success(self, taskToken: str, output: str) -> None:
        if taskToken in self.answers:
            raise TokenGone
        self.answers[taskToken] = ("success", json.loads(output))

    def send_task_failure(
        self, taskToken: str, error: str, cause: str = ""
    ) -> None:
        if taskToken in self.answers:
            raise TokenGone
        self.answers[taskToken] = ("failure", (error, cause))

    def start_execution(
        self, stateMachineArn: str, name: str, input: str
    ) -> dict[str, str]:
        self.started.append({"name": name, "input": json.loads(input)})
        return {"executionArn": f"{stateMachineArn}:{name}"}

    def answered(self, token: str) -> bool:
        return token in self.answers

    def take(self, token: str) -> Any:
        kind, value = self.answers[token]
        if kind == "failure":
            error, cause = value
            raise TaskFailed(error, cause)
        return value


# --- the result --------------------------------------------------------------


@dataclass
class ReplayResult:
    script: Script
    visits: list[Visit]
    stop: str
    refusal: str | None
    world: w.World
    table: Table
    lines: list[str]

    @property
    def path(self) -> list[str]:
        return [v.name for v in self.visits]

    @property
    def ok(self) -> bool:
        return self.stop == self.script.expect and (
            self.script.refusal is None or self.refusal == self.script.refusal
        )


# --- the run -------------------------------------------------------------------


@dataclass
class Replay:
    script: Script
    work: Path
    fixtures: Path = w.FIXTURES
    out: Callable[[str], None] = print
    models: dict[str, Any] = field(default_factory=lambda: dict(MODELS))
    clock: Clock = field(default_factory=Clock)
    sfn: Recorder = field(default_factory=Recorder)
    table: Table = field(default_factory=Table)
    lines: list[str] = field(default_factory=list)
    _deliveries: int = 0
    _nonces: int = 0

    def __post_init__(self) -> None:
        s = self.script
        repo = self.work / "github"
        self.base = w.init_repo(repo, s.base_files())
        self.world = w.World(
            repo=repo,
            title=s.issue.title,
            body=s.issue.body,
            author=s.issue.author,
            updated_at=self.clock.iso(),
            fixtures=self.fixtures,
            now=self.clock.iso,
        )
        self.gh = GitHubClient(w.REPO, StaticToken("replay"), self.world)
        self.params = Params(
            MemorySSM(
                {
                    f"{PREFIX}/pause": "false",
                    f"{PREFIX}/approvers": json.dumps([MAINTAINER]),
                    f"{PREFIX}/models": json.dumps(self.models),
                }
            ),
            PREFIX,
        )
        self.answers = Answers(s)
        self.actions = LocalActions(
            world=self.world,
            table=self.table,
            params=self.params,
            sfn=self.sfn,
            answers=self.answers,
            work=self.work / "runs",
            now=self.clock.now,
            clock=self.clock.time,
        )
        self.table.put({"pk": ready_pk(w.REPO_ID), "sk": "LATEST", "level": 3})
        self.table.put(
            {
                "pk": f"HOLDOUT#{w.REPO_ID}",
                "sk": "SET#LATEST",
                "tests": HOLDOUTS["tests"],
                "ids": HOLDOUTS["ids"],
            }
        )

    def say(self, line: str) -> None:
        self.lines.append(line)
        self.out(line)

    # --- start and walk -------------------------------------------------

    def run(self) -> ReplayResult:
        s = self.script
        self.say(f"replay {s.id}: {s.title}")
        self.say(f"  base {self.base[:12]} on main, issue #{w.ISSUE}")
        said = self.webhook(
            "issues",
            {
                "action": "labeled",
                "label": {"name": "factory:candidate"},
                "issue": self.world.issue_payload(),
            },
            sender=MAINTAINER,
        )
        if said["action"] != "start" or not self.sfn.started:
            raise ReplayError(f"the label did not start the item: {said}")
        started = self.sfn.started[-1]
        self.say(f"  started {started['name']}")
        arns = {role: ARN.format(role) for role in ROLES}
        machine = Interpreter(
            definition(arns),
            roles={arn: role for role, arn in arns.items()},
            invoke=self.invoke,
            on_visit=self.show,
            on_wait=self.clock.tick,
        )
        data = machine.run(started["input"])
        stop = str(data.get("stop") or "failed")
        meta = self.table.get(item_pk(w.REPO_ID, w.ISSUE), META) or {}
        refusal = meta.get("refusal")
        tail = f" ({refusal})" if refusal else ""
        self.say(f"stop: {stop}{tail}")
        return ReplayResult(
            script=s,
            visits=machine.visits,
            stop=stop,
            refusal=refusal,
            world=self.world,
            table=self.table,
            lines=self.lines,
        )

    def show(self, visit: Visit) -> None:
        if visit.kind == "Task":
            what = visit.role or ""
            if visit.stage and visit.stage != visit.role:
                what += f" {visit.stage}"
            said = visit.outcome or (
                f"error {visit.error}" if visit.error else "called back"
            )
            detail = f"{what}: {said}"
        elif visit.kind == "Choice":
            detail = f"-> {visit.next}"
        elif visit.kind == "Wait":
            detail = f"wait {visit.seconds} s (not slept)"
        elif visit.kind == "Pass":
            detail = f"stop {visit.outcome}" if visit.outcome else "counters"
        else:
            detail = visit.kind.lower()
        self.say(f"  {visit.name:<18} {detail}")

    # --- tasks ----------------------------------------------------------

    def invoke(
        self, role: str, payload: dict[str, Any], token: str | None
    ) -> Any:
        self.clock.tick(1)
        event = dict(payload)
        if token is not None:
            event["task_token"] = token
        with contextlib.redirect_stdout(io.StringIO()):
            result = self.lambda_(role, event)
            if token is None:
                return result
            if not self.sfn.answered(token):
                self.outside(role, event, token)
        if not self.sfn.answered(token):
            raise ReplayError(f"nothing answered the {event['stage']} wait")
        return self.sfn.take(token)

    def lambda_(self, role: str, event: dict[str, Any]) -> Any:
        now, gh, p, t = (
            self.clock.now,
            lambda: self.gh,
            self.params,
            self.table,
        )
        if role == "intake":
            return intake.run(event, table=t, gh=gh, params=p, now=now)
        if role == "ledger":
            return ledger.run(event, table=t, params=p, now=now)
        if role == "spec":
            return spec.run(event, table=t, gh=gh, params=p, now=now)
        if role == "gate":
            return gate.run(
                event, table=t, gh=gh, sfn=self.sfn, params=p, now=now
            )
        if role == "dispatch":
            return dispatch.run(
                event,
                table=t,
                gh=gh,
                sfn=self.sfn,
                params=p,
                api_key=lambda: None,
                now=now,
                clock=self.clock.time,
                mint=self.mint,
            )
        if role == "store":
            return store.run(
                event,
                table=t,
                params=p,
                now=now,
                jitter=lambda low, high: low,
                metric=lambda values: None,
            )
        if role == "review":
            return review.run(event, table=t, params=p, now=now)
        if role == "publish":
            return publish.run(event, table=t, gh=gh, params=p, now=now)
        if role == "merge":
            return merge.run(event, table=t, gh=gh, params=p, now=now)
        if role == "record":
            return record.run(
                event, table=t, gh=gh, now=now, metric=lambda values: None
            )
        raise ReplayError(f"no Lambda for role {role!r}")

    def mint(self) -> str:
        self._nonces += 1
        return f"replay-nonce-{self._nonces:04d}-".ljust(43, "n")

    # --- the outside world ----------------------------------------------

    def outside(self, role: str, event: dict[str, Any], token: str) -> None:
        stage = event["stage"]
        if role == "dispatch":
            inputs = self.world.dispatched[-1]
            if inputs.get("task_token") != token:
                raise ReplayError(f"{stage}: no run was dispatched")
            self.actions.run(inputs)
            return
        if role != "gate":
            raise ReplayError(f"{role} waited on a token")
        if stage == "needs_info":
            self.reply(self.answers.next("needs_info"))
        elif stage == "gate1":
            self.gate1(self.answers.next("gate1"))
        elif stage == "ci":
            self.ci(self.answers.next("ci"))
        elif stage == "gate2":
            self.gate2(self.answers.next("gate2"))
        else:
            raise ReplayError(f"a gate named {stage!r}")

    def reply(self, text: str) -> None:
        self.clock.tick(PERSON_S)
        author = self.script.issue.author
        cid = self.world.add_comment(author, text)
        self.resumed(
            self.webhook(
                "issue_comment",
                {
                    "action": "created",
                    "issue": self.world.issue_payload(),
                    "comment": {"id": cid, "body": text},
                },
                sender=author,
            )
        )

    def gate1(self, answer: str) -> None:
        self.clock.tick(PERSON_S)
        if answer == "timeout":
            self.sfn.send_task_failure(self._token("gate1"), "States.Timeout")
            return
        if answer == "edit":
            self.world.edit_issue(None, self.world.body + "\n\n(edited)\n")
            payload = {
                "action": "edited",
                "issue": self.world.issue_payload(),
                "changes": {"body": {"from": self.script.issue.body}},
            }
            self.resumed(
                self.webhook("issues", payload, sender=self.world.author)
            )
            return
        if answer == "approve":
            held = self.table.get(item_pk(w.REPO_ID, w.ISSUE), SPEC) or {}
            body = f"/changeworks approve {spec8(str(held['spec_hash']))}"
        else:
            body = f"/changeworks {answer}"
        self.command(body)

    def command(self, body: str) -> None:
        cid = self.world.add_comment(MAINTAINER, body)
        self.resumed(
            self.webhook(
                "issue_comment",
                {
                    "action": "created",
                    "issue": self.world.issue_payload(),
                    "comment": {"id": cid, "body": body},
                },
                sender=MAINTAINER,
            )
        )

    def ci(self, result: Any) -> None:
        self.clock.tick(CI_S)
        head = self.world.pull_payload()["head"]
        if result.move_base:
            self.world.commit_on(
                "main",
                "docs/changelog.md",
                "# Changelog\n\n- Another change landed first.\n",
                "Another change",
            )
        self.resumed(
            self.webhook(
                "check_suite",
                {
                    "action": "completed",
                    "check_suite": {
                        "id": 5000 + self.clock.at.minute,
                        "head_sha": head["sha"],
                        "conclusion": result.conclusion,
                        "app": {"id": w.CI_APP_ID},
                        "pull_requests": [
                            {"number": w.PR_NUMBER, "head": head}
                        ],
                    },
                },
                sender="github-actions[bot]",
                bot=True,
                headers={"X-GitHub-Hook-Installation-Target-ID": w.APP_ID},
            )
        )

    def gate2(self, answer: str) -> None:
        self.clock.tick(PERSON_S)
        if answer == "timeout":
            self.sfn.send_task_failure(self._token("gate2"), "States.Timeout")
            return
        if answer == "refuse":
            self.command("/changeworks refuse")
            return
        pull = self.world.pull_payload()
        if answer == "push":
            ref = pull["head"]["ref"]
            path = "docs/usage.md"
            text = (self.world.file_at(ref, path) or "") + "\nA note.\n"
            self.world.commit_on(ref, path, text, "A person's edit")
            self.resumed(
                self.webhook(
                    "pull_request",
                    {
                        "action": "synchronize",
                        "pull_request": self.world.pull_payload(),
                    },
                    sender=MAINTAINER,
                )
            )
            return
        head = pull["head"]["sha"]
        rid = self.world.review(MAINTAINER, "APPROVED", head)
        self.resumed(
            self.webhook(
                "pull_request_review",
                {
                    "action": "submitted",
                    "review": {
                        "id": rid,
                        "state": "approved",
                        "commit_id": head,
                    },
                    "pull_request": pull,
                },
                sender=MAINTAINER,
            )
        )

    def _token(self, gate_name: str) -> str:
        held = self.table.get(
            item_pk(w.REPO_ID, w.ISSUE), f"TOKEN#{gate_name}"
        )
        if not held or not held.get("token"):
            raise ReplayError(f"{gate_name} holds no token")
        return str(held["token"])

    def resumed(self, said: dict[str, Any]) -> None:
        if said.get("action") != "resume":
            raise ReplayError(f"the answer resumed nothing: {said}")

    # --- webhooks -------------------------------------------------------

    def webhook(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        sender: str,
        bot: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._deliveries += 1
        body = {
            **payload,
            "sender": {"login": sender, "type": "Bot" if bot else "User"},
            "repository": {"id": w.REPO_ID, "full_name": w.REPO},
            "installation": {"id": w.INSTALLATION},
        }
        raw = json.dumps(body).encode()
        digest = hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
        with contextlib.redirect_stdout(io.StringIO()):
            reply = self._deliver(event, raw, digest, headers or {})
        return json.loads(reply["body"])

    def _deliver(
        self, event: str, raw: bytes, digest: str, headers: dict[str, str]
    ) -> dict[str, Any]:
        return ingress.run(
            {
                "headers": {
                    "X-GitHub-Event": event,
                    "X-GitHub-Delivery": f"replay-{self._deliveries:04d}",
                    "X-Hub-Signature-256": f"sha256={digest}",
                    **headers,
                },
                "body": raw.decode(),
            },
            ingress.Deps(
                table=self.table,
                sfn=self.sfn,
                params=self.params,
                secret=lambda: SECRET,
                permission=lambda keys, login: self.gh.collaborator_permission(
                    login
                ),
                machine_arn=MACHINE,
                now=self.clock.now,
                clock=self.clock.time,
                metric=lambda values: None,
            ),
        )


def replay(
    script: Script,
    *,
    work: Path | None = None,
    fixtures: Path | None = None,
    out: Callable[[str], None] = print,
    models: dict[str, Any] | None = None,
) -> ReplayResult:
    """Run ``script`` to its stop; ``work`` keeps the files if given.

    ``models`` replaces the ``models`` parameter (for example with
    ``bench_repos`` for a bench-mode replay).
    """
    options: dict[str, Any] = {
        "fixtures": fixtures or w.FIXTURES,
        "out": out,
        "models": dict(MODELS if models is None else models),
    }
    if work is not None:
        work = work.resolve()
        work.mkdir(parents=True, exist_ok=True)
        return Replay(script, work, **options).run()
    with tempfile.TemporaryDirectory(prefix="changeworks-replay-") as tmp:
        return Replay(script, Path(tmp), **options).run()
