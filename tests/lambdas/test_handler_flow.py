"""One item through every handler, in the order the state machine calls
them, on the in-memory table and on moto DynamoDB.

Step Functions is played by this test: it passes ``_keys`` (and the
callbacks) the way ``pipeline/asl.py`` does and checks every Lambda
result against the ASL's choices. The Actions jobs are played by
holdout fetches and ``report``-shaped callbacks.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from lambdakit import FakeSfn, params, sign

from changeworks.jobs import ImplementPayload, ThinkPayload, VerifyPayload
from changeworks.jobs.report import (
    ImplementCallback,
    ThinkCallback,
    VerifyCallback,
)
from changeworks.lambdas import (
    dispatch,
    gate,
    holdout,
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
from changeworks.stages import MERGE, META, RECORD, SPEC
from changeworks.state.table import TableLike
from tests.stages.stagekit import (
    BASE,
    BUG_PATCH,
    EXECUTION,
    HEAD,
    ISSUE,
    NOW,
    PK,
    REPO_ID,
    RUN,
    TREE,
    FakeGitHub,
    approve_review,
    seed_ready,
    spec_json,
    triage_json,
)

SECRET = b"hook-secret"
BANNED = ("patch", "body", "report", "evidence", "holdout", "diff")


class FlowGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.dispatched: list[dict[str, str]] = []

    def dispatch_workflow(self, workflow: str, ref: str, inputs: Any) -> None:
        self.dispatched.append(dict(inputs))


class Flow:
    def __init__(self, table: TableLike) -> None:
        self.table = table
        self.gh = FlowGitHub()
        self.sfn = FakeSfn()
        self.p = params(approvers=["maintainer"])
        self.state: dict[str, Any] = {}
        self.tokens = 0
        self.deliveries = 0

    # the state machine's side ---------------------------------------------

    def keys(self, stage: str) -> dict[str, Any]:
        s = self.state
        return {
            "stage": stage,
            "item": s["item"],
            "round": s["round"],
            "attempt": s["attempt"],
            "asked": s["asked"],
            "drafts": s["drafts"],
        }

    def lam(self, fn: Any, stage: str, **kw: Any) -> dict[str, Any]:
        result = fn.run(
            self.keys(stage), table=self.table, now=lambda: NOW, **kw
        )
        text = json.dumps(result, default=str).lower()
        assert not any(word in text for word in BANNED), result
        return result

    def token(self) -> str:
        self.tokens += 1
        return f"token-{self.tokens:04d}-" + "x" * 30

    def wait(self, fn: Any, stage: str, **kw: Any) -> str:
        token = self.token()
        fn.run(
            {**self.keys(stage), "task_token": token},
            table=self.table,
            now=lambda: NOW,
            **kw,
        )
        return token

    def callback(self, token: str) -> dict[str, Any]:
        found = [out for t, out in self.sfn.success if t == token]
        assert len(found) == 1, token
        return found[0]

    def run_job(self, stage: str, output: Any) -> dict[str, Any]:
        """Dispatch, the job (fetch + report), then store."""
        token = self.wait(
            dispatch,
            stage,
            gh=lambda: self.gh,
            sfn=self.sfn,
            params=self.p,
            api_key=lambda: None,
        )
        inputs = self.gh.dispatched[-1]
        assert inputs["task_token"] == token
        fetched = self.fetch(inputs)
        return self.store(stage, output(fetched))

    def store(self, stage: str, callback: dict[str, Any]) -> dict[str, Any]:
        event = {**self.keys(stage), "callback": callback}
        result = store.run(
            event, table=self.table, params=self.p, now=lambda: NOW
        )
        assert "raw" not in json.dumps(result)
        return result

    def fetch(self, inputs: dict[str, str]) -> dict[str, Any]:
        body = json.dumps(
            {
                "item": inputs["item"],
                "stage": inputs["stage"],
                "nonce": inputs["nonce"],
            }
        )
        reply = holdout.run(
            {"body": body}, table=self.table, params=self.p, now=lambda: NOW
        )
        assert reply["statusCode"] == 200, reply
        again = holdout.run(
            {"body": body}, table=self.table, params=self.p, now=lambda: NOW
        )
        assert again["statusCode"] == 403
        return json.loads(reply["body"])

    # GitHub's side ----------------------------------------------------------

    def webhook(self, event: str, payload: dict[str, Any], **headers: str):
        self.deliveries += 1
        raw = json.dumps(payload)
        reply = ingress.run(
            {
                "headers": {
                    "X-GitHub-Event": event,
                    "X-GitHub-Delivery": f"flow-{self.deliveries}",
                    "X-Hub-Signature-256": sign(SECRET, raw.encode()),
                    **headers,
                },
                "body": raw,
            },
            ingress.Deps(
                table=self.table,
                sfn=self.sfn,
                params=self.p,
                secret=lambda: SECRET,
                permission=lambda keys, login: self.gh.collaborator_permission(
                    login
                ),
                machine_arn="arn:machine",
                now=lambda: NOW,
                metric=lambda v: None,
            ),
        )
        return json.loads(reply["body"])


def base_payload(**extra: Any) -> dict[str, Any]:
    return {
        "sender": {"login": "maintainer", "type": "User"},
        "repository": {"id": REPO_ID, "full_name": "acme/quillstack"},
        "installation": {"id": 99},
        **extra,
    }


def think(fetched: dict[str, Any], raw: str) -> dict[str, Any]:
    payload = ThinkPayload.model_validate(fetched)
    assert payload.item == EXECUTION
    output = {
        "schema": "changeworks.report/1",
        "stage": "think",
        "item": EXECUTION,
        "run_id": "1",
        "run_attempt": "1",
        "record": {"raw": raw, "claude": {"num_turns": 1}},
    }
    ThinkCallback.model_validate(output)
    return output


def test_one_item_through_every_handler(any_table: TableLike) -> None:
    f = Flow(any_table)
    seed_ready(any_table)
    any_table.put(
        {
            "pk": f"HOLDOUT#{REPO_ID}",
            "sk": "SET#LATEST",
            "tests": {"test_zero.py": "def test_zero():\n    pass\n"},
            "ids": ["test_zero.py::test_zero"],
        }
    )

    # §2.2 step 1: the label starts the execution
    issue = {
        "number": ISSUE,
        "title": f.gh.issue.title,
        "body": f.gh.issue.body,
        "user": {"login": "outsider"},
    }
    said = f.webhook(
        "issues",
        base_payload(
            action="labeled", label={"name": "factory:candidate"}, issue=issue
        ),
    )
    assert said["action"] == "start"
    [started] = f.sfn.started
    f.state = {
        **started["input"],
        "round": 0,
        "attempt": 1,
        "throttles": 0,
        "asked": 0,
        "drafts": 0,
    }

    # step 2: intake -> think -> store -> intake decides
    common_kw = {"gh": lambda: f.gh, "params": f.p}
    assert f.lam(intake, "intake", **common_kw) == {"outcome": "think"}
    out = f.run_job("triage", lambda got: think(got, triage_json()))
    assert out == {"outcome": "ok"}
    assert f.lam(intake, "intake", **common_kw) == {"outcome": "accept"}

    # step 3: reserve
    assert f.lam(ledger, "reserve", params=f.p)["outcome"] == "ok"

    # step 4: spec -> think -> store -> spec posts
    assert f.lam(spec, "spec", **common_kw) == {"outcome": "think"}
    f.run_job("draft", lambda got: think(got, spec_json()))
    specced = f.lam(spec, "spec", **common_kw)
    assert specced["outcome"] == "ok"
    spec8 = specced["spec8"]

    # Gate 1: the gate waits, the approval comment resumes it
    token = f.wait(gate, "gate1", gh=lambda: f.gh, sfn=f.sfn, params=f.p)
    said = f.webhook(
        "issue_comment",
        base_payload(
            action="created",
            comment={"id": 1, "body": f"/changeworks approve {spec8}"},
            issue=issue,
        ),
    )
    assert said["reason"] == "gate1 approved"
    assert f.callback(token) == {"outcome": "approved"}

    # steps 5-6: implement
    stored_spec = any_table.get(PK, SPEC)

    def implemented(got: dict[str, Any]) -> dict[str, Any]:
        payload = ImplementPayload.model_validate(got)
        assert payload.spec_sha256 == stored_spec["spec_hash"]
        data = BUG_PATCH.encode()
        output = {
            "schema": "changeworks.report/1",
            "stage": "implement",
            "item": EXECUTION,
            "run_id": "2",
            "run_attempt": "1",
            "spec_sha256": payload.spec_sha256,
            "base_sha": BASE,
            "record": {
                "patch": BUG_PATCH,
                "patch_bytes": len(data),
                "patch_sha256": hashlib.sha256(data).hexdigest(),
                "claude": {"is_error": False, "usage": {"output_tokens": 9}},
                "readiness": {"level": 3, "unlocks": ["bug"]},
            },
        }
        ImplementCallback.model_validate(output)
        return output

    assert f.run_job("implement", implemented) == {"outcome": "ok"}

    # step 7: verify (+ the review the verify run returns)
    def verified(got: dict[str, Any]) -> dict[str, Any]:
        payload = VerifyPayload.model_validate(got)
        assert payload.patch == BUG_PATCH
        assert payload.base_sha == BASE
        assert payload.holdout_ids == ("test_zero.py::test_zero",)
        output = {
            "schema": "changeworks.report/1",
            "stage": "verify",
            "item": EXECUTION,
            "run_id": "3",
            "run_attempt": "1",
            "spec_sha256": payload.spec_sha256,
            "base_sha": BASE,
            "tree": TREE,
            "decision": "pass",
            "record": {
                "evidence": {
                    "decision": "pass",
                    "policy": {"base_sha": BASE, "tree": TREE},
                    "checks": {"exit_code": 0, "tail": ""},
                    "holdouts": {"required": ["t"], "passed": ["t"]},
                    "collected_before": 1,
                    "collected_after": 2,
                },
                "review": {
                    "structured_output": {"findings": [], "summary": "ok"}
                },
            },
        }
        VerifyCallback.model_validate(output)
        return output

    assert f.run_job("verify", verified) == {"outcome": "pass"}

    # step 8: review; step 9: publish, then repo CI
    assert f.lam(review, "review", params=f.p)["outcome"] == "pass"
    published = f.lam(publish, "publish", **common_kw)
    assert published == {"outcome": "ok", "pr": 12}
    token = f.wait(gate, "ci", gh=lambda: f.gh, sfn=f.sfn, params=f.p)
    said = f.webhook(
        "check_suite",
        base_payload(
            action="completed",
            check_suite={
                "id": 1,
                "head_sha": HEAD,
                "conclusion": "success",
                "app": {"id": 15368},
                "pull_requests": [
                    {
                        "number": 12,
                        "head": {"ref": "changeworks/issue-7-1", "sha": HEAD},
                    }
                ],
            },
        ),
        **{"X-GitHub-Hook-Installation-Target-ID": "4242"},
    )
    assert said["reason"] == "ci green"
    assert f.callback(token) == {"outcome": "green"}

    # step 10: route to Gate 2, the review approves the verified head
    assert f.lam(merge, "route", **common_kw) == {"outcome": "gate2"}
    token = f.wait(gate, "gate2", gh=lambda: f.gh, sfn=f.sfn, params=f.p)
    said = f.webhook(
        "pull_request_review",
        base_payload(
            action="submitted",
            review={"id": 2, "state": "approved", "commit_id": HEAD},
            pull_request={
                "number": 12,
                "head": {"ref": "changeworks/issue-7-1", "sha": HEAD},
            },
        ),
    )
    assert said["reason"] == "gate2 approved"
    assert f.callback(token) == {"outcome": "approved"}

    # step 11: merge and record
    f.gh.reviews = [approve_review(commit=HEAD)]
    assert f.lam(merge, "merge", **common_kw) == {
        "outcome": "merged",
        "pr": 12,
    }
    assert any_table.get(PK, MERGE)["execution"] == EXECUTION
    result = record.run(
        {"stage": "record", "item": f.state["item"], "stop": "merged"},
        table=any_table,
        gh=lambda: f.gh,
        now=lambda: NOW,
        metric=lambda v: None,
    )
    assert result == {"outcome": "recorded", "status": "done"}
    assert any_table.get(RUN, RECORD)["pr"] == 12
    assert any_table.get(PK, META)["status"] == "done"
    assert f.sfn.failure == []
