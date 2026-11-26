"""GitHub for a replay: recorded responses over a real local repository.

:class:`World` is the transport the real
:class:`~changeworks.github.client.GitHubClient` sends through
(``(method, url, headers, body) -> Response``). Every response body
starts from a recorded fixture in ``tests/fixtures/github`` (the same
files the client's own tests replay) and only the fields that depend on
this replay are filled in: SHAs, numbers, labels, the issue text.

Git objects are real. The repository is a local ``git init`` built
from the script's base files, so a blob, tree, commit or ref the client
creates through the Git Data API is created with ``git`` itself, and
the tree ``publish`` reads back is the tree ``verify`` computed with
``git write-tree``: the tree check means what it means on GitHub.

Rules decided here (GitHub is the model; the design is silent):

- **One repository, one issue, one PR**: ``acme/quillstack`` (id 501),
  issue 7 and PR 12, as in the fixtures.
- **Deterministic SHAs.** Every commit uses one fixed author, committer
  and date, so the same script gives the same SHAs on every machine.
- **Merge** is a squash commit on the base with the head's tree, and is
  refused like GitHub: 409 when ``sha`` is not the head, 405 "Base
  branch was modified" when the base is not an ancestor of the head
  (the ruleset's "up to date" rule).
- **A route the client should never call** (anything not listed in
  :data:`ROUTES`) raises :class:`WorldError`, so a new client call is
  caught by the replay tests rather than answered with a guess.
- The webhook payloads a person or CI would cause are built here
  (:meth:`World.issue_payload` and friends), from the same state.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from changeworks.github.client import Response

API = "https://api.github.com"
OWNER, NAME = "acme", "quillstack"
REPO = f"{OWNER}/{NAME}"
REPO_ID = 501
INSTALLATION = 99
ISSUE = 7
PR_NUMBER = 12
APP_ID = "4242"  # the App: ingress tells our own check suite by it
CI_APP_ID = 15368  # GitHub Actions, which runs the repo's own CI
GIT_DATE = "2026-11-25T10:00:00+00:00"
GIT_WHO = ("Replay", "replay@changeworks.invalid")

#: Where the recorded responses live, from a source checkout.
FIXTURES = Path(__file__).resolve().parents[3] / "tests/fixtures/github"


class WorldError(RuntimeError):
    """The client asked for something this world does not serve."""


# --- git -----------------------------------------------------------------------


def git_env() -> dict[str, str]:
    """No system or global config, one fixed identity and date."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME=GIT_WHO[0],
        GIT_AUTHOR_EMAIL=GIT_WHO[1],
        GIT_COMMITTER_NAME=GIT_WHO[0],
        GIT_COMMITTER_EMAIL=GIT_WHO[1],
        GIT_AUTHOR_DATE=GIT_DATE,
        GIT_COMMITTER_DATE=GIT_DATE,
    )
    return env


def run_git(
    repo: Path,
    *args: str,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> bytes:
    """``git -C repo args``; stdout, or WorldError on failure."""
    done = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        env={**git_env(), **(env or {})},
        check=False,
    )
    if check and done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise WorldError(f"git {args[0]}: {message}")
    return done.stdout


def init_repo(path: Path, files: Mapping[str, str]) -> str:
    """A repository at ``path`` with ``files`` on ``main``; its SHA."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "--quiet", "--initial-branch=main")
    for rel, text in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    run_git(path, "add", "--all")
    run_git(path, "commit", "--quiet", "-m", "base")
    return run_git(path, "rev-parse", "HEAD").decode().strip()


# --- the world -------------------------------------------------------------


@dataclass
class World:
    """The repository, the issue and the PR, as GitHub would hold them."""

    repo: Path
    title: str
    body: str
    author: str = "outsider"
    updated_at: str = "2026-11-25T10:00:00Z"
    permissions: dict[str, str] = field(
        default_factory=lambda: {"maintainer": "write"}
    )
    labels: set[str] = field(default_factory=lambda: {"factory:candidate"})
    comments: list[dict[str, Any]] = field(default_factory=list)
    posted: list[str] = field(default_factory=list)
    dispatched: list[dict[str, str]] = field(default_factory=list)
    check_runs: list[tuple[str, str]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    pr: dict[str, Any] | None = None
    fixtures: Path = FIXTURES
    now: Callable[[], str] = lambda: "2026-11-25T10:00:00Z"
    _ids: int = 77000

    # --- the transport -------------------------------------------------

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> Response:
        parts = urllib.parse.urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" != API:
            raise WorldError(f"not the GitHub API: {url}")
        query = {
            k: v[-1] for k, v in urllib.parse.parse_qs(parts.query).items()
        }
        data = json.loads(body) if body else None
        path = parts.path
        prefix = f"/repos/{REPO}"
        if path == "/graphql":
            return self._graphql(data)
        if not (path == prefix or path.startswith(prefix + "/")):
            raise WorldError(f"another repository: {path}")
        rest = path[len(prefix) :]
        for verb, pattern, name in ROUTES:
            match = re.fullmatch(pattern, rest)
            if verb == method and match:
                handler = getattr(self, name)
                args = {
                    k: urllib.parse.unquote(v)
                    for k, v in match.groupdict().items()
                }
                return handler(data=data, query=query, **args)
        raise WorldError(f"no recorded answer for {method} {rest or '/'}")

    # --- fixtures ------------------------------------------------------

    def fixture(self, name: str) -> tuple[int, dict[str, str], Any]:
        path = self.fixtures / f"{name}.json"
        if not path.is_file():
            raise WorldError(
                f"recorded response {path} is missing: replay runs from a "
                "source checkout (tests/fixtures/github)"
            )
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw["status"], dict(raw.get("headers") or {}), raw["body"]

    def answer(self, name: str, body: Any = None, **kw: Any) -> Response:
        status, headers, recorded = self.fixture(name)
        headers.pop("link", None)
        value = recorded if body is None else body
        if isinstance(value, dict):
            value = {**value, **kw}
        text = b"" if value is None else json.dumps(value).encode()
        return Response(status, headers, text)

    def _new_id(self) -> int:
        self._ids += 1
        return self._ids

    # --- repository state ----------------------------------------------

    def sha(self, ref: str) -> str | None:
        out = run_git(
            self.repo, "rev-parse", "--verify", "--quiet", ref, check=False
        )
        text = out.decode().strip()
        return text or None

    def branch(self, name: str) -> str | None:
        return self.sha(f"refs/heads/{name}^{{commit}}")

    def commit_on(self, branch: str, path: str, text: str, msg: str) -> str:
        """A commit on ``branch`` that writes ``path``; its SHA."""
        head = self.branch(branch)
        if head is None:
            raise WorldError(f"no branch {branch}")
        index = self.repo / ".git" / "replay.index"
        env = {"GIT_INDEX_FILE": str(index)}
        run_git(self.repo, "read-tree", head, env=env)
        blob = (
            run_git(
                self.repo, "hash-object", "-w", "--stdin", stdin=text.encode()
            )
            .decode()
            .strip()
        )
        run_git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"100644,{blob},{path}",
            env=env,
        )
        tree = run_git(self.repo, "write-tree", env=env).decode().strip()
        index.unlink(missing_ok=True)
        commit = (
            run_git(self.repo, "commit-tree", tree, "-p", head, "-m", msg)
            .decode()
            .strip()
        )
        run_git(self.repo, "update-ref", f"refs/heads/{branch}", commit)
        return commit

    def file_at(self, ref: str, path: str) -> str | None:
        kind = run_git(
            self.repo, "cat-file", "-t", f"{ref}:{path}", check=False
        )
        if kind.decode().strip() != "blob":
            return None
        return run_git(self.repo, "show", f"{ref}:{path}").decode("utf-8")

    # --- what people and CI do (for webhooks) ----------------------------

    def edit_issue(self, title: str | None, body: str | None) -> None:
        self.title = title if title is not None else self.title
        self.body = body if body is not None else self.body
        self.updated_at = self.now()

    def add_comment(self, login: str, body: str, bot: bool = False) -> int:
        cid = self._new_id()
        self.comments.append(
            {
                "id": cid,
                "user": {"login": login, "type": "Bot" if bot else "User"},
                "body": body,
                "created_at": self.now(),
                "updated_at": self.now(),
            }
        )
        return cid

    def review(self, login: str, state: str, commit: str) -> int:
        rid = self._new_id()
        self.reviews.append(
            {
                "id": rid,
                "user": {"login": login, "type": "User"},
                "state": state,
                "commit_id": commit,
                "submitted_at": self.now(),
            }
        )
        return rid

    def issue_payload(self) -> dict[str, Any]:
        return {
            "number": ISSUE,
            "title": self.title,
            "body": self.body,
            "state": "open",
            "user": {"login": self.author, "type": "User"},
        }

    def pull_payload(self) -> dict[str, Any]:
        if self.pr is None:
            raise WorldError("there is no PR yet")
        return {
            "number": PR_NUMBER,
            "head": {"ref": self.pr["head_ref"], "sha": self._pr_head()},
            "base": {"ref": self.pr["base_ref"]},
        }

    # --- issues --------------------------------------------------------

    def get_repo(self, **_: Any) -> Response:
        return self.answer("repo", id=REPO_ID, full_name=REPO)

    def get_issue(self, number: str, **_: Any) -> Response:
        _, _, body = self.fixture("issue")
        body.update(
            number=int(number),
            title=self.title,
            body=self.body,
            user={**body["user"], "login": self.author},
            labels=[
                {"id": i + 1, "name": name, "color": "ededed"}
                for i, name in enumerate(sorted(self.labels))
            ],
            updated_at=self.updated_at,
            comments=len(self.comments),
        )
        return self.answer("issue", body)

    def list_comments(self, number: str, **_: Any) -> Response:
        return self.answer("comments_page1", copy.deepcopy(self.comments))

    def add_labels(self, number: str, data: Any, **_: Any) -> Response:
        self.labels |= set(data["labels"])
        rows = [
            {"id": i + 1, "name": n} for i, n in enumerate(sorted(self.labels))
        ]
        return self.answer("labels_added", rows)

    def remove_label(self, number: str, name: str, **_: Any) -> Response:
        if name not in self.labels:
            return self.answer("label_missing")
        self.labels.discard(name)
        rows = [
            {"id": i + 1, "name": n} for i, n in enumerate(sorted(self.labels))
        ]
        return self.answer("label_removed", rows)

    def create_comment(self, number: str, data: Any, **_: Any) -> Response:
        self.posted.append(str(data["body"]))
        cid = self.add_comment("changeworks[bot]", str(data["body"]), True)
        _, _, body = self.fixture("comment_created")
        body.update(id=cid, body=str(data["body"]), created_at=self.now())
        return self.answer("comment_created", body)

    def permission(self, login: str, **_: Any) -> Response:
        role = self.permissions.get(login)
        if role is None:
            return self.answer("collaborator_missing")
        _, _, body = self.fixture("collaborator_maintain")
        body.update(permission=role, role_name=role)
        body["user"] = {**body["user"], "login": login}
        return self.answer("collaborator_maintain", body)

    # --- contents and refs ---------------------------------------------

    def contents(self, path: str, query: Mapping[str, str], **_: Any):
        ref = query.get("ref") or "main"
        text = self.file_at(ref, path)
        if text is None:
            return self.answer("contents_missing")
        raw = text.encode()
        _, _, body = self.fixture("contents_factory_toml")
        body.update(
            size=len(raw),
            name=path.rsplit("/", 1)[-1],
            path=path,
            sha=self.sha(f"{ref}:{path}"),
            content=base64.encodebytes(raw).decode(),
        )
        return self.answer("contents_factory_toml", body)

    def get_ref(self, branch: str, **_: Any) -> Response:
        sha = self.branch(branch)
        if sha is None:
            return self.answer("contents_missing")
        _, _, body = self.fixture("ref_main")
        body.update(
            ref=f"refs/heads/{branch}", object={"sha": sha, "type": "commit"}
        )
        return self.answer("ref_main", body)

    def get_commit(self, sha: str, **_: Any) -> Response:
        if self.sha(f"{sha}^{{commit}}") is None:
            return self.answer("contents_missing")
        parents = (
            run_git(self.repo, "rev-list", "--parents", "-n", "1", sha)
            .decode()
            .split()[1:]
        )
        _, _, body = self.fixture("commit_base")
        body.update(
            sha=sha,
            tree={"sha": self.sha(f"{sha}^{{tree}}")},
            parents=[{"sha": p} for p in parents],
            message=run_git(self.repo, "log", "-1", "--format=%s", sha)
            .decode()
            .strip(),
        )
        return self.answer("commit_base", body)

    def dispatch(self, workflow: str, data: Any, **_: Any) -> Response:
        if workflow != "changeworks.yml":
            raise WorldError(f"dispatch of {workflow}")
        self.dispatched.append(dict(data["inputs"]))
        return self.answer("dispatched")

    # --- the Git Data API (publish) ------------------------------------

    def create_blob(self, data: Any, **_: Any) -> Response:
        content = base64.b64decode(data["content"])
        sha = run_git(self.repo, "hash-object", "-w", "--stdin", stdin=content)
        _, _, body = self.fixture("blob_created")
        body.update(sha=sha.decode().strip())
        return self.answer("blob_created", body)

    def create_tree(self, data: Any, **_: Any) -> Response:
        index = self.repo / ".git" / "replay.index"
        env = {"GIT_INDEX_FILE": str(index)}
        run_git(self.repo, "read-tree", str(data["base_tree"]), env=env)
        for entry in data["tree"]:
            if entry.get("sha") is None:
                run_git(
                    self.repo,
                    "update-index",
                    "--force-remove",
                    entry["path"],
                    env=env,
                )
                continue
            run_git(
                self.repo,
                "update-index",
                "--add",
                "--cacheinfo",
                f"{entry['mode']},{entry['sha']},{entry['path']}",
                env=env,
            )
        tree = run_git(self.repo, "write-tree", env=env).decode().strip()
        index.unlink(missing_ok=True)
        return self.answer("tree_created", sha=tree)

    def create_commit(self, data: Any, **_: Any) -> Response:
        argv = ["commit-tree", str(data["tree"])]
        for parent in data["parents"]:
            argv += ["-p", str(parent)]
        sha = run_git(self.repo, *argv, "-m", str(data["message"]))
        sha_text = sha.decode().strip()
        _, _, body = self.fixture("commit_created")
        body.update(
            sha=sha_text,
            tree={"sha": str(data["tree"])},
            parents=[{"sha": p} for p in data["parents"]],
            message=str(data["message"]),
        )
        return self.answer("commit_created", body)

    def create_ref(self, data: Any, **_: Any) -> Response:
        ref = str(data["ref"])
        if self.sha(ref) is not None:
            return self.answer("ref_exists")
        run_git(self.repo, "update-ref", ref, str(data["sha"]))
        _, _, body = self.fixture("ref_created")
        body.update(ref=ref, object={"sha": data["sha"], "type": "commit"})
        return self.answer("ref_created", body)

    def update_ref(self, branch: str, data: Any, **_: Any) -> Response:
        ref = f"refs/heads/{branch}"
        run_git(self.repo, "update-ref", ref, str(data["sha"]))
        _, _, body = self.fixture("ref_updated")
        body.update(ref=ref, object={"sha": data["sha"], "type": "commit"})
        return self.answer("ref_updated", body)

    # --- pull requests -------------------------------------------------

    def _pr_head(self) -> str:
        assert self.pr is not None
        return self.branch(self.pr["head_ref"]) or ""

    def _pull_body(self, fixture: str) -> dict[str, Any]:
        assert self.pr is not None
        _, _, body = self.fixture(fixture)
        body.update(
            number=PR_NUMBER,
            state=self.pr["state"],
            draft=self.pr["draft"],
            merged=self.pr["merged"],
            title=self.pr["title"],
            head={
                **body["head"],
                "ref": self.pr["head_ref"],
                "sha": self._pr_head(),
            },
            base={
                **body["base"],
                "ref": self.pr["base_ref"],
                "sha": self.branch(self.pr["base_ref"]),
            },
        )
        return body

    def list_pulls(self, query: Mapping[str, str], **_: Any) -> Response:
        want = query.get("head", "")
        if (
            self.pr is None
            or query.get("state") != "open"
            or self.pr["state"] != "open"
            or want != f"{OWNER}:{self.pr['head_ref']}"
        ):
            return self.answer("pulls_open_none")
        return self.answer("pulls_open_one", [self._pull_body("pull")])

    def create_pull(self, data: Any, **_: Any) -> Response:
        if self.pr is not None and self.pr["state"] == "open":
            raise WorldError("a second open PR for one item")
        self.pr = {
            "head_ref": str(data["head"]),
            "base_ref": str(data["base"]),
            "title": str(data["title"]),
            "body": str(data["body"]),
            "draft": bool(data.get("draft")),
            "state": "open",
            "merged": False,
        }
        return self.answer("pull_created", self._pull_body("pull_created"))

    def get_pull(self, number: str, **_: Any) -> Response:
        if self.pr is None or int(number) != PR_NUMBER:
            return self.answer("contents_missing")
        return self.answer("pull", self._pull_body("pull"))

    def update_pull(self, number: str, data: Any, **_: Any) -> Response:
        assert self.pr is not None
        if "body" in data:
            self.pr["body"] = str(data["body"])
        return self.answer("pull", self._pull_body("pull"))

    def request_review(self, number: str, data: Any, **_: Any) -> Response:
        return self.answer("review_requested", self._pull_body("pull"))

    def list_reviews(self, number: str, **_: Any) -> Response:
        return self.answer("reviews", copy.deepcopy(self.reviews))

    def check_run(self, data: Any, **_: Any) -> Response:
        self.check_runs.append(
            (str(data["head_sha"]), str(data["conclusion"]))
        )
        _, _, body = self.fixture("check_run_created")
        body.update(
            id=88000 + len(self.check_runs),
            name=data["name"],
            head_sha=data["head_sha"],
            conclusion=data["conclusion"],
        )
        return self.answer("check_run_created", body)

    def merge(self, number: str, data: Any, **_: Any) -> Response:
        assert self.pr is not None
        head = self._pr_head()
        if data["sha"] != head:
            return self.answer("merge_head_moved")
        base_ref = self.pr["base_ref"]
        base = self.branch(base_ref)
        ok = subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "merge-base",
                "--is-ancestor",
                str(base),
                head,
            ],
            env=git_env(),
            capture_output=True,
            check=False,
        )
        if ok.returncode != 0:
            return self.answer("merge_base_moved")
        tree = self.sha(f"{head}^{{tree}}")
        title = str(data.get("commit_title") or self.pr["title"])
        squash = (
            run_git(
                self.repo,
                "commit-tree",
                str(tree),
                "-p",
                str(base),
                "-m",
                title,
            )
            .decode()
            .strip()
        )
        run_git(self.repo, "update-ref", f"refs/heads/{base_ref}", squash)
        self.pr.update(state="closed", merged=True, draft=False)
        return self.answer("merge_ok", sha=squash)

    def _graphql(self, data: Any) -> Response:
        query = str((data or {}).get("query", ""))
        if "markPullRequestReadyForReview" not in query or self.pr is None:
            raise WorldError("unexpected GraphQL call")
        self.pr["draft"] = False
        return self.answer("graphql_ready")


#: ``(method, path pattern after /repos/<owner>/<name>, World method)``
ROUTES: tuple[tuple[str, str, str], ...] = (
    ("GET", r"", "get_repo"),
    ("GET", r"/issues/(?P<number>\d+)", "get_issue"),
    ("GET", r"/issues/(?P<number>\d+)/comments", "list_comments"),
    ("POST", r"/issues/(?P<number>\d+)/labels", "add_labels"),
    (
        "DELETE",
        r"/issues/(?P<number>\d+)/labels/(?P<name>[^/]+)",
        "remove_label",
    ),
    ("POST", r"/issues/(?P<number>\d+)/comments", "create_comment"),
    ("GET", r"/collaborators/(?P<login>[^/]+)/permission", "permission"),
    ("GET", r"/contents/(?P<path>.+)", "contents"),
    ("GET", r"/git/ref/heads/(?P<branch>.+)", "get_ref"),
    ("GET", r"/git/commits/(?P<sha>[0-9a-f]{40})", "get_commit"),
    ("POST", r"/actions/workflows/(?P<workflow>[^/]+)/dispatches", "dispatch"),
    ("POST", r"/git/blobs", "create_blob"),
    ("POST", r"/git/trees", "create_tree"),
    ("POST", r"/git/commits", "create_commit"),
    ("POST", r"/git/refs", "create_ref"),
    ("PATCH", r"/git/refs/heads/(?P<branch>.+)", "update_ref"),
    ("GET", r"/pulls", "list_pulls"),
    ("POST", r"/pulls", "create_pull"),
    ("GET", r"/pulls/(?P<number>\d+)", "get_pull"),
    ("PATCH", r"/pulls/(?P<number>\d+)", "update_pull"),
    ("POST", r"/pulls/(?P<number>\d+)/requested_reviewers", "request_review"),
    ("GET", r"/pulls/(?P<number>\d+)/reviews", "list_reviews"),
    ("POST", r"/check-runs", "check_run"),
    ("PUT", r"/pulls/(?P<number>\d+)/merge", "merge"),
)
