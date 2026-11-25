"""The work item's state machine, as Amazon States Language (DESIGN §2.2).

One Step Functions Standard execution holds one work item from intake to
merge. Every stage is a Lambda; the two human gates, the CI wait and the
GitHub Actions runs are `.waitForTaskToken` tasks, so the execution sleeps
for free until a person or a job calls back.

The state carries keys only (repo, issue, item and run IDs, counters).
Patches, reports and evidence live in the table (`RUN#`), never in the
execution's input or output (§2.1, MN-1). A job's callback necessarily
arrives as a task's output, so every run wait is followed at once by
`store`, which writes the callback to `RUN#` and replaces it in the state
with its outcome: the payload lives in the state for one transition.

Model stages (triage, the spec draft) are "think" runs: `intake` and
`spec` answer `think` when they need the model, `dispatch` starts a
tool-less, checkout-free `claude -p` job on the plan route (or calls the
API itself on the api route and calls back at once), `store` keeps the
raw output, and the stage runs again to decide on it (§2.1 "Lambda
stages", §2.4 "Injection"). The raw output is keyed by `asked` and
`drafts`, so new information or a redraft always asks the model again.

`definition(arns)` returns the definition as a dict. The CDK stack turns
it into JSON; tests read the dict directly, so the rules below are checked
without AWS.

Rules this definition keeps (each one is a test):
- every waiting task has a timeout: 7 days for a gate, 40 minutes for an
  Actions run (the job's own limit is 35) and 2 hours for repo CI;
- `throttled` never fails an item: it waits for the reset, then reruns
  implement from base as a new attempt (§2.2 step 6, MJ-6);
- verify and review failures go back to implement at most twice
  (`ci_rounds`, §3); a base that moved after verify forces a re-verify,
  which counts as a round (BL-4);
- merge is reachable only through publish's tree check and then either
  Gate 2 or the auto-merge choice (§2.2 steps 9–11);
- every stage's unexpected error ends in `Record` with a reason, so the
  ledger is always settled (§2.2 step 11).
"""

from typing import Any

GATE_TIMEOUT = 7 * 24 * 3600  # §2.3: 7 days, then approval_timeout
RUN_TIMEOUT = 40 * 60  # an Actions run: the job stops itself at 35
CI_TIMEOUT = 2 * 3600  # repo CI on the draft PR
MAX_ROUNDS = 2  # §3: CI rounds per item
MAX_THROTTLES = 6  # reruns after plan limits before needs_human
MAX_DRAFTS = 3  # spec re-drafts (issue edits) before needs_human

#: The Lambdas the definition calls, by role. The stack fills in ARNs.
ROLES = (
    "intake",  # rules, policy from the default branch, triage decision
    "ledger",  # reserve and settle (§2.2 step 3)
    "spec",  # checks, stores and posts the drafted spec with its hash
    "gate",  # stores a gate's task token in the table, posts the ask
    "dispatch",  # starts an Actions run (or an API call) with its token
    "store",  # writes a callback's report to RUN#, returns keys only
    "review",  # reads the tool-less review the verify run returned
    "publish",  # pushes the stored patch, tree check, draft PR
    "merge",  # merges the verified head, or says the base moved
    "record",  # settles the ledger, writes the run, emits metrics
)

ANY = ["States.ALL"]


def _task(
    role: str,
    arns: dict[str, str],
    payload: dict[str, Any],
    nxt: str,
    *,
    wait: bool = False,
    timeout: int | None = None,
) -> dict[str, Any]:
    """A Lambda task. With `wait`, it sleeps on a task token."""
    resource = "arn:aws:states:::lambda:invoke"
    params: dict[str, Any] = {"FunctionName": arns[role]}
    body = dict(payload)
    if wait:
        resource += ".waitForTaskToken"
        body["task_token.$"] = "$$.Task.Token"
    params["Payload"] = body
    state: dict[str, Any] = {
        "Type": "Task",
        "Resource": resource,
        "Parameters": params,
        "ResultPath": "$.last",
        "Next": nxt,
        "Retry": [
            {
                "ErrorEquals": [
                    "Lambda.TooManyRequestsException",
                    "Lambda.ServiceException",
                ],
                "IntervalSeconds": 2,
                "MaxAttempts": 3,
                "BackoffRate": 2.0,
            }
        ],
        "Catch": [
            {"ErrorEquals": ANY, "ResultPath": "$.error", "Next": "Failed"}
        ],
    }
    if not wait:
        # a Lambda's return sits under Payload; a callback's output is
        # the result itself. Both end up as $.last.outcome (+ details).
        state["ResultSelector"] = {
            "outcome.$": "$.Payload.outcome",
            "data.$": "$.Payload",
        }
    if wait:
        state["TimeoutSeconds"] = timeout
        # a gate or run that never calls back ends the item cleanly
        state["Catch"].insert(
            0,
            {
                "ErrorEquals": ["States.Timeout"],
                "ResultPath": "$.error",
                "Next": "TimedOut",
            },
        )
    return state


def _keys(stage: str) -> dict[str, Any]:
    """The keys every stage receives: never a body, patch or report."""
    return {
        "stage": stage,
        "item.$": "$.item",
        "round.$": "$.round",
        "attempt.$": "$.attempt",
        "asked.$": "$.asked",
        "drafts.$": "$.drafts",
    }


def _choice(var: str, cases: dict[str, str], default: str) -> dict[str, Any]:
    return {
        "Type": "Choice",
        "Choices": [
            {"Variable": var, "StringEquals": value, "Next": nxt}
            for value, nxt in cases.items()
        ],
        "Default": default,
    }


def _stop(reason: str) -> dict[str, Any]:
    """Name the run stop, then record it."""
    return {
        "Type": "Pass",
        "Result": reason,
        "ResultPath": "$.stop",
        "Next": "Record",
    }


def definition(arns: dict[str, str]) -> dict[str, Any]:
    """The state machine for one work item."""
    missing = [role for role in ROLES if role not in arns]
    if missing:
        raise ValueError(f"no ARN for: {', '.join(missing)}")
    out = "$.last.outcome"
    states: dict[str, Any] = {
        "Start": {
            "Type": "Pass",
            "Parameters": {
                "item.$": "$.item",
                "round": 0,
                "attempt": 1,
                "throttles": 0,
                "asked": 0,
                "drafts": 0,
            },
            "Next": "Intake",
        },
        # §2.2 step 2: accept, needs-info (one round), reject
        "Intake": _task("intake", arns, _keys("intake"), "Triaged"),
        "Triaged": _choice(
            out,
            {
                "accept": "Reserve",
                "needs_info": "AskedBefore",
                "think": "Triage",
                "paused": "Paused",
            },
            "Rejected",
        ),
        # the triage model call: a think run, then intake decides on it
        **_run("Triage", "triage", arns, after="Intake"),
        "AskedBefore": {
            "Type": "Choice",
            "Choices": [
                {
                    "Variable": "$.asked",
                    "NumericGreaterThanEquals": 1,
                    "Next": "Ambiguous",
                }
            ],
            "Default": "CountAsk",
        },
        "CountAsk": {
            "Type": "Pass",
            "Parameters": _carry(asked="States.MathAdd($.asked, 1)"),
            "Next": "WaitInfo",
        },
        "WaitInfo": _task(
            "gate",
            arns,
            {**_keys("needs_info")},
            "Intake",
            wait=True,
            timeout=GATE_TIMEOUT,
        ),
        "Ambiguous": _stop("R-AMBIGUOUS"),
        "Rejected": _stop("rejected"),
        # §2.2 step 3: reserve before anything runs
        "Reserve": _task("ledger", arns, {**_keys("reserve")}, "Reserved"),
        "Reserved": _choice(
            out, {"ok": "Spec", "paused": "Paused"}, "BudgetExceeded"
        ),
        "BudgetExceeded": _stop("budget_exceeded"),
        # §2.2 step 4: spec, then Gate 1
        "Spec": _task("spec", arns, _keys("spec"), "Specced"),
        # the kill switch is checked before the spec's model call
        "Specced": _choice(
            out,
            {"ok": "Gate1", "think": "Draft", "paused": "Paused"},
            "Failed",
        ),
        **_run("Draft", "draft", arns, after="Spec"),
        "Gate1": _task(
            "gate",
            arns,
            _keys("gate1"),
            "Gate1Said",
            wait=True,
            timeout=GATE_TIMEOUT,
        ),
        "Gate1Said": _choice(
            out,
            {
                "approved": "Implement",
                "redraft": "CountDraft",
                "paused": "Paused",
            },
            "Refused",
        ),
        # an issue edit or a re-draft asks the model again, a bounded
        # number of times (each draft is a model call)
        "CountDraft": {
            "Type": "Choice",
            "Choices": [
                {
                    "Variable": "$.drafts",
                    "NumericGreaterThanEquals": MAX_DRAFTS,
                    "Next": "NeedsHuman",
                }
            ],
            "Default": "NextDraft",
        },
        "NextDraft": {
            "Type": "Pass",
            "Parameters": _carry(drafts="States.MathAdd($.drafts, 1)"),
            "Next": "Spec",
        },
        "Refused": _stop("refused_at_gate1"),
        # §2.2 steps 5–6: implement as an Actions run
        **_run("Implement", "implement", arns, after="Implemented"),
        "Implemented": _choice(
            out,
            {
                "ok": "Verify",
                "throttled": "TooManyThrottles",
                "paused": "Paused",
            },
            "ImplementStopped",
        ),
        "TooManyThrottles": {
            "Type": "Choice",
            "Choices": [
                {
                    "Variable": "$.throttles",
                    "NumericGreaterThanEquals": MAX_THROTTLES,
                    "Next": "NeedsHuman",
                }
            ],
            "Default": "CountThrottle",
        },
        "CountThrottle": {
            "Type": "Pass",
            "Parameters": _carry(
                throttles="States.MathAdd($.throttles, 1)",
                attempt="States.MathAdd($.attempt, 1)",
                wait="$.last.data.wait_seconds",
            ),
            "Next": "WaitForReset",
        },
        # the reset time from the error, plus jitter, set by dispatch
        "WaitForReset": {
            "Type": "Wait",
            "SecondsPath": "$.wait",
            "Next": "Implement",
        },
        # budget_exceeded, monthly_budget and the like end the item
        "ImplementStopped": {
            "Type": "Pass",
            "ResultPath": "$.stop",
            "InputPath": "$.last.outcome",
            "Next": "Record",
        },
        # §2.2 step 7: offline verify with holdouts
        # (the verify run also runs the tool-less review job, §2.1)
        **_run("Verify", "verify", arns, after="Verified"),
        # a rework costs a round; a protected or unsafe path in the diff
        # is refused outright (§3: high risk, also judged from the diff)
        "Verified": _choice(
            out,
            {
                "pass": "Review",
                "refused": "HighRisk",
                "paused": "Paused",
            },
            "AnotherRound",
        ),
        # §2.2 step 8: decide on the review the verify run returned
        "Review": _task("review", arns, _keys("review"), "Reviewed"),
        "Reviewed": _choice(
            out,
            {
                "pass": "Publish",
                "blocking": "AnotherRound",
                "paused": "Paused",
            },
            "NeedsHuman",
        ),
        "AnotherRound": {
            "Type": "Choice",
            "Choices": [
                {
                    "Variable": "$.round",
                    "NumericGreaterThanEquals": MAX_ROUNDS,
                    "Next": "CiRounds",
                }
            ],
            "Default": "CountRound",
        },
        "CountRound": {
            "Type": "Pass",
            "Parameters": _carry(
                round="States.MathAdd($.round, 1)",
                attempt="States.MathAdd($.attempt, 1)",
            ),
            "Next": "Implement",
        },
        "CiRounds": _stop("ci_rounds"),
        # §2.2 step 9: push, tree check, draft PR, then repo CI
        "Publish": _task("publish", arns, _keys("publish"), "Published"),
        "Published": _choice(
            out, {"ok": "CiWait", "paused": "Paused"}, "NeedsHuman"
        ),
        "CiWait": _task(
            "gate", arns, _keys("ci"), "CiSaid", wait=True, timeout=CI_TIMEOUT
        ),
        "CiSaid": _choice(
            out, {"green": "AutoOrGate", "paused": "Paused"}, "AnotherRound"
        ),
        # §2.2 step 10: auto-merge only for earned docs; else Gate 2
        "AutoOrGate": _task("merge", arns, _keys("route"), "Routed"),
        # route re-checks the tree and heads before asking anyone:
        # a moved base verifies again; a mismatch goes to a person
        "Routed": _choice(
            out,
            {
                "auto": "Merge",
                "gate2": "Gate2",
                "base_moved": "ReverifyRound",
                "needs_human": "NeedsHuman",
                "paused": "Paused",
            },
            "NeedsHuman",
        ),
        "Gate2": _task(
            "gate",
            arns,
            _keys("gate2"),
            "Gate2Said",
            wait=True,
            timeout=GATE_TIMEOUT,
        ),
        "Gate2Said": _choice(
            out,
            # a new push voids the approval: verify the new head, as a
            # round, so pushes can't loop forever
            {
                "approved": "Merge",
                "new_push": "ReverifyRound",
                "paused": "Paused",
            },
            "Refused2",
        ),
        "Refused2": _stop("refused_at_gate2"),
        # §2.2 step 11: merge the verified head, or verify again
        "Merge": _task("merge", arns, _keys("merge"), "Merged"),
        "Merged": _choice(
            out,
            {
                "merged": "Done",
                "base_moved": "ReverifyRound",
                "paused": "Paused",
            },
            "NeedsHuman",
        ),
        # BL-4: a base that moved after verify means verify again, as a
        # round; never merge a tree nobody verified
        "ReverifyRound": {
            "Type": "Choice",
            "Choices": [
                {
                    "Variable": "$.round",
                    "NumericGreaterThanEquals": MAX_ROUNDS,
                    "Next": "CiRounds",
                }
            ],
            "Default": "CountReverify",
        },
        "CountReverify": {
            "Type": "Pass",
            "Parameters": _carry(round="States.MathAdd($.round, 1)"),
            "Next": "Verify",
        },
        "HighRisk": _stop("R-HIGH-RISK"),
        "Done": _stop("merged"),
        "NeedsHuman": _stop("needs_human"),
        "Paused": _stop("paused"),
        "TimedOut": _stop("approval_timeout"),
        # an Actions run that never called back (the job stops at 35 min)
        "RunLost": _stop("failed"),
        "Failed": _stop("failed"),
        "Record": {
            "Type": "Task",
            "Resource": "arn:aws:states:::lambda:invoke",
            "Parameters": {
                "FunctionName": arns["record"],
                "Payload": {
                    "stage": "record",
                    "item.$": "$.item",
                    "stop.$": "$.stop",
                },
            },
            "ResultPath": None,
            "Retry": [
                {
                    "ErrorEquals": ANY,
                    "IntervalSeconds": 5,
                    "MaxAttempts": 5,
                    "BackoffRate": 2.0,
                }
            ],
            "Next": "End",
        },
        "End": {"Type": "Succeed"},
    }
    return {
        "Comment": "Changeworks: one work item, issue to merge",
        "StartAt": "Start",
        "TimeoutSeconds": 30 * 24 * 3600,
        "States": states,
    }


def _run(
    name: str, stage: str, arns: dict[str, str], *, after: str
) -> dict[str, Any]:
    """An Actions run (or API call) and the `store` that follows it.

    `<name>` dispatches with a task token and sleeps; `Store<name>`
    writes the callback to `RUN#` and leaves only its outcome in the
    state. A run that never calls back ends the item as `failed`.
    """
    wait = _task(
        "dispatch",
        arns,
        _keys(stage),
        f"Store{name}",
        wait=True,
        timeout=RUN_TIMEOUT,
    )
    wait["Catch"][0]["Next"] = "RunLost"
    store = _task(
        "store",
        arns,
        {**_keys(stage), "callback.$": "$.last"},
        after,
    )
    return {name: wait, f"Store{name}": store}


def _carry(**changes: str) -> dict[str, Any]:
    """Keep the counters, applying `changes` (intrinsics or paths)."""
    keep = {
        "item": "$.item",
        "round": "$.round",
        "attempt": "$.attempt",
        "throttles": "$.throttles",
        "asked": "$.asked",
        "drafts": "$.drafts",
    }
    keep.update(changes)
    return {f"{key}.$": value for key, value in keep.items()}
