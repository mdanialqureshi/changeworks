"""The ``verify`` job: diff policy first, then checks offline in docker.

DESIGN §2.2 step 7 and §2.4 "Verify runs the patch it judges". Three
subcommands, run as separate workflow steps so the network step sits
between "nothing has run" and "patch code runs":

``fetch --out DIR``
    Fetch patch, spec and holdouts once with the single-use nonce
    (``FETCH_URL``, ``ITEM``, ``NONCE``); write them under ``DIR``
    (outside the workspace) and set the step output ``base_sha``.
``policy --repo R --dir DIR``
    Apply the patch to a scratch index on the base commit (no work-tree
    change, nothing executed), record ``git write-tree``, parse
    ``git diff --numstat -z`` and ``--name-status -z`` into
    :class:`~changeworks.contract.ChangedFile` s, count tests
    statically, and run :func:`~changeworks.contract.diff_policy`. Sets
    the step output ``decision``: ``check``, ``rework`` or ``refused``.
``run --repo R --dir DIR --tools T --image I``
    After ``uv sync --frozen`` has run on the base tree (with network,
    as a separate step), run everything that executes repo code inside
    ``docker run --network none --read-only --tmpfs /tmp -v <workspace>``
    through an injectable runner: collect tests on base, the ``bug``
    repro on base, apply the patch, collect again, the check command,
    then holdouts. Writes ``evidence.json`` and, on a pass, the review
    input; sets ``decision`` to ``pass`` or ``fail``.

Rules decided where the design is silent:

* Static test count (for the policy, before anything runs): top-level
  ``test*`` functions plus ``test*`` methods of ``Test*`` classes in
  every test path (:func:`~changeworks.contract.is_test_path`) ending in
  ``.py``; a file that does not parse counts 0. The run step also
  compares pytest's collected counts on base and head, which must not
  fall.
* Binary files count 0 lines (``-`` in numstat); the file cap still
  applies.
* Symlinks (mode 120000) and submodules (160000) are refused as unsafe
  paths; a copy (``C``) counts as an added file.
* ``factory.toml``'s ``must_not_touch`` globs are refused like
  protected paths.
* A patch that does not apply is ``rework``.
* ``bug``: the patch's added or modified test files must fail on base
  (pytest exit 1: tests ran and failed) and pass on head (exit 0). A
  ``bug`` patch with no test file fails verify.
* Order inside docker: checks run before the holdouts are written into
  the workspace, so check output (kept, last 4000 characters) can never
  contain holdout text. Holdout results record IDs and outcomes only.
* The image is pinned by digest. The interpreter and virtualenv live in
  a tools directory outside the workspace (``UV_PROJECT_ENVIRONMENT``,
  ``UV_PYTHON_INSTALL_DIR``), mounted read-only at the same path, so a
  patch cannot replace them.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field

from changeworks.contract import (
    ChangedFile,
    FileStatus,
    TaskClass,
    Violation,
    ViolationCode,
    diff_policy,
    is_test_path,
    refusal_of,
)
from changeworks.jobs import (
    JobError,
    Opener,
    Runner,
    VerifyPayload,
    fetch_payload,
    git,
    load_factory,
    require_env,
    set_output,
    subprocess_runner,
    write_json,
)
from changeworks.untrusted import delimit

CHECK_IMAGE = (
    "ubuntu:24.04@sha256:"
    "562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b"
)
"""Docker Hub's ``ubuntu:24.04`` index digest, read 25 Nov 2026."""

HOLDOUT_DIR = ".changeworks-holdout"
OUTPUT_TAIL = 4000
JUNIT_MAX_BYTES = 5 * 1024 * 1024
UNSAFE_MODES = {"120000": "symlink", "160000": "submodule"}
_COLLECTED = re.compile(r"(\d+) tests? collected")

Decision = Literal["check", "rework", "refused", "pass", "fail"]


# --- git output parsing ------------------------------------------------------


def _fields(data: bytes) -> list[str]:
    parts = data.decode("utf-8", "surrogateescape").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def parse_numstat(data: bytes) -> dict[str, tuple[int, int]]:
    """``git diff --numstat -z`` as ``{new path: (added, deleted)}``.

    A rename or copy is ``added\\tdeleted\\t`` then old and new paths as
    separate fields; binary files show ``-`` and count 0.
    """
    fields = _fields(data)
    counts: dict[str, tuple[int, int]] = {}
    index = 0
    while index < len(fields):
        head = fields[index].split("\t")
        if len(head) != 3:
            raise JobError("bad-numstat", f"numstat field {fields[index]!r}")
        added, deleted, path = head
        if path == "":
            path = fields[index + 2]
            index += 3
        else:
            index += 1
        counts[path] = (
            0 if added == "-" else int(added),
            0 if deleted == "-" else int(deleted),
        )
    return counts


def parse_name_status(data: bytes) -> list[tuple[str, str, str | None]]:
    """``git diff --name-status -z`` as ``(letter, path, old_path)``."""
    fields = _fields(data)
    entries: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(fields):
        letter = fields[index][:1]
        if letter in ("R", "C"):
            old, new = fields[index + 1], fields[index + 2]
            entries.append((letter, new, old))
            index += 3
        else:
            entries.append((letter, fields[index + 1], None))
            index += 2
    return entries


def parse_raw_modes(data: bytes) -> dict[str, str]:
    """``git diff --raw -z``: each new path's mode (old mode if deleted)."""
    fields = _fields(data)
    modes: dict[str, str] = {}
    index = 0
    while index < len(fields):
        meta = fields[index].lstrip(":").split()
        old_mode, new_mode, letter = meta[0], meta[1], meta[4][:1]
        if letter in ("R", "C"):
            path = fields[index + 2]
            index += 3
        else:
            path = fields[index + 1]
            index += 2
        modes[path] = old_mode if letter == "D" else new_mode
    return modes


_STATUS = {
    "A": FileStatus.ADDED,
    "C": FileStatus.ADDED,
    "M": FileStatus.MODIFIED,
    "T": FileStatus.MODIFIED,
    "D": FileStatus.DELETED,
    "R": FileStatus.RENAMED,
}


def changed_files(numstat: bytes, name_status: bytes) -> list[ChangedFile]:
    """Join numstat and name-status into ``ChangedFile`` records."""
    counts = parse_numstat(numstat)
    changed: list[ChangedFile] = []
    for letter, path, old in parse_name_status(name_status):
        status = _STATUS.get(letter)
        if status is None:
            raise JobError("bad-diff", f"unexpected status {letter!r}")
        added, deleted = counts.get(path, (0, 0))
        changed.append(
            ChangedFile(
                path=path,
                added=added,
                deleted=deleted,
                status=status,
                old_path=old if status is FileStatus.RENAMED else None,
            )
        )
    return changed


# --- static test counting ----------------------------------------------------


def count_tests_in_source(source: bytes) -> int:
    """``test*`` functions and ``Test*`` class methods; 0 if unparsable."""
    try:
        tree = ast.parse(source)
    except SyntaxError, ValueError:
        return 0
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    total = 0
    for node in tree.body:
        if isinstance(node, funcs) and node.name.startswith("test"):
            total += 1
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            total += sum(
                1
                for item in node.body
                if isinstance(item, funcs) and item.name.startswith("test")
            )
    return total


def static_test_count(repo: Path, treeish: str) -> int:
    """Tests in every test file of ``treeish``, counted without running."""
    listing = _fields(git(repo, "ls-tree", "-r", "-z", "--full-tree", treeish))
    total = 0
    for entry in listing:
        meta, _, path = entry.partition("\t")
        mode, kind, sha = meta.split()
        if kind != "blob" or mode == "120000":
            continue
        if path.endswith(".py") and is_test_path(path):
            total += count_tests_in_source(git(repo, "cat-file", "blob", sha))
    return total


# --- policy ------------------------------------------------------------------


class PolicyResult(BaseModel):
    """What the policy step decided, before any repo code ran."""

    model_config = ConfigDict(frozen=True)
    decision: Literal["check", "rework", "refused"]
    base_sha: str
    tree: str | None
    task_class: TaskClass
    changed: list[ChangedFile] = Field(default_factory=list)
    violations: list[Violation] = Field(default_factory=list)
    refusal: str | None = None
    static_tests_before: int = 0
    static_tests_after: int = 0
    reason: str | None = None


def _diff(repo: Path, index: Path, base: str, *fmt: str) -> bytes:
    env = {"GIT_INDEX_FILE": str(index)}
    return git(
        repo,
        "diff",
        "--cached",
        "-M",
        "--no-ext-diff",
        "--no-textconv",
        *fmt,
        "-z",
        base,
        env=env,
    )


def run_policy(
    repo: Path, payload: VerifyPayload, patch: Path, scratch: Path
) -> PolicyResult:
    """Apply the patch to a scratch index and judge the diff."""
    config = load_factory(repo)
    base = payload.base_sha
    index = scratch / "policy.index"
    env = {"GIT_INDEX_FILE": str(index)}
    git(repo, "read-tree", base, env=env)
    try:
        git(repo, "apply", "--cached", "--binary", str(patch), env=env)
    except JobError:
        return PolicyResult(
            decision="rework",
            base_sha=base,
            tree=None,
            task_class=payload.task_class,
            reason="the patch does not apply to the base commit",
        )
    tree = git(repo, "write-tree", env=env).decode().strip()
    changed = changed_files(
        _diff(repo, index, base, "--numstat"),
        _diff(repo, index, base, "--name-status"),
    )
    modes = parse_raw_modes(_diff(repo, index, base, "--raw", "--no-abbrev"))
    before = static_test_count(repo, base)
    after = static_test_count(repo, tree)
    budget = config.budget(payload.task_class)
    flagged = None
    if payload.task_class is TaskClass.LINT_TYPES:
        flagged = set(payload.flagged or ())
    violations = diff_policy(
        payload.task_class,
        changed,
        check_script=config.repo.check_script,
        max_files=budget.files,
        max_lines=budget.lines,
        tests_before=before,
        tests_after=after,
        flagged=flagged,
    )
    violations += _extra_violations(changed, modes, config.must_not_touch)
    refusal = refusal_of(violations)
    decision: Literal["check", "rework", "refused"] = "check"
    if refusal is not None:
        decision = "refused"
    elif violations or not changed:
        decision = "rework"
    return PolicyResult(
        decision=decision,
        base_sha=base,
        tree=tree,
        task_class=payload.task_class,
        changed=changed,
        violations=violations,
        refusal=str(refusal) if refusal else None,
        static_tests_before=before,
        static_tests_after=after,
        reason="the patch changes nothing" if not changed else None,
    )


def _extra_violations(
    changed: list[ChangedFile],
    modes: Mapping[str, str],
    must_not_touch: Sequence[str],
) -> list[Violation]:
    found: list[Violation] = []
    for change in changed:
        kind = UNSAFE_MODES.get(modes.get(change.path, ""))
        if kind:
            found.append(
                Violation(
                    code=ViolationCode.UNSAFE_PATH,
                    message=f"{change.path} is a {kind}",
                    path=change.path,
                )
            )
        for path in change.paths:
            pure = PurePosixPath(path)
            if any(
                pure.full_match(glob, case_sensitive=False)
                for glob in must_not_touch
            ):
                found.append(
                    Violation(
                        code=ViolationCode.PROTECTED_PATH,
                        message=f"{path} is in factory.toml must_not_touch",
                        path=path,
                    )
                )
    return found


# --- running inside docker ---------------------------------------------------


def docker_argv(
    command: Sequence[str],
    *,
    workspace: Path,
    tools: Path,
    results: Path,
    image: str = CHECK_IMAGE,
    uid: int | None = None,
    gid: int | None = None,
) -> list[str]:
    """The offline ``docker run`` for one command (§2.2 step 7)."""
    uid = os.getuid() if uid is None else uid
    gid = os.getgid() if gid is None else gid
    ws, tl, rs = str(workspace), str(tools), str(results)
    path = f"{tl}/venv/bin:{tl}/bin:/usr/local/bin:/usr/bin:/bin"
    env = {
        "HOME": "/tmp",
        "PATH": path,
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_OFFLINE": "1",
        "UV_NO_SYNC": "1",
        "UV_FROZEN": "1",
        "UV_PROJECT_ENVIRONMENT": f"{tl}/venv",
        "UV_PYTHON_INSTALL_DIR": f"{tl}/python",
        "UV_PYTHON_PREFERENCE": "only-managed",
        "UV_CACHE_DIR": "/tmp/uv-cache",
    }
    argv = [
        "docker", "run", "--rm",
        "--network", "none",
        "--read-only",
        "--tmpfs", "/tmp",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "1024",
        "--user", f"{uid}:{gid}",
        "-v", f"{ws}:{ws}",
        "-v", f"{tl}:{tl}:ro",
        "-v", f"{rs}:{rs}",
        "-w", ws,
    ]  # fmt: skip
    for key, value in env.items():
        argv += ["-e", f"{key}={value}"]
    return [*argv, image, *command]


PYTEST = ("python", "-m", "pytest", "-p", "no:cacheprovider")


class Outcome(BaseModel):
    """One command's exit code and the tail of its output."""

    model_config = ConfigDict(frozen=True)
    exit_code: int
    tail: str = ""


class HoldoutResult(BaseModel):
    """Which holdout IDs passed. Never their source or output."""

    model_config = ConfigDict(frozen=True)
    required: list[str] = Field(default_factory=list)
    passed: list[str] = Field(default_factory=list)
    missing_or_failed: list[str] = Field(default_factory=list)
    exit_code: int | None = None


class Evidence(BaseModel):
    """The typed evidence record ``report`` sends back (§2.2 step 7)."""

    model_config = ConfigDict(frozen=True)
    schema_: str = Field(default="changeworks.verify/1", alias="schema")
    item: str
    decision: Decision
    policy: PolicyResult
    reasons: list[str] = Field(default_factory=list)
    collected_before: int | None = None
    collected_after: int | None = None
    checks: Outcome | None = None
    bug_repro_base: Outcome | None = None
    bug_repro_head: Outcome | None = None
    holdouts: HoldoutResult | None = None


def _tail(text: str) -> str:
    return text[-OUTPUT_TAIL:]


def _collected(result_text: str) -> int | None:
    if "no tests collected" in result_text:
        return 0
    match = _COLLECTED.search(result_text)
    return int(match.group(1)) if match else None


def holdout_ids_from_junit(xml_text: str) -> dict[str, bool]:
    """``{id: passed}`` from an xunit1 JUnit file (``file`` attribute)."""
    root = ElementTree.fromstring(xml_text)
    results: dict[str, bool] = {}
    prefix = HOLDOUT_DIR + "/"
    for case in root.iter("testcase"):
        file = case.get("file", "")
        name = case.get("name", "")
        classname = case.get("classname", "")
        rel = file.removeprefix(prefix)
        module = PurePosixPath(rel).stem
        last = classname.rsplit(".", 1)[-1]
        test_id = (
            f"{rel}::{name}" if last == module else f"{rel}::{last}::{name}"
        )
        bad = any(
            child.tag in ("failure", "error", "skipped") for child in case
        )
        results[test_id] = not bad
    return results


def _bug_test_files(policy: PolicyResult) -> list[ChangedFile]:
    return [
        c
        for c in policy.changed
        if c.status in (FileStatus.ADDED, FileStatus.MODIFIED)
        and c.path.endswith(".py")
        and is_test_path(c.path)
    ]


def run_checks(
    repo: Path,
    payload: VerifyPayload,
    policy: PolicyResult,
    patch: Path,
    *,
    tools: Path,
    results: Path,
    image: str = CHECK_IMAGE,
    runner: Runner = subprocess_runner,
) -> Evidence:
    """Everything that runs repo code, each command in offline docker."""
    if policy.decision != "check" or policy.tree is None:
        raise JobError("not-checkable", "policy did not allow the checks")
    config = load_factory(repo)
    results.mkdir(parents=True, exist_ok=True)

    def docker(command: Sequence[str]) -> Outcome:
        argv = docker_argv(
            command, workspace=repo, tools=tools, results=results, image=image
        )
        done = runner(argv)
        return Outcome(
            exit_code=done.returncode, tail=_tail(done.stdout + done.stderr)
        )

    reasons: list[str] = []
    collect = (*PYTEST, "--collect-only", "-q")
    base_collect = docker(collect)
    before = _collected(base_collect.tail)

    repro_base = repro_head = None
    bug_files = _bug_test_files(policy)
    is_bug = policy.task_class is TaskClass.BUG
    if is_bug and not bug_files:
        reasons.append("a bug patch must add or change a repro test")
    elif is_bug:
        for change in bug_files:
            data = git(
                repo, "cat-file", "blob", f"{policy.tree}:{change.path}"
            )
            target = repo / change.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        repro_base = docker((*PYTEST, "-q", *[c.path for c in bug_files]))
        for change in bug_files:  # put the base tree back
            if change.status is FileStatus.ADDED:
                (repo / change.path).unlink(missing_ok=True)
            else:
                git(repo, "checkout", policy.base_sha, "--", change.path)
        if repro_base.exit_code != 1:
            reasons.append(
                f"repro tests must fail on base (pytest exit 1), got "
                f"{repro_base.exit_code}"
            )

    git(repo, "apply", "--binary", str(patch))
    head_collect = docker(collect)
    after = _collected(head_collect.tail)
    if head_collect.exit_code != 0 or after is None:
        reasons.append("pytest could not collect the tests on head")
    elif before is not None and after < before:
        reasons.append(f"collected tests fell from {before} to {after}")

    checks = docker(config.repo.check_command)
    if checks.exit_code != 0:
        reasons.append(f"the check command exited {checks.exit_code}")
    if is_bug and bug_files:
        repro_head = docker((*PYTEST, "-q", *[c.path for c in bug_files]))
        if repro_head.exit_code != 0:
            reasons.append(
                f"repro tests must pass on head, got {repro_head.exit_code}"
            )

    holdouts = _run_holdouts(repo, payload, results, docker)
    if holdouts is not None and holdouts.missing_or_failed:
        reasons.append(
            f"{len(holdouts.missing_or_failed)} holdout test(s) did not pass"
        )
    return Evidence(
        item=payload.item,
        decision="fail" if reasons else "pass",
        policy=policy,
        reasons=reasons,
        collected_before=before,
        collected_after=after,
        checks=checks,
        bug_repro_base=repro_base,
        bug_repro_head=repro_head,
        holdouts=holdouts,
    )


def _run_holdouts(
    repo: Path,
    payload: VerifyPayload,
    results: Path,
    docker: Any,
) -> HoldoutResult | None:
    if not payload.holdouts:
        return None
    root = repo / HOLDOUT_DIR
    for rel, text in payload.holdouts.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    junit = results / "holdouts.xml"
    junit.unlink(missing_ok=True)
    outcome = docker(
        (
            *PYTEST,
            "-q",
            "-o",
            "junit_family=xunit1",
            f"--junitxml={junit}",
            HOLDOUT_DIR,
        )
    )
    shutil.rmtree(root, ignore_errors=True)
    seen: dict[str, bool] = {}
    if junit.is_file() and junit.stat().st_size <= JUNIT_MAX_BYTES:
        try:
            seen = holdout_ids_from_junit(junit.read_text(encoding="utf-8"))
        except ElementTree.ParseError:
            seen = {}
    required = list(payload.holdout_ids)
    passed = [i for i in required if seen.get(i) is True]
    failed = [i for i in required if seen.get(i) is not True]
    if outcome.exit_code != 0 and not failed:
        failed = ["<holdout run exited non-zero>"]
    return HoldoutResult(
        required=required,
        passed=passed,
        missing_or_failed=failed,
        exit_code=outcome.exit_code,
    )


# --- review input ------------------------------------------------------------

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "findings"],
    "properties": {
        "verdict": {"enum": ["approve", "block"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "summary"],
                "properties": {
                    "severity": {"enum": ["blocking", "non-blocking"]},
                    "file": {"type": "string"},
                    "summary": {"type": "string", "maxLength": 500},
                },
            },
        },
    },
}

REVIEW_PREFACE = """\
Review this patch against its approved spec. Block it only for a
concrete problem: it does not do what the spec says, it does something
the spec does not ask for, it weakens a test, or it adds a security
risk. Return the verdict and findings in the required JSON shape.

--- approved spec ---
"""


def write_review_input(out: Path, spec: str, patch_text: str) -> None:
    """The tool-less review's prompt (patch fenced as data) and schema."""
    out.mkdir(parents=True, exist_ok=True)
    prompt = (
        REVIEW_PREFACE
        + spec.rstrip("\n")
        + "\n\n--- patch ---\n"
        + delimit(patch_text, "patch")
        + "\n"
    )
    (out / "prompt.md").write_text(prompt, encoding="utf-8")
    write_json(out / "schema.json", REVIEW_SCHEMA)


# --- CLI ---------------------------------------------------------------------


def fetch(
    out: Path, env: Mapping[str, str], opener: Opener | None = None
) -> VerifyPayload:
    """Fetch the verify payload once; write it under ``out``."""
    data = fetch_payload(
        require_env(env, "FETCH_URL"),
        item=require_env(env, "ITEM"),
        stage="verify",
        nonce=require_env(env, "NONCE"),
        opener=opener,
    )
    try:
        payload = VerifyPayload.model_validate(data)
    except ValueError as exc:
        raise JobError("bad-payload", f"verify payload: {exc}") from exc
    if payload.item != env["ITEM"]:
        raise JobError("bad-payload", "payload is for another item")
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "payload.json", payload.model_dump(mode="json"))
    (out / "changes.patch").write_text(payload.patch, encoding="utf-8")
    (out / "spec.md").write_text(payload.spec, encoding="utf-8")
    (out / "spec.sha256").write_text(payload.spec_sha256 + "\n")
    return payload


def _load_payload(work: Path) -> VerifyPayload:
    raw = json.loads((work / "payload.json").read_text(encoding="utf-8"))
    return VerifyPayload.model_validate(raw)


def _evidence_from_policy(
    payload: VerifyPayload, policy: PolicyResult
) -> Evidence:
    reasons = [v.message for v in policy.violations]
    if policy.reason:
        reasons.append(policy.reason)
    decision: Decision = "fail" if policy.decision == "rework" else "refused"
    return Evidence(
        item=payload.item, decision=decision, policy=policy, reasons=reasons
    )


def _write_evidence(work: Path, evidence: Evidence) -> None:
    write_json(
        work / "report" / "evidence.json",
        evidence.model_dump(mode="json", by_alias=True),
    )
    for name in ("spec.md", "spec.sha256"):
        shutil.copyfile(work / name, work / "report" / name)


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    opener: Opener | None = None,
    runner: Runner = subprocess_runner,
) -> int:
    """CLI entry point; returns the exit code."""
    parser = argparse.ArgumentParser(prog="changeworks.jobs.verify")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = sub.add_parser("fetch")
    fetch_cmd.add_argument("--out", type=Path, required=True)
    for name in ("policy", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--repo", type=Path, default=Path("."))
        cmd.add_argument("--dir", type=Path, required=True)
        if name == "run":
            cmd.add_argument("--tools", type=Path, required=True)
            cmd.add_argument("--image", default=CHECK_IMAGE)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        if args.command == "fetch":
            payload = fetch(args.out, env, opener)
            set_output("base_sha", payload.base_sha)
            print(json.dumps({"item": payload.item, "fetched": True}))
            return 0
        repo = args.repo.resolve()
        work = args.dir.resolve()
        payload = _load_payload(work)
        if args.command == "policy":
            policy = run_policy(repo, payload, work / "changes.patch", work)
            write_json(work / "policy.json", policy.model_dump(mode="json"))
            if policy.decision != "check":
                _write_evidence(work, _evidence_from_policy(payload, policy))
            set_output("decision", policy.decision)
            print(json.dumps({"decision": policy.decision}))
            return 0
        policy = PolicyResult.model_validate_json(
            (work / "policy.json").read_text(encoding="utf-8")
        )
        tools = args.tools.resolve()
        uv = shutil.which("uv")
        if uv:
            (tools / "bin").mkdir(parents=True, exist_ok=True)
            shutil.copy2(uv, tools / "bin" / "uv")
        evidence = run_checks(
            repo,
            payload,
            policy,
            work / "changes.patch",
            tools=tools,
            results=work / "results",
            image=args.image,
            runner=runner,
        )
        _write_evidence(work, evidence)
        if evidence.decision == "pass":
            write_review_input(
                work / "review-input", payload.spec, payload.patch
            )
        set_output("decision", evidence.decision)
        print(json.dumps({"decision": evidence.decision}))
    except JobError as exc:
        print(f"::error::verify {exc.code}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
