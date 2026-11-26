"""`npx cdk synth` / `deploy` / `destroy` entry point (DESIGN §2.8).

The Lambda code is the bundle `make bundle` writes to build/lambda: the
`changeworks` package plus its runtime dependencies for Linux ARM64.
"""

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_lambda as lambda_

from infra.stack import ChangeworksStack, GuardStack

BUNDLE = Path(__file__).parent / "build" / "lambda"

app = cdk.App()
if not BUNDLE.is_dir():
    raise SystemExit("no Lambda bundle: run `make bundle` first")
env = cdk.Environment(region="us-east-1")
# deployed first and alone (owner step B): `make deploy-guard`
GuardStack(
    app,
    "ChangeworksGuard",
    # one Code per stack: CDK refuses an asset shared between stacks
    code=lambda_.Code.from_asset(str(BUNDLE)),
    env=env,
    description="Changeworks: Budget alerts and the breaker",
)
ChangeworksStack(
    app,
    "Changeworks",
    code=lambda_.Code.from_asset(str(BUNDLE)),
    env=env,
    description="Changeworks: issues to verified pull requests",
)
cdk.Tags.of(app).add("project", "changeworks")
app.synth()
