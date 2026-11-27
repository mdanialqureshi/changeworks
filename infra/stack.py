"""The Changeworks control plane as two CDK stacks (DESIGN §2.1, §2.6).

`ChangeworksGuard` holds the Budget, its SNS topics, the breaker and the
"breaker fired" alarm. It is deployed first and alone (owner step B, §8),
so the $1 and $5 alerts exist before anything that could cost money.
`Changeworks` holds the rest in four groups: the constructs `State`,
`Pipeline`, `Guard` and `Observe` (the dashboard and the other alarms,
§2.7).

DESIGN §2.8 sketches core, pipeline and observe stacks. They are not
split further, and the two stacks share no CloudFormation references:
the breaker finds the ingress function, the pause parameter and the state
machine by their fixed names, and the alarms in `Changeworks` find the
warn topic by its fixed name (`changeworks-warn`). So either stack
deploys or destroys on its own, in any order.

Observability stays inside CloudWatch's always-free allowance (the
pricing page, read 25 Nov 2026): 10 standard-resolution alarm metrics
(six used: one alarm per metric, no metric math), 3 dashboards of up
to 50 metrics (one used, 31 metrics) and 10 custom metrics, billed by
the metric-hour (the ten EMF metrics of §2.7, sent only when something
happens, plus two the escape monitor sends only when non-zero). A test
counts them.

What the stack holds and what it never holds:
- no VPC, NAT, ECR, Fargate or S3 (Route A; §2.1 "Dropped");
- every resource is destroyed with the stack (RemovalPolicy.DESTROY);
- the only public endpoints are two Lambda function URLs, each capped by
  reserved concurrency (ingress 5, holdout-fetch 2);
- only holdout-fetch can read `HOLDOUT#` rows: every other function is
  denied reads of that prefix and table scans, so the holdout tests
  reach a job only through a single-use nonce;
- secrets are SSM SecureStrings the owner writes with a script; the stack
  only names them and grants read to the functions that need them;
- the GitHub callback role trusts exact `sub` strings only (MJ-1), and may
  call only SendTaskSuccess and SendTaskFailure.

Context the stack reads (`cdk.json` or `-c key=value`):
- `oidc_subjects`: the exact rendered `sub` claims, one per installed
  repo, read from GitHub in M0b (`scripts/subject.py`). Without them the
  stack deploys with no callback role: nothing on GitHub can call back.
- `alert_email`: optional (guard stack); gets both budget alerts by
  email as well as the breaker, and every alarm (they publish to the
  warn topic).
- `alarm_daily_list_usd`: the daily list-price cost above which the
  `changeworks-daily-list-cost` alarm fires; default 1 (USD).
"""

import json
from typing import Any

from aws_cdk import (
    ArnFormat,
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import (
    aws_budgets as budgets,
)
from aws_cdk import (
    aws_cloudwatch as cw,
)
from aws_cdk import (
    aws_cloudwatch_actions as cw_actions,
)
from aws_cdk import (
    aws_dynamodb as dynamodb,
)
from aws_cdk import (
    aws_events as events,
)
from aws_cdk import (
    aws_events_targets as targets,
)
from aws_cdk import (
    aws_iam as iam,
)
from aws_cdk import (
    aws_lambda as lambda_,
)
from aws_cdk import (
    aws_logs as logs,
)
from aws_cdk import (
    aws_sns as sns,
)
from aws_cdk import (
    aws_sns_subscriptions as subs,
)
from aws_cdk import (
    aws_ssm as ssm,
)
from aws_cdk import (
    aws_stepfunctions as sfn,
)
from constructs import Construct

from changeworks.lambdas.common import NAMESPACE
from changeworks.pipeline.asl import ROLES, definition

PREFIX = "/changeworks"
SECRETS = f"{PREFIX}/secret"  # SecureStrings, written by the owner
GITHUB_OIDC = "token.actions.githubusercontent.com"
MACHINE_NAME = "changeworks-item"
FUNCTION_PREFIX = "changeworks-"  # fixed names: the breaker and CLI find
#: functions without cross-stack references
RUNTIME = lambda_.Runtime.PYTHON_3_14
ARCH = lambda_.Architecture.ARM_64

#: Fixed names (§2.7): the alarms in `Changeworks` publish to the warn
#: topic by name, and the CLI finds the dashboard and alarms by name.
BUDGET_NAME = "changeworks-monthly"  # fixed: `changeworks cost` asks by name
WARN_TOPIC = "changeworks-warn"
TRIP_TOPIC = "changeworks-trip"
DASHBOARD = "changeworks"
ALARM_PREFIX = "changeworks-"
DAILY_LIST_USD = 1.0  # default of `alarm_daily_list_usd`

#: CloudWatch's always-free allowance (aws.amazon.com/cloudwatch/pricing,
#: read 25 Nov 2026). Custom metrics are metric-months, billed by the hour.
FREE_ALARM_METRICS = 10  # standard resolution, metrics listed directly
FREE_DASHBOARDS = 3
FREE_DASHBOARD_METRICS = 50  # per dashboard
FREE_CUSTOM_METRICS = 10

#: Which functions may read which secret (§2.4 "Credentials").
SECRET_READERS = {
    "ingress": ("webhook-secret", "app-key"),  # reads sender permission
    "intake": ("app-key",),  # rules and the decision; the model is a run
    "spec": ("app-key",),  # checks and posts the draft a run returned
    "gate": ("app-key",),  # posts the ask, reads approvals
    # starts Actions runs; on the api route it also makes the model call
    "dispatch": ("app-key", "api-key"),
    # store and review read and write the table only: no secret at all
    "publish": ("app-key",),
    "merge": ("app-key",),
    "record": ("app-key",),  # mirrors the final labels
    "monitor": ("app-key",),
}

#: The partition prefix of holdout sets and verify nonces.
HOLDOUT_PREFIX = "HOLDOUT#"

#: Plain parameters the stack creates; the owner may change them.
PARAMETERS = {
    "pause": "false",
    "caps": (
        '{"task_usd": 0.25, "day_usd": 2, "month_usd": 5, '
        '"plan_runs_per_day": 40, "plan_turns": 40, '
        '"plan_minutes": 30}'
    ),
    "approvers": "[]",
    "models": '{"default": "claude-haiku-5-5"}',
}


class State(Construct):
    """The table and the parameters: the factory's memory."""

    def __init__(self, scope: Construct, cid: str) -> None:
        super().__init__(scope, cid)
        self.table = dynamodb.Table(
            self,
            "Table",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            # provisioned 5/5: inside the always-free 25/25
            billing_mode=dynamodb.BillingMode.PROVISIONED,
            read_capacity=5,
            write_capacity=5,
            time_to_live_attribute="ttl",  # DELIVERY# items, 7 days
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.params = {
            name: ssm.StringParameter(
                self,
                f"P-{name}",
                parameter_name=f"{PREFIX}/{name}",
                string_value=value,
            )
            for name, value in PARAMETERS.items()
        }


class Pipeline(Construct):
    """The functions, the state machine and the two function URLs."""

    def __init__(
        self, scope: Construct, cid: str, *, state: State, code: lambda_.Code
    ) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        self.functions: dict[str, lambda_.Function] = {}
        names = list(ROLES) + ["ingress", "holdout", "monitor"]
        for role in names:
            self.functions[role] = self._function(role, code, state)
        fn = self.functions
        fn["ingress"].node.default_child.add_property_override(
            "ReservedConcurrentExecutions", 5
        )
        fn["holdout"].node.default_child.add_property_override(
            "ReservedConcurrentExecutions", 2
        )
        # the item's state machine, from the same definition the tests read.
        # Its name is fixed so its ARN is a plain string: the functions
        # need the ARN and the machine needs theirs, and two references
        # the other way round would be a cycle CloudFormation refuses.
        self.machine_arn = stack.format_arn(
            service="states",
            resource="stateMachine",
            resource_name=MACHINE_NAME,
            arn_format=ArnFormat.COLON_RESOURCE_NAME,
        )
        arns = {role: fn[role].function_arn for role in ROLES}
        self.machine = sfn.StateMachine(
            self,
            "Item",
            state_machine_name=MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_string(
                stack.to_json_string(definition(arns))
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )
        for role in ROLES:
            fn[role].grant_invoke(self.machine)
        fn["ingress"].add_to_role_policy(
            iam.PolicyStatement(
                actions=["states:StartExecution"], resources=[self.machine_arn]
            )
        )
        # SendTaskSuccess/Failure take no resource scope (§2.1 invariant)
        # webhooks and gates resume; dispatch answers its own token on
        # the api route, when paused, and when a dispatch fails
        for role in ("ingress", "gate", "dispatch"):
            fn[role].add_to_role_policy(
                iam.PolicyStatement(
                    actions=[
                        "states:SendTaskSuccess",
                        "states:SendTaskFailure",
                    ],
                    resources=["*"],
                )
            )
        # the escape monitor lists running executions to find approvals
        # waiting more than 3 days (§2.7); it reads, never stops, them
        fn["monitor"].add_to_role_policy(
            iam.PolicyStatement(
                actions=["states:ListExecutions"],
                resources=[self.machine_arn],
            )
        )
        for role in ("ingress", "dispatch", "gate", "monitor"):
            fn[role].add_environment("STATE_MACHINE", self.machine_arn)
        # the two public doors, each capped above
        self.ingress_url = fn["ingress"].add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE
        )
        self.holdout_url = fn["holdout"].add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE
        )

    def _function(
        self, role: str, code: lambda_.Code, state: State
    ) -> lambda_.Function:
        log = logs.LogGroup(
            self,
            f"Logs-{role}",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        function = lambda_.Function(
            self,
            f"Fn-{role}",
            runtime=RUNTIME,
            architecture=ARCH,
            code=code,
            function_name=f"{FUNCTION_PREFIX}{role}",
            handler=f"changeworks.lambdas.{role}.handler",
            timeout=Duration.seconds(60),
            memory_size=256,
            log_group=log,
            environment={"TABLE": state.table.table_name, "PARAMS": PREFIX},
        )
        if role == "holdout":
            # holdout-fetch reads the table and may write only HOLDOUT#
            # rows: it consumes a nonce with a conditional put
            state.table.grant_read_data(function)
            function.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["dynamodb:PutItem"],
                    resources=[state.table.table_arn],
                    conditions={
                        "ForAllValues:StringLike": {
                            "dynamodb:LeadingKeys": [f"{HOLDOUT_PREFIX}*"]
                        }
                    },
                )
            )
        else:
            state.table.grant_read_write_data(function)
            # only holdout-fetch ever reads the holdout tests: every other
            # function is denied reads of HOLDOUT# rows, and scans (a scan
            # has no key to condition on). dispatch may still write its
            # nonce there.
            function.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.DENY,
                    actions=[
                        "dynamodb:GetItem",
                        "dynamodb:BatchGetItem",
                        "dynamodb:Query",
                    ],
                    resources=[state.table.table_arn],
                    conditions={
                        "ForAnyValue:StringLike": {
                            "dynamodb:LeadingKeys": [f"{HOLDOUT_PREFIX}*"]
                        }
                    },
                )
            )
            function.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.DENY,
                    actions=["dynamodb:Scan"],
                    resources=[state.table.table_arn],
                )
            )
        for name in ("pause", "caps", "approvers", "models"):
            state.params[name].grant_read(function)
        stack = Stack.of(self)
        for secret in SECRET_READERS.get(role, ()):
            function.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["ssm:GetParameter"],
                    resources=[
                        stack.format_arn(
                            service="ssm",
                            resource="parameter",
                            resource_name=f"{SECRETS[1:]}/{secret}",
                        )
                    ],
                )
            )
        return function


class Guard(Construct):
    """The escape monitor and the GitHub callback role."""

    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        pipeline: Pipeline,
        subjects: list[str],
    ) -> None:
        super().__init__(scope, cid)
        fn = pipeline.functions
        # §2.1: a daily escape monitor (GitHub disables idle cron jobs)
        events.Rule(
            self,
            "Daily",
            schedule=events.Schedule.cron(minute="17", hour="6"),
            targets=[targets.LambdaFunction(fn["monitor"])],
        )
        # MJ-1: exact-sub trust, SendTaskSuccess/Failure only
        self.callback_role: iam.Role | None = None
        if subjects:
            provider = iam.CfnOIDCProvider(
                self,
                "GitHubOidc",
                url=f"https://{GITHUB_OIDC}",
                client_id_list=["sts.amazonaws.com"],
            )
            self.callback_role = iam.Role(
                self,
                "Callback",
                assumed_by=iam.FederatedPrincipal(
                    provider.attr_arn,
                    conditions={
                        "StringEquals": {
                            f"{GITHUB_OIDC}:aud": "sts.amazonaws.com",
                            f"{GITHUB_OIDC}:sub": subjects,
                        }
                    },
                    assume_role_action="sts:AssumeRoleWithWebIdentity",
                ),
                max_session_duration=Duration.hours(1),
            )
            # these actions take no resource scope (§2.1 invariant): only
            # implement and verify tokens ever leave the table
            self.callback_role.add_to_policy(
                iam.PolicyStatement(
                    actions=[
                        "states:SendTaskSuccess",
                        "states:SendTaskFailure",
                    ],
                    resources=["*"],
                )
            )
            out = CfnOutput(
                self, "CallbackRoleArn", value=self.callback_role.role_arn
            )
            # Keep the documented output name: inside this construct CDK
            # would prefix it (GuardCallbackRoleArn<hash>).
            out.override_logical_id("CallbackRoleArn")


def _alarm(
    scope: Construct,
    cid: str,
    *,
    name: str,
    metric: cw.IMetric,
    threshold: float,
    action: cw.IAlarmAction,
    description: str,
) -> cw.Alarm:
    """One alarm: above ``threshold`` in one period, quiet when idle.

    Missing data is not breaching: the EMF metrics are sent only when
    something happens, so an idle account has no data and no alarm.
    """
    alarm = cw.Alarm(
        scope,
        cid,
        alarm_name=f"{ALARM_PREFIX}{name}",
        alarm_description=description,
        metric=metric,
        threshold=threshold,
        comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
        evaluation_periods=1,
        datapoints_to_alarm=1,
        treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
    )
    alarm.add_alarm_action(action)
    return alarm


def daily_list_usd(value: Any) -> float:
    """The `alarm_daily_list_usd` context value: a positive number."""
    if value is None:
        return DAILY_LIST_USD
    try:
        usd = float(value)
    except TypeError, ValueError:
        usd = 0.0
    if not usd > 0 or usd == float("inf"):
        raise ValueError(
            f"alarm_daily_list_usd must be a positive number of USD: {value!r}"
        )
    return usd


class Observe(Construct):
    """The dashboard and five of the six alarms of §2.7.

    The sixth, "breaker fired", lives in the guard stack beside the
    breaker. Every alarm here publishes to the guard stack's warn topic,
    found by its fixed name: no CloudFormation reference crosses stacks.

    | alarm | metric | statistic, period | fires when |
    |---|---|---|---|
    | daily-list-cost | `ListCostUsd` | Sum, 1 day | > `alarm_daily_list_usd` |
    | failed | `Failed` | Sum, 1 day | > 0 |
    | throttled | `Throttled` | Sum, 1 day | > 6 |
    | approvals-waiting | `ApprovalsWaiting` | Maximum, 1 day | > 0 |
    | autonomy-revoked | `AutonomyRevoked` | Sum, 1 day | > 0 |
    """

    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        pipeline: Pipeline,
        list_usd: float,
    ) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        warn = sns.Topic.from_topic_arn(
            self, "Warn", stack.format_arn(service="sns", resource=WARN_TOPIC)
        )
        action = cw_actions.SnsAction(warn)
        day = Duration.days(1)
        hour = Duration.hours(1)

        def emf(
            name: str, statistic: str = "Sum", *, label: bool = True
        ) -> cw.Metric:
            # an alarm's metric carries no label, so the alarm lists the
            # metric directly (no metric-data query)
            return cw.Metric(
                namespace=NAMESPACE,
                metric_name=name,
                statistic=statistic,
                period=day,
                label=name if label else None,
            )

        specs = (
            (
                "DailyListCost",
                "daily-list-cost",
                emf("ListCostUsd", label=False),
                list_usd,
                (
                    f"List-price cost above ${list_usd:g} in a day (§2.7). "
                    "list_usd is reported, never enforced: check the route "
                    "with `changeworks cost`."
                ),
            ),
            (
                "Failed",
                "failed",
                emf("Failed", label=False),
                0,
                "An item ended failed today (§2.7). Read its RUN# record.",
            ),
            (
                "Throttled",
                "throttled",
                emf("Throttled", label=False),
                6,
                (
                    "More than 6 throttled runs today: plan limits (§2.2 "
                    "step 6). Runs wait and retry; consider pausing."
                ),
            ),
            (
                "ApprovalsWaiting",
                "approvals-waiting",
                emf("ApprovalsWaiting", "Maximum", label=False),
                0,
                (
                    "A Gate 1 or Gate 2 approval has waited more than 3 "
                    "days (escape monitor, daily). It times out at 7 days."
                ),
            ),
            (
                "AutonomyRevoked",
                "autonomy-revoked",
                emf("AutonomyRevoked", label=False),
                0,
                (
                    "A repo lost earned auto-merge (§2.3): an escape, "
                    "readiness below L3, or a new engine, model, prompt or "
                    "route."
                ),
            ),
        )
        self.alarms = [
            _alarm(
                self,
                alarm_id,
                name=name,
                metric=metric,
                threshold=threshold,
                action=action,
                description=description,
            )
            for alarm_id, name, metric, threshold, description in specs
        ]
        breaker_alarm = cw.Alarm.from_alarm_arn(
            self,
            "BreakerFired",
            stack.format_arn(
                service="cloudwatch",
                resource="alarm",
                resource_name=f"{ALARM_PREFIX}breaker-fired",
                arn_format=ArnFormat.COLON_RESOURCE_NAME,
            ),
        )

        fn = pipeline.functions
        machine = pipeline.machine
        breaker = {
            "namespace": "AWS/Lambda",
            "dimensions_map": {"FunctionName": f"{FUNCTION_PREFIX}breaker"},
            "statistic": "Sum",
            "period": hour,
        }
        self.dashboard = cw.Dashboard(
            self,
            "Dashboard",
            dashboard_name=DASHBOARD,
            default_interval=Duration.days(14),
        )
        self.dashboard.add_widgets(
            cw.TextWidget(
                markdown=(
                    "# Changeworks\n"
                    "EMF metrics (namespace `Changeworks`) are daily sums; "
                    "AWS metrics are hourly. Alarms publish to the "
                    f"`{WARN_TOPIC}` topic (DESIGN §2.7)."
                ),
                width=24,
                height=2,
            )
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(
                title="Runs per day",
                left=[
                    emf(name)
                    for name in (
                        "RunsStarted",
                        "Merged",
                        "NeedsHuman",
                        "Failed",
                        "Throttled",
                    )
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="List cost per day (USD)",
                left=[emf("ListCostUsd")],
                left_annotations=[
                    cw.HorizontalAnnotation(value=list_usd, label="alarm")
                ],
                width=6,
            ),
            cw.GraphWidget(
                title="Output tokens per day",
                left=[emf("OutputTokens")],
                width=6,
            ),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(
                title="Cache-read ratio (daily average)",
                left=[emf("CacheReadRatio", "Average")],
                left_y_axis=cw.YAxisProps(min=0, max=1),
                width=6,
            ),
            cw.GraphWidget(
                title="Job minutes per day",
                left=[emf("JobMinutes")],
                width=6,
            ),
            cw.GraphWidget(
                title="Verify failures per day",
                left=[emf("VerifyFailures")],
                width=6,
            ),
            cw.GraphWidget(
                title="Alarm signals",
                left=[
                    emf("ApprovalsWaiting", "Maximum"),
                    emf("AutonomyRevoked"),
                ],
                right=[
                    cw.Metric(
                        metric_name="Invocations",
                        label="breaker invocations",
                        **breaker,
                    )
                ],
                width=6,
            ),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(
                title="Item executions per hour",
                left=[
                    machine.metric_started(period=hour, label="started"),
                    machine.metric_succeeded(period=hour, label="succeeded"),
                    machine.metric_failed(period=hour, label="failed"),
                    machine.metric_timed_out(period=hour, label="timed out"),
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="Lambda errors per hour",
                left=[
                    *(
                        fn[role].metric_errors(period=hour, label=role)
                        for role in sorted(fn)
                    ),
                    cw.Metric(
                        metric_name="Errors", label="breaker", **breaker
                    ),
                ],
                width=12,
            ),
        )
        self.dashboard.add_widgets(
            cw.AlarmStatusWidget(
                title="Alarms",
                alarms=[*self.alarms, breaker_alarm],
                width=24,
            )
        )


def _alert(amount: int, topic_arn: str) -> Any:
    return budgets.CfnBudget.NotificationWithSubscribersProperty(
        notification=budgets.CfnBudget.NotificationProperty(
            comparison_operator="GREATER_THAN",
            notification_type="ACTUAL",
            threshold=amount,
            threshold_type="ABSOLUTE_VALUE",
        ),
        subscribers=[
            budgets.CfnBudget.SubscriberProperty(
                subscription_type="SNS", address=topic_arn
            )
        ],
    )


class GuardStack(Stack):
    """The Budget, its topics and the breaker: deployed first, alone.

    §2.6 row 2 and MJ-3: alerts at $1 and $5 (actual spend), each on its
    own topic. The $1 alert only warns (by email, with `alert_email`).
    The $5 alert reaches the breaker, which sets ingress reserved concurrency to 0,
    sets `pause` and stops open executions. A deny policy alone would not
    stop public function-URL calls or running executions.
    """

    def __init__(
        self, scope: Construct, cid: str, *, code: lambda_.Code, **kwargs: Any
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        alert_email = self.node.try_get_context("alert_email")
        # two topics, so only the $5 alert can trip the breaker: the
        # Budgets message is free text, and parsing it would be fragile
        # The warn topic also takes the alarms (§2.7): its fixed name is
        # how the alarms in the other stack find it.
        warn = self._topic("WarnAlerts", WARN_TOPIC, alarms=f"{ALARM_PREFIX}*")
        trip = self._topic("BreakerAlerts", TRIP_TOPIC)
        log = logs.LogGroup(
            self,
            "Logs-breaker",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        breaker = lambda_.Function(
            self,
            "Breaker",
            function_name=f"{FUNCTION_PREFIX}breaker",
            runtime=RUNTIME,
            architecture=ARCH,
            code=code,
            handler="changeworks.lambdas.breaker.handler",
            timeout=Duration.seconds(30),
            memory_size=256,
            log_group=log,
            environment={
                "INGRESS": f"{FUNCTION_PREFIX}ingress",
                "PAUSE_PARAM": f"{PREFIX}/pause",
                "STATE_MACHINE": self.format_arn(
                    service="states",
                    resource="stateMachine",
                    resource_name=MACHINE_NAME,
                    arn_format=ArnFormat.COLON_RESOURCE_NAME,
                ),
            },
        )
        trip.add_subscription(subs.LambdaSubscription(breaker))
        if alert_email:
            for topic in (warn, trip):
                topic.add_subscription(subs.EmailSubscription(alert_email))
        budgets.CfnBudget(
            self,
            "Budget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name=BUDGET_NAME,
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(
                    amount=5, unit="USD"
                ),
            ),
            notifications_with_subscribers=[
                _alert(1, warn.topic_arn),
                _alert(5, trip.topic_arn),
            ],
        )
        breaker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lambda:PutFunctionConcurrency"],
                resources=[
                    self.format_arn(
                        service="lambda",
                        resource="function",
                        resource_name=f"{FUNCTION_PREFIX}ingress",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )
        breaker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter", "ssm:PutParameter"],
                resources=[
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name=f"{PREFIX[1:]}/pause",
                    )
                ],
            )
        )
        breaker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["states:ListExecutions"],
                resources=[
                    self.format_arn(
                        service="states",
                        resource="stateMachine",
                        resource_name=MACHINE_NAME,
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )
        breaker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["states:StopExecution"],
                resources=[
                    self.format_arn(
                        service="states",
                        resource="execution",
                        resource_name=f"{MACHINE_NAME}:*",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )
        # §2.7 "breaker fired": here, beside the breaker, so it exists
        # from owner step B and needs no name to find either end
        self.breaker_alarm = _alarm(
            self,
            "BreakerFired",
            name="breaker-fired",
            metric=breaker.metric_invocations(
                statistic="Sum", period=Duration.minutes(5)
            ),
            threshold=0,
            action=cw_actions.SnsAction(warn),
            description=(
                "The breaker ran: the $5 Budgets alert fired, ingress is "
                "capped at 0, pause is set and open executions stopped "
                "(§2.6, RUNBOOK)."
            ),
        )
        CfnOutput(self, "WarnTopicArn", value=warn.topic_arn)
        CfnOutput(self, "BreakerTopicArn", value=trip.topic_arn)

    def _topic(
        self, cid: str, name: str, *, alarms: str | None = None
    ) -> sns.Topic:
        """A topic only this account's Budgets may publish to, and, with
        ``alarms``, this account's CloudWatch alarms of that name pattern.

        The topic policy replaces SNS's default one, so CloudWatch needs
        its own statement.
        """
        topic = sns.Topic(self, cid, topic_name=name)
        account = {"StringEquals": {"aws:SourceAccount": self.account}}
        topic.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[topic.topic_arn],
                conditions=account,
            )
        )
        if alarms:
            topic.add_to_resource_policy(
                iam.PolicyStatement(
                    principals=[
                        iam.ServicePrincipal("cloudwatch.amazonaws.com")
                    ],
                    actions=["sns:Publish"],
                    resources=[topic.topic_arn],
                    conditions={
                        **account,
                        "ArnLike": {
                            "aws:SourceArn": self.format_arn(
                                service="cloudwatch",
                                resource="alarm",
                                resource_name=alarms,
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        },
                    },
                )
            )
        return topic


def _subjects(value: Any) -> list[str]:
    """``oidc_subjects`` from cdk.json (a list) or ``-c`` (a string).

    ``-c oidc_subjects='["repo:..."]'`` arrives as one string: it is read
    as JSON, never kept whole, or the trust would demand the literal
    text ``["repo:..."]`` and no token could ever match. A plain string
    is one subject.
    """
    if not value:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"oidc_subjects is not a JSON list: {exc}"
                ) from None
        else:
            value = [text]
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        raise ValueError("oidc_subjects must be a list of sub strings")
    subjects = [v.strip() for v in value]
    odd = [v for v in subjects if any(c in v for c in '[]"')]
    if odd:
        raise ValueError(
            f"oidc_subjects must be rendered sub claims, not JSON text: {odd}"
        )
    return subjects


class ChangeworksStack(Stack):
    """Everything Changeworks runs in your account, destroyed together."""

    def __init__(
        self, scope: Construct, cid: str, *, code: lambda_.Code, **kwargs: Any
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        subjects = _subjects(self.node.try_get_context("oidc_subjects"))
        loose = [s for s in subjects if any(c in s for c in "*?")]
        if loose:
            raise ValueError(
                f"oidc_subjects must be exact sub claims, not patterns: "
                f"{loose} (MJ-1)"
            )
        state = State(self, "State")
        pipeline = Pipeline(self, "Pipeline", state=state, code=code)
        Guard(self, "Guard", pipeline=pipeline, subjects=list(subjects))
        Observe(
            self,
            "Observe",
            pipeline=pipeline,
            list_usd=daily_list_usd(
                self.node.try_get_context("alarm_daily_list_usd")
            ),
        )
        CfnOutput(self, "IngressUrl", value=pipeline.ingress_url.url)
        CfnOutput(self, "HoldoutUrl", value=pipeline.holdout_url.url)
        CfnOutput(self, "TableName", value=state.table.table_name)
