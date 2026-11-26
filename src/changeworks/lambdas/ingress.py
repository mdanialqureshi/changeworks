"""Ingress: the webhook door (DESIGN §2.1, §2.2 step 1, §2.3).

A Lambda function URL (reserved concurrency 5). In order:

1. ``POST`` only; the raw body is checked with the webhook secret in
   constant time (:func:`~changeworks.github.webhook.verify_signature`):
   401 on failure, before anything else is read.
2. Delivery headers (400 if missing or malformed), then dedupe on
   ``DELIVERY#<id>`` (kept 7 days by TTL).
3. :func:`~changeworks.github.webhook.decide` for the three events it
   knows (``factory:candidate`` labelled, a ``/changeworks`` command, a
   PR review), then the gate checks of :mod:`changeworks.gates`:

   - **start**: claim execution ``n`` (``ITEM#`` / ``COUNTER#<n>``, if
     absent), set ``COUNTER``, ``StartExecution`` named
     ``W-<repoId>-<issue>-<n>`` with ``{"item": {...keys}}``;
   - ``/changeworks approve <spec8>``: Gate 1's check against the stored
     spec hash and the issue's digest now; a valid approval is written
     to ``APPROVAL#gate1`` and resumes ``Gate1`` (``approved``);
   - ``/changeworks redraft`` / ``/changeworks refuse`` from an
     allowlisted write+ login: ``redraft`` (Gate 1) or ``refused``
     (whichever gate waits);
   - a PR review: ``approved`` passes Gate 2's check (allowlist, write+,
     ``commit_id`` = verified head = PR head now), is written to
     ``APPROVAL#gate2`` and resumes ``Gate2``; ``changes_requested``
     from an allowlisted write+ login resumes it ``refused``.

4. Events :func:`decide` ignores but a waiting gate needs:

   - a reply on the issue while ``WaitInfo`` waits, from the issue's
     author or a write+ login: ``answered``;
   - an issue edit that changes title or body while ``Gate1`` waits:
     ``redraft`` (§2.3 "invalidated by issue edit");
   - a push to the factory PR's branch by a person while ``Gate2`` waits:
     ``new_push`` (§2.3);
   - ``check_suite`` ``completed`` on the factory PR's verified head:
     ``CI#<head>`` is recorded and ``CiWait`` resumed ``green`` or
     ``red``.

5. Everything else is 202 and ignored. The answer never echoes the
   payload, a token or a secret.

Rules decided here (the design is silent):

- **The item** an execution carries is ``repo_id``, ``issue``,
  ``execution``, ``repo`` (``owner/name``) and ``installation``: the keys
  the stages need to build their GitHub client.
- **Factory PRs** are recognised by their branch,
  ``changeworks/issue-<issue>-<n>`` (the stages' branch rule), and only
  when ``ITEM#`` / ``PR`` records that PR number for that execution.
- **Our own check suite** (the ``changeworks/verify`` check run) is
  told apart by the App ID GitHub sends in
  ``X-GitHub-Hook-Installation-Target-ID``; without that header a
  ``check_suite`` event is ignored (fail closed: the CI wait times out).
  A suite concluding ``success``, ``neutral`` or ``skipped`` is green;
  any other conclusion is red, and a red head stays red.
- **The delivery is marked after it is handled**, so a failure (5xx)
  lets GitHub redeliver; every action is idempotent (a duplicate start
  names the same execution; a used token is refused by Step Functions
  and ignored here).
- **Sender permission** comes from GitHub, as the App (``read`` scope).
  If it cannot be read, it is ``none``: everything is refused.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from changeworks.gates import (
    WRITE_PERMISSIONS,
    Comment,
    Review,
    check_change_approval,
    check_spec_approval,
)
from changeworks.github.webhook import (
    COMMAND_PREFIX,
    Delivery,
    IngressAction,
    IngressDecision,
    decide,
    dedupe_ttl_seconds,
    execution_name,
    verify_signature,
)
from changeworks.lambdas import common
from changeworks.lambdas.gate import ci_sk
from changeworks.stages import (
    COUNTER,
    PR,
    SPEC,
    approval_sk,
    get_fields,
    iso,
    item_pk,
    replace,
    repo_pk,
    token_sk,
)
from changeworks.state.table import IF_ABSENT, ConditionFailed, TableLike

BRANCH_RE = re.compile(r"changeworks/issue-([0-9]+)-([0-9]+)")
GREEN = frozenset({"success", "neutral", "skipped"})
APP_ID_HEADER = "x-github-hook-installation-target-id"
GONE_TOKEN_CODES = frozenset(
    {"TaskTimedOut", "InvalidToken", "TaskDoesNotExist"}
)
INSTALL = "INSTALL"
#: ``REPOS`` / ``<repoId>``: every repo ingress has started an item for
REPOS = "REPOS"

Permission = Callable[[Mapping[str, Any], str], str]
"""``(item keys, login) -> permission``: write, maintain, admin, ..."""


@dataclass(frozen=True)
class Result:
    action: str
    reason: str
    status: int = 202


@dataclass
class Deps:
    table: TableLike
    sfn: Any
    params: Any
    secret: Callable[[], bytes]
    permission: Permission
    machine_arn: str
    now: Callable[[], datetime] = common.utc_now
    clock: Callable[[], float] = time.time
    metric: Callable[..., Any] = common.emit


def respond(result: Result) -> dict[str, Any]:
    return {
        "statusCode": result.status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"action": result.action, "reason": result.reason}),
    }


def run(event: Mapping[str, Any], deps: Deps) -> dict[str, Any]:
    """Handle one function-URL request; return the HTTP response."""
    method = (event.get("requestContext") or {}).get("http", {}).get("method")
    if method not in (None, "POST"):
        return respond(Result("refused", "POST only", 405))
    headers = {
        str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()
    }
    body = _body(event)
    signature = headers.get("x-hub-signature-256")
    try:
        secret = deps.secret()
    except common.ConfigError as exc:
        # Before the App exists there is no webhook secret: refuse every
        # request (fail closed) with a clear 503, not a crash and a 502.
        common.log("ingress_not_configured", error=str(exc))
        return respond(Result("refused", "not configured", 503))
    if not verify_signature(secret, body, signature):
        return respond(Result("refused", "bad signature", 401))
    try:
        delivery = Delivery.from_headers(headers)
    except ValueError as exc:
        return respond(Result("refused", str(exc), 400))
    try:
        payload = json.loads(body)
    except UnicodeDecodeError, json.JSONDecodeError:
        return respond(Result("refused", "body is not JSON", 400))
    if not isinstance(payload, dict):
        return respond(Result("refused", "body is not an object", 400))
    if delivery.event == "ping":
        return respond(Result("pong", "ping", 200))
    marker = f"DELIVERY#{delivery.delivery_id}"
    if deps.table.get(marker, "DELIVERY") is not None:
        return respond(Result(IngressAction.IGNORE_DUPLICATE, "seen"))
    result = handle(delivery.event, payload, headers, deps)
    deps.table.put(
        {
            "pk": marker,
            "sk": "DELIVERY",
            "event": delivery.event,
            "action": str(result.action),
            "at": iso(deps.now()),
            "ttl": int(deps.clock()) + dedupe_ttl_seconds,
        }
    )
    common.log(
        "ingress",
        delivery=delivery.delivery_id,
        github_event=delivery.event,
        action=str(result.action),
        reason=result.reason,
    )
    return respond(result)


def _body(event: Mapping[str, Any]) -> bytes:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(raw)
    return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)


# --- routing -------------------------------------------------------------------


def handle(
    name: str,
    payload: dict[str, Any],
    headers: Mapping[str, str],
    deps: Deps,
) -> Result:
    repo_id = _int(_get(payload, "repository", "id"))
    issue = _payload_issue(name, payload, deps.table, repo_id)
    current_n = _counter(deps.table, repo_id, issue)
    allowlist = set(deps.params.approvers())
    paused = common.killswitch(deps.params).is_paused()
    first = decide(
        name,
        payload,
        delivery_seen=False,
        sender_permission="none",
        allowlist=allowlist,
        paused=paused,
        current_n=current_n,
        pr_issue=issue if name == "pull_request_review" else None,
    )
    if first.action is IngressAction.IGNORE_EVENT:
        return _other(name, payload, headers, deps, issue, current_n, paused)
    if first.action is not IngressAction.REFUSE_SENDER:
        return Result(first.action, first.reason)
    login = str(_get(payload, "sender", "login"))
    permission = _permission(deps, payload, login)
    decision = decide(
        name,
        payload,
        delivery_seen=False,
        sender_permission=permission,
        allowlist=allowlist,
        paused=paused,
        current_n=current_n,
        pr_issue=issue if name == "pull_request_review" else None,
    )
    if decision.action is IngressAction.START:
        return _start(decision, payload, deps)
    if decision.action is not IngressAction.RESUME:
        return Result(decision.action, decision.reason)
    if name == "issue_comment":
        return _command(decision, payload, deps, allowlist, permission)
    return _review(decision, payload, deps, allowlist, permission)


def _other(
    name: str,
    payload: dict[str, Any],
    headers: Mapping[str, str],
    deps: Deps,
    issue: int | None,
    current_n: int,
    paused: bool,
) -> Result:
    action = payload.get("action")
    wanted = {
        ("issue_comment", "created"),
        ("issues", "edited"),
        ("pull_request", "synchronize"),
        ("check_suite", "completed"),
    }
    if (name, action) not in wanted:
        return Result(IngressAction.IGNORE_EVENT, f"{name} {action} ignored")
    repo_id = _int(_get(payload, "repository", "id"))
    if repo_id is None or issue is None or current_n < 1:
        return Result(IngressAction.IGNORE_EVENT, "not a factory item")
    if paused:
        return Result(IngressAction.REFUSE_PAUSED, "kill switch is on")
    execution = execution_name(repo_id, issue, current_n)
    pk = item_pk(repo_id, issue)
    if name == "check_suite":
        return _ci(payload, headers, deps, pk, execution)
    if _get(payload, "sender", "type") == "Bot":
        return Result(IngressAction.IGNORE_EVENT, "sender is a bot")
    if name == "issue_comment":
        return _answer(payload, deps, pk, execution)
    if name == "issues":
        return _edited(payload, deps, pk, execution)
    return _new_push(payload, deps, pk, execution)


# --- start -----------------------------------------------------------------------


def _start(
    decision: IngressDecision, payload: dict[str, Any], deps: Deps
) -> Result:
    assert decision.repo_id and decision.issue and decision.n
    installation = _int(_get(payload, "installation", "id"))
    repo = _get(payload, "repository", "full_name")
    if installation is None or not isinstance(repo, str):
        return Result(IngressAction.IGNORE_EVENT, "no installation or repo")
    pk = item_pk(decision.repo_id, decision.issue)
    when = iso(deps.now())
    try:
        deps.table.put(
            {"pk": pk, "sk": f"{COUNTER}#{decision.n}", "at": when},
            condition=IF_ABSENT,
        )
    except ConditionFailed:
        return Result(IngressAction.IGNORE_DUPLICATE, "already started")
    deps.table.put({"pk": pk, "sk": COUNTER, "n": decision.n, "at": when})
    replace(
        deps.table,
        repo_pk(decision.repo_id),
        INSTALL,
        repo=repo,
        installation=installation,
        at=when,
    )
    # the escape monitor reads this index instead of scanning the table
    deps.table.put({"pk": REPOS, "sk": str(decision.repo_id), "at": when})
    item = {
        "repo_id": decision.repo_id,
        "issue": decision.issue,
        "execution": decision.execution_name,
        "repo": repo,
        "installation": installation,
    }
    try:
        deps.sfn.start_execution(
            stateMachineArn=deps.machine_arn,
            name=decision.execution_name,
            input=json.dumps({"item": item}, sort_keys=True),
        )
    except Exception as exc:
        if _code(exc) != "ExecutionAlreadyExists":
            raise
        return Result(IngressAction.IGNORE_DUPLICATE, "already started")
    deps.metric({"RunsStarted": 1})
    return Result(IngressAction.START, str(decision.execution_name))


# --- Gate 1 and Gate 2 -------------------------------------------------------


def _command(
    decision: IngressDecision,
    payload: dict[str, Any],
    deps: Deps,
    allowlist: set[str],
    permission: str,
) -> Result:
    assert decision.repo_id and decision.issue and decision.execution_name
    execution = decision.execution_name
    pk = item_pk(decision.repo_id, decision.issue)
    body = str(_get(payload, "comment", "body") or "")
    login = str(decision.sender)
    words = body.strip().removeprefix(COMMAND_PREFIX.strip()).split()
    verb = words[0] if words else ""
    if verb == "approve":
        spec = get_fields(deps.table, pk, SPEC)
        if spec.get("execution") != execution or not spec.get("spec_hash"):
            return Result(IngressAction.IGNORE_EVENT, "no spec to approve")
        check = check_spec_approval(
            Comment(login, body),
            allowlist=allowlist,
            permission=permission,
            spec_hash=str(spec["spec_hash"]),
            issue_edited_after_spec=_digest(payload)
            != spec.get("issue_digest"),
        )
        if not check.ok:
            return Result(IngressAction.IGNORE_EVENT, f"gate1 {check.reason}")
        replace(
            deps.table,
            pk,
            approval_sk("gate1"),
            execution=execution,
            login=login,
            spec_hash=str(spec["spec_hash"]),
            comment_id=_int(_get(payload, "comment", "id")),
            at=iso(deps.now()),
        )
        return _resume(deps, pk, execution, ("gate1",), "approved")
    if verb in ("redraft", "refuse") and len(words) == 1:
        if not _approver(login, allowlist, permission):
            return Result(IngressAction.REFUSE_SENDER, "not an approver")
        if verb == "redraft":
            return _resume(deps, pk, execution, ("gate1",), "redraft")
        return _resume(deps, pk, execution, ("gate1", "gate2"), "refused")
    return Result(IngressAction.IGNORE_EVENT, "unknown command")


def _review(
    decision: IngressDecision,
    payload: dict[str, Any],
    deps: Deps,
    allowlist: set[str],
    permission: str,
) -> Result:
    assert decision.repo_id and decision.issue and decision.execution_name
    execution = decision.execution_name
    pk = item_pk(decision.repo_id, decision.issue)
    login = str(decision.sender)
    state = str(_get(payload, "review", "state") or "").casefold()
    record = get_fields(deps.table, pk, PR)
    if state == "approved":
        commit = str(_get(payload, "review", "commit_id") or "")
        check = check_change_approval(
            Review(login, state, commit),
            allowlist=allowlist,
            permission=permission,
            evidence_head_sha=str(record.get("head_sha") or ""),
            pr_head_sha=str(_get(payload, "pull_request", "head", "sha")),
        )
        if not check.ok:
            return Result(IngressAction.IGNORE_EVENT, f"gate2 {check.reason}")
        replace(
            deps.table,
            pk,
            approval_sk("gate2"),
            execution=execution,
            login=login,
            state="approved",
            commit_id=commit,
            review_id=_int(_get(payload, "review", "id")),
            at=iso(deps.now()),
        )
        return _resume(deps, pk, execution, ("gate2",), "approved")
    if state == "changes_requested" and _approver(
        login, allowlist, permission
    ):
        return _resume(deps, pk, execution, ("gate2",), "refused")
    return Result(IngressAction.IGNORE_EVENT, f"review {state} is not a gate")


# --- events decide() ignores -------------------------------------------------


def _answer(
    payload: dict[str, Any], deps: Deps, pk: str, execution: str
) -> Result:
    if "pull_request" in (payload.get("issue") or {}):
        return Result(IngressAction.IGNORE_EVENT, "comment is on a PR")
    body = str(_get(payload, "comment", "body") or "")
    if body.startswith(COMMAND_PREFIX):
        return Result(IngressAction.IGNORE_EVENT, "command, not an answer")
    if _waiting(deps.table, pk, execution, "needs_info") is None:
        return Result(IngressAction.IGNORE_EVENT, "no question is waiting")
    login = str(_get(payload, "sender", "login") or "")
    author = str(_get(payload, "issue", "user", "login") or "")
    if (
        login.casefold() != author.casefold()
        and _permission(deps, payload, login) not in WRITE_PERMISSIONS
    ):
        return Result(IngressAction.REFUSE_SENDER, "neither author nor write+")
    return _resume(deps, pk, execution, ("needs_info",), "answered")


def _edited(
    payload: dict[str, Any], deps: Deps, pk: str, execution: str
) -> Result:
    if _waiting(deps.table, pk, execution, "gate1") is None:
        return Result(IngressAction.IGNORE_EVENT, "no spec is waiting")
    spec = get_fields(deps.table, pk, SPEC)
    if spec.get("execution") != execution:
        return Result(IngressAction.IGNORE_EVENT, "no spec for this run")
    if _digest(payload) == spec.get("issue_digest"):
        return Result(IngressAction.IGNORE_EVENT, "title and body unchanged")
    return _resume(deps, pk, execution, ("gate1",), "redraft")


def _new_push(
    payload: dict[str, Any], deps: Deps, pk: str, execution: str
) -> Result:
    held = _waiting(deps.table, pk, execution, "gate2")
    if held is None:
        return Result(IngressAction.IGNORE_EVENT, "no change is waiting")
    head = _get(payload, "pull_request", "head", "sha")
    if head == held.get("head_sha"):
        return Result(IngressAction.IGNORE_EVENT, "head unchanged")
    return _resume(deps, pk, execution, ("gate2",), "new_push")


def _ci(
    payload: dict[str, Any],
    headers: Mapping[str, str],
    deps: Deps,
    pk: str,
    execution: str,
) -> Result:
    ours = headers.get(APP_ID_HEADER)
    app = _get(payload, "check_suite", "app", "id")
    if not ours:
        return Result(IngressAction.IGNORE_EVENT, "no App ID header")
    if str(app) == ours:
        return Result(IngressAction.IGNORE_EVENT, "our own check suite")
    record = get_fields(deps.table, pk, PR)
    head = _get(payload, "check_suite", "head_sha")
    if record.get("execution") != execution or head != record.get("head_sha"):
        return Result(IngressAction.IGNORE_EVENT, "not the verified head")
    conclusion = str(_get(payload, "check_suite", "conclusion") or "")
    result = "green" if conclusion in GREEN else "red"
    before = get_fields(deps.table, pk, ci_sk(str(head))).get("outcome")
    if before == "red":
        result = "red"
    replace(
        deps.table,
        pk,
        ci_sk(str(head)),
        execution=execution,
        outcome=result,
        conclusion=conclusion,
        suite=_int(_get(payload, "check_suite", "id")),
        at=iso(deps.now()),
    )
    return _resume(deps, pk, execution, ("ci",), result)


# --- helpers ---------------------------------------------------------------------


def _resume(
    deps: Deps,
    pk: str,
    execution: str,
    gates: tuple[str, ...],
    result: str,
) -> Result:
    """Send ``result`` to the first of ``gates`` waiting for execution."""
    for gate in gates:
        held = _waiting(deps.table, pk, execution, gate)
        if held is None:
            continue
        try:
            deps.sfn.send_task_success(
                taskToken=held["token"],
                output=json.dumps({"outcome": result}),
            )
        except Exception as exc:
            if _code(exc) not in GONE_TOKEN_CODES:
                raise
            result = "expired"
        held.pop("token", None)
        replace(
            deps.table,
            pk,
            token_sk(gate),
            **held,
            answered=result,
            answered_at=iso(deps.now()),
        )
        return Result(IngressAction.RESUME, f"{gate} {result}")
    return Result(
        IngressAction.IGNORE_EVENT, f"recorded; {gates[0]} not waiting"
    )


def _waiting(
    table: TableLike, pk: str, execution: str, gate: str
) -> dict[str, Any] | None:
    held = get_fields(table, pk, token_sk(gate))
    if held.get("execution") != execution or not held.get("token"):
        return None
    return held


def _payload_issue(
    name: str,
    payload: Mapping[str, Any],
    table: TableLike,
    repo_id: int | None,
) -> int | None:
    """The factory issue an event is about (None if none)."""
    if name in ("issues", "issue_comment"):
        return _int(_get(payload, "issue", "number"))
    if repo_id is None:
        return None
    if name in ("pull_request", "pull_request_review"):
        pulls = [payload.get("pull_request")]
    elif name == "check_suite":
        pulls = list(_get(payload, "check_suite", "pull_requests") or [])
    else:
        return None
    for pull in pulls:
        if not isinstance(pull, Mapping):
            continue
        ref = _get(pull, "head", "ref")
        match = BRANCH_RE.fullmatch(ref) if isinstance(ref, str) else None
        number = _int(pull.get("number"))
        if match is None or number is None:
            continue
        issue, n = int(match[1]), int(match[2])
        if issue < 1 or n < 1:
            continue
        record = get_fields(table, item_pk(repo_id, issue), PR)
        if record.get("number") == number and record.get(
            "execution"
        ) == execution_name(repo_id, issue, n):
            return issue
    return None


def _counter(table: TableLike, repo_id: int | None, issue: int | None) -> int:
    if repo_id is None or issue is None:
        return 0
    held = table.get(item_pk(repo_id, issue), COUNTER)
    return int(held["n"]) if held and "n" in held else 0


def _permission(deps: Deps, payload: Mapping[str, Any], login: str) -> str:
    keys = {
        "repo_id": _int(_get(payload, "repository", "id")),
        "repo": _get(payload, "repository", "full_name"),
        "installation": _int(_get(payload, "installation", "id")),
    }
    try:
        return str(deps.permission(keys, login))
    except Exception as exc:  # noqa: BLE001 - fail closed
        common.log("permission_unavailable", error=type(exc).__name__)
        return "none"


def _approver(login: str, allowlist: set[str], permission: str) -> bool:
    allowed = {name.casefold() for name in allowlist}
    return login.casefold() in allowed and permission in WRITE_PERMISSIONS


def _digest(payload: Mapping[str, Any]) -> str:
    """``Issue.digest`` of the payload's issue (title and body)."""
    title = _get(payload, "issue", "title") or ""
    body = _get(payload, "issue", "body") or ""
    return hashlib.sha256(f"{title}\0{body}".encode()).hexdigest()


def _get(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, Mapping):
            return None
        data = data.get(key)
    return data


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        return str((response.get("Error") or {}).get("Code", ""))
    return ""


# --- entry point -----------------------------------------------------------------


def _github_permission(secrets: common.Secrets) -> Permission:
    def permission(keys: Mapping[str, Any], login: str) -> str:
        gh = common.github(keys, secrets)
        return str(gh.collaborator_permission(login))

    return permission


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("ingress")
    deps = Deps(
        table=common.table(),
        sfn=common.client("stepfunctions"),
        params=common.params(),
        secret=lambda: secrets.get("webhook-secret").encode("utf-8"),
        permission=_github_permission(secrets),
        machine_arn=common.require("STATE_MACHINE"),
    )
    return run(event, deps)
