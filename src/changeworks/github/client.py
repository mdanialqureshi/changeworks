"""A small GitHub REST client for the stages (DESIGN §2.1, §2.2, §2.4).

Standard library HTTP only (``urllib.request``) behind an injectable
transport, so tests replay recorded responses and never touch the
network. The App signs an RS256 JWT with ``cryptography``, which must be
a runtime dependency of the Lambdas that build an :class:`AppAuth`.

Credentials (§2.4 "installation tokens narrowed per stage"). Every call
names a *scope*; :class:`AppAuth` mints an installation token for that
scope alone, limited to the one repository, and caches it until five
minutes before it expires:

| Scope      | Permissions                                 | Used by        |
|------------|---------------------------------------------|----------------|
| ``read``   | contents, issues, pull_requests: read       | every reader   |
| ``issues`` | issues: write                               | labels, comments|
| ``publish``| contents: write, pull_requests: write       | push, PR, review|
| ``merge``  | contents: write                             | merge          |
| ``checks`` | checks: write                               | check run      |
| ``dispatch``| actions: write                             | workflow runs  |

Rules decided here (the design is silent):

- **Narrowing is verified.** If GitHub grants a token any permission
  that was not asked for, or a higher level than asked (``metadata:
  read`` excepted, GitHub always adds it), the token is refused.
- **JWT** ``iat`` is now - 60 s (clock drift) and ``exp`` now + 540 s,
  inside GitHub's 10-minute limit.
- **Pagination** follows ``Link: rel="next"`` for at most
  ``MAX_PAGES`` pages of 100, and only to URLs on the same API host, so
  a token is never sent elsewhere.
- **Merge errors are typed.** 409 is :class:`HeadMoved` (the PR head is
  not ``sha``); 405 and 422 are :class:`MergeBlocked`, whose
  ``base_moved`` is true when GitHub says the branch is not up to date
  with the base. A squash merge is used: with the up-to-date rule, the
  squash commit's tree is the verified head's tree.
- **Collaborator permission** is the ``role_name`` when it is one of
  ``admin``, ``maintain``, ``write``, ``triage``, ``read``, else the
  legacy ``permission``; a 404 (not a collaborator) is ``none``.
- **Removing a label** that is not there (404) is not an error.
- **Workflow dispatch inputs** are strings, at most ten of them.
- **Pushing a patch** (Git Data API, no clone): the stored patch is a
  ``git diff`` (≤200 KB, text files only, modes 100644/100755). Each
  changed file's base content is read at the *base SHA* and the hunks
  are applied strictly: every context and removed line must match at
  the stated line number, with no fuzz and no offset. Binary patches,
  symlinks, submodules, C-quoted or unsafe paths raise
  :class:`PatchError`. Blobs, a tree on the base tree, a commit whose
  only parent is the base SHA, then the branch ref: created, or
  force-moved if it exists (``changeworks/`` branches are the
  factory's). The result's tree SHA is **re-read from GitHub** (the
  branch ref, then that commit), never taken from what was sent.
- **Reverts** of merged PRs are found from GitHub's revert-button body
  ``Reverts <owner>/<repo>#<n>``; ``regression-of: #<n>`` in a body is
  the factory's escape link (Day 26).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from changeworks.contract import is_unsafe

API = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "changeworks"
MAX_PAGES = 10
PER_PAGE = 100
MAX_PATCH_BYTES = 200 * 1024
MAX_DISPATCH_INPUTS = 10
TOKEN_REFRESH_MARGIN = 300  # seconds before expiry
JWT_BACKDATE = 60
JWT_LIFETIME = 540

SCOPES: dict[str, dict[str, str]] = {
    "read": {
        "contents": "read",
        "issues": "read",
        "pull_requests": "read",
    },
    "issues": {"issues": "write"},
    "publish": {"contents": "write", "pull_requests": "write"},
    "merge": {"contents": "write"},
    "checks": {"checks": "write"},
    "dispatch": {"actions": "write"},
}
"""Installation-token permissions per scope (see the module table)."""

ROLES = frozenset({"admin", "maintain", "write", "triage", "read"})
FILE_MODES = frozenset({"100644", "100755"})
_LEVEL = {"read": 1, "write": 2, "admin": 3}
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_REVERTS_RE = re.compile(
    r"^Reverts\s+([\w.-]+/[\w.-]+)#(\d+)\s*$", re.MULTILINE
)
_REGRESSION_RE = re.compile(r"regression-of:?\s*#(\d+)", re.IGNORECASE)
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


# --- transport ---------------------------------------------------------


@dataclass(frozen=True)
class Response:
    """One HTTP response. Header names are lowercased."""

    status: int
    headers: Mapping[str, str]
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None


Transport = Callable[[str, str, Mapping[str, str], bytes | None], Response]
"""``(method, url, headers, body) -> Response``; never raises for an
HTTP status, only for a network failure."""


def urllib_transport(timeout: float = 10.0) -> Transport:
    """The real transport: ``urllib.request``, HTTP errors as responses."""

    def send(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        if not url.startswith("https://"):
            raise ValueError(f"refusing a non-https URL: {url}")
        request = urllib.request.Request(
            url, data=body, headers=dict(headers), method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                return Response(
                    reply.status, _lower(reply.headers.items()), reply.read()
                )
        except urllib.error.HTTPError as exc:
            return Response(exc.code, _lower(exc.headers.items()), exc.read())

    return send


def _lower(items: Iterable[tuple[str, str]]) -> dict[str, str]:
    return {key.lower(): value for key, value in items}


# --- errors ------------------------------------------------------------


class GitHubError(Exception):
    """A GitHub call answered with an unexpected status."""

    def __init__(self, status: int, message: str, body: Any = None) -> None:
        super().__init__(f"GitHub {status}: {message}")
        self.status = status
        self.message = message
        self.body = body


class NotFound(GitHubError):
    """404."""


class HeadMoved(GitHubError):
    """409 on merge: the PR head is not the SHA we verified."""


class MergeBlocked(GitHubError):
    """405 or 422 on merge: GitHub (rulesets, checks, draft) said no."""

    @property
    def base_moved(self) -> bool:
        text = self.message.casefold()
        return "up to date" in text or "base branch was modified" in text


class TokenRefused(GitHubError):
    """An installation token came back broader than was asked for."""


class PatchError(ValueError):
    """A stored patch cannot be pushed exactly; publish refuses."""


# --- App auth ----------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(app_id: str | int, private_key_pem: bytes, now: int) -> str:
    """An RS256 JWT that authenticates as the App for ~9 minutes."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TypeError("a GitHub App key is an RSA private key")
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iat": now - JWT_BACKDATE,
        "exp": now + JWT_LIFETIME,
        "iss": str(app_id),
    }
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, payload)
    )
    signature = key.sign(
        signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
    )
    return f"{signing_input}.{_b64url(signature)}"


class TokenSource:
    """Anything that returns a bearer token for a scope."""

    def token(self, scope: str) -> str:  # pragma: no cover - protocol
        raise NotImplementedError


@dataclass
class AppAuth(TokenSource):
    """Installation tokens, one per scope, for one repository."""

    app_id: str | int
    private_key_pem: bytes
    installation_id: int
    repository_id: int
    transport: Transport
    clock: Callable[[], float] = time.time
    api: str = API
    _cache: dict[str, tuple[str, float]] = field(default_factory=dict)

    def token(self, scope: str) -> str:
        if scope not in SCOPES:
            raise ValueError(f"unknown scope: {scope!r}")
        now = self.clock()
        cached = self._cache.get(scope)
        if cached is not None and cached[1] - now > TOKEN_REFRESH_MARGIN:
            return cached[0]
        jwt = app_jwt(self.app_id, self.private_key_pem, int(now))
        wanted = SCOPES[scope]
        body = {
            "repository_ids": [self.repository_id],
            "permissions": wanted,
        }
        url = f"{self.api}/app/installations/{self.installation_id}"
        response = self.transport(
            "POST",
            url + "/access_tokens",
            _headers(jwt, json_body=True),
            json.dumps(body).encode(),
        )
        if response.status != 201:
            raise _error(response)
        data = response.json()
        _check_narrowed(wanted, data.get("permissions") or {})
        expires = _parse_time(data["expires_at"]).timestamp()
        self._cache[scope] = (data["token"], expires)
        return data["token"]


@dataclass
class StaticToken(TokenSource):
    """One token for every scope (local tools; never in a Lambda)."""

    value: str

    def token(self, scope: str) -> str:
        if scope not in SCOPES:
            raise ValueError(f"unknown scope: {scope!r}")
        return self.value


def _check_narrowed(wanted: Mapping[str, str], got: Mapping[str, str]) -> None:
    for name, level in got.items():
        if name == "metadata" and level == "read":
            continue
        asked = wanted.get(name)
        if asked is None or _LEVEL.get(level, 99) > _LEVEL[asked]:
            raise TokenRefused(
                201, f"token grants {name}:{level}, asked {wanted}"
            )


def _headers(token: str, *, json_body: bool = False) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _error(response: Response) -> GitHubError:
    try:
        data = response.json()
    except ValueError:
        data = None
    message = ""
    if isinstance(data, dict):
        message = str(data.get("message", ""))
    message = message or response.body[:200].decode("utf-8", "replace")
    cls = NotFound if response.status == 404 else GitHubError
    return cls(response.status, message, data)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


# --- records -----------------------------------------------------------


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    state: str
    author: str
    updated_at: datetime
    labels: tuple[str, ...]
    is_pull_request: bool = False

    @property
    def digest(self) -> str:
        """SHA-256 of title and body: what "edited" means for Gate 1."""
        text = f"{self.title}\0{self.body}".encode()
        return hashlib.sha256(text).hexdigest()


@dataclass(frozen=True)
class IssueComment:
    id: int
    login: str
    body: str
    created_at: datetime
    is_bot: bool


@dataclass(frozen=True)
class PullRequest:
    number: int
    node_id: str
    state: str
    draft: bool
    merged: bool
    head_sha: str
    head_ref: str
    base_ref: str
    html_url: str


@dataclass(frozen=True)
class PullReview:
    id: int
    login: str
    state: str
    commit_id: str
    submitted_at: datetime | None


@dataclass(frozen=True)
class MergedPull:
    number: int
    title: str
    head_ref: str
    merged_at: datetime
    merge_commit_sha: str | None
    reverts: int | None
    regression_of: int | None


@dataclass(frozen=True)
class PushResult:
    branch: str
    base_sha: str
    commit_sha: str
    tree_sha: str


# --- the client --------------------------------------------------------


class GitHubClient:
    """The calls the stages make, for one repository (``owner/name``)."""

    def __init__(
        self,
        repo: str,
        tokens: TokenSource,
        transport: Transport,
        api: str = API,
    ) -> None:
        if not _REPO_RE.match(repo):
            raise ValueError(f"not an owner/name repository: {repo!r}")
        self.repo = repo
        self._tokens = tokens
        self._transport = transport
        self._api = api.rstrip("/")

    # issues ------------------------------------------------------------

    def get_issue(self, number: int) -> Issue:
        data = self._json("GET", f"/issues/{_int(number)}", "read")
        return Issue(
            number=data["number"],
            title=data.get("title") or "",
            body=data.get("body") or "",
            state=data["state"],
            author=(data.get("user") or {}).get("login", ""),
            updated_at=_parse_time(data["updated_at"]),
            labels=tuple(label["name"] for label in data.get("labels", [])),
            is_pull_request="pull_request" in data,
        )

    def list_comments(self, number: int) -> list[IssueComment]:
        rows = self._pages(f"/issues/{_int(number)}/comments", "read")
        return [
            IssueComment(
                id=row["id"],
                login=(row.get("user") or {}).get("login", ""),
                body=row.get("body") or "",
                created_at=_parse_time(row["created_at"]),
                is_bot=(row.get("user") or {}).get("type") == "Bot",
            )
            for row in rows
        ]

    def add_labels(self, number: int, labels: Iterable[str]) -> None:
        names = sorted(set(labels))
        if names:
            self._json(
                "POST",
                f"/issues/{_int(number)}/labels",
                "issues",
                body={"labels": names},
            )

    def remove_label(self, number: int, label: str) -> None:
        name = urllib.parse.quote(label, safe="")
        try:
            self._call(
                "DELETE", f"/issues/{_int(number)}/labels/{name}", "issues"
            )
        except NotFound:
            return

    def create_comment(self, number: int, body: str) -> int:
        data = self._json(
            "POST",
            f"/issues/{_int(number)}/comments",
            "issues",
            body={"body": body},
            ok=(201,),
        )
        return int(data["id"])

    def collaborator_permission(self, login: str) -> str:
        who = urllib.parse.quote(login, safe="")
        try:
            data = self._json(
                "GET", f"/collaborators/{who}/permission", "read"
            )
        except NotFound:
            return "none"
        role = data.get("role_name")
        if role in ROLES:
            return str(role)
        return str(data.get("permission") or "none")

    # contents and refs -------------------------------------------------

    def default_branch(self) -> str:
        data = self._json("GET", "", "read")
        return str(data["default_branch"])

    def get_file(self, path: str, ref: str) -> str | None:
        """A text file's content at ``ref``, or None if absent."""
        if is_unsafe(path):
            raise ValueError(f"unsafe path: {path!r}")
        raw = self._file_bytes(path, ref, "read")
        return None if raw is None else _utf8(raw, path)

    def get_default_branch_file(self, path: str) -> str | None:
        """A file from the default branch (policy is read only there)."""
        return self.get_file(path, self.default_branch())

    def branch_sha(self, branch: str) -> str:
        data = self._json("GET", f"/git/ref/heads/{_branch(branch)}", "read")
        return str(data["object"]["sha"])

    def commit_tree(self, sha: str) -> str:
        data = self._json("GET", f"/git/commits/{_sha(sha)}", "read")
        return str(data["tree"]["sha"])

    # actions -----------------------------------------------------------

    def dispatch_workflow(
        self, workflow: str, ref: str, inputs: Mapping[str, str]
    ) -> None:
        if len(inputs) > MAX_DISPATCH_INPUTS:
            raise ValueError("a workflow dispatch takes at most 10 inputs")
        if not all(isinstance(v, str) for v in inputs.values()):
            raise TypeError("workflow dispatch inputs are strings")
        name = urllib.parse.quote(workflow, safe="")
        self._call(
            "POST",
            f"/actions/workflows/{name}/dispatches",
            "dispatch",
            body={"ref": ref, "inputs": dict(inputs)},
            ok=(204,),
        )

    # publish -----------------------------------------------------------

    def push_patch(
        self, base_sha: str, branch: str, patch: str, message: str
    ) -> PushResult:
        """Commit ``patch`` on ``base_sha`` and point ``branch`` at it."""
        base_sha, branch = _sha(base_sha), _branch(branch)
        files = parse_patch(patch)
        if not files:
            raise PatchError("the patch changes no file")
        base_commit = self._json("GET", f"/git/commits/{base_sha}", "publish")
        entries: list[dict[str, Any]] = []
        for change in files:
            old = None
            if change.old_path is not None:
                raw = self._file_bytes(change.old_path, base_sha, "publish")
                if raw is None:
                    raise PatchError(f"{change.old_path} is not in the base")
                old = _utf8(raw, change.old_path)
            elif change.new_path is not None:
                exists = self._file_bytes(change.new_path, base_sha, "publish")
                if exists is not None:
                    raise PatchError(f"{change.new_path} already exists")
            new = apply_file(old, change)
            if change.old_path is not None and (
                change.new_path != change.old_path
            ):
                entries.append(_tree_delete(change.old_path))
            if change.new_path is not None and new is not None:
                blob = self._json(
                    "POST",
                    "/git/blobs",
                    "publish",
                    body={
                        "content": base64.b64encode(new.encode()).decode(),
                        "encoding": "base64",
                    },
                    ok=(201,),
                )
                entries.append(
                    {
                        "path": change.new_path,
                        "mode": change.mode,
                        "type": "blob",
                        "sha": blob["sha"],
                    }
                )
        tree = self._json(
            "POST",
            "/git/trees",
            "publish",
            body={"base_tree": base_commit["tree"]["sha"], "tree": entries},
            ok=(201,),
        )
        commit = self._json(
            "POST",
            "/git/commits",
            "publish",
            body={
                "message": message,
                "tree": tree["sha"],
                "parents": [base_sha],
            },
            ok=(201,),
        )
        self._point_branch(branch, commit["sha"])
        # Re-read what GitHub now has at the branch, not what we sent.
        head = self._json("GET", f"/git/ref/heads/{branch}", "publish")
        head_sha = str(head["object"]["sha"])
        if head_sha != commit["sha"]:
            raise GitHubError(409, f"{branch} moved to {head_sha} on push")
        pushed = self._json("GET", f"/git/commits/{head_sha}", "publish")
        parents = [p["sha"] for p in pushed.get("parents", [])]
        if parents != [base_sha]:
            raise GitHubError(409, f"pushed commit's parents are {parents}")
        return PushResult(
            branch=branch,
            base_sha=base_sha,
            commit_sha=head_sha,
            tree_sha=str(pushed["tree"]["sha"]),
        )

    def open_pull_for(self, branch: str) -> PullRequest | None:
        """The open PR whose head is ``branch`` in this repo, if any."""
        owner = self.repo.split("/")[0]
        rows = self._pages(
            "/pulls",
            "read",
            query={"state": "open", "head": f"{owner}:{_branch(branch)}"},
        )
        return _pull(rows[0]) if rows else None

    def create_draft_pr(
        self, head: str, base: str, title: str, body: str
    ) -> PullRequest:
        data = self._json(
            "POST",
            "/pulls",
            "publish",
            body={
                "title": title,
                "head": _branch(head),
                "base": _branch(base),
                "body": body,
                "draft": True,
                "maintainer_can_modify": False,
            },
            ok=(201,),
        )
        return _pull(data)

    def update_pr_body(self, number: int, body: str) -> None:
        self._json(
            "PATCH", f"/pulls/{_int(number)}", "publish", body={"body": body}
        )

    def mark_ready_for_review(self, node_id: str) -> None:
        """Drafts cannot be merged; REST cannot un-draft, GraphQL can."""
        query = (
            "mutation($id: ID!) { markPullRequestReadyForReview("
            "input: {pullRequestId: $id}) { pullRequest { isDraft } } }"
        )
        data = self._request(
            "POST",
            f"{self._api}/graphql",
            "publish",
            body={"query": query, "variables": {"id": node_id}},
            ok=(200,),
        ).json()
        if not isinstance(data, dict) or data.get("errors"):
            raise GitHubError(200, f"graphql: {data.get('errors')}", data)

    def request_review(self, number: int, reviewers: Iterable[str]) -> None:
        names = sorted(set(reviewers))
        if names:
            self._json(
                "POST",
                f"/pulls/{_int(number)}/requested_reviewers",
                "publish",
                body={"reviewers": names},
                ok=(201,),
            )

    def create_check_run(
        self,
        head_sha: str,
        name: str,
        conclusion: str,
        title: str,
        summary: str,
        external_id: str = "",
    ) -> int:
        data = self._json(
            "POST",
            "/check-runs",
            "checks",
            body={
                "name": name,
                "head_sha": _sha(head_sha),
                "status": "completed",
                "conclusion": conclusion,
                "external_id": external_id,
                "output": {"title": title, "summary": summary},
            },
            ok=(201,),
        )
        return int(data["id"])

    # merge -------------------------------------------------------------

    def get_pull(self, number: int) -> PullRequest:
        return _pull(self._json("GET", f"/pulls/{_int(number)}", "read"))

    def list_reviews(self, number: int) -> list[PullReview]:
        rows = self._pages(f"/pulls/{_int(number)}/reviews", "read")
        return [
            PullReview(
                id=row["id"],
                login=(row.get("user") or {}).get("login", ""),
                state=str(row.get("state", "")),
                commit_id=str(row.get("commit_id") or ""),
                submitted_at=(
                    _parse_time(row["submitted_at"])
                    if row.get("submitted_at")
                    else None
                ),
            )
            for row in rows
        ]

    def merge_pull(self, number: int, sha: str, title: str = "") -> str:
        """Squash-merge only if the head is still ``sha``; the new SHA."""
        body: dict[str, Any] = {"sha": _sha(sha), "merge_method": "squash"}
        if title:
            body["commit_title"] = title
        response = self._request(
            "PUT",
            self._url(f"/pulls/{_int(number)}/merge"),
            "merge",
            body=body,
            ok=(200, 405, 409, 422),
        )
        data = response.json() or {}
        message = str(data.get("message", ""))
        if response.status == 409:
            raise HeadMoved(409, message, data)
        if response.status in (405, 422):
            raise MergeBlocked(response.status, message, data)
        if not data.get("merged"):
            raise MergeBlocked(200, message or "not merged", data)
        return str(data["sha"])

    def list_merged_pulls(self, base: str) -> list[MergedPull]:
        """Merged PRs into ``base``, newest update first, with reverts."""
        rows = self._pages(
            "/pulls",
            "read",
            query={
                "state": "closed",
                "base": _branch(base),
                "sort": "updated",
                "direction": "desc",
            },
        )
        merged = []
        for row in rows:
            if not row.get("merged_at"):
                continue
            body = row.get("body") or ""
            reverts = None
            for repo, number in _REVERTS_RE.findall(body):
                if repo.casefold() == self.repo.casefold():
                    reverts = int(number)
            regression = _REGRESSION_RE.search(body)
            merged.append(
                MergedPull(
                    number=row["number"],
                    title=row.get("title") or "",
                    head_ref=row["head"]["ref"],
                    merged_at=_parse_time(row["merged_at"]),
                    merge_commit_sha=row.get("merge_commit_sha"),
                    reverts=reverts,
                    regression_of=(
                        int(regression.group(1)) if regression else None
                    ),
                )
            )
        return merged

    # plumbing ----------------------------------------------------------

    def _point_branch(self, branch: str, sha: str) -> None:
        response = self._request(
            "POST",
            self._url("/git/refs"),
            "publish",
            body={"ref": f"refs/heads/{branch}", "sha": sha},
            ok=(201, 422),
        )
        if response.status == 201:
            return
        message = str((response.json() or {}).get("message", ""))
        if "already exists" not in message.casefold():
            raise _error(response)
        self._json(
            "PATCH",
            f"/git/refs/heads/{branch}",
            "publish",
            body={"sha": sha, "force": True},
        )

    def _file_bytes(self, path: str, ref: str, scope: str) -> bytes | None:
        if is_unsafe(path):
            raise PatchError(f"unsafe path: {path!r}")
        quoted = urllib.parse.quote(path, safe="/")
        try:
            data = self._json(
                "GET", f"/contents/{quoted}", scope, query={"ref": ref}
            )
        except NotFound:
            return None
        if not isinstance(data, dict) or data.get("type") != "file":
            raise PatchError(f"{path} is not a file at {ref}")
        if data.get("encoding") != "base64":
            raise PatchError(f"{path} is too large for the contents API")
        return base64.b64decode(data.get("content", ""))

    def _url(self, path: str, query: Mapping[str, str] | None = None) -> str:
        url = f"{self._api}/repos/{self.repo}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def _call(
        self,
        method: str,
        path: str,
        scope: str,
        *,
        body: Any = None,
        query: Mapping[str, str] | None = None,
        ok: tuple[int, ...] = (200, 204),
    ) -> Response:
        return self._request(
            method, self._url(path, query), scope, body=body, ok=ok
        )

    def _json(
        self,
        method: str,
        path: str,
        scope: str,
        *,
        body: Any = None,
        query: Mapping[str, str] | None = None,
        ok: tuple[int, ...] = (200,),
    ) -> Any:
        return self._call(
            method, path, scope, body=body, query=query, ok=ok
        ).json()

    def _request(
        self,
        method: str,
        url: str,
        scope: str,
        *,
        body: Any = None,
        ok: tuple[int, ...] = (200,),
    ) -> Response:
        if not url.startswith(self._api + "/"):
            raise ValueError(f"refusing to send a token to {url}")
        data = None if body is None else json.dumps(body).encode()
        headers = _headers(
            self._tokens.token(scope), json_body=data is not None
        )
        response = self._transport(method, url, headers, data)
        if response.status not in ok:
            raise _error(response)
        return response

    def _pages(
        self,
        path: str,
        scope: str,
        query: Mapping[str, str] | None = None,
    ) -> list[Any]:
        params = {**(query or {}), "per_page": str(PER_PAGE)}
        url: str | None = self._url(path, params)
        rows: list[Any] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            response = self._request("GET", url, scope)
            rows.extend(response.json() or [])
            match = _NEXT_RE.search(response.headers.get("link", ""))
            url = match.group(1) if match else None
        return rows


def _pull(data: Mapping[str, Any]) -> PullRequest:
    return PullRequest(
        number=data["number"],
        node_id=data.get("node_id", ""),
        state=data["state"],
        draft=bool(data.get("draft")),
        merged=bool(data.get("merged")),
        head_sha=data["head"]["sha"],
        head_ref=data["head"]["ref"],
        base_ref=data["base"]["ref"],
        html_url=data.get("html_url", ""),
    )


def _tree_delete(path: str) -> dict[str, Any]:
    return {"path": path, "mode": "100644", "type": "blob", "sha": None}


def _int(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"not a positive number: {value!r}")
    return value


def _sha(value: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise ValueError(f"not a 40-hex commit SHA: {value!r}")
    return value


def _branch(value: str) -> str:
    if (
        not isinstance(value, str)
        or not _BRANCH_RE.match(value)
        or ".." in value
        or value.startswith("/")
        or value.endswith("/")
    ):
        raise ValueError(f"not a branch name: {value!r}")
    return value


def _utf8(raw: bytes, path: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError(f"{path} is not UTF-8 text") from exc


# --- patches -----------------------------------------------------------


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    old_lines: tuple[str, ...]  # with their "\n", if they had one
    new_lines: tuple[str, ...]


@dataclass(frozen=True)
class FilePatch:
    """One file of a ``git diff``. A None path is ``/dev/null``."""

    old_path: str | None
    new_path: str | None
    mode: str = "100644"
    hunks: tuple[Hunk, ...] = ()

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(p for p in (self.old_path, self.new_path) if p)
        )


def changed_paths(patch: str) -> list[str]:
    """Every path a patch touches (both sides of a rename)."""
    seen: dict[str, None] = {}
    for change in parse_patch(patch):
        for path in change.paths:
            seen[path] = None
    return list(seen)


def parse_patch(patch: str) -> list[FilePatch]:
    """Parse a ``git diff`` strictly; :class:`PatchError` if unsupported."""
    if len(patch.encode()) > MAX_PATCH_BYTES:
        raise PatchError("the patch is over 200 KB")
    lines = _split(patch)
    files: list[FilePatch] = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\n")
        if not line.startswith("diff --git "):
            if line.strip():
                raise PatchError(f"unexpected line: {line[:80]!r}")
            i += 1
            continue
        i, change = _parse_file(lines, i)
        files.append(change)
    seen: set[str] = set()
    for change in files:
        for path in change.paths:
            if path in seen:
                raise PatchError(f"{path} appears twice in the patch")
            seen.add(path)
    return files


def _parse_file(lines: list[str], i: int) -> tuple[int, FilePatch]:
    header = lines[i].rstrip("\n")
    if '"' in header:
        raise PatchError("quoted paths are not supported")
    match = re.match(r"^diff --git a/(\S+) b/(\S+)$", header)
    if match is None:
        raise PatchError(f"cannot read {header[:80]!r}")
    old_path: str | None = match.group(1)
    new_path: str | None = match.group(2)
    mode = None
    i += 1
    minus = plus = None
    while i < len(lines) and not lines[i].startswith(("@@", "diff --git ")):
        text = lines[i].rstrip("\n")
        if text.startswith(("new file mode ", "new mode ")):
            mode = text.split()[-1]
        elif text.startswith("deleted file mode "):
            mode = text.split()[-1]
            new_path = None
        elif text.startswith("old mode "):
            pass
        elif text.startswith("index "):
            parts = text.split()
            if len(parts) == 3 and mode is None:
                mode = parts[2]
        elif text.startswith("rename from "):
            old_path = text[len("rename from ") :]
        elif text.startswith("rename to "):
            new_path = text[len("rename to ") :]
        elif text.startswith(("similarity index ", "dissimilarity index ")):
            pass
        elif text.startswith("--- "):
            minus = text[4:]
        elif text.startswith("+++ "):
            plus = text[4:]
        elif text.startswith(("Binary files ", "GIT binary patch")):
            raise PatchError(f"binary change to {new_path or old_path}")
        elif text.startswith(("copy from ", "copy to ")):
            raise PatchError("copies are not supported")
        else:
            raise PatchError(f"unexpected header line: {text[:80]!r}")
        i += 1
    if minus == "/dev/null":
        old_path = None
    elif minus is not None:
        old_path = _strip_prefix(minus, "a/")
    if plus == "/dev/null":
        new_path = None
    elif plus is not None:
        new_path = _strip_prefix(plus, "b/")
    mode = mode or "100644"
    if mode not in FILE_MODES:
        raise PatchError(f"mode {mode} is not a regular file")
    for path in (old_path, new_path):
        if path is not None and is_unsafe(path):
            raise PatchError(f"unsafe path: {path!r}")
    hunks: list[Hunk] = []
    while i < len(lines) and lines[i].startswith("@@"):
        i, hunk = _parse_hunk(lines, i)
        hunks.append(hunk)
    return i, FilePatch(old_path, new_path, mode, tuple(hunks))


def _strip_prefix(path: str, prefix: str) -> str:
    if not path.startswith(prefix):
        raise PatchError(f"path without {prefix}: {path!r}")
    return path[len(prefix) :]


def _parse_hunk(lines: list[str], i: int) -> tuple[int, Hunk]:
    match = _HUNK_RE.match(lines[i])
    if match is None:
        raise PatchError(f"bad hunk header: {lines[i][:80]!r}")
    old_start, new_start = int(match.group(1)), int(match.group(3))
    old_len = int(match.group(2)) if match.group(2) is not None else 1
    new_len = int(match.group(4)) if match.group(4) is not None else 1
    i += 1
    old: list[str] = []
    new: list[str] = []
    while i < len(lines) and (len(old) < old_len or len(new) < new_len):
        line = lines[i]
        tag, text = line[:1], line[1:]
        if not text.endswith("\n"):
            text += "\n"  # the patch's own last line
        no_newline = i + 1 < len(lines) and lines[i + 1].startswith("\\")
        if no_newline:
            text = text[:-1]
        if tag == " ":
            old.append(text)
            new.append(text)
        elif tag == "-":
            old.append(text)
        elif tag == "+":
            new.append(text)
        else:
            raise PatchError(f"bad hunk line: {line[:80]!r}")
        i += 2 if no_newline else 1
    if len(old) != old_len or len(new) != new_len:
        raise PatchError("a hunk's line counts do not match its header")
    return i, Hunk(
        old_start, old_len, new_start, new_len, tuple(old), tuple(new)
    )


def apply_file(old: str | None, change: FilePatch) -> str | None:
    """The file after ``change``; None if it is deleted. Strict."""
    lines = _split(old or "")
    out: list[str] = []
    cursor = 0
    for hunk in change.hunks:
        start = hunk.old_start if hunk.old_len == 0 else hunk.old_start - 1
        if start < cursor or start > len(lines):
            raise PatchError(f"hunk out of order in {change.paths}")
        if tuple(lines[start : start + hunk.old_len]) != hunk.old_lines:
            raise PatchError(f"hunk does not apply to {change.paths[0]}")
        out.extend(lines[cursor:start])
        out.extend(hunk.new_lines)
        cursor = start + hunk.old_len
    out.extend(lines[cursor:])
    result = "".join(out)
    if change.new_path is None:
        if result:
            raise PatchError(f"deleting {change.old_path} leaves content")
        return None
    return result


def _split(text: str) -> list[str]:
    """Lines with their ``\\n``; only ``\\n`` ends a line (as in git)."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines
