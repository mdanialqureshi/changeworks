"""Webhook ingress: signature check, delivery headers, start/resume rules.

DESIGN §2.1 (Ingress Lambda) and §2.2 step 1. The ingress handler does,
in order:

1. ``verify_signature`` on the raw body (constant time); 401 on failure.
2. ``Delivery.from_headers``; 400 when a header is missing or malformed.
3. Look up ``DELIVERY#<id>`` (kept ``dedupe_ttl_seconds``), the sender's
   repository permission, the approver allowlist, the ``pause`` flag and
   the ``ITEM#`` run counter, then call the pure ``decide``.
4. Act on the ``IngressDecision``: start or resume the named execution,
   or answer 202 and do nothing.

``decide`` checks in this order: duplicate delivery, event shape, kill
switch, sender. Rules chosen here where the design is silent:

* Events from bot accounts (``sender.type == "Bot"``, which includes the
  App itself) are ignored, so the factory can never trigger itself.
* ``issue_comment`` on a pull request is ignored: Gate 1 commands live on
  the issue, and Gate 2 is a PR review.
* A ``/changeworks `` command must be the first characters of the
  comment body (no leading whitespace), as GitHub stores it.
* ``pull_request_review`` events are resumed only when the caller passes
  ``pr_issue`` (the issue the factory recorded for that PR in ``ITEM#``);
  otherwise the PR is not the factory's and the event is ignored.
* Allowlist logins are compared case-insensitively (GitHub logins are).
* The allowlist applies to the ``factory:candidate`` label only; comments
  and reviews need ``write``+ here, and the gates re-check the allowlist.
* While paused, resumes are refused too; an approval sent during a pause
  must be sent again afterwards.
* ``current_n`` is the ``ITEM#`` counter now (0 = no execution yet). A
  start uses ``current_n + 1``, and the caller writes it with the
  condition ``n = current_n`` so concurrent deliveries cannot both start.
  A resume targets execution ``current_n``; with none, it is ignored.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from changeworks.gates import WRITE_PERMISSIONS

dedupe_ttl_seconds = 7 * 24 * 3600

CANDIDATE_LABEL = "factory:candidate"
COMMAND_PREFIX = "/changeworks "

SIGNATURE_HEADER = "X-Hub-Signature-256"
EVENT_HEADER = "X-GitHub-Event"
DELIVERY_HEADER = "X-GitHub-Delivery"

MAX_EXECUTION_NAME = 80
_SIGNATURE_RE = re.compile(r"sha256=[0-9a-f]{64}")
_EXECUTION_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
_EVENT_RE = re.compile(r"[a-z_]{1,64}")
_DELIVERY_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


def verify_signature(secret: bytes, body: bytes, header: str | None) -> bool:
    """True only if ``header`` is ``sha256=<hex>`` of HMAC(secret, body)."""
    if not secret or not header or not _SIGNATURE_RE.fullmatch(header):
        return False
    digest = hmac.new(secret, body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}".encode("ascii")
    return hmac.compare_digest(expected, header.encode("ascii"))


@dataclass(frozen=True)
class Delivery:
    """The GitHub headers ingress needs from one webhook delivery."""

    event: str
    delivery_id: str
    signature: str | None

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> Delivery:
        """Read headers case-insensitively; ValueError if one is bad."""
        lower = {str(k).lower(): v for k, v in headers.items()}
        event = lower.get(EVENT_HEADER.lower())
        delivery_id = lower.get(DELIVERY_HEADER.lower())
        if not isinstance(event, str) or not _EVENT_RE.fullmatch(event):
            raise ValueError(f"missing or malformed {EVENT_HEADER}")
        if not isinstance(delivery_id, str) or not _DELIVERY_RE.fullmatch(
            delivery_id
        ):
            raise ValueError(f"missing or malformed {DELIVERY_HEADER}")
        signature = lower.get(SIGNATURE_HEADER.lower())
        return cls(event, delivery_id, signature)


def is_valid_execution_name(name: str) -> bool:
    """Step Functions name rules: 1-80 chars of ``[A-Za-z0-9_-]``."""
    return bool(_EXECUTION_NAME_RE.fullmatch(name))


def execution_name(repo_id: int, issue: int, n: int) -> str:
    """``W-<repoId>-<issue>-<n>``; ValueError if it breaks the rules."""
    for label, value in (("repo_id", repo_id), ("issue", issue), ("n", n)):
        if not _positive_int(value):
            raise ValueError(f"{label} must be a positive int: {value!r}")
    name = f"W-{repo_id}-{issue}-{n}"
    if not is_valid_execution_name(name):
        raise ValueError(f"invalid execution name: {name!r}")
    return name


class IngressAction(StrEnum):
    IGNORE_DUPLICATE = "ignore_duplicate"
    IGNORE_EVENT = "ignore_event"
    REFUSE_PAUSED = "refuse_paused"
    REFUSE_SENDER = "refuse_sender"
    START = "start"
    RESUME = "resume"


@dataclass(frozen=True)
class IngressDecision:
    """What ingress does with one delivery, and why."""

    action: IngressAction
    reason: str
    repo_id: int | None = None
    issue: int | None = None
    n: int | None = None
    execution_name: str | None = None
    sender: str | None = None

    @property
    def runs(self) -> bool:
        """True when an execution is started or resumed."""
        return self.action in (IngressAction.START, IngressAction.RESUME)


@dataclass(frozen=True)
class _Trigger:
    action: IngressAction
    repo_id: int
    issue: int
    sender: str


def decide(
    event: str,
    payload: Mapping[str, Any],
    *,
    delivery_seen: bool,
    sender_permission: str,
    allowlist: set[str],
    paused: bool,
    current_n: int = 0,
    pr_issue: int | None = None,
) -> IngressDecision:
    """Pure ingress rule; see the module docstring for the order."""
    if delivery_seen:
        return IngressDecision(IngressAction.IGNORE_DUPLICATE, "seen")
    trigger = _trigger(event, payload, pr_issue)
    if isinstance(trigger, str):
        return IngressDecision(IngressAction.IGNORE_EVENT, trigger)
    base = {
        "repo_id": trigger.repo_id,
        "issue": trigger.issue,
        "sender": trigger.sender,
    }
    if paused:
        return IngressDecision(
            IngressAction.REFUSE_PAUSED, "kill switch is on", **base
        )
    if sender_permission not in WRITE_PERMISSIONS:
        return IngressDecision(
            IngressAction.REFUSE_SENDER,
            f"permission {sender_permission!r} is below write",
            **base,
        )
    if trigger.action is IngressAction.START:
        allowed = {login.casefold() for login in allowlist}
        if trigger.sender.casefold() not in allowed:
            return IngressDecision(
                IngressAction.REFUSE_SENDER,
                "label added by a login not on the allowlist",
                **base,
            )
        n = current_n + 1
        reason = f"{CANDIDATE_LABEL} added"
    else:
        if current_n < 1:
            return IngressDecision(
                IngressAction.IGNORE_EVENT, "no execution to resume", **base
            )
        n = current_n
        reason = f"{event} for a waiting execution"
    name = execution_name(trigger.repo_id, trigger.issue, n)
    return IngressDecision(
        trigger.action, reason, n=n, execution_name=name, **base
    )


def _trigger(
    event: str, payload: Mapping[str, Any], pr_issue: int | None
) -> _Trigger | str:
    """The start/resume trigger, or the reason the event is ignored."""
    action = payload.get("action")
    sender = payload.get("sender")
    repository = payload.get("repository")
    if not isinstance(sender, Mapping) or not isinstance(repository, Mapping):
        return "payload has no sender or repository"
    login = sender.get("login")
    repo_id = repository.get("id")
    if not isinstance(login, str) or not login or not _positive_int(repo_id):
        return "payload has no sender login or repository id"
    if sender.get("type") == "Bot":
        return "sender is a bot"
    issue_obj = payload.get("issue")
    if event == "issues":
        if action != "labeled":
            return f"issues action {action!r} is not labeled"
        label = payload.get("label")
        name = label.get("name") if isinstance(label, Mapping) else None
        if name != CANDIDATE_LABEL:
            return f"label {name!r} is not {CANDIDATE_LABEL}"
        trigger_action = IngressAction.START
        issue = _issue_number(issue_obj)
    elif event == "issue_comment":
        if action != "created":
            return f"issue_comment action {action!r} is not created"
        comment = payload.get("comment")
        body = comment.get("body") if isinstance(comment, Mapping) else None
        if not isinstance(body, str) or not body.startswith(COMMAND_PREFIX):
            return "comment is not a /changeworks command"
        if isinstance(issue_obj, Mapping) and "pull_request" in issue_obj:
            return "comment is on a pull request"
        trigger_action = IngressAction.RESUME
        issue = _issue_number(issue_obj)
    elif event == "pull_request_review":
        if action != "submitted":
            return f"review action {action!r} is not submitted"
        if pr_issue is None:
            return "pull request is not a factory PR"
        trigger_action = IngressAction.RESUME
        issue = pr_issue
    else:
        return f"event {event!r} is not handled"
    if not _positive_int(issue):
        return "payload has no issue number"
    return _Trigger(trigger_action, repo_id, issue, login)


def _issue_number(issue_obj: object) -> int | None:
    if not isinstance(issue_obj, Mapping):
        return None
    number = issue_obj.get("number")
    return number if _positive_int(number) else None


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
