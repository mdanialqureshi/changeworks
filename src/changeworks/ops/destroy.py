"""`changeworks destroy` and its audit (DESIGN §2.8, §2.6 "If you see
a charge", RUNBOOK).

`destroy` runs `cdk destroy --all --force`, deletes the secrets the owner
wrote under `/changeworks/secret/`, and then audits. The audit exits
non-zero while anything that could bill remains, and names each thing.

What the audit counts as "could bill" (rules decided here):
- either Changeworks stack in any state but deleted;
- any resource still tagged `project=changeworks` (the app tags all of
  them; the tagging API lists most types, including log groups);
- a log group named `/aws/lambda/changeworks-*` (one a function would
  create by itself if its own log group were missing);
- the CDK bootstrap stack `CDKToolkit`, because its staging bucket is S3,
  which is not always-free. It is shared by every CDK app in the account,
  so `destroy` removes it only with `include_bootstrap`; otherwise the
  audit lists it with the command to remove it.

SSM String and SecureString parameters on the standard tier don't bill,
so leftover `/changeworks/*` parameters are reported, not counted.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

STACKS = ("Changeworks", "ChangeworksGuard")
BOOTSTRAP = "CDKToolkit"
TAG = ("project", "changeworks")
LOG_PREFIX = "/aws/lambda/changeworks-"
SECRETS_PATH = "/changeworks/secret/"
PARAMS_PATH = "/changeworks/"
CDK_DESTROY = ("npx", "--no-install", "cdk", "destroy", "--all", "--force")

Runner = Callable[[Sequence[str]], int]


@dataclass
class Audit:
    billable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.billable

    def summary(self) -> str:
        lines = [f"- {b}" for b in self.billable]
        lines += [f"  note: {n}" for n in self.notes]
        head = (
            "0 billable resources"
            if self.clean
            else f"{len(self.billable)} billable resource(s) left:"
        )
        return "\n".join([head, *lines])


def _stack_status(cfn: Any, name: str) -> str | None:
    try:
        stacks = cfn.describe_stacks(StackName=name)["Stacks"]
    except cfn.exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return None
        raise
    status = stacks[0]["StackStatus"] if stacks else None
    return None if status == "DELETE_COMPLETE" else status


def audit(session: Any) -> Audit:
    result = Audit()
    cfn = session.client("cloudformation")
    for name in STACKS:
        status = _stack_status(cfn, name)
        if status:
            result.billable.append(f"stack {name} ({status})")
    if _stack_status(cfn, BOOTSTRAP):
        result.billable.append(
            f"stack {BOOTSTRAP} (CDK bootstrap; its staging bucket is "
            "S3): `changeworks destroy --include-bootstrap` removes it"
        )
    tagging = session.client("resourcegroupstaggingapi")
    pages = tagging.get_paginator("get_resources").paginate(
        TagFilters=[{"Key": TAG[0], "Values": [TAG[1]]}]
    )
    for page in pages:
        for res in page["ResourceTagMappingList"]:
            result.billable.append(f"tagged {res['ResourceARN']}")
    logs = session.client("logs")
    for page in logs.get_paginator("describe_log_groups").paginate(
        logGroupNamePrefix=LOG_PREFIX
    ):
        for group in page["logGroups"]:
            result.billable.append(f"log group {group['logGroupName']}")
    ssm = session.client("ssm")
    left = _params(ssm, PARAMS_PATH)
    if left:
        result.notes.append(
            f"{len(left)} SSM parameter(s) under {PARAMS_PATH} remain "
            "(standard tier, no charge): " + ", ".join(sorted(left))
        )
    return result


def _params(ssm: Any, path: str) -> list[str]:
    names: list[str] = []
    for page in ssm.get_paginator("get_parameters_by_path").paginate(
        Path=path, Recursive=True
    ):
        names += [p["Name"] for p in page["Parameters"]]
    return names


def _empty_bucket(s3: Any, bucket: str) -> None:
    pages = s3.get_paginator("list_object_versions").paginate(Bucket=bucket)
    for page in pages:
        keys = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in page.get("Versions", []) + page.get("DeleteMarkers", [])
        ]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})


def _remove_bootstrap(session: Any) -> None:
    cfn = session.client("cloudformation")
    if not _stack_status(cfn, BOOTSTRAP):
        return
    resources = cfn.describe_stack_resources(StackName=BOOTSTRAP)
    s3 = session.client("s3")
    for res in resources["StackResources"]:
        if res["ResourceType"] == "AWS::S3::Bucket":
            _empty_bucket(s3, res["PhysicalResourceId"])
    cfn.delete_stack(StackName=BOOTSTRAP)
    cfn.get_waiter("stack_delete_complete").wait(StackName=BOOTSTRAP)


def destroy(
    session: Any,
    run: Runner,
    *,
    include_bootstrap: bool = False,
) -> Audit:
    """Destroy both stacks, delete the secrets, then audit."""
    code = run(CDK_DESTROY)
    if code != 0:
        result = audit(session)
        result.billable.insert(0, f"`cdk destroy` exited {code}")
        return result
    ssm = session.client("ssm")
    secrets = _params(ssm, SECRETS_PATH)
    for i in range(0, len(secrets), 10):  # delete_parameters takes 10
        ssm.delete_parameters(Names=secrets[i : i + 10])
    if include_bootstrap:
        _remove_bootstrap(session)
    return audit(session)
