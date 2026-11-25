"""The Changeworks control plane as one CDK stack (DESIGN §2.1).

DESIGN §2.8 sketches three stacks (core, pipeline, observe). They are one
stack here, in three groups, because cross-stack references would make
`cdk destroy` order-dependent and buy nothing at this size. The groups
are the constructs `State`, `Pipeline` and `Guard`.

What the stack holds and what it never holds:
- no VPC, NAT, ECR, Fargate or S3 (Route A; §2.1 "Dropped");
- every resource is destroyed with the stack (RemovalPolicy.DESTROY);
- the only public endpoints are two Lambda function URLs, each capped by
  reserved concurrency (ingress 5, holdout-fetch 2);
- secrets are SSM SecureStrings the owner writes with a script; the stack
  only names them and grants read to the functions that need them;
- the GitHub callback role trusts exact `sub` strings only (MJ-1), and may
  call only SendTaskSuccess and SendTaskFailure.

Context the stack reads (`cdk.json` or `-c key=value`):
- `oidc_subjects`: the exact rendered `sub` claims, one per installed
  repo, read from GitHub in M0b (`scripts/subject.py`). Without them the
  stack deploys with no callback role: nothing on GitHub can call back.
- `alert_email`: optional; gets the $1 budget alert.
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
RUNTIME = lambda_.Runtime.PYTHON_3_14
ARCH = lambda_.Architecture.ARM_64

#: Which functions may read which secret (§2.4 "Credentials").
SECRET_READERS = {
    "ingress": ("webhook-secret",),
    "intake": ("app-key", "api-key"),  # triage is a model stage
    "spec": ("app-key", "api-key"),
    "review": ("app-key",),  # dispatches the tool-less review job
    "gate": ("app-key",),  # posts the ask, reads approvals
    "dispatch": ("app-key",),  # starts Actions runs; never runs a model
    "publish": ("app-key",),
    "merge": ("app-key",),
    "monitor": ("app-key",),
}

#: Plain parameters the stack creates; the owner may change them.
PARAMETERS = {
    "pause": "false",
    "caps": ('{"task_usd": 0.25, "day_usd": 2, "month_usd": 5, '
             '"plan_runs_per_day": 40, "plan_turns": 40, '
             '"plan_minutes": 30}'),
    "approvers": "[]",
    "models": '{"default": "claude-haiku-5-5"}',
}


class State(Construct):
    """The table and the parameters: the factory's memory."""

    def __init__(self, scope: Construct, cid: str) -> None:
        super().__init__(scope, cid)
        self.table = dynamodb.Table(
            self, "Table",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING),
            # provisioned 5/5: inside the always-free 25/25
            billing_mode=dynamodb.BillingMode.PROVISIONED,
            read_capacity=5,
            write_capacity=5,
            time_to_live_attribute="ttl",  # DELIVERY# items, 7 days
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.params = {
            name: ssm.StringParameter(
                self, f"P-{name}", parameter_name=f"{PREFIX}/{name}",
                string_value=value)
            for name, value in PARAMETERS.items()
        }


class Pipeline(Construct):
    """The functions, the state machine and the two function URLs."""

    def __init__(self, scope: Construct, cid: str, *, state: State,
                 code: lambda_.Code) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        self.functions: dict[str, lambda_.Function] = {}
        names = list(ROLES) + ["ingress", "holdout", "breaker", "monitor"]
        for role in names:
            self.functions[role] = self._function(role, code, state)
        fn = self.functions
        fn["ingress"].node.default_child.add_property_override(
            "ReservedConcurrentExecutions", 5)
        fn["holdout"].node.default_child.add_property_override(
            "ReservedConcurrentExecutions", 2)
        # the item's state machine, from the same definition the tests read.
        # Its name is fixed so its ARN is a plain string: the functions
        # need the ARN and the machine needs theirs, and two references
        # the other way round would be a cycle CloudFormation refuses.
        self.machine_arn = stack.format_arn(
            service="states", resource="stateMachine",
            resource_name=MACHINE_NAME,
            arn_format=ArnFormat.COLON_RESOURCE_NAME)
        arns = {role: fn[role].function_arn for role in ROLES}
        self.machine = sfn.StateMachine(
            self, "Item",
            state_machine_name=MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_string(
                stack.to_json_string(definition(arns))),
            removal_policy=RemovalPolicy.DESTROY,
        )
        for role in ROLES:
            fn[role].grant_invoke(self.machine)
        fn["ingress"].add_to_role_policy(iam.PolicyStatement(
            actions=["states:StartExecution"],
            resources=[self.machine_arn]))
        # SendTaskSuccess/Failure take no resource scope (§2.1 invariant)
        for role in ("ingress", "gate"):  # webhooks and gates resume
            fn[role].add_to_role_policy(iam.PolicyStatement(
                actions=["states:SendTaskSuccess",
                         "states:SendTaskFailure"],
                resources=["*"]))
        for role in ("ingress", "dispatch", "gate"):
            fn[role].add_environment("STATE_MACHINE", self.machine_arn)
        # the two public doors, each capped above
        self.ingress_url = fn["ingress"].add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE)
        self.holdout_url = fn["holdout"].add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE)

    def _function(self, role: str, code: lambda_.Code,
                  state: State) -> lambda_.Function:
        log = logs.LogGroup(
            self, f"Logs-{role}",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)
        function = lambda_.Function(
            self, f"Fn-{role}",
            runtime=RUNTIME,
            architecture=ARCH,
            code=code,
            handler=f"changeworks.lambdas.{role}.handler",
            timeout=Duration.seconds(60 if role != "breaker" else 30),
            memory_size=256,
            log_group=log,
            environment={"TABLE": state.table.table_name,
                         "PARAMS": PREFIX},
        )
        if role == "holdout":
            # holdout read only: the one function that sees HOLDOUT#
            state.table.grant_read_data(function)
        else:
            state.table.grant_read_write_data(function)
        for name in ("pause", "caps", "approvers", "models"):
            state.params[name].grant_read(function)
        stack = Stack.of(self)
        for secret in SECRET_READERS.get(role, ()):
            function.add_to_role_policy(iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[stack.format_arn(
                    service="ssm", resource="parameter",
                    resource_name=f"{SECRETS[1:]}/{secret}")],
            ))
        return function


class Guard(Construct):
    """Budget, breaker, escape monitor, and the GitHub callback role."""

    def __init__(self, scope: Construct, cid: str, *, state: State,
                 pipeline: Pipeline, subjects: list[str],
                 alert_email: str | None) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        fn = pipeline.functions
        # §2.6 row 2: the $5 alert trips the breaker (MJ-3)
        self.topic = sns.Topic(self, "BudgetAlerts")
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[self.topic.topic_arn],
            conditions={"StringEquals": {
                "aws:SourceAccount": stack.account}},
        ))
        self.topic.add_subscription(subs.LambdaSubscription(fn["breaker"]))
        if alert_email:
            self.topic.add_subscription(subs.EmailSubscription(alert_email))
        budgets.CfnBudget(
            self, "Budget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_type="COST", time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(
                    amount=5, unit="USD")),
            notifications_with_subscribers=[
                _alert(amount, self.topic.topic_arn) for amount in (1, 5)],
        )
        breaker = fn["breaker"]
        breaker.add_environment("INGRESS", fn["ingress"].function_name)
        breaker.add_environment("STATE_MACHINE", pipeline.machine_arn)
        breaker.add_to_role_policy(iam.PolicyStatement(
            actions=["lambda:PutFunctionConcurrency"],
            resources=[fn["ingress"].function_arn]))
        state.params["pause"].grant_write(breaker)
        breaker.add_to_role_policy(iam.PolicyStatement(
            actions=["states:ListExecutions"],
            resources=[pipeline.machine_arn]))
        breaker.add_to_role_policy(iam.PolicyStatement(
            actions=["states:StopExecution"],
            resources=[stack.format_arn(
                service="states", resource="execution",
                resource_name=f"{MACHINE_NAME}:*",
                arn_format=ArnFormat.COLON_RESOURCE_NAME)]))
        # §2.1: a daily escape monitor (GitHub disables idle cron jobs)
        events.Rule(
            self, "Daily",
            schedule=events.Schedule.cron(minute="17", hour="6"),
            targets=[targets.LambdaFunction(fn["monitor"])],
        )
        # MJ-1: exact-sub trust, SendTaskSuccess/Failure only
        self.callback_role: iam.Role | None = None
        if subjects:
            provider = iam.CfnOIDCProvider(
                self, "GitHubOidc", url=f"https://{GITHUB_OIDC}",
                client_id_list=["sts.amazonaws.com"])
            self.callback_role = iam.Role(
                self, "Callback",
                assumed_by=iam.FederatedPrincipal(
                    provider.attr_arn,
                    conditions={"StringEquals": {
                        f"{GITHUB_OIDC}:aud": "sts.amazonaws.com",
                        f"{GITHUB_OIDC}:sub": subjects,
                    }},
                    assume_role_action="sts:AssumeRoleWithWebIdentity"),
                max_session_duration=Duration.hours(1),
            )
            # these actions take no resource scope (§2.1 invariant): only
            # implement and verify tokens ever leave the table
            self.callback_role.add_to_policy(iam.PolicyStatement(
                actions=["states:SendTaskSuccess",
                         "states:SendTaskFailure"],
                resources=["*"]))
            CfnOutput(self, "CallbackRoleArn",
                      value=self.callback_role.role_arn)


def _alert(amount: int, topic_arn: str) -> Any:
    return budgets.CfnBudget.NotificationWithSubscribersProperty(
        notification=budgets.CfnBudget.NotificationProperty(
            comparison_operator="GREATER_THAN",
            notification_type="ACTUAL",
            threshold=amount,
            threshold_type="ABSOLUTE_VALUE"),
        subscribers=[budgets.CfnBudget.SubscriberProperty(
            subscription_type="SNS", address=topic_arn)],
    )


class ChangeworksStack(Stack):
    """Everything Changeworks runs in your account, destroyed together."""

    def __init__(self, scope: Construct, cid: str, *, code: lambda_.Code,
                 **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        subjects = self.node.try_get_context("oidc_subjects") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        loose = [s for s in subjects if any(c in s for c in "*?")]
        if loose:
            raise ValueError(
                f"oidc_subjects must be exact sub claims, not patterns: "
                f"{loose} (MJ-1)")
        alert_email = self.node.try_get_context("alert_email")
        state = State(self, "State")
        pipeline = Pipeline(self, "Pipeline", state=state, code=code)
        Guard(self, "Guard", state=state, pipeline=pipeline,
              subjects=list(subjects), alert_email=alert_email)
        CfnOutput(self, "IngressUrl", value=pipeline.ingress_url.url)
        CfnOutput(self, "HoldoutUrl", value=pipeline.holdout_url.url)
        CfnOutput(self, "TableName", value=state.table.table_name)
