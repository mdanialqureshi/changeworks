"""The state machine keeps DESIGN §2.2's rules, checked without AWS."""

import json
from collections import deque

import pytest

from changeworks.pipeline.asl import (
    GATE_TIMEOUT,
    MAX_DRAFTS,
    MAX_ROUNDS,
    ROLES,
    RUN_TIMEOUT,
    definition,
)

ARNS = {
    role: f"arn:aws:lambda:us-east-1:111111111111:function:{role}"
    for role in ROLES
}
D = definition(ARNS)
S = D["States"]


def targets(state: dict) -> list[str]:
    """Every state this one can move to."""
    out = []
    if "Next" in state:
        out.append(state["Next"])
    out += [c["Next"] for c in state.get("Choices", [])]
    if "Default" in state:
        out.append(state["Default"])
    out += [c["Next"] for c in state.get("Catch", [])]
    return out


def reachable(start: str, *, avoid: set[str] = frozenset()) -> set[str]:
    seen, todo = {start}, deque([start])
    while todo:
        for nxt in targets(S[todo.popleft()]):
            if nxt not in seen and nxt not in avoid:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def test_it_is_plain_json_with_no_missing_arn():
    json.dumps(D)
    with pytest.raises(ValueError, match="no ARN for: record"):
        definition({k: v for k, v in ARNS.items() if k != "record"})


def test_every_target_exists_and_every_state_is_reachable():
    for name, state in S.items():
        for nxt in targets(state):
            assert nxt in S, f"{name} -> {nxt}"
    assert reachable(D["StartAt"]) == set(S)


def test_every_path_ends_in_record_then_succeeds():
    ends = [n for n, s in S.items() if s["Type"] in ("Succeed", "Fail")]
    assert ends == ["End"]
    assert S["Record"]["Next"] == "End"
    # everything except Record and End can still reach Record
    for name in set(S) - {"Record", "End"}:
        assert "Record" in reachable(name), name


def test_every_waiting_task_has_a_timeout_and_catches_it():
    waits = {
        n: s
        for n, s in S.items()
        if s["Type"] == "Task" and s["Resource"].endswith(".waitForTaskToken")
    }
    assert {
        "Gate1",
        "Gate2",
        "Triage",
        "Draft",
        "Implement",
        "Verify",
        "CiWait",
        "WaitInfo",
    } <= set(waits)
    for name, state in waits.items():
        assert state["TimeoutSeconds"] > 0, name
        assert state["Catch"][0]["ErrorEquals"] == ["States.Timeout"]
        assert (
            state["Parameters"]["Payload"]["task_token.$"] == "$$.Task.Token"
        )
    assert S["Gate1"]["TimeoutSeconds"] == GATE_TIMEOUT
    assert S["Gate2"]["TimeoutSeconds"] == GATE_TIMEOUT
    assert S["Implement"]["TimeoutSeconds"] == RUN_TIMEOUT > 35 * 60
    # the review decision reads stored output: it never waits
    assert "Review" not in waits


RUNS = ("Triage", "Draft", "Implement", "Verify")


def test_every_run_is_stored_at_once_and_a_lost_run_fails():
    for run in RUNS:
        wait = S[run]
        assert wait["Parameters"]["FunctionName"] == ARNS["dispatch"]
        assert wait["Next"] == f"Store{run}"
        assert wait["Catch"][0]["Next"] == "RunLost"
        store = S[f"Store{run}"]
        assert store["Parameters"]["FunctionName"] == ARNS["store"]
        assert store["Parameters"]["Payload"]["callback.$"] == "$.last"
        # the stored result replaces the callback in the state
        assert store["ResultPath"] == "$.last"
        assert set(store["ResultSelector"]) == {"outcome.$", "data.$"}
    assert S["StoreTriage"]["Next"] == "Intake"
    assert S["StoreDraft"]["Next"] == "Spec"
    assert S["RunLost"]["Result"] == "failed"
    # only a store step ever sees a callback
    for name, state in S.items():
        payload = state.get("Parameters", {}).get("Payload", {})
        if "callback.$" in payload:
            assert name.startswith("Store"), name


def test_model_stages_think_then_decide():
    triaged = {c["StringEquals"]: c["Next"] for c in S["Triaged"]["Choices"]}
    assert triaged["think"] == "Triage"
    assert S["Triage"]["Parameters"]["Payload"]["stage"] == "triage"
    assert S["Draft"]["Parameters"]["Payload"]["stage"] == "draft"


def test_redrafts_are_bounded():
    gate1 = {c["StringEquals"]: c["Next"] for c in S["Gate1Said"]["Choices"]}
    assert gate1["redraft"] == "CountDraft"
    choice = S["CountDraft"]["Choices"][0]
    assert choice["Variable"] == "$.drafts"
    assert choice["NumericGreaterThanEquals"] == MAX_DRAFTS
    assert choice["Next"] == "NeedsHuman"
    assert S["NextDraft"]["Next"] == "Spec"


def test_the_state_carries_keys_never_bodies():
    banned = ("patch", "body", "report", "evidence", "holdout", "diff")
    text = json.dumps(D)
    for word in banned:
        assert f'"{word}' not in text, word


def test_throttled_waits_then_reruns_implement_never_fails():
    assert S["Implemented"]["Choices"][1] == {
        "Variable": "$.last.outcome",
        "StringEquals": "throttled",
        "Next": "TooManyThrottles",
    }
    assert S["CountThrottle"]["Next"] == "WaitForReset"
    assert S["WaitForReset"] == {
        "Type": "Wait",
        "SecondsPath": "$.wait",
        "Next": "Implement",
    }
    params = S["CountThrottle"]["Parameters"]
    assert params["attempt.$"] == "States.MathAdd($.attempt, 1)"


def test_rounds_are_bounded():
    for gate in ("AnotherRound", "ReverifyRound"):
        choice = S[gate]["Choices"][0]
        assert choice["NumericGreaterThanEquals"] == MAX_ROUNDS == 2
        assert choice["Next"] == "CiRounds"
    assert S["CountRound"]["Next"] == "Implement"


def test_a_moved_base_verifies_again_and_never_merges():
    merged = {c["StringEquals"]: c["Next"] for c in S["Merged"]["Choices"]}
    assert merged["base_moved"] == "ReverifyRound"
    assert S["CountReverify"]["Next"] == "Verify"


def test_merge_only_after_the_tree_check_and_a_gate_or_earned_route():
    # with Publish removed, Merge can't be reached at all
    assert "Merge" not in reachable("Start", avoid={"Publish"})
    # with both Gate 2 and the auto route removed, likewise
    assert "Merge" not in reachable("Start", avoid={"Gate2", "Routed"})
    routed = {c["StringEquals"]: c["Next"] for c in S["Routed"]["Choices"]}
    assert routed == {
        "auto": "Merge",
        "gate2": "Gate2",
        "base_moved": "ReverifyRound",
        "needs_human": "NeedsHuman",
        "paused": "Paused",
    }
    # an unknown outcome never merges and never asks: a person looks
    assert S["Routed"]["Default"] == "NeedsHuman"


def test_a_paused_spec_stops_as_paused_before_gate_one():
    specced = {c["StringEquals"]: c["Next"] for c in S["Specced"]["Choices"]}
    assert specced == {"ok": "Gate1", "think": "Draft", "paused": "Paused"}
    assert S["Spec"]["Next"] == "Specced"


def test_implement_needs_gate_one():
    assert "Implement" not in reachable("Start", avoid={"Gate1"})


def test_needs_info_asks_once_then_refuses_as_ambiguous():
    assert S["AskedBefore"]["Choices"][0]["Next"] == "Ambiguous"
    assert S["Ambiguous"]["Result"] == "R-AMBIGUOUS"
    assert S["WaitInfo"]["Next"] == "Intake"


def test_every_stage_answer_can_pause():
    # a stage or gate that answers `paused` stops the item as paused,
    # never as needs_human, refused or another round
    for name in (
        "Triaged",
        "Reserved",
        "Specced",
        "Gate1Said",
        "Implemented",
        "Verified",
        "Reviewed",
        "Published",
        "CiSaid",
        "Routed",
        "Gate2Said",
        "Merged",
    ):
        nexts = {c["StringEquals"]: c["Next"] for c in S[name]["Choices"]}
        assert nexts.get("paused") == "Paused", name


def test_a_new_push_at_gate_two_costs_a_round():
    gate2 = {c["StringEquals"]: c["Next"] for c in S["Gate2Said"]["Choices"]}
    assert gate2["new_push"] == "ReverifyRound"
    assert S["CountReverify"]["Next"] == "Verify"


def test_a_refused_diff_stops_high_risk_without_another_round():
    verified = {c["StringEquals"]: c["Next"] for c in S["Verified"]["Choices"]}
    assert verified["refused"] == "HighRisk"
    assert S["HighRisk"]["Result"] == "R-HIGH-RISK"
    assert S["Verified"]["Default"] == "AnotherRound"
