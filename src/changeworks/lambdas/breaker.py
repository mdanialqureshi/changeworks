"""The breaker: what happens when the $5 Budget alert fires (DESIGN §2.1,
§2.6 row 2, MJ-3).

Subscribed only to the breaker topic, which only the $5 alert publishes
to. In order, each step independent of the others:

1. ingress reserved concurrency → 0, so webhooks are throttled at the
   door (a deny policy alone wouldn't stop public function-URL calls);
2. `pause` → `true`, so every stage and dispatch stops at its check;
3. every running execution of the item machine is stopped.

Rules decided here:
- Each step runs even if an earlier one failed, and a missing target
  (the main stack not deployed yet, since the guard goes first) is
  skipped, not an error: the breaker's job is to stop what exists.
- `pause` is only overwritten, never created: creating it here would
  make the next `make deploy` fail on an existing parameter.
- It never deletes anything and never touches GitHub; RUNBOOK covers
  cancelling Actions runs and `make destroy`.
- It is idempotent: firing twice leaves the same state.
- The return value (and the log line) says what each step did, so the
  RUNBOOK's first question, "what did the breaker do?", has an answer.
"""

from __future__ import annotations

import json
import os
from typing import Any

CAUSE = "breaker: the $5 Budget alert fired (RUNBOOK)"


def trip(
    *,
    lam: Any,
    ssm: Any,
    sfn: Any,
    ingress: str,
    pause_param: str,
    machine_arn: str,
) -> dict[str, Any]:
    done: dict[str, Any] = {}
    try:
        lam.put_function_concurrency(
            FunctionName=ingress, ReservedConcurrentExecutions=0
        )
        done["ingress"] = "concurrency 0"
    except lam.exceptions.ResourceNotFoundException:
        done["ingress"] = "absent"
    except Exception as exc:  # noqa: BLE001 - later steps still run
        done["ingress"] = f"error: {type(exc).__name__}"

    try:
        ssm.get_parameter(Name=pause_param)
        ssm.put_parameter(
            Name=pause_param, Value="true", Type="String", Overwrite=True
        )
        done["pause"] = "true"
    except ssm.exceptions.ParameterNotFound:
        done["pause"] = "absent"
    except Exception as exc:  # noqa: BLE001
        done["pause"] = f"error: {type(exc).__name__}"

    stopped: list[str] = []
    try:
        pages = sfn.get_paginator("list_executions").paginate(
            stateMachineArn=machine_arn, statusFilter="RUNNING"
        )
        for page in pages:
            for execution in page["executions"]:
                sfn.stop_execution(
                    executionArn=execution["executionArn"],
                    error="Breaker",
                    cause=CAUSE,
                )
                stopped.append(execution["name"])
        done["executions"] = stopped
    except sfn.exceptions.StateMachineDoesNotExist:
        done["executions"] = "absent"
    except Exception as exc:  # noqa: BLE001
        done["executions"] = f"error: {type(exc).__name__}"
        done["stopped_before_error"] = stopped
    return done


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    import boto3

    done = trip(
        lam=boto3.client("lambda"),
        ssm=boto3.client("ssm"),
        sfn=boto3.client("stepfunctions"),
        ingress=os.environ["INGRESS"],
        pause_param=os.environ["PAUSE_PARAM"],
        machine_arn=os.environ["STATE_MACHINE"],
    )
    print(json.dumps({"breaker": done}))
    return done
