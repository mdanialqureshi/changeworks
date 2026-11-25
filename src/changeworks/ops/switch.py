"""`changeworks pause` and `resume` (DESIGN §2.6 row 5, RUNBOOK).

Both write `/changeworks/pause` in SSM. The parameter is created by the
main stack with `false`; these commands only overwrite it, so a pause
sent before the stack exists fails loudly instead of creating a
parameter that the next deploy would then collide with.

Rules decided here:
- `pause` prints what is still running (open executions) but does not
  stop them: each stops at its next kill-switch check, after the stage
  it is in. The breaker is the one that stops executions outright.
- `resume` refuses while ingress has reserved concurrency 0 (the
  breaker's mark), because resuming then would look healthy while every
  webhook is still throttled. RUNBOOK says how to reset it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PAUSE_PARAM = "/changeworks/pause"
INGRESS = "changeworks-ingress"
MACHINE_NAME = "changeworks-item"


class SwitchError(RuntimeError):
    """The switch could not be set; the message says why."""


@dataclass(frozen=True)
class SwitchResult:
    paused: bool
    running: tuple[str, ...]  # open execution names


def _set(session: Any, value: str) -> None:
    ssm = session.client("ssm")
    try:
        ssm.get_parameter(Name=PAUSE_PARAM)
    except ssm.exceptions.ParameterNotFound as exc:
        raise SwitchError(
            f"{PAUSE_PARAM} does not exist: is the Changeworks stack "
            "deployed? (`make deploy`)"
        ) from exc
    ssm.put_parameter(
        Name=PAUSE_PARAM, Value=value, Type="String", Overwrite=True
    )


def _running(session: Any) -> tuple[str, ...]:
    sfn = session.client("stepfunctions")
    account = session.client("sts").get_caller_identity()["Account"]
    region = session.region_name
    arn = f"arn:aws:states:{region}:{account}:stateMachine:{MACHINE_NAME}"
    names: list[str] = []
    try:
        pages = sfn.get_paginator("list_executions").paginate(
            stateMachineArn=arn, statusFilter="RUNNING"
        )
        for page in pages:
            names += [e["name"] for e in page["executions"]]
    except sfn.exceptions.StateMachineDoesNotExist:
        return ()
    return tuple(names)


def pause(session: Any) -> SwitchResult:
    _set(session, "true")
    return SwitchResult(paused=True, running=_running(session))


def resume(session: Any) -> SwitchResult:
    lam = session.client("lambda")
    try:
        conc = lam.get_function_concurrency(FunctionName=INGRESS)
    except lam.exceptions.ResourceNotFoundException as exc:
        raise SwitchError(
            f"{INGRESS} does not exist: is the stack deployed?"
        ) from exc
    if conc.get("ReservedConcurrentExecutions") == 0:
        raise SwitchError(
            "ingress has reserved concurrency 0: the breaker fired. "
            "Find the cause first (RUNBOOK, 'When the breaker fires'), "
            "then reset ingress and resume."
        )
    _set(session, "false")
    return SwitchResult(paused=False, running=_running(session))
