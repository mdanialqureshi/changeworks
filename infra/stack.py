"""The Changeworks control plane as two CDK stacks (DESIGN §2.1, §2.6).

`ChangeworksGuard` holds the Budget, its SNS topics and the breaker. It is
deployed first and alone (owner step B, §8), so the $1 and $5 alerts
exist before anything that could cost money. `Changeworks` holds the rest
in three groups: the constructs `State`, `Pipeline` and `Guard`.

DESIGN §2.8 sketches core, pipeline and observe stacks. They are not
split further, and the two stacks share no CloudFormation references:
the breaker finds the ingress function, the pause parameter and the state
machine by their fixed names. So either stack deploys or destroys on its
own, in any order.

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
  email as well as the breaker.
"""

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

from changeworks.pipeline.asl import ROLES, definition

PREFIX = "/changeworks"
SECRETS = f"{PREFIX}/secret"  # SecureStrings, written by the owner
GITHUB_OIDC = "token.actions.githubusercontent.com"
MACHINE_NAME = "changeworks-item"
FUNCTION_PREFIX = "changeworks-"  # fixed names: the breaker and CLI find
#: functions without cross-stack references
RUNTIME = lambda_.Runtime.PYTHON_3_14
ARCH = lambda_.Architecture.ARM_64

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
        for role in ("ingress", "dispatch", "gate"):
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
            CfnOutput(
                self, "CallbackRoleArn", value=self.callback_role.role_arn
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
        warn = self._topic("WarnAlerts")
        trip = self._topic("BreakerAlerts")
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
        CfnOutput(self, "WarnTopicArn", value=warn.topic_arn)
        CfnOutput(self, "BreakerTopicArn", value=trip.topic_arn)

    def _topic(self, cid: str) -> sns.Topic:
        """A topic only this account's Budgets may publish to."""
        topic = sns.Topic(self, cid)
        topic.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[topic.topic_arn],
                conditions={
                    "StringEquals": {"aws:SourceAccount": self.account}
                },
            )
        )
        return topic


class ChangeworksStack(Stack):
    """Everything Changeworks runs in your account, destroyed together."""

    def __init__(
        self, scope: Construct, cid: str, *, code: lambda_.Code, **kwargs: Any
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        subjects = self.node.try_get_context("oidc_subjects") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        loose = [s for s in subjects if any(c in s for c in "*?")]
        if loose:
            raise ValueError(
                f"oidc_subjects must be exact sub claims, not patterns: "
                f"{loose} (MJ-1)"
            )
        state = State(self, "State")
        pipeline = Pipeline(self, "Pipeline", state=state, code=code)
        Guard(self, "Guard", pipeline=pipeline, subjects=list(subjects))
        CfnOutput(self, "IngressUrl", value=pipeline.ingress_url.url)
        CfnOutput(self, "HoldoutUrl", value=pipeline.holdout_url.url)
        CfnOutput(self, "TableName", value=state.table.table_name)
