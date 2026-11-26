"""What is deployed: the stack's table and state machine, if any.

The operator commands (``status``, ``cost``, ``metrics``, ``autonomy``,
``history --remote``) read the factory's table and Step Functions as the
operator (``aws login``). They must work, and say so plainly, when
nothing is deployed.

Rules decided here (the design is silent):

- **The table** is the ``Changeworks`` stack's ``TableName`` output
  (the stack does not fix the name); ``--table`` overrides it. No stack,
  no output, or a table that does not exist is "nothing deployed".
- **The state machine** is ``changeworks-item`` in the session's account
  and region (the stack's fixed name).
- Reading is all these helpers do: no command here writes anything.
"""

from __future__ import annotations

from typing import Any, Protocol

from changeworks.state.dynamo import DynamoTable

STACK = "Changeworks"
TABLE_OUTPUT = "TableName"
MACHINE_NAME = "changeworks-item"
NOTHING = "nothing deployed"


class Scannable(Protocol):
    """A table the commands can read whole (memory or DynamoDB)."""

    def scan(self) -> list[dict[str, Any]]: ...


def stack_output(cfn: Any, key: str, stack: str = STACK) -> str | None:
    """One output of the stack, or None (no stack, no output)."""
    try:
        stacks = cfn.describe_stacks(StackName=stack)["Stacks"]
    except Exception:  # noqa: BLE001 - an absent stack is a ValidationError
        return None
    for output in (stacks[0].get("Outputs") or []) if stacks else []:
        if output.get("OutputKey") == key:
            return str(output["OutputValue"])
    return None


def find_table(session: Any, name: str | None = None) -> DynamoTable | None:
    """The deployed table, or None when nothing is deployed."""
    name = name or stack_output(session.client("cloudformation"), TABLE_OUTPUT)
    if not name:
        return None
    client = session.client("dynamodb")
    try:
        client.describe_table(TableName=name)
    except client.exceptions.ResourceNotFoundException:
        return None
    return DynamoTable(name, client)


def machine_arn(session: Any) -> str:
    account = session.client("sts").get_caller_identity()["Account"]
    region = session.region_name
    return f"arn:aws:states:{region}:{account}:stateMachine:{MACHINE_NAME}"
