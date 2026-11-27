"""Print the exact OIDC ``sub`` claims for cdk.json's ``oidc_subjects``.

DESIGN §2.1 "OIDC callback role" [MJ-1]: the callback role trusts the
exact rendered ``sub`` of ``changeworks.yml`` on the default branch, one
per installed repo, never a pattern. This script reads each repo's
subject template and IDs with ``gh api`` and prints the claims::

    uv run python scripts/subject.py owner/repo [owner/other ...]

It prints one JSON list on stdout, ready to paste as ``oidc_subjects``
in ``cdk.json`` (or pass as ``-c oidc_subjects='[...]'``), and the
owner and repo IDs it read on stderr. It writes nothing.

``make deploy`` and ``make diff`` call it as ``subject.py --deploy`` and
pass what it prints as ``-c oidc_subjects=...``. In that mode the repos
come from ``CHANGEWORKS_REPOS`` (space- or comma-separated) when none
are given, the list prints on one line, and an empty list is refused
while the deployed stack still has a callback role: deploying ``[]``
would delete it, and no job could report back. A first deploy, before
any repo exists, prints ``[]``.

What it reads (``gh api``, as you):

- ``repos/{owner}/{repo}/actions/oidc/customization/sub``:
  ``{"use_default": false, "include_claim_keys": [...]}``;
- ``repos/{owner}/{repo}``: ``id``, ``owner.id``, ``default_branch``.

Rules decided here (GitHub's OIDC reference, checked 25 Nov 2026, as
the workflow template's header records; DESIGN is silent on the rest):

- **The template must be custom and carry DESIGN's three keys**
  ``repo``, ``context`` and ``job_workflow_ref``. A default template
  (``use_default: true``) or one without any of them is refused, with
  the ``gh api`` command that sets it.
- **Rendering** follows GitHub's rule for a custom template: each
  claim as ``<key>:<value>``, in the template's order, joined by ``:``.
  ``context`` for a push or dispatch on a branch is ``ref:<ref>``, so
  it renders ``ref:refs/heads/<default>``, not ``context:...``.
- **Values** for a dispatch of ``changeworks.yml`` on the default
  branch: ``repo`` is ``<owner>/<name>``; ``ref`` is
  ``refs/heads/<default>``; ``job_workflow_ref`` and ``workflow_ref``
  are ``<owner>/<name>/.github/workflows/changeworks.yml@refs/heads/
  <default>`` (for a plain, non-reusable workflow GitHub sets
  ``job_workflow_ref`` to the workflow itself: build test #1's OIDC line
  checks this live); ``repository_id`` and ``repository_owner_id`` are
  the numeric IDs; ``repository`` and ``repository_owner`` the names;
  ``event_name`` is ``workflow_dispatch``; ``ref_type`` is ``branch``.
  Any other key cannot be known ahead of a run and is refused.
- **Owner and repo IDs** are printed for every repo. They enter the
  ``sub`` only where the template names ``repository_owner_id`` or
  ``repository_id``; repos created on GitHub after 15 Jul 2026 may
  render IDs by default, so compare one live token's ``sub`` with this
  output before trusting it (build test #3).
- **No wildcards.** An argument or a rendered claim containing ``*``
  or ``?`` is refused (``infra/stack.py`` refuses them too).
- The owner/name argument is checked before it reaches ``gh``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

WORKFLOW = ".github/workflows/changeworks.yml"
REQUIRED_KEYS = ("repo", "context", "job_workflow_ref")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")

#: run(argv) -> (exit code, stdout+stderr)
Runner = Callable[[Sequence[str]], tuple[int, str]]

SET_TEMPLATE = (
    "gh api -X PUT repos/{repo}/actions/oidc/customization/sub "
    "-F use_default=false -f 'include_claim_keys[]=repo' "
    "-f 'include_claim_keys[]=context' "
    "-f 'include_claim_keys[]=job_workflow_ref'"
)


class SubjectError(RuntimeError):
    """The subject cannot be rendered exactly; the message says why."""


@dataclass(frozen=True)
class RepoFacts:
    """What GitHub says about one repo."""

    full_name: str
    repo_id: int
    owner_id: int
    default_branch: str
    claim_keys: tuple[str, ...]
    immutable: bool = False
    prefix: str | None = None


def gh_json(run: Runner, path: str) -> Any:
    """``gh api <path>`` as JSON, or SubjectError."""
    try:
        code, text = run(["gh", "api", path])
    except FileNotFoundError:
        raise SubjectError("gh is not installed") from None
    if code != 0:
        first = text.strip().splitlines()[0] if text.strip() else ""
        raise SubjectError(f"gh api {path} failed: {first}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise SubjectError(f"gh api {path} did not return JSON") from None


def check_repo(name: str) -> str:
    if "*" in name or "?" in name:
        raise SubjectError(f"no wildcards: {name!r}")
    if not _REPO_RE.fullmatch(name):
        raise SubjectError(f"not an owner/name repository: {name!r}")
    return name


def read_facts(run: Runner, name: str) -> RepoFacts:
    """The template and IDs of ``owner/name``, checked."""
    name = check_repo(name)
    template = gh_json(run, f"repos/{name}/actions/oidc/customization/sub")
    if not isinstance(template, dict):
        raise SubjectError(f"{name}: the subject template is not an object")
    if template.get("use_default", True):
        raise SubjectError(
            f"{name} uses GitHub's default subject template; set it with:\n"
            + SET_TEMPLATE.format(repo=name)
        )
    keys = template.get("include_claim_keys") or []
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise SubjectError(f"{name}: include_claim_keys is not a list")
    missing = [k for k in REQUIRED_KEYS if k not in keys]
    if missing:
        raise SubjectError(
            f"{name}: the template lacks {', '.join(missing)}; set it with:\n"
            + SET_TEMPLATE.format(repo=name)
        )
    repo = gh_json(run, f"repos/{name}")
    try:
        return RepoFacts(
            full_name=str(repo["full_name"]),
            repo_id=int(repo["id"]),
            owner_id=int(repo["owner"]["id"]),
            default_branch=str(repo["default_branch"]),
            claim_keys=tuple(keys),
            immutable=template.get("use_immutable_subject") is True,
            prefix=template.get("sub_claim_prefix") or None,
        )
    except KeyError, TypeError, ValueError:
        raise SubjectError(f"{name}: repo reply lacks id or owner") from None


def claim_values(facts: RepoFacts) -> dict[str, str]:
    """Each claim a dispatch of changeworks.yml on main carries."""
    ref = f"refs/heads/{facts.default_branch}"
    workflow = f"{facts.full_name}/{WORKFLOW}@{ref}"
    owner = facts.full_name.split("/")[0]
    return {
        "repo": facts.full_name,
        "repository": facts.full_name,
        "repository_owner": owner,
        "repository_id": str(facts.repo_id),
        "repository_owner_id": str(facts.owner_id),
        "ref": ref,
        "ref_type": "branch",
        "event_name": "workflow_dispatch",
        "job_workflow_ref": workflow,
        "workflow_ref": workflow,
    }


def repo_claim(facts: RepoFacts) -> str:
    """The ``repo`` part of the sub, immutable form when the repo uses it.

    With ``use_immutable_subject`` GitHub renders the repo claim with IDs,
    ``repo:<owner>@<owner_id>/<name>@<repo_id>``, and reports it as
    ``sub_claim_prefix``; the other claims keep their names (checked
    against a live token's ``sub`` in CloudTrail, 27 Nov 2026). A prefix
    that disagrees with the IDs is refused rather than guessed.
    """
    owner, name = facts.full_name.split("/")
    if not facts.immutable:
        if facts.prefix and facts.prefix != f"repo:{facts.full_name}":
            raise SubjectError(
                f"{facts.full_name}: GitHub reports sub_claim_prefix "
                f"{facts.prefix!r} without use_immutable_subject; compare a "
                "live token's sub before trusting any rendering"
            )
        return f"repo:{facts.full_name}"
    claim = f"repo:{owner}@{facts.owner_id}/{name}@{facts.repo_id}"
    if facts.prefix and facts.prefix != claim:
        raise SubjectError(
            f"{facts.full_name}: GitHub's sub_claim_prefix {facts.prefix!r} "
            f"is not the rendered {claim!r}"
        )
    return claim


def render(facts: RepoFacts) -> str:
    """The exact ``sub`` for the template's keys, in its order."""
    values = claim_values(facts)
    parts: list[str] = []
    for key in facts.claim_keys:
        if key == "repo":
            parts.append(repo_claim(facts))
        elif key == "context":
            parts.append(f"ref:{values['ref']}")
        elif key in values:
            parts.append(f"{key}:{values[key]}")
        else:
            raise SubjectError(
                f"{facts.full_name}: claim {key!r} is not known before a "
                "run, so the sub cannot be exact"
            )
    sub = ":".join(parts)
    if "*" in sub or "?" in sub:
        raise SubjectError(f"{facts.full_name}: the sub has a wildcard")
    return sub


def subjects(run: Runner, names: Sequence[str]) -> list[tuple[RepoFacts, str]]:
    """``(facts, sub)`` for each repo, in argument order, no repeats."""
    seen: set[str] = set()
    found = []
    for name in names:
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        facts = read_facts(run, name)
        found.append((facts, render(facts)))
    return found


def _run(argv: Sequence[str]) -> tuple[int, str]:
    done = subprocess.run(
        list(argv), capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


#: The deployed stack and the output that exists only with a callback role.
STACK = "Changeworks"
ROLE_OUTPUT = "CallbackRoleArn"

#: () -> whether the deployed stack has a callback role.
RoleCheck = Callable[[], bool]


def deployed_role() -> bool:
    """Whether the deployed ``Changeworks`` stack has a callback role."""
    import boto3  # the infra group's dependency; only --deploy needs it

    cfn = boto3.client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=STACK)["Stacks"][0]
    except cfn.exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return False
        raise
    return any(
        o.get("OutputKey") == ROLE_OUTPUT for o in stack.get("Outputs") or []
    )


def env_repos(env: Mapping[str, str]) -> list[str]:
    """``CHANGEWORKS_REPOS`` split on spaces and commas."""
    return [
        r for r in re.split(r"[\s,]+", env.get("CHANGEWORKS_REPOS", "")) if r
    ]


def main(
    argv: Sequence[str] | None = None,
    run: Runner = _run,
    env: Mapping[str, str] | None = None,
    role: RoleCheck = deployed_role,
) -> int:
    parser = argparse.ArgumentParser(
        prog="subject.py",
        description=(
            "Print the exact OIDC sub claims of changeworks.yml on the "
            "default branch, for cdk.json's oidc_subjects."
        ),
    )
    parser.add_argument("repos", nargs="*", metavar="OWNER/NAME")
    parser.add_argument(
        "--deploy",
        action="store_true",
        help="one-line list for make deploy; repos from CHANGEWORKS_REPOS",
    )
    args = parser.parse_args(argv)
    repos = list(args.repos)
    if args.deploy and not repos:
        repos = env_repos(os.environ if env is None else env)
    if not repos:
        if not args.deploy:
            parser.error("name at least one OWNER/NAME")
        try:
            has_role = role()
        except Exception as exc:  # noqa: BLE001 - any failure: refuse
            print(
                f"subject: cannot read stack {STACK}: {exc}", file=sys.stderr
            )
            return 1
        if has_role:
            print(
                f"subject: CHANGEWORKS_REPOS is empty, but stack {STACK} has "
                "a callback role; deploying [] would delete it and no job "
                "could report back. Set it first, e.g.\n"
                "  export CHANGEWORKS_REPOS=<owner>/<demo-repo>",
                file=sys.stderr,
            )
            return 1
        print(
            "# no repos yet: deploying without a callback role",
            file=sys.stderr,
        )
        print("[]")
        return 0
    try:
        found = subjects(run, repos)
    except SubjectError as exc:
        print(f"subject: {exc}", file=sys.stderr)
        return 1
    for facts, _ in found:
        print(
            f"# {facts.full_name}: repo ID {facts.repo_id}, owner ID "
            f"{facts.owner_id}, default branch {facts.default_branch}",
            file=sys.stderr,
        )
    subs = [sub for _, sub in found]
    print(json.dumps(subs) if args.deploy else json.dumps(subs, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
