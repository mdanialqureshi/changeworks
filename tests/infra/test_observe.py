"""CDK assertions for the dashboard and alarms (DESIGN §2.7, §2.6).

Also checks that observability stays inside CloudWatch's always-free
allowance (aws.amazon.com/cloudwatch/pricing, read 25 Nov 2026).
"""

import json
from typing import Any

import pytest
from aws_cdk.assertions import Template

from changeworks.lambdas.common import METRICS
from changeworks.lambdas.monitor import APPROVAL_GATES, APPROVAL_STALE
from changeworks.pipeline.asl import ROLES
from infra.stack import (
    DASHBOARD,
    FREE_ALARM_METRICS,
    FREE_CUSTOM_METRICS,
    FREE_DASHBOARD_METRICS,
    FREE_DASHBOARDS,
    FUNCTION_PREFIX,
    MACHINE_NAME,
    WARN_TOPIC,
)
from tests.infra.test_stack import of_type, statements_by_function, synth

ACCOUNT = "111111111111"
REGION = "us-east-1"
DAY = 86400

#: alarm name -> (namespace, metric, statistic, period, threshold)
ALARMS = {
    "changeworks-daily-list-cost": (
        "Changeworks",
        "ListCostUsd",
        "Sum",
        DAY,
        1,
    ),
    "changeworks-failed": ("Changeworks", "Failed", "Sum", DAY, 0),
    "changeworks-throttled": ("Changeworks", "Throttled", "Sum", DAY, 6),
    "changeworks-approvals-waiting": (
        "Changeworks",
        "ApprovalsWaiting",
        "Maximum",
        DAY,
        0,
    ),
    "changeworks-autonomy-revoked": (
        "Changeworks",
        "AutonomyRevoked",
        "Sum",
        DAY,
        0,
    ),
    "changeworks-breaker-fired": ("AWS/Lambda", "Invocations", "Sum", 300, 0),
}

#: what the escape monitor sends only when non-zero (common.METRICS' tail)
SPARSE = ("ApprovalsWaiting", "AutonomyRevoked")


@pytest.fixture(scope="module")
def main(t) -> dict:
    return t.to_json()["Resources"]


@pytest.fixture(scope="module")
def guard(g) -> dict:
    return g.to_json()["Resources"]


@pytest.fixture(scope="module")
def t() -> Template:
    return synth()


@pytest.fixture(scope="module")
def g() -> Template:
    from tests.infra.test_stack import synth_guard

    return synth_guard()


def resolve(value: Any) -> str:
    """A template string with every token as a readable placeholder."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if "Fn::Join" in value:
        sep, parts = value["Fn::Join"]
        return sep.join(resolve(p) for p in parts)
    if "Ref" in value:
        return f"<Ref:{value['Ref']}>"
    if "Fn::GetAtt" in value:
        return f"<GetAtt:{'.'.join(value['Fn::GetAtt'])}>"
    raise AssertionError(f"unexpected token {value}")


def refs(value: Any) -> set[str]:
    """Every logical ID or pseudo parameter ``value`` refers to."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            if key == "Ref":
                found.add(inner)
            elif key == "Fn::GetAtt":
                found.add(inner[0])
            elif key in ("Fn::ImportValue", "Fn::GetStackOutput"):
                found.add(f"!{key}")
            else:
                found |= refs(inner)
    elif isinstance(value, list):
        for inner in value:
            found |= refs(inner)
    return found


def dashboard_metrics(dashboard: dict) -> set[tuple[str, ...]]:
    """Distinct (namespace, name, dimension name, value, ...) in a body."""
    body = json.loads(resolve(dashboard["Properties"]["DashboardBody"]))
    found = set()
    for widget in body["widgets"]:
        for metric in widget.get("properties", {}).get("metrics", []):
            assert "." not in metric, "no repeat shorthand expected"
            found.add(tuple(p for p in metric if not isinstance(p, dict)))
    return found


def alarms_by_name(*templates: dict) -> dict[str, dict]:
    found = {}
    for resources in templates:
        for alarm in of_type(resources, "AWS::CloudWatch::Alarm").values():
            found[alarm["Properties"]["AlarmName"]] = alarm["Properties"]
    return found


# --- the dashboard -------------------------------------------------------------


def test_one_dashboard_named_changeworks(main, guard):
    dashboards = of_type(main, "AWS::CloudWatch::Dashboard")
    assert [d["Properties"]["DashboardName"] for d in dashboards.values()] == [
        DASHBOARD
    ]
    assert DASHBOARD == "changeworks"
    assert not of_type(guard, "AWS::CloudWatch::Dashboard")


def test_dashboard_shows_every_emf_metric(main):
    (dashboard,) = of_type(main, "AWS::CloudWatch::Dashboard").values()
    metrics = dashboard_metrics(dashboard)
    emf = {m[1] for m in metrics if m[0] == "Changeworks"}
    assert emf == set(METRICS)
    # the EMF metrics have no dimensions (§2.7)
    assert all(len(m) == 2 for m in metrics if m[0] == "Changeworks")


def test_dashboard_shows_executions_and_lambda_errors(main):
    (dashboard,) = of_type(main, "AWS::CloudWatch::Dashboard").values()
    metrics = dashboard_metrics(dashboard)
    (machine_id,) = of_type(main, "AWS::StepFunctions::StateMachine")
    states = {
        m[1]
        for m in metrics
        if m[0] == "AWS/States"
        and m[2:] == ("StateMachineArn", f"<Ref:{machine_id}>")
    }
    assert states == {
        "ExecutionsStarted",
        "ExecutionsSucceeded",
        "ExecutionsFailed",
        "ExecutionsTimedOut",
    }
    name_of = {
        f"<Ref:{lid}>": fn["Properties"]["FunctionName"]
        for lid, fn in of_type(main, "AWS::Lambda::Function").items()
        if "FunctionName" in fn["Properties"]
    }
    errors = {
        name_of.get(m[3], m[3])
        for m in metrics
        if m[:3] == ("AWS/Lambda", "Errors", "FunctionName")
    }
    expected = {
        f"{FUNCTION_PREFIX}{role}"
        for role in (*ROLES, "ingress", "holdout", "monitor", "breaker")
    }
    assert errors == expected
    assert (
        "AWS/Lambda",
        "Invocations",
        "FunctionName",
        f"{FUNCTION_PREFIX}breaker",
    ) in metrics


def test_dashboard_lists_every_alarm(main, guard):
    (dashboard,) = of_type(main, "AWS::CloudWatch::Dashboard").values()
    body = json.loads(resolve(dashboard["Properties"]["DashboardBody"]))
    (status,) = [w for w in body["widgets"] if w["type"] == "alarm"]
    # this stack's alarms by reference; the guard's by its fixed name
    assert set(status["properties"]["alarms"]) == {
        *(
            f"<GetAtt:{lid}.Arn>"
            for lid in of_type(main, "AWS::CloudWatch::Alarm")
        ),
        (
            f"arn:<Ref:AWS::Partition>:cloudwatch:{REGION}:{ACCOUNT}:alarm:"
            "changeworks-breaker-fired"
        ),
    }
    assert set(alarms_by_name(guard)) == {"changeworks-breaker-fired"}


# --- the alarms ----------------------------------------------------------------


def test_the_six_alarms_and_where_they_live(main, guard):
    assert set(alarms_by_name(main)) == set(ALARMS) - {
        "changeworks-breaker-fired"
    }
    assert set(alarms_by_name(guard)) == {"changeworks-breaker-fired"}


def test_each_alarm_has_its_metric_threshold_and_period(main, guard):
    for name, props in alarms_by_name(main, guard).items():
        namespace, metric, stat, period, threshold = ALARMS[name]
        # the metric is listed directly: no metric math, no query
        assert "Metrics" not in props, name
        assert props["Namespace"] == namespace, name
        assert props["MetricName"] == metric, name
        assert props["Statistic"] == stat, name
        assert props["Period"] == period, name
        assert props["Threshold"] == threshold, name
        assert props["ComparisonOperator"] == "GreaterThanThreshold", name
        assert props["EvaluationPeriods"] == 1, name
        assert props["DatapointsToAlarm"] == 1, name
        # an idle account has no data, and stays quiet
        assert props["TreatMissingData"] == "notBreaching", name
        assert props.get("Dimensions", []) == [] or namespace != "Changeworks"
        assert props["AlarmDescription"], name


def test_breaker_alarm_watches_the_breaker(guard):
    props = alarms_by_name(guard)["changeworks-breaker-fired"]
    (dimension,) = props["Dimensions"]
    assert dimension["Name"] == "FunctionName"
    breaker = guard[dimension["Value"]["Ref"]]
    assert breaker["Type"] == "AWS::Lambda::Function"
    assert breaker["Properties"]["FunctionName"] == f"{FUNCTION_PREFIX}breaker"


def test_daily_list_cost_threshold_comes_from_context():
    res = synth(alarm_daily_list_usd="2.5").to_json()["Resources"]
    props = alarms_by_name(res)["changeworks-daily-list-cost"]
    assert props["Threshold"] == 2.5
    (dashboard,) = of_type(res, "AWS::CloudWatch::Dashboard").values()
    assert '"value":2.5' in resolve(dashboard["Properties"]["DashboardBody"])


@pytest.mark.parametrize("bad", ["0", "-1", "lots", "inf", "nan"])
def test_a_bad_daily_list_cost_threshold_is_refused(bad):
    with pytest.raises(ValueError, match="alarm_daily_list_usd"):
        synth(alarm_daily_list_usd=bad)


def test_approvals_alarm_matches_the_monitor():
    # the monitor reports Gate 1 and Gate 2 waits older than 3 days
    assert APPROVAL_GATES == ("gate1", "gate2")
    assert APPROVAL_STALE.days == 3


# --- no reference crosses the stacks -------------------------------------------


def test_every_alarm_publishes_only_to_the_warn_topic(main, guard):
    for props in alarms_by_name(main, guard).values():
        assert len(props["AlarmActions"]) == 1
        assert "OKActions" not in props
        assert "InsufficientDataActions" not in props
    (topic_id,) = [
        lid
        for lid, topic in of_type(guard, "AWS::SNS::Topic").items()
        if topic["Properties"].get("TopicName") == WARN_TOPIC
    ]
    (action,) = alarms_by_name(guard)["changeworks-breaker-fired"][
        "AlarmActions"
    ]
    assert action == {"Ref": topic_id}  # same stack


def test_no_alarm_action_crosses_stacks_by_reference(main):
    for name, props in alarms_by_name(main).items():
        for action in props["AlarmActions"]:
            # only pseudo parameters: never a resource, import or output
            assert {r for r in refs(action) if not r.startswith("AWS::")} == (
                set()
            ), name
            assert resolve(action) == (
                f"arn:<Ref:AWS::Partition>:sns:{REGION}:{ACCOUNT}:{WARN_TOPIC}"
            ), name


def test_main_stack_names_the_warn_topic_without_an_account_too():
    # app.py gives no account: the ARN is built from pseudo parameters
    import aws_cdk as cdk
    from aws_cdk import aws_lambda as lambda_

    from infra.stack import ChangeworksStack
    from tests.infra.test_stack import SRC

    app = cdk.App()
    stack = ChangeworksStack(
        app,
        "N",
        code=lambda_.Code.from_asset(str(SRC)),
        env=cdk.Environment(region=REGION),
    )
    res = Template.from_stack(stack).to_json()["Resources"]
    for props in alarms_by_name(res).values():
        (action,) = props["AlarmActions"]
        assert refs(action) <= {"AWS::Partition", "AWS::AccountId"}
        assert resolve(action).endswith(f":<Ref:AWS::AccountId>:{WARN_TOPIC}")


def test_warn_topic_takes_only_this_accounts_changeworks_alarms(guard):
    (policy,) = [
        p
        for p in of_type(guard, "AWS::SNS::TopicPolicy").values()
        if any(
            s["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
            for s in p["Properties"]["PolicyDocument"]["Statement"]
        )
    ]
    (topic_ref,) = policy["Properties"]["Topics"]
    assert guard[topic_ref["Ref"]]["Properties"]["TopicName"] == WARN_TOPIC
    (st,) = [
        s
        for s in policy["Properties"]["PolicyDocument"]["Statement"]
        if s["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
    ]
    assert st["Action"] == "sns:Publish"
    assert st["Condition"]["StringEquals"] == {"aws:SourceAccount": ACCOUNT}
    assert resolve(st["Condition"]["ArnLike"]["aws:SourceArn"]) == (
        f"arn:<Ref:AWS::Partition>:cloudwatch:{REGION}:{ACCOUNT}:alarm:"
        "changeworks-*"
    )
    # every alarm's name fits that pattern
    assert all(name.startswith("changeworks-") for name in ALARMS)


def test_the_breaker_topic_takes_no_alarms(guard):
    for policy in of_type(guard, "AWS::SNS::TopicPolicy").values():
        (topic_ref,) = policy["Properties"]["Topics"]
        if guard[topic_ref["Ref"]]["Properties"]["TopicName"] == WARN_TOPIC:
            continue
        principals = {
            s["Principal"]["Service"]
            for s in policy["Properties"]["PolicyDocument"]["Statement"]
        }
        assert principals == {"budgets.amazonaws.com"}


def test_monitor_lists_running_executions_of_the_machine(main):
    by_fn = statements_by_function(main)
    listing = [
        s for s in by_fn["monitor"] if s["Action"] == "states:ListExecutions"
    ]
    (st,) = listing
    assert resolve(st["Resource"]).endswith(f":stateMachine:{MACHINE_NAME}")
    # it may only read: nothing in the monitor's grants stops or starts one
    actions = json.dumps([s["Action"] for s in by_fn["monitor"]])
    for verb in ("StopExecution", "StartExecution", "SendTask"):
        assert verb not in actions
    (monitor,) = [
        fn
        for fn in of_type(main, "AWS::Lambda::Function").values()
        if fn["Properties"].get("FunctionName") == f"{FUNCTION_PREFIX}monitor"
    ]
    env = monitor["Properties"]["Environment"]["Variables"]
    assert resolve(env["STATE_MACHINE"]).endswith(
        f":stateMachine:{MACHINE_NAME}"
    )


# --- the always-free allowance ---------------------------------------------------


def test_free_limits_are_the_ones_read_on_the_pricing_page():
    assert (FREE_ALARM_METRICS, FREE_DASHBOARDS, FREE_DASHBOARD_METRICS) == (
        10,
        3,
        50,
    )
    assert FREE_CUSTOM_METRICS == 10


def test_alarms_and_dashboards_stay_inside_the_free_allowance(main, guard):
    alarms = alarms_by_name(main, guard)
    # one metric per alarm, standard resolution (period >= 60 s), listed
    # directly: each counts once against the 10 free alarm metrics
    for name, props in alarms.items():
        assert "Metrics" not in props and props["Period"] >= 60, name
    assert len(alarms) == 6
    assert len(alarms) <= FREE_ALARM_METRICS
    dashboards = [
        *of_type(main, "AWS::CloudWatch::Dashboard").values(),
        *of_type(guard, "AWS::CloudWatch::Dashboard").values(),
    ]
    assert len(dashboards) == 1
    assert len(dashboards) <= FREE_DASHBOARDS
    for dashboard in dashboards:
        count = len(dashboard_metrics(dashboard))
        assert count == 31
        assert count <= FREE_DASHBOARD_METRICS


def test_custom_metrics_stay_inside_the_free_metric_hours():
    # Custom metrics bill by the metric-hour (10 free metric-months, about
    # 7,300 metric-hours). The ten §2.7 metrics fit even if each were sent
    # in every hour of the month. The monitor's two are sent at most once a
    # day and only when non-zero (tests/lambdas/test_escape_monitor.py):
    # at most 62 metric-hours a month, and only on a day something is
    # wrong. Only a month with a run in every single hour would pass the
    # allowance, by those 62 hours (under $0.03 at list price).
    assert tuple(METRICS)[10:] == SPARSE
    assert len(METRICS) - len(SPARSE) <= FREE_CUSTOM_METRICS
