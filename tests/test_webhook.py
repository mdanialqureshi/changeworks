import hashlib
import hmac

import pytest

from changeworks.github.webhook import (
    CANDIDATE_LABEL,
    Delivery,
    IngressAction,
    decide,
    dedupe_ttl_seconds,
    execution_name,
    is_valid_execution_name,
    verify_signature,
)

SECRET = b"webhook-secret"
BODY = b'{"action":"labeled"}'
ALLOW = {"Maintainer"}


def sign(body: bytes, secret: bytes = SECRET) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


# --- signatures -----------------------------------------------------------


def test_valid_signature():
    assert verify_signature(SECRET, BODY, sign(BODY))


def test_wrong_secret():
    assert not verify_signature(SECRET, BODY, sign(BODY, b"other"))


def test_body_changed_by_one_byte():
    changed = BODY[:-1] + b"]"
    assert not verify_signature(SECRET, changed, sign(BODY))


@pytest.mark.parametrize("header", [None, ""])
def test_missing_signature(header):
    assert not verify_signature(SECRET, BODY, header)


@pytest.mark.parametrize(
    "header",
    [
        "sha1=" + "0" * 40,
        "sha256=",
        "sha256=xyz",
        "sha256=" + "0" * 63,
        "SHA256=" + hmac.new(SECRET, BODY, hashlib.sha256).hexdigest(),
        hmac.new(SECRET, BODY, hashlib.sha256).hexdigest(),
        "sha256=é" + "0" * 63,
    ],
)
def test_malformed_signature(header):
    assert not verify_signature(SECRET, BODY, header)


def test_empty_secret_never_verifies():
    assert not verify_signature(b"", BODY, sign(BODY, b""))


def test_dedupe_ttl_is_seven_days():
    assert dedupe_ttl_seconds == 604800


# --- delivery headers -----------------------------------------------------


def test_delivery_headers_case_insensitive():
    d = Delivery.from_headers(
        {
            "x-github-event": "issues",
            "X-GITHUB-DELIVERY": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
            "X-Hub-Signature-256": "sha256=abc",
        }
    )
    assert d.event == "issues"
    assert d.delivery_id == "72d3162e-cc78-11e3-81ab-4c9367dc0958"
    assert d.signature == "sha256=abc"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-GitHub-Delivery": "abc"},
        {"X-GitHub-Event": "issues"},
        {"X-GitHub-Event": "Issues!", "X-GitHub-Delivery": "abc"},
        {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "a b"},
        {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "x" * 65},
    ],
)
def test_delivery_headers_bad(headers):
    with pytest.raises(ValueError):
        Delivery.from_headers(headers)


# --- execution names ------------------------------------------------------


def test_execution_name_format():
    assert execution_name(123456, 42, 3) == "W-123456-42-3"


@pytest.mark.parametrize(
    "args", [(0, 1, 1), (1, -1, 1), (1, 1, 0), (True, 1, 1), ("1", 1, 1)]
)
def test_execution_name_rejects_bad_parts(args):
    with pytest.raises(ValueError):
        execution_name(*args)


def test_execution_name_too_long():
    with pytest.raises(ValueError):
        execution_name(10**40, 10**20, 10**20)


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("W-1-2-3", True),
        ("a_b-C9", True),
        ("x" * 80, True),
        ("x" * 81, False),
        ("", False),
        ("W 1", False),
        ("W:1", False),
        ("W*1", False),
        ("W-é", False),
    ],
)
def test_name_rules(name, ok):
    assert is_valid_execution_name(name) is ok


# --- decide ---------------------------------------------------------------


def labeled(label=CANDIDATE_LABEL, login="Maintainer", **extra):
    payload = {
        "action": "labeled",
        "label": {"name": label},
        "issue": {"number": 7},
        "repository": {"id": 99},
        "sender": {"login": login, "type": "User"},
    }
    payload.update(extra)
    return payload


def comment(body="/changeworks approve deadbeef", login="Someone"):
    return {
        "action": "created",
        "comment": {"body": body},
        "issue": {"number": 7},
        "repository": {"id": 99},
        "sender": {"login": login, "type": "User"},
    }


def review(action="submitted"):
    return {
        "action": action,
        "review": {"state": "approved"},
        "pull_request": {"number": 12},
        "repository": {"id": 99},
        "sender": {"login": "Someone", "type": "User"},
    }


def run(event, payload, **kw):
    args = {
        "delivery_seen": False,
        "sender_permission": "write",
        "allowlist": ALLOW,
        "paused": False,
    }
    args.update(kw)
    return decide(event, payload, **args)


def test_start_on_candidate_label():
    d = run("issues", labeled(), current_n=2)
    assert d.action is IngressAction.START
    assert d.execution_name == "W-99-7-3"
    assert (d.repo_id, d.issue, d.n, d.sender) == (99, 7, 3, "Maintainer")
    assert d.runs


def test_first_start_is_n1():
    assert run("issues", labeled()).execution_name == "W-99-7-1"


def test_allowlist_case_insensitive():
    d = run("issues", labeled(login="maintainer"))
    assert d.action is IngressAction.START


def test_duplicate_delivery_wins_over_everything():
    d = run("issues", labeled(), delivery_seen=True, paused=True)
    assert d.action is IngressAction.IGNORE_DUPLICATE
    assert not d.runs


def test_outsider_label_refused():
    d = run("issues", labeled(login="drive-by"), sender_permission="admin")
    assert d.action is IngressAction.REFUSE_SENDER
    assert "allowlist" in d.reason


@pytest.mark.parametrize("perm", ["read", "triage", "none", ""])
def test_low_permission_refused(perm):
    d = run("issues", labeled(), sender_permission=perm)
    assert d.action is IngressAction.REFUSE_SENDER


@pytest.mark.parametrize("perm", ["write", "maintain", "admin"])
def test_write_plus_accepted(perm):
    d = run("issues", labeled(), sender_permission=perm)
    assert d.action is IngressAction.START


def test_paused_refused():
    d = run("issues", labeled(), paused=True)
    assert d.action is IngressAction.REFUSE_PAUSED
    d = run("issue_comment", comment(), paused=True, current_n=1)
    assert d.action is IngressAction.REFUSE_PAUSED


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("push", labeled()),
        ("pull_request", labeled()),
        ("issues", labeled(label="bug")),
        ("issues", labeled(action="unlabeled")),
        ("issues", labeled(action="opened")),
        ("issues", labeled(sender={"login": "app[bot]", "type": "Bot"})),
        ("issues", labeled(issue={})),
        ("issues", labeled(repository={})),
        ("issues", {"action": "labeled"}),
        ("issue_comment", comment(body="looks good")),
        ("issue_comment", comment(body=" /changeworks approve x")),
        ("issue_comment", comment(body="/changeworksapprove")),
        ("issue_comment", {**comment(), "action": "edited"}),
        (
            "issue_comment",
            {**comment(), "issue": {"number": 7, "pull_request": {}}},
        ),
        ("pull_request_review", review(action="edited")),
    ],
)
def test_wrong_event_ignored(event, payload):
    d = run(event, payload, current_n=1, pr_issue=7)
    assert d.action is IngressAction.IGNORE_EVENT
    assert d.execution_name is None


def test_wrong_event_ignored_even_when_paused():
    d = run("push", labeled(), paused=True)
    assert d.action is IngressAction.IGNORE_EVENT


def test_comment_resumes_current_execution():
    d = run("issue_comment", comment(), current_n=2)
    assert d.action is IngressAction.RESUME
    assert d.execution_name == "W-99-7-2"


def test_comment_needs_write_not_allowlist():
    d = run("issue_comment", comment(login="not-listed"), current_n=1)
    assert d.action is IngressAction.RESUME
    d = run("issue_comment", comment(), current_n=1, sender_permission="read")
    assert d.action is IngressAction.REFUSE_SENDER


def test_comment_without_execution_ignored():
    d = run("issue_comment", comment(), current_n=0)
    assert d.action is IngressAction.IGNORE_EVENT


def test_review_resumes_factory_pr():
    d = run("pull_request_review", review(), current_n=1, pr_issue=7)
    assert d.action is IngressAction.RESUME
    assert d.execution_name == "W-99-7-1"


def test_review_on_foreign_pr_ignored():
    d = run("pull_request_review", review(), current_n=1)
    assert d.action is IngressAction.IGNORE_EVENT
