"""GitHub client: App auth, narrowed tokens, recorded responses, patches.

Every response comes from ``tests/fixtures/github/*.json``; nothing
touches the network.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from changeworks.github.client import (
    SCOPES,
    AppAuth,
    FilePatch,
    GitHubClient,
    GitHubError,
    HeadMoved,
    MergeBlocked,
    NotFound,
    PatchError,
    Response,
    StaticToken,
    TokenRefused,
    TokenSource,
    app_jwt,
    apply_file,
    changed_paths,
    parse_patch,
    urllib_transport,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "github"
REPO = "acme/quillstack"
R = f"/repos/{REPO}"
BASE = "4f2a6c1d9e8b7a6f5e4d3c2b1a09f8e7d6c5b4a3"
COMMIT = "c0ffee1234567890abcdef1234567890abcdef12"
NEW_TREE = "7b3c9e1f2a4d6b8c0e2f4a6b8d0c2e4f6a8b0d2e"
BRANCH = "changeworks/issue-7-1"
NOW = 1_795_600_800  # 2026-11-25T10:00:00Z

DOCS_PATCH = """\
diff --git a/docs/usage.md b/docs/usage.md
index 3b18e51..a0c1d2e 100644
--- a/docs/usage.md
+++ b/docs/usage.md
@@ -1,3 +1,3 @@
 # Usage
-Run `quill invoice`.
+Run `quill invoice --dry-run` first.
 That is all.
"""


def load(name: str) -> Response:
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    body = b"" if data["body"] is None else json.dumps(data["body"]).encode()
    return Response(data["status"], data["headers"], body)


class Replay:
    """A transport that answers from fixtures by (method, path)."""

    def __init__(self, routes: Mapping[tuple[str, str], str | list[str]]):
        self.routes = {k: v for k, v in routes.items()}
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> Response:
        parts = urlsplit(url)
        self.calls.append(
            {
                "method": method,
                "url": url,
                "path": parts.path,
                "query": parse_qs(parts.query),
                "headers": dict(headers),
                "body": json.loads(body) if body else None,
            }
        )
        key = (method, parts.path)
        if key not in self.routes:
            raise AssertionError(f"no recorded response for {key}")
        names = self.routes[key]
        if isinstance(names, list):
            name = names.pop(0) if len(names) > 1 else names[0]
        else:
            name = names
        return load(name)

    def scopes(self) -> list[str]:
        return [
            c["headers"]["Authorization"].removeprefix("Bearer tok-")
            for c in self.calls
        ]


class ScopedTokens(TokenSource):
    """``tok-<scope>``: lets a test see which scope each call used."""

    def token(self, scope: str) -> str:
        assert scope in SCOPES
        return f"tok-{scope}"


def client(
    routes: Mapping[tuple[str, str], Any],
) -> tuple[GitHubClient, Replay]:
    replay = Replay(routes)
    return GitHubClient(REPO, ScopedTokens(), replay), replay


@pytest.fixture(scope="module")
def rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


# --- App JWT and installation tokens -----------------------------------


def test_app_jwt_is_rs256_signed_with_short_lifetime(rsa_pem: bytes) -> None:
    jwt = app_jwt(123456, rsa_pem, NOW)
    header, payload, signature = jwt.split(".")
    assert json.loads(b64url_decode(header)) == {"alg": "RS256", "typ": "JWT"}
    claims = json.loads(b64url_decode(payload))
    assert claims == {"iat": NOW - 60, "exp": NOW + 540, "iss": "123456"}
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's 10-minute cap
    key = serialization.load_pem_private_key(rsa_pem, password=None)
    key.public_key().verify(  # type: ignore[union-attr]
        b64url_decode(signature),
        f"{header}.{payload}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_app_jwt_refuses_non_rsa_key() -> None:
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(TypeError):
        app_jwt(1, pem, NOW)


def test_scopes_are_narrowed_per_stage_as_designed() -> None:
    assert SCOPES["publish"] == {
        "contents": "write",
        "pull_requests": "write",
    }
    assert SCOPES["merge"] == {"contents": "write"}
    assert SCOPES["issues"] == {"issues": "write"}
    assert SCOPES["checks"] == {"checks": "write"}
    assert SCOPES["dispatch"] == {"actions": "write"}
    assert all(level == "read" for level in SCOPES["read"].values())
    for perms in SCOPES.values():
        assert not {"workflows", "administration", "statuses"} & set(perms)


def auth(rsa_pem: bytes, replay: Replay, clock: list[float]) -> AppAuth:
    return AppAuth(
        app_id=123456,
        private_key_pem=rsa_pem,
        installation_id=77,
        repository_id=501,
        transport=replay,
        clock=lambda: clock[0],
    )


TOKENS = "/app/installations/77/access_tokens"


def test_installation_token_asks_one_repo_and_scope_permissions(
    rsa_pem: bytes,
) -> None:
    replay = Replay({("POST", TOKENS): "access_token_publish"})
    token = auth(rsa_pem, replay, [NOW]).token("publish")
    assert token == "ghs_access_token_publish"
    (call,) = replay.calls
    assert call["body"] == {
        "repository_ids": [501],
        "permissions": {"contents": "write", "pull_requests": "write"},
    }
    jwt = call["headers"]["Authorization"].removeprefix("Bearer ")
    assert json.loads(b64url_decode(jwt.split(".")[1]))["iss"] == "123456"


def test_installation_tokens_cached_per_scope_until_near_expiry(
    rsa_pem: bytes,
) -> None:
    replay = Replay(
        {("POST", TOKENS): ["access_token_publish", "access_token_read"]}
    )
    clock = [float(NOW)]  # token expires 13:00, now 10:00
    tokens = auth(rsa_pem, replay, clock)
    tokens.token("publish")
    tokens.token("publish")
    assert len(replay.calls) == 1
    clock[0] = NOW + 3 * 3600 - 301  # 5 min + 1 s before expiry: reuse
    tokens.token("publish")
    assert len(replay.calls) == 1
    clock[0] = NOW + 3 * 3600 - 299  # inside the margin: refresh
    replay.routes[("POST", TOKENS)] = "access_token_publish"
    tokens.token("publish")
    assert len(replay.calls) == 2


def test_token_broader_than_asked_is_refused(rsa_pem: bytes) -> None:
    replay = Replay({("POST", TOKENS): "access_token_broad"})
    with pytest.raises(TokenRefused):
        auth(rsa_pem, replay, [NOW]).token("publish")


def test_token_with_write_where_read_was_asked_is_refused(
    rsa_pem: bytes,
) -> None:
    replay = Replay({("POST", TOKENS): "access_token_publish"})
    with pytest.raises(TokenRefused):
        auth(rsa_pem, replay, [NOW]).token("read")


def test_token_errors_and_unknown_scope(rsa_pem: bytes) -> None:
    replay = Replay({("POST", TOKENS): "access_token_401"})
    with pytest.raises(GitHubError) as info:
        auth(rsa_pem, replay, [NOW]).token("read")
    assert info.value.status == 401
    with pytest.raises(ValueError):
        auth(rsa_pem, replay, [NOW]).token("admin")
    with pytest.raises(ValueError):
        StaticToken("x").token("admin")


def test_app_auth_drives_client_calls(rsa_pem: bytes) -> None:
    replay = Replay(
        {
            ("POST", TOKENS): "access_token_read",
            ("GET", f"{R}/issues/7"): "issue",
        }
    )
    gh = GitHubClient(REPO, auth(rsa_pem, replay, [NOW]), replay)
    gh.get_issue(7)
    assert replay.calls[1]["headers"]["Authorization"] == (
        "Bearer ghs_access_token_read"
    )


# --- issues ------------------------------------------------------------


def test_get_issue_and_digest_ignores_updated_at() -> None:
    gh, replay = client({("GET", f"{R}/issues/7"): "issue"})
    issue = gh.get_issue(7)
    assert issue.number == 7
    assert issue.author == "outsider"
    assert issue.labels == ("factory:candidate",)
    assert issue.updated_at.isoformat() == "2026-11-25T10:15:00+00:00"
    assert not issue.is_pull_request
    assert replay.scopes() == ["read"]
    from dataclasses import replace
    from datetime import UTC, datetime

    later = replace(issue, updated_at=datetime(2027, 1, 1, tzinfo=UTC))
    assert later.digest == issue.digest
    assert replace(issue, body=issue.body + "!").digest != issue.digest
    assert replace(issue, title="x").digest != issue.digest


def test_list_comments_follows_pages() -> None:
    page2 = "/repositories/501/issues/7/comments"
    gh, replay = client(
        {
            ("GET", f"{R}/issues/7/comments"): "comments_page1",
            ("GET", page2): "comments_page2",
        }
    )
    comments = gh.list_comments(7)
    assert [c.id for c in comments] == [11, 12, 13]
    assert [c.is_bot for c in comments] == [False, True, False]
    assert replay.calls[0]["query"]["per_page"] == ["100"]


def test_pagination_never_sends_a_token_to_another_host() -> None:
    gh, replay = client(
        {("GET", f"{R}/issues/7/comments"): "comments_evil_next"}
    )
    with pytest.raises(ValueError, match="refusing"):
        gh.list_comments(7)
    assert len(replay.calls) == 1


def test_labels_add_and_remove() -> None:
    gh, replay = client(
        {
            ("POST", f"{R}/issues/7/labels"): "labels_added",
            ("DELETE", f"{R}/issues/7/labels/reason%3AR-HIGH-RISK"): (
                "label_missing"
            ),
            ("DELETE", f"{R}/issues/7/labels/factory%3Atriaged"): (
                "label_removed"
            ),
        }
    )
    gh.add_labels(7, ["type:bug", "factory:triaged", "type:bug"])
    assert replay.calls[0]["body"] == {
        "labels": ["factory:triaged", "type:bug"]
    }
    gh.add_labels(7, [])
    assert len(replay.calls) == 1
    gh.remove_label(7, "reason:R-HIGH-RISK")  # 404 is fine
    gh.remove_label(7, "factory:triaged")
    assert replay.scopes() == ["issues"] * 3


def test_create_comment_returns_id_with_issues_scope() -> None:
    gh, replay = client(
        {("POST", f"{R}/issues/7/comments"): "comment_created"}
    )
    assert gh.create_comment(7, "hello") == 77001
    assert replay.calls[0]["body"] == {"body": "hello"}
    assert replay.scopes() == ["issues"]


def test_collaborator_permission_roles() -> None:
    gh, _ = client(
        {
            ("GET", f"{R}/collaborators/maintainer/permission"): (
                "collaborator_maintain"
            ),
            ("GET", f"{R}/collaborators/auditor/permission"): (
                "collaborator_custom_role"
            ),
            ("GET", f"{R}/collaborators/stranger/permission"): (
                "collaborator_missing"
            ),
        }
    )
    assert gh.collaborator_permission("maintainer") == "maintain"
    assert gh.collaborator_permission("auditor") == "read"
    assert gh.collaborator_permission("stranger") == "none"


# --- contents and refs -------------------------------------------------


def test_policy_is_read_from_the_default_branch() -> None:
    gh, replay = client(
        {
            ("GET", R): "repo",
            ("GET", f"{R}/contents/factory.toml"): "contents_factory_toml",
        }
    )
    text = gh.get_default_branch_file("factory.toml")
    assert text is not None and 'check_script = "scripts/check.sh"' in text
    assert replay.calls[1]["query"]["ref"] == ["main"]


def test_missing_dir_and_large_files() -> None:
    gh, _ = client(
        {
            ("GET", f"{R}/contents/nope.toml"): "contents_missing",
            ("GET", f"{R}/contents/docs"): "contents_dir",
            ("GET", f"{R}/contents/big.md"): "contents_too_large",
        }
    )
    assert gh.get_file("nope.toml", "main") is None
    with pytest.raises(PatchError):
        gh.get_file("docs", "main")
    with pytest.raises(PatchError):
        gh.get_file("big.md", "main")
    with pytest.raises(ValueError):
        gh.get_file("../etc/passwd", "main")


def test_branch_sha_and_commit_tree() -> None:
    gh, _ = client(
        {
            ("GET", f"{R}/git/ref/heads/main"): "ref_main",
            ("GET", f"{R}/git/commits/{COMMIT}"): "commit_pushed",
        }
    )
    assert gh.branch_sha("main") == BASE
    assert gh.commit_tree(COMMIT) == NEW_TREE
    with pytest.raises(ValueError):
        gh.commit_tree("HEAD")


# --- actions -----------------------------------------------------------


def test_dispatch_workflow() -> None:
    path = f"{R}/actions/workflows/changeworks.yml/dispatches"
    gh, replay = client({("POST", path): "dispatched"})
    gh.dispatch_workflow("changeworks.yml", "main", {"stage": "implement"})
    assert replay.calls[0]["body"] == {
        "ref": "main",
        "inputs": {"stage": "implement"},
    }
    assert replay.scopes() == ["dispatch"]
    with pytest.raises(ValueError):
        gh.dispatch_workflow("x.yml", "main", {str(i): "v" for i in range(11)})
    with pytest.raises(TypeError):
        gh.dispatch_workflow("x.yml", "main", {"n": 1})  # type: ignore[dict-item]


# --- push a patch via the Git Data API ---------------------------------


def push_routes(
    overrides: dict[tuple[str, str], Any] | None = None,
) -> dict[tuple[str, str], Any]:
    routes: dict[tuple[str, str], Any] = {
        ("GET", f"{R}/git/commits/{BASE}"): "commit_base",
        ("GET", f"{R}/contents/docs/usage.md"): "contents_usage_md",
        ("POST", f"{R}/git/blobs"): "blob_created",
        ("POST", f"{R}/git/trees"): "tree_created",
        ("POST", f"{R}/git/commits"): "commit_created",
        ("POST", f"{R}/git/refs"): "ref_created",
        ("GET", f"{R}/git/ref/heads/{BRANCH}"): "ref_branch",
        ("GET", f"{R}/git/commits/{COMMIT}"): "commit_pushed",
    }
    routes.update(overrides or {})
    return routes


def test_push_patch_builds_blob_tree_commit_ref_and_rereads_tree() -> None:
    gh, replay = client(push_routes())
    result = gh.push_patch(BASE, BRANCH, DOCS_PATCH, "changeworks: W-501-7-1")
    assert result.tree_sha == NEW_TREE
    assert result.commit_sha == COMMIT
    assert result.base_sha == BASE
    calls = {(c["method"], c["path"]): c for c in replay.calls}
    content = calls[("GET", f"{R}/contents/docs/usage.md")]
    assert content["query"]["ref"] == [BASE]  # base SHA, not a branch
    blob = calls[("POST", f"{R}/git/blobs")]["body"]
    assert base64.b64decode(blob["content"]).decode() == (
        "# Usage\nRun `quill invoice --dry-run` first.\nThat is all.\n"
    )
    tree = calls[("POST", f"{R}/git/trees")]["body"]
    assert tree["base_tree"] == "9d1e2f3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9d0"
    assert tree["tree"] == [
        {
            "path": "docs/usage.md",
            "mode": "100644",
            "type": "blob",
            "sha": "a0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9",
        }
    ]
    commit = calls[("POST", f"{R}/git/commits")]["body"]
    assert commit["parents"] == [BASE]
    assert commit["tree"] == NEW_TREE
    ref = calls[("POST", f"{R}/git/refs")]["body"]
    assert ref == {"ref": f"refs/heads/{BRANCH}", "sha": COMMIT}
    assert set(replay.scopes()) == {"publish"}
    # the last two calls re-read the branch and its commit from GitHub
    assert [c["method"] for c in replay.calls[-2:]] == ["GET", "GET"]


def test_push_patch_force_moves_an_existing_factory_branch() -> None:
    gh, replay = client(
        push_routes(
            {
                ("POST", f"{R}/git/refs"): "ref_exists",
                ("PATCH", f"{R}/git/refs/heads/{BRANCH}"): "ref_updated",
            }
        )
    )
    gh.push_patch(BASE, BRANCH, DOCS_PATCH, "m")
    patch = [c for c in replay.calls if c["method"] == "PATCH"]
    assert patch[0]["body"] == {"sha": COMMIT, "force": True}


def test_push_patch_refuses_when_branch_moved_after_push() -> None:
    gh, _ = client(
        push_routes(
            {("GET", f"{R}/git/ref/heads/{BRANCH}"): "ref_branch_moved"}
        )
    )
    with pytest.raises(GitHubError, match="moved"):
        gh.push_patch(BASE, BRANCH, DOCS_PATCH, "m")


def test_push_patch_that_does_not_apply_creates_nothing() -> None:
    bad = DOCS_PATCH.replace(" That is all.", " That is not all.")
    gh, replay = client(push_routes())
    with pytest.raises(PatchError):
        gh.push_patch(BASE, BRANCH, bad, "m")
    assert all(c["method"] == "GET" for c in replay.calls)


def test_push_patch_validates_arguments_before_any_call() -> None:
    gh, replay = client({})
    with pytest.raises(ValueError):
        gh.push_patch("main", BRANCH, DOCS_PATCH, "m")
    with pytest.raises(ValueError):
        gh.push_patch(BASE, "../main", DOCS_PATCH, "m")
    with pytest.raises(PatchError):
        gh.push_patch(BASE, BRANCH, "", "m")
    assert replay.calls == []


# --- pull requests, reviews, checks ------------------------------------


def test_create_draft_pr_and_find_open_pr() -> None:
    gh, replay = client(
        {
            ("POST", f"{R}/pulls"): "pull_created",
            ("GET", f"{R}/pulls"): "pulls_open_one",
        }
    )
    pr = gh.create_draft_pr(BRANCH, "main", "Fix", "body")
    assert pr.number == 12 and pr.draft and pr.head_sha == COMMIT
    sent = replay.calls[0]["body"]
    assert sent["draft"] is True
    assert sent["maintainer_can_modify"] is False
    found = gh.open_pull_for(BRANCH)
    assert found is not None and found.number == 12
    assert replay.calls[1]["query"]["head"] == [f"acme:{BRANCH}"]
    assert replay.scopes() == ["publish", "read"]


def test_no_open_pr() -> None:
    gh, _ = client({("GET", f"{R}/pulls"): "pulls_open_none"})
    assert gh.open_pull_for(BRANCH) is None


def test_mark_ready_for_review_uses_graphql() -> None:
    gh, replay = client({("POST", "/graphql"): "graphql_ready"})
    gh.mark_ready_for_review("PR_kwDOAbc")
    assert replay.calls[0]["body"]["variables"] == {"id": "PR_kwDOAbc"}
    assert replay.scopes() == ["publish"]
    gh, _ = client({("POST", "/graphql"): "graphql_error"})
    with pytest.raises(GitHubError):
        gh.mark_ready_for_review("PR_kwDOAbc")


def test_request_review_and_check_run() -> None:
    gh, replay = client(
        {
            ("POST", f"{R}/pulls/12/requested_reviewers"): "review_requested",
            ("POST", f"{R}/check-runs"): "check_run_created",
        }
    )
    gh.request_review(12, ["maintainer"])
    run = gh.create_check_run(
        COMMIT, "changeworks/verify", "success", "Verified", "tree ok"
    )
    assert run == 88001
    body = replay.calls[1]["body"]
    assert body["head_sha"] == COMMIT
    assert body["status"] == "completed"
    assert body["conclusion"] == "success"
    assert replay.scopes() == ["publish", "checks"]


def test_get_pull_and_reviews() -> None:
    gh, _ = client(
        {
            ("GET", f"{R}/pulls/12"): "pull",
            ("GET", f"{R}/pulls/12/reviews"): "reviews",
        }
    )
    pr = gh.get_pull(12)
    assert (pr.head_sha, pr.base_ref, pr.draft) == (COMMIT, "main", False)
    reviews = gh.list_reviews(12)
    assert [(r.login, r.state) for r in reviews] == [
        ("maintainer", "CHANGES_REQUESTED"),
        ("maintainer", "APPROVED"),
        ("drive-by", "COMMENTED"),
    ]
    assert reviews[2].submitted_at is None


# --- merge -------------------------------------------------------------


MERGE = ("PUT", f"{R}/pulls/12/merge")


def test_merge_sends_verified_sha_and_squash() -> None:
    gh, replay = client({MERGE: "merge_ok"})
    assert gh.merge_pull(12, COMMIT) == "e1" * 20
    assert replay.calls[0]["body"] == {
        "sha": COMMIT,
        "merge_method": "squash",
    }
    assert replay.scopes() == ["merge"]


def test_merge_409_is_head_moved() -> None:
    gh, _ = client({MERGE: "merge_head_moved"})
    with pytest.raises(HeadMoved) as info:
        gh.merge_pull(12, COMMIT)
    assert info.value.status == 409


def test_merge_405_base_modified_is_base_moved() -> None:
    gh, _ = client({MERGE: "merge_base_moved"})
    with pytest.raises(MergeBlocked) as info:
        gh.merge_pull(12, COMMIT)
    assert info.value.base_moved


def test_merge_405_and_422_other_reasons_are_blocked() -> None:
    for name, status in (("merge_not_mergeable", 405), ("merge_invalid", 422)):
        gh, _ = client({MERGE: name})
        with pytest.raises(MergeBlocked) as info:
            gh.merge_pull(12, COMMIT)
        assert info.value.status == status
        assert not info.value.base_moved


def test_merge_refuses_a_non_sha_before_calling() -> None:
    gh, replay = client({})
    with pytest.raises(ValueError):
        gh.merge_pull(12, "main")
    assert replay.calls == []


def test_list_merged_pulls_with_reverts_and_regression_links() -> None:
    gh, replay = client({("GET", f"{R}/pulls"): "pulls_closed"})
    merged = {p.number: p for p in gh.list_merged_pulls("main")}
    assert set(merged) == {20, 18, 12, 15}  # 19 was never merged
    assert merged[20].reverts == 12
    assert merged[15].reverts is None  # reverts another repo's PR
    assert merged[18].regression_of == 12
    assert merged[12].reverts is None and merged[12].regression_of is None
    assert replay.calls[0]["query"]["state"] == ["closed"]
    assert replay.calls[0]["query"]["base"] == ["main"]


# --- errors and transport ----------------------------------------------


def test_unexpected_status_and_not_found() -> None:
    gh, _ = client(
        {
            ("GET", f"{R}/pulls/12"): "server_error",
            ("GET", f"{R}/issues/7"): "contents_missing",
        }
    )
    with pytest.raises(GitHubError) as info:
        gh.get_pull(12)
    assert info.value.status == 502
    with pytest.raises(NotFound):
        gh.get_issue(7)


def test_client_validates_repo_and_numbers() -> None:
    with pytest.raises(ValueError):
        GitHubClient("not a repo", StaticToken("t"), Replay({}))
    gh, _ = client({})
    with pytest.raises(ValueError):
        gh.get_issue(0)
    with pytest.raises(ValueError):
        gh.get_issue(True)  # type: ignore[arg-type]


def test_urllib_transport_refuses_plain_http() -> None:
    with pytest.raises(ValueError):
        urllib_transport()("GET", "http://api.github.com/x", {}, None)


def test_every_request_carries_api_version_and_user_agent() -> None:
    gh, replay = client({("GET", f"{R}/issues/7"): "issue"})
    gh.get_issue(7)
    headers = replay.calls[0]["headers"]
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["User-Agent"] == "changeworks"


# --- patch parsing and strict application ------------------------------


def one(patch: str) -> FilePatch:
    (change,) = parse_patch(patch)
    return change


def test_modify_applies_exactly() -> None:
    change = one(DOCS_PATCH)
    assert change.paths == ("docs/usage.md",)
    old = "# Usage\nRun `quill invoice`.\nThat is all.\n"
    assert apply_file(old, change) == (
        "# Usage\nRun `quill invoice --dry-run` first.\nThat is all.\n"
    )


def test_hunk_at_wrong_line_is_refused_no_fuzz() -> None:
    old = "\n# Usage\nRun `quill invoice`.\nThat is all.\n"  # shifted
    with pytest.raises(PatchError):
        apply_file(old, one(DOCS_PATCH))


def test_new_file_and_delete() -> None:
    added = one(
        "diff --git a/docs/new.md b/docs/new.md\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/docs/new.md\n"
        "@@ -0,0 +1,2 @@\n"
        "+# New\n"
        "+text\n"
    )
    assert added.old_path is None and added.new_path == "docs/new.md"
    assert apply_file(None, added) == "# New\ntext\n"
    deleted = one(
        "diff --git a/old.md b/old.md\n"
        "deleted file mode 100644\n"
        "index e69de29..0000000\n"
        "--- a/old.md\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-gone\n"
    )
    assert deleted.new_path is None
    assert apply_file("gone\n", deleted) is None
    with pytest.raises(PatchError):
        apply_file("gone\nmore\n", deleted)


def test_rename_and_mode_change() -> None:
    renamed = one(
        "diff --git a/a.md b/b.md\n"
        "similarity index 100%\n"
        "rename from a.md\n"
        "rename to b.md\n"
    )
    assert (renamed.old_path, renamed.new_path) == ("a.md", "b.md")
    assert apply_file("x\n", renamed) == "x\n"
    assert changed_paths(
        "diff --git a/a.md b/b.md\nsimilarity index 100%\n"
        "rename from a.md\nrename to b.md\n"
    ) == ["a.md", "b.md"]
    exe = one(
        "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
    )
    assert exe.mode == "100755"


def test_no_newline_at_end_of_file_both_ways() -> None:
    change = one(
        "diff --git a/a.md b/a.md\n"
        "index 1..2 100644\n"
        "--- a/a.md\n"
        "+++ b/a.md\n"
        "@@ -1,2 +1,2 @@\n"
        " one\n"
        "-two\n"
        "\\ No newline at end of file\n"
        "+two\n"
    )
    assert apply_file("one\ntwo", change) == "one\ntwo\n"
    with pytest.raises(PatchError):
        apply_file("one\ntwo\n", change)


def test_crlf_lines_are_kept() -> None:
    change = one(
        "diff --git a/a.md b/a.md\n"
        "index 1..2 100644\n"
        "--- a/a.md\n"
        "+++ b/a.md\n"
        "@@ -1 +1 @@\n"
        "-a\r\n"
        "+b\r\n"
    )
    assert apply_file("a\r\n", change) == "b\r\n"


@pytest.mark.parametrize(
    "patch",
    [
        (
            "diff --git a/x.png b/x.png\nindex 1..2 100644\n"
            "Binary files a/x.png and b/x.png differ\n"
        ),
        'diff --git "a/sp ace.md" "b/sp ace.md"\n',
        "diff --git a/../x b/../x\nindex 1..2 100644\n",
        "diff --git a/l b/l\nnew file mode 120000\n",
        "diff --git a/m b/m\nnew file mode 160000\n",
        "diff --git a/a b/a\ncopy from a\ncopy to b\n",
        (
            "diff --git a/a.md b/a.md\nindex 1..2 100644\n--- a/a.md\n"
            "+++ b/a.md\n@@ -1,2 +1,2 @@\n-x\n+y\n"
        ),
        "garbage\n",
        (
            "diff --git a/a.md b/a.md\nindex 1..2 100644\n"
            "diff --git a/a.md b/a.md\nindex 1..2 100644\n"
        ),
        "diff --git a/a.md b/a.md\n--- x/a.md\n+++ b/a.md\n",
    ],
    ids=[
        "binary",
        "quoted",
        "unsafe",
        "symlink",
        "submodule",
        "copy",
        "count-mismatch",
        "garbage",
        "duplicate",
        "bad-prefix",
    ],
)
def test_unsupported_patches_are_refused(patch: str) -> None:
    with pytest.raises(PatchError):
        parse_patch(patch)


def test_patch_over_200_kb_is_refused() -> None:
    with pytest.raises(PatchError):
        parse_patch("+" * (200 * 1024 + 1))


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_apply_matches_git_on_a_real_diff(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    before = {
        "src/a.py": "".join(f"line {i}\n" for i in range(40)),
        "docs/b.md": "keep\nold\n",
        "gone.md": "bye\n",
        "tail.txt": "no newline",
    }
    for path, text in before.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "base")
    after = dict(before)
    lines = before["src/a.py"].splitlines(keepends=True)
    lines[3] = "changed 3\n"
    lines.insert(30, "inserted\n")
    after["src/a.py"] = "".join(lines)
    after["docs/b.md"] = "keep\nnew\n"
    after["tail.txt"] = "no newline\nnow one\n"
    after["docs/c.md"] = "brand new\n"
    del after["gone.md"]
    (tmp_path / "gone.md").unlink()
    for path, text in after.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    git("add", "-A")
    diff = git("diff", "--cached", "--no-renames")
    for change in parse_patch(diff):
        old = before.get(change.old_path) if change.old_path else None
        new = apply_file(old, change)
        expected = after.get(change.new_path) if change.new_path else None
        assert new == expected, change.paths
    assert sorted(changed_paths(diff)) == sorted(set(before) | set(after))
