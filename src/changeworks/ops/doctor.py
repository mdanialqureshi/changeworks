"""`changeworks doctor`: is it safe to deploy and run? (DESIGN §2.6, §2.8)

Each check returns a `Check`; `doctor` passes only when every required
check passes. It reads; it never changes anything. It never prints a
credential's value, only whether one is present.

The checks, in order:
1. tools: git, uv, docker, node, gh, claude, and the AWS CLI at 2.32.0 or
   later (`aws login` needs it). Docker passes only when the engine
   answers (`docker version --format '{{.Server.Version}}'`), not when
   only the client is installed;
2. the AWS profile checked: `AWS_PROFILE` (or `AWS_DEFAULT_PROFILE`,
   which boto3 reads first), else `default`. An unset profile whose
   `default` is root fails;
3. no long-lived AWS keys: none in the environment (`AKIA...`), and the
   signed-in IAM user has no access keys;
4. the session is an IAM user or role, never root, in us-east-1;
5. MFA: the signed-in IAM user has an MFA device, and root has MFA
   (`AccountMFAEnabled`);
6. the Budget exists with alerts at $1 and $5 (the guard stack);
7. `notes/guardrails.local.md`, the learner's gitignored copy of the
   template `notes/guardrails.md`, is signed: every box ticked with
   initials, or marked `n/a` (the Free-plan or Paid-plan line, and the
   API lines, may not apply). The template itself stays unsigned;
8. no `ANTHROPIC_API_KEY` in this shell (an API key always wins over the
   plan in `claude -p` and bills the API);
9. optional, with a workflow path: the workflow lints clean, including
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

#: the shipped, unsigned checklist, and the learner's signed copy (gitignored)
GUARDRAILS = "notes/guardrails.md"
GUARDRAILS_LOCAL = "notes/guardrails.local.md"
COPY_GUARDRAILS = f"cp {GUARDRAILS} {GUARDRAILS_LOCAL}"

#: the profile the course signs in with, so `default` is never used
PROFILE = "changeworks"
ROOT_FIX = (
    f"run `aws login --profile {PROFILE}`, choose IAM user on the sign-in "
    f"page, then `export AWS_PROFILE={PROFILE}`"
)

DOCKER_ENGINE = ["docker", "version", "--format", "{{.Server.Version}}"]
DOCKER_MISSING = (
    "not found: install it (macOS: `brew install colima docker`, then "
    "`colima start`; elsewhere Docker Desktop)"
)
DOCKER_STOPPED = (
    "client installed, engine not running: on macOS run `colima start` "
    "(or start Docker Desktop), then `docker version` must show a Server "
    "section"
)

MFA_PATH = (
    "Security credentials → Multi-factor authentication (MFA) → "
    "Assign MFA device"
)
USER_MFA_FIX = "IAM console → Users → {user} → " + MFA_PATH
ROOT_MFA_FIX = (
    "sign in to the console as root, then your account name (top right) → "
    + MFA_PATH
)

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
        if tool == "docker":
            out.append(check_docker(run))
            continue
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


def check_docker(run: Runner) -> Check:
    """The engine must answer: an installed client alone can't run verify."""
    try:
        code, text = run(DOCKER_ENGINE)
    except FileNotFoundError:
        return Check("tool docker", False, DOCKER_MISSING)
    version = text.strip().splitlines()[0].strip() if text.strip() else ""
    if code != 0 or not version:
        # the daemon's error names a socket path: not printed, it differs
        # per machine and says nothing the fix doesn't
        return Check("tool docker", False, DOCKER_STOPPED)
    return Check("tool docker", True, f"engine {version} running")


def _profile(env: Mapping[str, str]) -> tuple[str, str | None]:
    """The profile boto3 uses, and the variable it came from (None: unset)."""
    for var in ("AWS_DEFAULT_PROFILE", "AWS_PROFILE"):  # botocore's order
        if env.get(var):
            return env[var], var
    return "default", None


class MissingProfile:
    """Stands in for a boto3 session when the named profile doesn't exist.

    ``boto3.Session`` raises ``ProfileNotFound`` before any check could
    run; with this, every AWS row fails with that error instead of the
    whole command ending in a traceback.
    """

    def __init__(self, error: Exception) -> None:
        self.error = error

    def client(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error


def check_profile(session: Any, env: Mapping[str, str]) -> Check:
    name, var = _profile(env)
    shown = f"{name} (from {var})" if var else "default (AWS_PROFILE is unset)"
    if isinstance(session, MissingProfile):
        return Check(
            "aws profile",
            False,
            f"{shown}: no such profile in your AWS config: {ROOT_FIX}",
        )
    try:
        arn = session.client("sts").get_caller_identity()["Arn"]
    except Exception:  # noqa: BLE001 - the session row prints the error
        return Check(
            "aws profile", False, f"{shown}: not signed in: {ROOT_FIX}"
        )
    if var:
        return Check("aws profile", True, shown)
    if arn.endswith(":root"):
        return Check(
            "aws profile", False, f"{shown} is the root user: {ROOT_FIX}"
        )
    return Check(
        "aws profile",
        True,
        f"{shown}; `export AWS_PROFILE={PROFILE}` so a stray root session "
        "in `default` is never used",
    )


def _user_name(arn: str) -> str | None:
    if ":user/" not in arn:
        return None
    return arn.split(":user/")[-1].split("/")[-1]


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
            + ("" if who_ok else f" (root is refused: {ROOT_FIX})"),
        )
    )
    user = _user_name(arn)
    if user:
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


def check_mfa(session: Any) -> list[Check]:
    """MFA on the signed-in IAM user and on root (both read-only calls)."""
    checks: list[Check] = []
    try:
        arn = session.client("sts").get_caller_identity()["Arn"]
    except Exception:  # noqa: BLE001
        arn = ""
    user = _user_name(arn)
    if not arn:
        checks.append(Check("IAM user MFA", False, "not signed in"))
    elif user:  # a role's MFA is its identity provider's, not IAM's
        try:
            iam = session.client("iam")
            n = len(iam.list_mfa_devices(UserName=user)["MFADevices"])
            checks.append(
                Check(
                    "IAM user MFA",
                    n > 0,
                    f"{user}: {n} device{'s' if n > 1 else ''}"
                    if n
                    else f"{user} has none: " + USER_MFA_FIX.format(user=user),
                )
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                Check(
                    "IAM user MFA",
                    False,
                    f"could not read (needs iam:ListMFADevices): {exc}",
                )
            )
    try:
        summary = session.client("iam").get_account_summary()["SummaryMap"]
        on = summary.get("AccountMFAEnabled") == 1
        checks.append(
            Check("root MFA", on, "on" if on else f"off: {ROOT_MFA_FIX}")
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            Check(
                "root MFA",
                False,
                f"could not read (needs iam:GetAccountSummary): {exc}",
            )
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
        shown = (
            GUARDRAILS_LOCAL
            if path.as_posix().endswith(GUARDRAILS_LOCAL)
            else str(path)
        )
        return Check(
            "guardrails signed",
            False,
            f"{shown} not found: copy the template, then sign the copy: "
            f"`{COPY_GUARDRAILS}`",
        )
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
    checks.append(check_profile(session, env))
    checks += check_no_long_lived_keys(session, env)
    checks += check_mfa(session)
    checks.append(check_budget(session))
    checks.append(check_guardrails(root / GUARDRAILS_LOCAL))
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
