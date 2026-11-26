"""Ingress: signature, dedupe, start, and the resumes a gate waits for."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import boto3
import pytest
from lambdakit import REGION, TOKEN, FakeSfn, create_table, params, sign
from moto import mock_aws

from changeworks.lambdas import common, ingress
from changeworks.lambdas.gate import ci_sk
from changeworks.stages import COUNTER, SPEC, approval_sk, token_sk
from changeworks.state.dynamo import DynamoTable
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import (
    BASE,
    BRANCH,
    BUG_BODY,
    EXECUTION,
    HEAD,
    ISSUE,
    PK,
    REPO_ID,
    SPEC_HASH,
    seed_published,
)

SECRET = b"hook-secret"
ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:changeworks-item"
APP_ID = "4242"
TITLE = "invoice --total 0 crashes"


def issue(**extra: Any) -> dict[str, Any]:
    return {
        "number": ISSUE,
        "title": TITLE,
        "body": BUG_BODY,
        "user": {"login": "outsider"},
        **extra,
    }


def payload(sender: str = "maintainer", **extra: Any) -> dict[str, Any]:
    return {
        "sender": {"login": sender, "type": "User"},
        "repository": {"id": REPO_ID, "full_name": "acme/quillstack"},
        "installation": {"id": 99},
        **extra,
    }


def labelled(sender: str = "maintainer") -> dict[str, Any]:
    return payload(
        sender,
        action="labeled",
        label={"name": "factory:candidate"},
        issue=issue(),
    )


def comment(body: str, sender: str = "maintainer", **i: Any) -> dict[str, Any]:
    return payload(
        sender,
        action="created",
        comment={"id": 31, "body": body},
        issue=issue(**i),
    )


def pull(head: str = HEAD) -> dict[str, Any]:
    return {
        "number": 12,
        "head": {"ref": BRANCH, "sha": head},
        "base": {"ref": "main"},
    }


class Deliveries:
    """Signs and delivers webhooks to ``ingress.run``."""

    def __init__(self, table: TableLike, **kw: Any) -> None:
        self.table = table
        self.sfn = kw.pop("sfn", None) or FakeSfn()
        self.perms = kw.pop("perms", {"maintainer": "write"})
        self.metrics: list[dict[str, Any]] = []
        self.p = kw.pop("p", None) or params()
        self.arn = kw.pop("arn", ARN)
        self.n = 0

    def permission(self, keys: Any, login: str) -> str:
        if self.perms is None:
            raise RuntimeError("GitHub is down")
        assert keys["installation"] == 99
        return self.perms.get(login, "read")

    def deps(self) -> ingress.Deps:
        return ingress.Deps(
            table=self.table,
            sfn=self.sfn,
            params=self.p,
            secret=lambda: SECRET,
            permission=self.permission,
            machine_arn=self.arn,
            clock=lambda: 1_000_000.0,
            metric=self.metrics.append,
        )

    def send(
        self,
        event: str,
        data: dict[str, Any],
        *,
        delivery: str | None = None,
        secret: bytes = SECRET,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        self.n += 1
        body = json.dumps(data)
        h = {
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery or f"d-{id(self)}-{self.n}",
            "X-Hub-Signature-256": sign(secret, body.encode()),
            **(headers or {}),
        }
        ev = {
            "requestContext": {"http": {"method": "POST"}},
            "headers": h,
            "body": body,
        }
        reply = ingress.run(ev, self.deps())
        return reply["statusCode"], json.loads(reply["body"])


def wait(table: TableLike, gate: str, **extra: Any) -> None:
    table.put(
        {
            "pk": PK,
            "sk": token_sk(gate),
            "execution": EXECUTION,
            "token": TOKEN,
            **extra,
        }
    )


def started(table: TableLike, n: int = 1) -> None:
    table.put({"pk": PK, "sk": COUNTER, "n": n})


# --- the door ----------------------------------------------------------------------


def test_bad_signature_is_401_before_anything() -> None:
    table = Table()
    d = Deliveries(table)
    status, body = d.send("issues", labelled(), secret=b"wrong")
    assert status == 401
    assert table._items == {}
    assert "maintainer" not in json.dumps(body)


def test_no_webhook_secret_yet_is_503_before_anything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Before the App exists, SSM has no webhook secret: fail closed, clearly
    table = Table()
    d = Deliveries(table)

    def missing() -> bytes:
        raise common.ConfigError("secret 'webhook-secret' is not set")

    deps = dataclasses.replace(d.deps(), secret=missing)
    body = json.dumps(labelled()).encode()
    event = {
        "requestContext": {"http": {"method": "POST"}},
        "headers": {
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "d-1",
            "X-Hub-Signature-256": sign(SECRET, body),
        },
        "body": body.decode(),
    }
    response = ingress.run(event, deps)
    assert response["statusCode"] == 503
    assert "not configured" in response["body"]
    assert table._items == {}
    assert "ingress_not_configured" in capsys.readouterr().out


def test_missing_headers_and_bad_bodies_are_400() -> None:
    d = Deliveries(Table())
    status, _ = d.send("issues", labelled(), headers={"X-GitHub-Delivery": ""})
    assert status == 400
    ev = {
        "headers": {
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "d-x",
            "X-Hub-Signature-256": sign(SECRET, b"[1]"),
        },
        "body": "[1]",
    }
    assert ingress.run(ev, d.deps())["statusCode"] == 400
    get = {"requestContext": {"http": {"method": "GET"}}}
    assert ingress.run(get, d.deps())["statusCode"] == 405


def test_ping_is_200() -> None:
    status, body = Deliveries(Table()).send("ping", payload())
    assert (status, body["action"]) == (200, "pong")


# --- start -------------------------------------------------------------------------


def test_label_starts_one_execution_with_keys_only() -> None:
    table = Table()
    d = Deliveries(table)
    status, body = d.send("issues", labelled(), delivery="abc")
    assert (status, body) == (202, {"action": "start", "reason": EXECUTION})
    [run] = d.sfn.started
    assert run["arn"] == ARN
    assert run["name"] == EXECUTION
    assert run["input"] == {
        "item": {
            "repo_id": REPO_ID,
            "issue": ISSUE,
            "execution": EXECUTION,
            "repo": "acme/quillstack",
            "installation": 99,
        }
    }
    assert table.get(PK, COUNTER)["n"] == 1
    assert table.get(f"REPO#{REPO_ID}", "INSTALL")["installation"] == 99
    # the escape monitor's index, so it never has to scan the table
    assert table.get("REPOS", str(REPO_ID)) is not None
    assert table.get("DELIVERY#abc", "DELIVERY")["ttl"] > 1_000_000
    assert d.metrics == [{"RunsStarted": 1}]

    status, body = d.send("issues", labelled(), delivery="abc")
    assert body["action"] == "ignore_duplicate"
    assert len(d.sfn.started) == 1

    d.send("issues", labelled())  # a new label event: the next execution
    assert d.sfn.started[-1]["name"] == "W-501-7-2"


def test_label_refusals() -> None:
    table = Table()
    d = Deliveries(table, perms={"maintainer": "write", "dev": "write"})
    assert d.send("issues", labelled("dev"))[1]["action"] == "refuse_sender"
    assert d.send("issues", labelled("reader"))[1]["action"] == (
        "refuse_sender"
    )
    paused = Deliveries(table, p=params(pause="true"))
    assert paused.send("issues", labelled())[1]["action"] == "refuse_paused"
    down = Deliveries(table, perms=None)
    assert down.send("issues", labelled())[1]["action"] == "refuse_sender"
    assert d.sfn.started == []


def test_an_execution_that_already_exists_is_a_duplicate() -> None:
    table = Table()
    sfn = FakeSfn()
    sfn.names.add(EXECUTION)
    d = Deliveries(table, sfn=sfn)
    assert d.send("issues", labelled())[1]["action"] == "ignore_duplicate"


def test_start_on_dynamodb_and_step_functions(monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        dynamo = boto3.client("dynamodb", region_name=REGION)
        create_table(dynamo)
        sfn = boto3.client("stepfunctions", region_name=REGION)
        arn = sfn.create_state_machine(
            name="changeworks-item",
            definition=json.dumps(
                {
                    "StartAt": "Hold",
                    "States": {
                        "Hold": {"Type": "Wait", "Seconds": 60, "End": True}
                    },
                }
            ),
            roleArn="arn:aws:iam::123456789012:role/sfn",
        )["stateMachineArn"]
        table = DynamoTable("changeworks", dynamo)
        d = Deliveries(table, sfn=sfn, arn=arn)
        assert d.send("issues", labelled())[1]["action"] == "start"
        # the counter was lost: the same name and input start nothing new
        # (StartExecution is idempotent for a running execution)
        table.put({"pk": PK, "sk": COUNTER, "n": 0})
        dynamo.delete_item(
            TableName="changeworks",
            Key={"pk": {"S": PK}, "sk": {"S": "COUNTER#1"}},
        )
        d.send("issues", labelled())
        [execution] = sfn.list_executions(stateMachineArn=arn)["executions"]
        assert execution["name"] == EXECUTION
        detail = sfn.describe_execution(executionArn=execution["executionArn"])
        assert json.loads(detail["input"])["item"]["execution"] == EXECUTION


# --- Gate 1 ------------------------------------------------------------------------


def seed_spec(table: TableLike, digest: str | None = None) -> None:
    import hashlib

    real = hashlib.sha256(f"{TITLE}\0{BUG_BODY}".encode()).hexdigest()
    table.put(
        {
            "pk": PK,
            "sk": SPEC,
            "execution": EXECUTION,
            "spec_hash": SPEC_HASH,
            "issue_digest": digest or real,
        }
    )


def test_approval_resumes_gate1_and_is_recorded() -> None:
    table = Table()
    started(table)
    seed_spec(table)
    wait(table, "gate1")
    d = Deliveries(table)
    _status, body = d.send(
        "issue_comment", comment(f"/changeworks approve {SPEC_HASH[:8]}")
    )
    assert body == {"action": "resume", "reason": "gate1 approved"}
    assert d.sfn.success == [(TOKEN, {"outcome": "approved"})]
    approval = table.get(PK, approval_sk("gate1"))
    assert approval["login"] == "maintainer"
    assert approval["spec_hash"] == SPEC_HASH
    held = table.get(PK, token_sk("gate1"))
    assert "token" not in held
    assert held["answered"] == "approved"
    # the token is spent: a second approval resumes nothing
    _, body = d.send(
        "issue_comment", comment(f"/changeworks approve {SPEC_HASH[:8]}")
    )
    assert body["action"] == "ignore_event"
    assert len(d.sfn.success) == 1


def test_approval_before_the_gate_waits_is_kept_for_it() -> None:
    table = Table()
    started(table)
    seed_spec(table)
    d = Deliveries(table)
    _, body = d.send(
        "issue_comment", comment(f"/changeworks approve {SPEC_HASH[:8]}")
    )
    assert body["reason"] == "recorded; gate1 not waiting"
    assert table.get(PK, approval_sk("gate1"))["spec_hash"] == SPEC_HASH


@pytest.mark.parametrize(
    ("text", "sender", "digest", "action"),
    [
        ("/changeworks approve 00000000", "maintainer", None, "ignore_event"),
        (
            f"/changeworks approve {SPEC_HASH[:8]}",
            "dev",
            None,
            "refuse_sender",
        ),
        (
            f"/changeworks approve {SPEC_HASH[:8]}",
            "maintainer",
            "0" * 64,
            "ignore_event",
        ),
        ("/changeworks dance", "maintainer", None, "ignore_event"),
    ],
)
def test_approvals_that_do_not_hold(text, sender, digest, action) -> None:
    table = Table()
    started(table)
    seed_spec(table, digest)
    wait(table, "gate1")
    d = Deliveries(table, perms={"maintainer": "write"})
    _, body = d.send("issue_comment", comment(text, sender))
    assert body["action"] == action
    assert d.sfn.success == []
    assert table.get(PK, approval_sk("gate1")) is None


def test_redraft_and_refuse_commands() -> None:
    table = Table()
    started(table)
    wait(table, "gate1")
    d = Deliveries(table)
    _, body = d.send("issue_comment", comment("/changeworks redraft"))
    assert body["reason"] == "gate1 redraft"
    wait(table, "gate2")
    _, body = d.send("issue_comment", comment("/changeworks refuse"))
    assert body["reason"] == "gate2 refused"
    outcomes = [o["outcome"] for _, o in d.sfn.success]
    assert outcomes == ["redraft", "refused"]


def test_issue_edit_while_gate1_waits_asks_for_a_redraft() -> None:
    table = Table()
    started(table)
    seed_spec(table)
    wait(table, "gate1")
    d = Deliveries(table)
    same = payload("outsider", action="edited", issue=issue())
    assert d.send("issues", same)[1]["reason"] == "title and body unchanged"
    edited = payload(
        "outsider", action="edited", issue=issue(body=BUG_BODY + "\nmore")
    )
    _, body = d.send("issues", edited)
    assert body["reason"] == "gate1 redraft"


# --- needs_info ----------------------------------------------------------------


def test_the_authors_reply_answers_needs_info() -> None:
    table = Table()
    started(table)
    wait(table, "needs_info")
    d = Deliveries(table)
    _, body = d.send("issue_comment", comment("It is 3.2", "stranger"))
    assert body["action"] == "refuse_sender"
    _, body = d.send("issue_comment", comment("It is 3.2", "outsider"))
    assert body["reason"] == "needs_info answered"
    bot = comment("ok", "outsider")
    bot["sender"]["type"] = "Bot"
    assert d.send("issue_comment", bot)[1]["reason"] == "sender is a bot"


def test_a_reply_with_no_question_waiting_is_ignored() -> None:
    table = Table()
    started(table)
    d = Deliveries(table)
    _, body = d.send("issue_comment", comment("hello", "outsider"))
    assert body["reason"] == "no question is waiting"
    unknown = Table()
    _, body = Deliveries(unknown).send("issue_comment", comment("hi"))
    assert body["reason"] == "not a factory item"


# --- Gate 2 and CI -----------------------------------------------------------------


def review(state: str, commit: str = HEAD, sender: str = "maintainer"):
    return payload(
        sender,
        action="submitted",
        review={"id": 5, "state": state, "commit_id": commit},
        pull_request=pull(),
    )


def test_review_approval_resumes_gate2() -> None:
    table = Table()
    started(table)
    seed_published(table)
    wait(table, "gate2", head_sha=HEAD)
    d = Deliveries(table)
    _, body = d.send("pull_request_review", review("approved", "e" * 40))
    assert body["reason"] == "gate2 stale_commit"
    _, body = d.send("pull_request_review", review("approved"))
    assert body["reason"] == "gate2 approved"
    approval = table.get(PK, approval_sk("gate2"))
    assert approval["commit_id"] == HEAD
    assert approval["login"] == "maintainer"


def test_changes_requested_refuses_and_comments_do_not_count() -> None:
    table = Table()
    started(table)
    seed_published(table)
    wait(table, "gate2", head_sha=HEAD)
    d = Deliveries(table)
    _, body = d.send("pull_request_review", review("commented"))
    assert body["action"] == "ignore_event"
    _, body = d.send("pull_request_review", review("changes_requested"))
    assert body["reason"] == "gate2 refused"


def test_reviews_on_other_prs_are_ignored() -> None:
    table = Table()
    started(table)
    seed_published(table)
    other = review("approved")
    other["pull_request"]["number"] = 13
    d = Deliveries(table)
    _, body = d.send("pull_request_review", other)
    assert body["action"] == "ignore_event"
    assert d.sfn.success == []


def test_a_new_push_while_gate2_waits_reverifies() -> None:
    table = Table()
    started(table)
    seed_published(table)
    wait(table, "gate2", head_sha=HEAD)
    d = Deliveries(table)
    same = payload("dev", action="synchronize", pull_request=pull())
    assert d.send("pull_request", same)[1]["reason"] == "head unchanged"
    pushed = payload("dev", action="synchronize", pull_request=pull("e" * 40))
    _, body = d.send("pull_request", pushed)
    assert body["reason"] == "gate2 new_push"


def suite(conclusion: str, app: int = 7, head: str = HEAD) -> dict[str, Any]:
    return payload(
        "github-actions",
        action="completed",
        check_suite={
            "id": 3,
            "head_sha": head,
            "conclusion": conclusion,
            "app": {"id": app},
            "pull_requests": [pull()],
        },
    )


def test_repo_ci_resumes_the_ci_wait() -> None:
    table = Table()
    started(table)
    seed_published(table)
    wait(table, "ci", head_sha=HEAD)
    d = Deliveries(table)
    header = {"X-GitHub-Hook-Installation-Target-ID": APP_ID}
    _, body = d.send("check_suite", suite("success"))
    assert body["reason"] == "no App ID header"
    _, body = d.send("check_suite", suite("success", app=4242), headers=header)
    assert body["reason"] == "our own check suite"
    _, body = d.send(
        "check_suite", suite("success", head=BASE), headers=header
    )
    assert body["action"] == "ignore_event"
    _, body = d.send("check_suite", suite("success"), headers=header)
    assert body["reason"] == "ci green"
    assert table.get(PK, ci_sk(HEAD))["outcome"] == "green"


def test_a_red_suite_stays_red() -> None:
    table = Table()
    started(table)
    seed_published(table)
    d = Deliveries(table)
    header = {"X-GitHub-Hook-Installation-Target-ID": APP_ID}
    d.send("check_suite", suite("failure"), headers=header)
    d.send("check_suite", suite("success"), headers=header)
    assert table.get(PK, ci_sk(HEAD))["outcome"] == "red"


def test_an_expired_token_is_recorded_not_raised() -> None:
    table = Table()
    started(table)
    wait(table, "gate1")
    sfn = FakeSfn()
    sfn.gone.add(TOKEN)
    d = Deliveries(table, sfn=sfn)
    _, body = d.send("issue_comment", comment("/changeworks redraft"))
    assert body["reason"] == "gate1 expired"
    assert table.get(PK, token_sk("gate1"))["answered"] == "expired"


def test_unhandled_events_are_202() -> None:
    d = Deliveries(Table())
    status, body = d.send("star", payload(action="created"))
    assert (status, body["action"]) == (202, "ignore_event")
