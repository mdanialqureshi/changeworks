"""`changeworks doctor`: is it safe to deploy and run? (DESIGN §2.6, §2.8)

Each check returns a `Check`; `doctor` passes only when every required
check passes. It reads; it never changes anything. It never prints a
credential's value, only whether one is present.

The checks, in order:
1. tools: git, uv, docker, node, gh, claude, and the AWS CLI at 2.32.0 or
   later (`aws login` needs it);
2. no long-lived AWS keys: none in the environment (`AKIA...`), and the
   signed-in IAM user has no access keys;
3. the session is an IAM user or role, never root, in us-east-1;
4. the Budget exists with alerts at $1 and $5 (the guard stack);
5. `notes/guardrails.md` is signed: every box ticked with initials, or
   marked `n/a` (the Paid-plan and API lines may not apply);
6. no `ANTHROPIC_API_KEY` in this shell (an API key always wins over the
   plan in `claude -p` and bills the API);
7. optional, with a workflow path: the workflow lints clean, including
   one credential per `implement` step (§2.4 "Credentials").

Rules decided here:
- A check that can't run (a tool missing, an API refused) fails; it
  never passes by default.
- Actions minutes are checked by `changeworks bench`, not here: GitHub's
  billing-usage API depends on the account's billing platform, and the
  bench is the only thing that spends private minutes (§2.5).
- The "one 20-token call on your route" check runs only with `live`,
  because on the API route it costs (a fraction of a cent) and on the
  plan route it uses plan usage.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOLS = ("git", "uv", "docker", "node", "gh", "claude")
AWS_MIN = (2, 32, 0)
REGION = "us-east-1"
BUDGET_ALERTS = {1.0, 5.0}

#: run(argv) -> (exit code, stdout+stderr)
Runner = Callable[[Sequence[str]], tuple[int, str]]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def check_tools(run: Runner) -> list[Check]:
    out: list[Check] = []
    for tool in TOOLS:
        try:
            code, text = run([tool, "--version"])
        except FileNotFoundError:
            code, text = 127, "not found"
        first = text.strip().splitlines()[0] if text.strip() else ""
        out.append(Check(f"tool {tool}", code == 0, first or "not found"))
    try:
        code, text = run(["aws", "--version"])
    except FileNotFoundError:
        code, text = 127, ""
    match = re.search(r"aws-cli/(\d+)\.(\d+)\.(\d+)", text)
    version = tuple(int(x) for x in match.groups()) if match else None
    ok = code == 0 and version is not None and version >= AWS_MIN
    shown = ".".join(map(str, version)) if version else "not found"
    out.append(
        Check(
            "tool aws",
            ok,
            f"aws-cli {shown} (needs 2.32.0+ for `aws login`)",
        )
    )
    return out


def check_no_long_lived_keys(
    session: Any, env: Mapping[str, str]
) -> list[Check]:
    key = env.get("AWS_ACCESS_KEY_ID", "")
    env_ok = not key.startswith("AKIA")
    checks = [
        Check(
            "no access key in env",
            env_ok,
            "none"
            if not key
            else (
                "temporary credentials"
                if env_ok
                else "a long-lived access key is set: remove it, use "
                "`aws login`"
            ),
        )
    ]
    try:
        ident = session.client("sts").get_caller_identity()
    except Exception as exc:  # noqa: BLE001 - any failure fails the check
        return [
            *checks,
            Check("aws session", False, f"not signed in: {exc}"),
        ]
    arn = ident["Arn"]
    region = session.region_name
    who_ok = not arn.endswith(":root")
    checks.append(
        Check(
            "aws session",
            who_ok and region == REGION,
            f"{arn.split(':')[-1]} in {region}"
            + ("" if who_ok else " (root: sign in as your IAM user)"),
        )
    )
    if ":user/" in arn:
        user = arn.split(":user/")[-1].split("/")[-1]
        try:
            keys = session.client("iam").list_access_keys(UserName=user)
            n = len(keys["AccessKeyMetadata"])
            checks.append(
                Check(
                    "IAM user has no access keys",
                    n == 0,
                    f"{n} access key(s)",
                )
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                Check("IAM user has no access keys", False, str(exc))
            )
    return checks


def check_budget(session: Any) -> Check:
    try:
        account = session.client("sts").get_caller_identity()["Account"]
        client = session.client("budgets")
        found = client.describe_budgets(AccountId=account).get("Budgets", [])
        for budget in found:
            if budget.get("BudgetType") != "COST":
                continue
            notes = client.describe_notifications_for_budget(
                AccountId=account, BudgetName=budget["BudgetName"]
            )["Notifications"]
            amounts = {
                float(n["Threshold"])
                for n in notes
                if n.get("ThresholdType") == "ABSOLUTE_VALUE"
            }
            if BUDGET_ALERTS <= amounts:
                return Check(
                    "budget alerts", True, f"{budget['BudgetName']}: $1, $5"
                )
    except Exception as exc:  # noqa: BLE001
        return Check("budget alerts", False, f"could not read: {exc}")
    return Check(
        "budget alerts",
        False,
        "no COST budget with $1 and $5 alerts: `make deploy-guard`",
    )


_BOX = re.compile(r"^- \[(?P<mark>[ xX])\] (?P<text>.*)$")
_SIGNED = re.compile(r"signed:\s*(?P<who>[^·\n]*?)\s+date:\s*(?P<d>\S+)")


def check_guardrails(path: Path) -> Check:
    if not path.is_file():
        return Check("guardrails signed", False, f"{path} not found")
    missing: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        box = _BOX.match(line)
        if not box:
            continue
        text = box["text"]
        label = text.split("**")[1] if text.count("**") >= 2 else text[:40]
        sig = _SIGNED.search(text)
        who = (sig["who"] if sig else "").strip("_ ")
        if who.lower() == "n/a":
            continue
        if box["mark"] == " " or not who or (sig and "_" in sig["d"]):
            missing.append(label)
    if missing:
        return Check(
            "guardrails signed",
            False,
            f"{len(missing)} unsigned: " + "; ".join(missing),
        )
    return Check("guardrails signed", True, "every line signed or n/a")


def check_no_api_key(env: Mapping[str, str]) -> Check:
    present = bool(env.get("ANTHROPIC_API_KEY"))
    return Check(
        "no API key in this shell",
        not present,
        "ANTHROPIC_API_KEY is set: it would win over your plan in "
        "`claude -p` and bill the API"
        if present
        else "none",
    )


def check_workflow(path: Path) -> Check:
    from changeworks.workflow_lint import lint

    findings = lint(path)
    if findings:
        return Check(
            "workflow lint",
            False,
            f"{len(findings)} finding(s): "
            + "; ".join(str(f) for f in findings[:5]),
        )
    return Check("workflow lint", True, f"{path.name} clean")


def doctor(
    session: Any,
    run: Runner,
    *,
    root: Path,
    env: Mapping[str, str] | None = None,
    workflow: Path | None = None,
) -> list[Check]:
    env = os.environ if env is None else env
    checks = check_tools(run)
    checks += check_no_long_lived_keys(session, env)
    checks.append(check_budget(session))
    checks.append(check_guardrails(root / "notes" / "guardrails.md"))
    checks.append(check_no_api_key(env))
    if workflow is not None:
        checks.append(check_workflow(workflow))
    return checks


def report(checks: list[Check]) -> tuple[bool, str]:
    ok = all(c.ok for c in checks)
    lines = [
        f"{'ok  ' if c.ok else 'FAIL'} {c.name}: {c.detail}" for c in checks
    ]
    lines.append("doctor: green" if ok else "doctor: not ready")
    return ok, "\n".join(lines)
