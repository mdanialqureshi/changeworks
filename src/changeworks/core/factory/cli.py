"""Day 15: the `factory` command. Each day adds a subcommand.

Day 16: `audit`. Day 17: `intake`, `triage`, `status`. Day 18: `spec`,
`approve`, `brief`. Day 19: `implement`. Day 20: `verify`, `review`.
Day 21: `ship`, `release`, `run`, `gate`. Day 22: `history`, and every
stage command adds one event to history/runs.jsonl (`note`). Day 23:
`bench` and `metrics`. Day 24: `score`. Day 25: `improve`. Day 26:
`nightly`, `monitor`, `regret`. Day 27: `autonomy`. Day 28: `freeze`,
`own-tests`, `gate block4` and `bench --final`, which Day 29 runs once.
Day 30: `route = "manual"`: a person answers where a model would, through
files (manual.py), and `triage W-NN --again`. Day 31: `defense`.
"""

import argparse
import json
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from changeworks.core.factory.bench import (
    bench_runs,
    load_run_rubric,
    run_bench,
    run_folder,
    run_record,
    run_request,
    verdict,
)
from changeworks.core.factory.config import (
    FactorySettings,
    load_factory,
    load_valid_factory,
    stage,
)
from changeworks.core.factory.defense import checklist
from changeworks.core.factory.definition import RISKS, Stage, problems
from changeworks.core.factory.final import (
    FINAL_HISTORY,
    FINAL_JSON,
    FINAL_MD,
    FREEZE,
    SEALED,
    freeze_record,
    play_final,
    read_freeze,
    refusals,
)
from changeworks.core.factory.gate import NOT_LIVE, run_gate
from changeworks.core.factory.gate4 import run_block4
from changeworks.core.factory.history import Event, Word, read, record, runs
from changeworks.core.factory.improve import Change, compare, patterns
from changeworks.core.factory.improve import decide as decide_change
from changeworks.core.factory.intake import WorkItem, take_in, triage
from changeworks.core.factory.manual import Asked, ManualRunner, Waiting
from changeworks.core.factory.metrics import outcomes, output, summarise
from changeworks.core.factory.monitor import Signal, lessons, requests
from changeworks.core.factory.monitor import key as signal_key
from changeworks.core.factory.pipeline import PERSON, exit_code, walk
from changeworks.core.factory.policy import EARNED, level, people
from changeworks.core.factory.readiness import audit
from changeworks.core.factory.review import review, review_request
from changeworks.core.factory.scorer import (
    agreement,
    disagreements,
    packet,
    rates,
)
from changeworks.core.factory.ship import decide, merge, release
from changeworks.core.factory.spec import (
    Decision,
    Spec,
    approve,
    draft,
    fingerprint,
    parse_spec,
    standing,
    to_goal,
    to_task,
)
from changeworks.core.factory.standins import (
    holdout,
    implementer,
    reviewer,
    run_judge,
    spec_model,
    triage_model,
)
from changeworks.core.factory.store import (
    STATE,
    approved_spec,
    drop_evidence,
    evidence_file,
    exact,
    load_decision,
    load_implementer,
    load_item,
    load_items,
    load_packet,
    load_spec,
    save_decision,
    save_implementer,
    save_item,
    save_packet,
    save_spec,
    spec_file,
)
from changeworks.core.factory.verify import (
    POLICY,
    EvidencePacket,
    RepoPolicy,
    checkout,
    read_policy,
    verify,
)
from changeworks.core.factory.worktree import (
    Round,
    commit,
    implement,
    open_worktree,
    state_of,
)
from changeworks.core.harness.budget import measure
from changeworks.core.harness.goal import Check, missing
from changeworks.core.harness.judge import (
    RecordedJudge,
    Rubric,
    Verdict,
    load_rubric,
    objections,
)
from changeworks.core.harness.model import Request
from changeworks.core.harness.repo import git
from changeworks.core.harness.runner import CommandRunner, Runner
from changeworks.core.harness.session import read_session
from changeworks.core.harness.tools import ToolError

# An item in one of these has an attempt: a branch with or without a commit.
TRIED = ("implemented", "failed", "verified", "reviewed", "awaiting_human")
INDENT = {"initial_indent": "      ", "subsequent_indent": "      "}
HISTORY = Path("history") / "runs.jsonl"  # Day 22: not under state/
REFUSED = ("denied", "outside_workspace")  # the harness's refusal codes
ASKS, ANSWERS = STATE / "asks", STATE / "answers"  # Day 30: manual route
SORTED = ("new", "needs_info", "ready", "rejected")  # triage may say again


def note(item: WorkItem, stage: str, **fields: object) -> None:
    """Day 22: one event in the history, after the stage wrote the item."""
    risk = "" if item.status in ("new", "duplicate") else item.risk
    fields.setdefault("outcome", item.status)
    try:
        event = Event(
            at=round(time.time(), 3),
            item=item.id,
            request=item.source,
            stage=stage,
            risk=risk,
            **fields,
        )
    except ValidationError as err:
        one = err.errors()[0]
        where = ".".join(str(part) for part in one["loc"])
        raise ValueError(f"{HISTORY}: {where}: {one['msg']}") from None
    record(HISTORY, event)


def person(by: str) -> str:
    """Day 22: a name the history can keep, checked before anything is
    decided. Nobody checks that it is the name of the person typing."""
    try:
        return TypeAdapter(Word).validate_python(by.strip())
    except ValidationError:
        raise ValueError(
            "--by: a name of at most 40 characters (letters, digits, "
            "spaces and _ . , ' # : / + -): the history keeps it"
        ) from None


def asked(
    item: WorkItem, stage: str, ext: str, rubric: Rubric | None = None
) -> Asked:
    """Day 30: the two files a person answers one stage through."""
    name = f"{item.id}-{stage}"
    return Asked(ASKS / f"{name}.txt", ANSWERS / f"{name}.{ext}", rubric)


def print_waiting(waiting: list[str], command: str) -> int:
    """Day 30: what waits for a person, and the command after it."""
    for line in waiting:
        print(textwrap.fill(line, 79, subsequent_indent="      "))
    print(f"waiting for a person: {len(waiting)}; then run")
    print(f"`factory {command}` again")
    return 3


def on_branch(settings: FactorySettings) -> str:
    """The branch the factory's repository is on, or a clear error."""
    repo = Path(settings.repo)
    if not (repo / ".git").exists():
        raise FileNotFoundError(
            f"no git repository at {settings.repo} (repo in factory.toml)"
        )
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def cmd_validate(args: argparse.Namespace) -> int:
    """Print the stage table and say whether it fits the definition."""
    settings = load_factory()
    if not (Path(settings.kit) / "VERSION").is_file():
        raise FileNotFoundError(f"no kit at {settings.kit}")
    branch = on_branch(settings)  # an error here comes before any output
    print(f"factory.toml: {len(settings.stages)} stages")
    print("stage      done by  a person decides at risk")
    for one in settings.stages:
        who = ", ".join(one.person) or "-"
        print(f"{one.name:<10} {one.by:<8} {who}")
    found = problems(settings.stages)
    for problem in found:
        print(f"not valid: {problem}")
    print(f"kit:  {settings.kit}")
    print(f"repo: {settings.repo} (a git repository, on {branch})")
    print(f"factory.toml: {'NOT valid' if found else 'valid'}")
    return 1 if found else 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Print every readiness sign of a repository; 1 if one is missing."""
    path = args.path or load_factory().repo
    if not Path(path).is_dir():
        raise FileNotFoundError(f"no folder {path}")
    signs = audit(Path(path))
    print(f"readiness of {path}")
    for sign in signs:
        print(f"  {'ok  ' if sign.ok else 'MISS'}  {sign.name}")
        if not sign.ok:
            print(f"        to do: {sign.fix}")
    found = sum(sign.ok for sign in signs)
    print(f"ready: {found} of {len(signs)} signs")
    print("(a checklist of files: it does not measure how agents do here)")
    return 0 if found == len(signs) else 1


def row(item: WorkItem, wide: int = 10) -> str:
    """One line of the items table. "-": triage has not said."""
    risk = "-" if item.status in ("new", "duplicate") else item.risk
    kind = item.type or "-"
    start = f"{item.id}  {item.status:<{wide}}  {kind:<8}  {risk:<6}"
    return f"{start}  {item.title or '-'}"


def no_longer(item: WorkItem) -> str:
    """Why an approved item's approval is of no use now. "": it stands."""
    if item.status != "approved":
        return ""
    try:
        approved_spec(item.id)
    except ValueError as err:
        return str(err).removeprefix(f"{item.id}: ")
    return ""


def print_items(items: list[WorkItem]) -> None:
    """The table. Under a line: a risk floor above low, a reason to stop."""
    wide = max(10, *[len(item.status) for item in items])
    print(f"item  {'status':<{wide}}  type      risk    title")
    stopped = ("needs_info", "rejected", "duplicate", "failed")
    for item in items:
        print(row(item, wide))
        said = next((n for n in item.history if n.startswith("triage")), "")
        if "the floor says" in said and not said.endswith("says low"):
            print(f"      risk: {said.split('risk: ')[1]}")
        if item.status in stopped and item.reason:
            print(textwrap.fill(item.reason, 79, **INDENT))
        if no_longer(item):
            print(textwrap.fill(no_longer(item), 79, **INDENT))


def cmd_intake(args: argparse.Namespace) -> int:
    """Make a work item for every request in the kit's inbox."""
    settings = load_factory()
    inbox = Path(settings.kit) / "inbox"
    if settings.inbox:  # Day 30: your own requests
        inbox = Path(settings.inbox)
    if not inbox.is_dir():
        raise FileNotFoundError(f"no inbox at {inbox}")
    new = take_in(inbox, load_items())
    if INBOX.is_dir():  # Day 26: requests that signals became
        new += take_in(INBOX, load_items() + new)
    for item in new:
        save_item(item)
        note(item, "intake")
        why = f"  {item.reason}" if item.reason else ""
        print(f"{item.id}  {item.source}  {item.status}{why}")
    copies = sum(item.status == "duplicate" for item in new)
    print(f"taken in: {len(new)} requests, {copies} of them a duplicate")
    print(f"work items: {len(load_items())}, in state/items/")
    return 0


def triage_one(item: WorkItem, settings: FactorySettings) -> None:
    """Ask the stand-in about one item; code decides what it becomes."""
    if settings.route == "manual":  # Day 30
        model = asked(item, "triage", "json")
    else:
        model = triage_model(Path(settings.kit), item.source)
    item = triage(item, model, settings.triage)
    save_item(item)
    note(item, "triage")


def one_to_triage(item_id: str, again: bool) -> WorkItem:
    """Day 30: the item named, if it may be triaged (again) now."""
    item = load_item(item_id)
    if item.status == "new" or (again and item.status in SORTED):
        return item
    hint = "--again triages it again" if item.status in SORTED else ""
    hint = hint or "only an item before its spec is triaged again"
    raise ValueError(f"{item.id} is {item.status}: {hint}")


def cmd_triage(args: argparse.Namespace) -> int:
    """Ask the triage stand-in about every new item; code decides."""
    settings = load_factory()
    items = load_items()
    new = [item for item in items if item.status == "new"]
    if args.item:
        new = [one_to_triage(args.item, args.again)]
    if not new:
        hint = "" if items else " (run `factory intake` first)"
        print(f"nothing to triage: no work item is new{hint}")
        return 0
    done, waiting = [], []
    for item in new:
        try:
            triage_one(item, settings)
            done.append(load_item(item.id))
        except Waiting as err:  # Day 30: the manual route
            waiting.append(f"{item.id}  {err}")
    if done:
        print_items(done)
        print(f"{len(done)} items triaged")
    if settings.route == "manual" and done:
        print("(your answers stand in for a model: code checks them as it")
        print(" checks a model's)")
    elif done:
        print("(answers written for the course stand in for a model: this")
        print(" shows what code does with an answer, not how a model triages)")
    return print_waiting(waiting, "triage") if waiting else 0


def spec_one(item: WorkItem, settings: FactorySettings) -> bool:
    """Ask for one draft and let code say whether it is a spec."""
    if settings.route == "manual":  # Day 30
        model = asked(item, "spec", "toml")
    else:
        model = spec_model(Path(settings.kit), item.source)
    text = draft(item, model)
    try:
        spec = parse_spec(text)
    except ValueError as err:
        item.status, item.reason = "needs_info", f"the draft is {err}"
        item.history.append(f"spec: {item.reason}")
        print(f"{item.id}  needs_info")
        print(textwrap.fill(item.reason, 79, **INDENT))
    else:
        path = save_spec(item.id, text)
        same = standing(load_decision(item.id, "spec"), text)
        item.status = "approved" if same else "specced"  # the text decides
        mark = fingerprint(text)[:12]
        item.history.append(f"spec: drafted, sha256 {mark}")
        sizes = (
            f"criteria: {len(spec.acceptance)}, checks: {len(spec.evidence)}"
        )
        print(f"{item.id}  {item.status:<10}  {path}  ({sizes})")
    save_item(item)
    kept = {} if item.status == "needs_info" else {"sha256": fingerprint(text)}
    note(item, "spec", **kept)
    return item.status != "needs_info"


def one_to_spec(item_id: str, again: bool) -> WorkItem:
    """The item named on the command line, if it may get a draft now."""
    item = load_item(item_id)
    has_one = item.status in ("specced", "approved")
    refused = item.status == "needs_info" and item.history[-1][:5] == "spec:"
    if item.status == "ready" or ((has_one or refused) and again):
        return item
    hint = "only a ready item gets a spec"
    if has_one:
        hint = "it has a spec (--again drafts a new one over the file)"
    raise ValueError(f"{item.id} is {item.status}: {hint}")


def cmd_spec(args: argparse.Namespace) -> int:
    """Draft a spec for every ready item, or for one."""
    settings = load_factory()
    if args.again and not args.item:
        raise ValueError("--again needs one item: factory spec W-NN --again")
    chosen = [item for item in load_items() if item.status == "ready"]
    if args.item:
        chosen = [one_to_spec(args.item, args.again)]
    if not chosen:
        print("nothing to spec: no work item is ready (see `factory status`)")
        return 0
    drafted, waiting = 0, []
    for item in chosen:
        try:
            drafted += spec_one(item, settings)
        except Waiting as err:  # Day 30: the manual route
            waiting.append(f"{item.id}  {err}")
    asked_now = len(chosen) - len(waiting)
    if asked_now:
        print(f"drafts: {asked_now}, kept as specs: {drafted}")
    if settings.route == "manual" and asked_now:
        print("(your drafts are checked as a model's: read the spec once")
        print(" more before you approve it)")
    elif asked_now:
        print("(drafts written for the course stand in for a model: read a")
        print(" spec before you approve it, as you would read a model's)")
    return print_waiting(waiting, "spec") if waiting else 0


def cmd_approve(args: argparse.Namespace) -> int:
    """A named person approves the spec file as it is right now."""
    item, by = load_item(args.item), person(args.by)
    never = item.status in ("new", "rejected", "duplicate")
    asked = item.status == "needs_info" and spec_file(item.id).is_file()
    if never or (item.status == "needs_info" and not asked):
        raise ValueError(
            f"{item.id} is {item.status}: there is no spec to approve"
        )
    decision = approve(item.id, by, load_spec(item.id))
    save_decision(decision)
    item.status = "approved"
    mark = decision.sha256[:12]
    item.history.append(f"spec: approved by {decision.by}, sha256 {mark}")
    save_item(item)
    note(item, "approve", by=decision.by, sha256=decision.sha256)
    print(f"{item.id}: spec approved by {decision.by}")
    print(f"sha256: {decision.sha256}")
    print("The approval is for this text only: change the spec file and")
    print("it no longer stands.")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    """What the implementer will be given, while the approval stands."""
    item = load_item(args.item)
    spec, decision = approved_spec(item.id)
    goal = to_goal(item.id, spec)
    print(f"{item.id}: what the implementer will be given")
    print(f"(spec {decision.sha256[:12]}, approved by {decision.by})")
    print("task:")
    for line in to_task(spec).splitlines():
        print(f"  | {line}".rstrip())
    most, paths = (
        goal.constraints.max_changed_lines,
        goal.constraints.only_touch,
    )
    print(
        f"goal {goal.id}: checks: {len(goal.evidence)}, paths: {len(paths)}, "
        f"changed lines: at most {most}"
    )
    for check in goal.evidence:
        print(f"  check: {check.name}")
    print("(the request is not in it: `factory status` shows the request)")
    return 0


def spec_to_build(item: WorkItem, again: bool) -> tuple[Spec, Decision]:
    """The approved spec of an item that may be implemented now."""
    tried = item.status in TRIED
    if item.status in ("ready", "specced", "approved") or tried:
        found = approved_spec(item.id)  # the one door; it says what lacks
    if item.status == "needs_info" and spec_file(item.id).is_file():
        raise ValueError(
            f"{item.id} is needs_info: a question waits for a person. "
            f"Answer it in {spec_file(item.id)}, then approve the spec again"
        )
    if item.status != "approved" and not tried:
        raise ValueError(
            f"{item.id} is {item.status}: only an item with an approved "
            f"spec is implemented"
        )
    if tried and not again:
        raise ValueError(
            f"{item.id} is {item.status}: --again drops that attempt (its "
            f"worktree and its branch) and starts a new one"
        )
    return found


def runner_and_name(
    settings: FactorySettings, item: WorkItem, args: argparse.Namespace
) -> tuple[Callable[[int], Runner], str]:
    """Who implements: the kit's scripted turns, or (--live) a program.
    Day 30: on the manual route, without --live, a person."""
    rules = settings.implement
    if not args.live and settings.route == "manual":
        person_works = ManualRunner(ASKS / f"{item.id}-implement.txt")
        return (lambda n: person_works), "a person, in the worktree (manual)"
    if not args.live:
        kit, runs = Path(settings.kit), STATE / "runs" / item.id
        who = f"scripted turns, variant {args.variant} (a replay: no model)"
        return implementer(kit, item.source, args.variant, runs), who
    if not (rules.allow_live and rules.live_command):
        raise PermissionError(
            "--live starts a real program: it also needs allow_live = true "
            "and a live_command under [implement] in factory.toml"
        )
    live = CommandRunner(rules.live_command, live=True)
    return (lambda n: live), f"live, the command `{rules.live_command}`"


def print_rounds(rounds: list[Round]) -> None:
    """Per round: what the runner claimed, then what code found."""
    wrap = {"initial_indent": "  - ", "subsequent_indent": "    "}
    for n, one in enumerate(rounds, 1):
        found = "the evidence says:" if one.found else "the evidence agrees"
        if one.claimed == "needs_human":
            found = "no evidence was run"
        print(f"round {n}: the runner said {one.claimed}; {found}")
        for line in one.found:
            print(textwrap.fill(line.splitlines()[0], 79, **wrap))


def close_attempt(
    item: WorkItem, status: str, rounds: list[Round], cap: int
) -> None:
    """Write the outcome into the item and say it in one line."""
    count = f"{len(rounds)} round{'s' if len(rounds) > 1 else ''}"
    item.status, item.reason = status, ""
    if status == "implemented":
        print(f"{item.id}: implemented in {count}; one commit on its branch")
    elif status == "needs_info":
        item.reason = rounds[-1].found[0]
        print(f"{item.id}: needs_info: a person answers in the spec file")
        print(f"({spec_file(item.id)}), approves it again, then implement")
    else:
        short = [line.splitlines()[0] for line in rounds[-1].found]
        item.reason = f"after {count}: " + "; ".join(short)
        print(f"{item.id}: failed after {count} (max_rounds = {cap});")
        print("nothing is committed, the attempt stays in the worktree")
    item.history.append(f"implement: {status} after {count}")
    save_item(item)


def refused(event: dict) -> bool:
    """A tool call the harness refused: by its permission policy, its path
    jail, or a hook before an edit (Day 6).

    Corrected on Day 26 (2026-11-24): this used to name only the policy
    and the path jail. The `1 refused` of Day 22's history is the Day 6
    hook refusing an edit of pyproject.toml.
    """
    if event["kind"] != "tool_result" or event["ok"]:
        return False
    try:
        return json.loads(event["content"]).get("error") in REFUSED
    except ValueError, AttributeError:
        return False


def spent(item_id: str, rounds: int, route: str) -> dict:
    """Day 22: what the implementer's rounds did, from their session logs.

    A live program or a person keeps no session log here: their calls
    are not known.
    """
    calls = denied = tokens = 0
    for n in range(1, rounds + 1):
        log = STATE / "runs" / item_id / f"round-{n}" / "session.jsonl"
        events = read_session(log) if log.is_file() else []
        meter = measure(events)
        calls += meter.tool_calls
        tokens += meter.tokens_in + meter.tokens_out
        denied += sum(refused(event) for event in events)
    return {"route": route, "rounds": rounds, "calls": calls,
            "denied": denied, "tokens": tokens}  # fmt: skip


def forget_attempt(item_id: str, live: str, args: argparse.Namespace) -> None:
    """Drop an earlier attempt's logs and evidence; note who works now."""
    shutil.rmtree(STATE / "runs" / item_id, ignore_errors=True)
    drop_evidence(item_id)  # Day 20: it was about an earlier commit
    by = {"live": live} if live else {"variant": args.variant}
    if live == "manual":  # Day 30
        by = {"route": "manual"}
    save_implementer(item_id, by)  # Day 20: the review asks who it was


def cmd_implement(args: argparse.Namespace) -> int:
    """Rounds of a runner in a worktree of the item's own; code checks."""
    settings = load_factory()
    item = load_item(args.item)
    spec, decision = spec_to_build(item, args.again)
    repo, base, cap = Path(settings.repo), settings.base, settings.implement
    path, branch = STATE / "worktrees" / item.id, f"factory/{item.id}"
    runner_for, who = runner_and_name(settings, item, args)
    route = "live" if args.live else "script"
    if settings.route == "manual" and not args.live:  # Day 30: a person
        route = "manual"
    most = 1 if route == "manual" else cap.max_rounds  # one per command
    before = state_of(repo, base)
    if item.status in TRIED:  # --again: from here the old attempt is gone
        item.status, item.reason = "approved", ""
        save_item(item)
    by = {"live": cap.live_command, "manual": "manual"}.get(route, "")
    forget_attempt(item.id, by, args)
    if route == "manual" and path.is_dir():  # the person's work stays
        print(f"{item.id}: worktree {path}, branch {branch}, kept")
    else:
        open_worktree(repo, path, branch, base)
        print(f"{item.id}: worktree {path}, branch {branch}, cut from {base}")
    print(f"spec {decision.sha256[:12]}, approved by {decision.by}")
    print(f"implementer: {who}")
    task, checks = to_task(spec), spec.evidence
    status, rounds = implement(task, checks, path, runner_for, most)
    print_rounds(rounds)
    same = state_of(repo, base) == before  # isolation: checked, not assumed
    moved = f"{base} or the files in {repo} changed during the attempt"
    if not same:
        status, rounds[-1].found = "failed", [moved]
    elif status == "implemented":
        commit(path, item.id, spec.title, decision.sha256, len(rounds))
    close_attempt(item, status, rounds, most)
    note(item, "implement", **spent(item.id, len(rounds), route))
    if not same:
        raise ValueError(moved)
    print(f"{repo}: {base} and the files in your folder are as they were")
    return 0 if status == "implemented" else 1


def commit_to_check(repo: Path, item: WorkItem, base: str, sha: str) -> str:
    """The item's branch, if its commit was made for the approved spec."""
    branch = f"factory/{item.id}"
    again = f"`factory implement {item.id} --again`"
    if item.status not in TRIED:
        raise ValueError(
            f"{item.id} is {item.status}: only an implemented item is "
            f"verified (`factory implement {item.id}`)"
        )
    if not git(repo, "branch", "--list", branch) or not git(
        repo, "rev-list", "-1", f"{base}..{branch}"
    ):
        raise ValueError(f"{item.id}: {branch} has no commit ({again})")
    asked = "--format=%(trailers:key=Spec-SHA256,valueonly)"
    made_for = git(repo, "log", "-1", asked, branch).strip()
    if made_for != sha:
        raise ValueError(
            f"{item.id}: the commit on {branch} was made for spec "
            f"{made_for[:12]}, the approved spec is {sha[:12]} ({again})"
        )
    return branch


def print_checks(packet: EvidencePacket) -> None:
    """One line per check; under a failed one, what was found."""
    wrap = {"initial_indent": "        ", "subsequent_indent": "        "}
    for what, why in packet.checks:
        print(f"  {'FAIL' if why else 'ok  '}  {what}")
        lines = why.splitlines()
        named = [x for x in lines[1:] if x.startswith("FAILED ")]
        tests = [x.split(" - ")[0].split("::")[-1] for x in named]
        for line in lines[:1] + [f"failed: {name}" for name in tests]:
            print(textwrap.fill(line, 79, **wrap))


def close_check(
    item: WorkItem, stage: str, good: str, bad: str, why: list[str], new: str
) -> int:
    """Write what a checking stage found into the item, and say it."""
    said = bad if why else good
    item.status, item.reason = said.split(":")[0], ""
    if why:
        item.reason = f"{stage}: " + "; ".join(why)
    item.history.append(f"{stage}: {item.status}, commit {new}")
    save_item(item)
    note(item, stage)
    print(f"{item.id}: {said}")
    print(f"evidence: {evidence_file(item.id)}")
    return 1 if why else 0


def policy_of(repo: Path, base: str) -> RepoPolicy:
    """The policy of the base branch, or an error that names the file."""
    here = f"{POLICY} of {base}"
    if not git(repo, "ls-tree", base, POLICY):
        raise ValueError(
            f"{base} of {repo} has no {POLICY}: write it and commit it"
        )
    try:
        return read_policy(repo, base)
    except tomllib.TOMLDecodeError as err:
        raise ValueError(f"{here}: not TOML: {err}") from None
    except ValidationError as err:
        one = err.errors()[0]
        where = ".".join(str(part) for part in one["loc"])
        raise ValueError(f"{here}: {where}: {one['msg']}") from None


def cmd_verify(args: argparse.Namespace) -> int:
    """Code checks the item's commit, away from where it was made."""
    settings = load_factory()
    item = load_item(args.item)
    spec, decision = approved_spec(item.id)
    repo, base = Path(settings.repo), settings.base
    branch = commit_to_check(repo, item, base, decision.sha256)
    policy = policy_of(repo, base)
    clean = STATE / "verify" / item.id
    mine = ANSWERS / f"{item.id}-holdout.py"  # Day 30: a person's tests
    if settings.route == "manual":
        hidden = mine if mine.is_file() else None
    else:
        hidden = holdout(Path(settings.kit), item.source)
    drop_evidence(item.id)
    packet = verify(
        item.id, spec, decision.sha256, repo, clean, base, branch, hidden
    )
    save_packet(packet)
    old, new = packet.base_commit[:12], packet.head_commit[:12]
    rules = f"checks: {len(policy.checks)}, protected paths: "
    print(f"{item.id}: commit {new} of {branch}, against {base} ({old})")
    print(f"policy: {POLICY} of {base}: {rules}{len(policy.must_not_touch)}")
    print(f"checked in {clean}: a clean checkout of the commit")
    print_checks(packet)
    if settings.route == "manual" and hidden is None:
        print(f"(manual route: tests written from the spec go in {mine},")
        print(" before the change is made)")
    bad, count = len(packet.failed), len(packet.checks)
    short = [line.splitlines()[0] for line in packet.failed]
    good = f"verified: {count} of {count} checks hold"
    told = f"failed: {bad} of {count} checks failed"
    return close_check(item, "verify", good, told, short, new)


def current_packet(
    item: WorkItem, settings: FactorySettings, sha: str
) -> EvidencePacket:
    """The item's evidence, if it is about the commits and spec of now."""
    packet = load_packet(item.id)
    repo, branch = Path(settings.repo), f"factory/{item.id}"
    names = (settings.base, branch)
    now = [git(repo, "rev-parse", name).strip() for name in names]
    then = [packet.base_commit, packet.head_commit]
    if now != then or packet.spec_sha256 != sha:
        raise ValueError(
            f"{item.id}: the evidence is about other commits or another "
            f"spec: run `factory verify {item.id}` again"
        )
    return packet


def print_review(item: WorkItem, rows: list[str], found: list[str]) -> None:
    """One line per rubric row: ok, or what the reviewer objects to."""
    wrap = {"initial_indent": "  OBJECTS  ", "subsequent_indent": " " * 11}
    for row in rows:
        mine = [line for line in found if line.startswith(f"{row}: ")]
        for line in mine:
            print(textwrap.fill(line, 79, **wrap))
        if not mine:
            print(f"  ok       {row}")


def scripted_reviewer(
    item: WorkItem, settings: FactorySettings
) -> tuple[RecordedJudge, str]:
    """The stand-in reviewer for the kit script that made this change."""
    made_by = load_implementer(item.id)
    if "variant" not in made_by:
        raise ValueError(
            f"{item.id} was not made by a kit script: the scripted route "
            f"has no reviewer for it (see the README)"
        )
    name = made_by["variant"]
    return reviewer(Path(settings.kit), item.source, name), name


def keep_shown(item_id: str, request: Request) -> Path:
    """Save what the reviewer is shown, so that a person can read it too."""
    shown = evidence_file(item_id).with_name(f"{item_id}-reviewer-saw.txt")
    shown.write_text(request.messages[0]["content"] + "\n", encoding="utf-8")
    return shown


def cmd_review(args: argparse.Namespace) -> int:
    """A reviewer with a context of its own reads the verified change."""
    settings = load_factory()
    item = load_item(args.item)
    if item.status not in ("verified", "reviewed"):
        raise ValueError(
            f"{item.id} is {item.status}: only a verified item is reviewed"
        )
    spec, decision = approved_spec(item.id)
    packet = current_packet(item, settings, decision.sha256)
    if settings.route == "manual":  # Day 30: a person in the reviewer's place
        rows = load_rubric(Path(settings.kit) / "rubrics/change-quality.toml")
        judge = asked(item, "review", "json", rows)
        who = f"a person, in {judge.answer} (manual: no model)"
    else:
        judge, script = scripted_reviewer(item, settings)
        who = f"an answer written for the course, for the script {script} "
        who += "(no model)"
    repo, count = Path(settings.repo), len(packet.checks)
    request = review_request(judge, spec, repo, packet)
    packet = review(judge, spec, repo, packet)
    shown = keep_shown(item.id, request)  # only what was really shown
    save_packet(packet)
    old, new = packet.base_commit[:12], packet.head_commit[:12]
    print(f"{item.id}: review of commit {new}, against {old}")
    print(f"reviewer: {who}")
    print(f"shown: the spec, the diff of the two commits, {count} results")
    print(f"       ({shown})")
    print("not shown: anything the implementer said")
    found = packet.review or []
    rows = [row.id for row in judge.rubric.criteria]
    print_review(item, rows, found)
    told = f"failed: the reviewer objects to {len(found)} of {len(rows)}"
    good = "reviewed: no objection"
    return close_check(item, "review", good, f"{told} rubric rows", found, new)


def release_text(item: WorkItem, settings: FactorySettings) -> str:
    """The evidence a release is decided on: reviewed, and of right now."""
    if item.status not in ("reviewed", "awaiting_human"):
        raise ValueError(
            f"{item.id} is {item.status}: only a reviewed item is released"
        )
    _, decision = approved_spec(item.id)
    current_packet(item, settings, decision.sha256)
    return exact(evidence_file(item.id))


def cmd_release(args: argparse.Namespace) -> int:
    """A named person says yes or no to shipping this evidence."""
    settings = load_valid_factory()
    item, by = load_item(args.item), person(args.by)
    text = release_text(item, settings)
    decision = decide(item.id, by, not args.reject, text)
    save_decision(decision)
    word = "approved" if decision.approved else "rejected"
    mark = decision.sha256[:12]
    item.history.append(f"release: {word} by {decision.by}, evidence {mark}")
    save_item(item)
    note(item, "release", outcome=word, by=decision.by, sha256=decision.sha256)
    print(f"{item.id}: release {word} by {decision.by}")
    print(f"evidence: {evidence_file(item.id)}, sha256 {mark}")
    print("The decision is for this evidence only, and nothing is merged")
    print(f"yet: `factory ship {item.id}` acts on it.")
    return 0


def close_release(
    item: WorkItem, settings: FactorySettings, verdict: str, why: str, new: str
) -> int:
    """Write what the release decision was into the item, and say it."""
    names = {"merge": "merged", "wait": "awaiting_human", "refuse": "failed"}
    item.status, item.reason = names[verdict], ""
    line = f"ship: {item.status}, commit {new}: {why}"
    if line not in item.history[-1:]:  # asked twice, noted once
        item.history.append(line)
    if verdict == "merge":
        where = f"{settings.base} of {settings.repo}"
        print(f"{item.id}: merged: {where} is now {new}")
    elif verdict == "wait":
        print(f"{item.id}: awaiting_human: nothing is merged. Next:")
        print(textwrap.fill(PERSON[item.status].format(id=item.id), 79))
    else:
        item.reason = f"ship: {why}"
        print(f"{item.id}: failed: nothing is merged")
    save_item(item)
    note(item, "ship")
    return exit_code(item.status)


def ship_row(settings: FactorySettings) -> tuple[Stage, str]:
    """Day 27: the ship row a release is decided with, and a line that
    says what the autonomy level did to it ("" with no [autonomy])."""
    row, earn = stage(settings, "ship"), settings.autonomy.earn
    if not earn:
        return row, ""
    at, clean = level(read(HISTORY), earn)
    mine = people(row, at)
    back = [risk for risk in mine.person if risk not in row.person]
    line = f"autonomy: level {at}, {clean} of {earn} merges since a regret"
    if back:
        line += f": {', '.join(back)} put back under a person"
    return mine, line


def cmd_ship(args: argparse.Namespace) -> int:
    """Merge, wait for a person, or refuse: `release` says which."""
    settings = load_valid_factory()
    item = load_item(args.item)
    text = release_text(item, settings)
    said = load_decision(item.id, "release")
    row, line = ship_row(settings)  # Day 27: the level changes the row
    verdict, why = release(text, item.risk, row, said)
    packet = EvidencePacket.model_validate_json(text)  # the text judged
    new, mark = packet.head_commit[:12], fingerprint(text)[:12]
    print(f"{item.id}: commit {new}, {item.risk} risk, evidence sha256 {mark}")
    if line:
        print(line)
    print(f"release: {verdict}: {why}")
    if verdict == "merge":
        merge(Path(settings.repo), settings.base, packet)
    return close_release(item, settings, verdict, why, new)


def stages_for(
    item_id: str, variant: str, settings: FactorySettings
) -> dict[str, Callable[[], object]]:
    """Every stage `run` can start, as the command you would type."""
    one = argparse.Namespace(
        item=item_id, variant=variant, again=False, live=False
    )

    def sort() -> None:
        triage_one(load_item(item_id), settings)
        print_items([load_item(item_id)])

    stages = {
        "triage": sort,
        "spec": lambda: spec_one(load_item(item_id), settings),
        "implement": lambda: cmd_implement(one),
        "verify": lambda: cmd_verify(one),
        "review": lambda: cmd_review(one),
        "ship": lambda: cmd_ship(one),
    }

    def titled(name: str) -> Callable[[], object]:
        return lambda: (print(f"--- {name}"), stages[name]())

    return {name: titled(name) for name in stages}


def cmd_run(args: argparse.Namespace) -> int:
    """Stage after stage for one item, until one stops or a person is due."""
    settings = load_valid_factory()
    item_id = load_item(args.item).id
    stages = stages_for(item_id, args.variant, settings)
    done = walk(lambda: load_item(item_id).status, stages)
    item = load_item(item_id)
    ran = ", ".join(done) or "none"
    print(f"--- {item.id} is {item.status}; stages run now: {ran}")
    if item.status == "specced":  # `ship` says its own next step
        print(textwrap.fill(PERSON["specced"].format(id=item.id), 79))
    if not done and item.reason:  # stopped before today: say why again
        print(textwrap.fill(f"reason: {item.reason}", 79))
    if item.status == "failed":
        print(f"`factory implement {item.id} --again` makes a new attempt")
    return exit_code(item.status)


def cmd_gate(args: argparse.Namespace) -> int:
    """Play the kit's factory scenarios with the commands of this file."""
    if args.block == "block4":  # Day 28: rows of commands, in order
        return run_block4(main)
    return run_gate(args.block, main)


def spec_lines(item: WorkItem) -> list[str]:
    """Two lines of `status W-NN`: the spec file and its approval."""
    if not spec_file(item.id).is_file():
        return []
    text = load_spec(item.id)
    lines = [f"spec: {spec_file(item.id)}, sha256 {fingerprint(text)[:12]}"]
    decision = load_decision(item.id, "spec")
    if decision is None:
        return [*lines, "approval: none yet"]
    verdict = "stands"
    if not standing(decision, text):
        verdict = "does NOT stand, the spec changed after it"
    who = f"by {decision.by}, for sha256 {decision.sha256[:12]}"
    return [*lines, f"approval: {who}: {verdict}"]


def release_lines(item: WorkItem, evidence: str) -> list[str]:
    """One line of `status W-NN`: a person's release decision, if any."""
    said = load_decision(item.id, "release")
    if said is None:
        return []
    word = "approved" if said.approved else "rejected"
    counts = "is about this evidence"
    if said.sha256 != fingerprint(evidence):
        counts = "is about OTHER evidence and decides nothing"
    return [f"release: {word} by {said.by}: {counts}"]


def evidence_lines(item: WorkItem) -> list[str]:
    """Up to two lines of `status W-NN`: the worktree, the evidence."""
    lines, where = [], STATE / "worktrees" / item.id
    if where.is_dir():
        lines.append(f"worktree: {where}, on branch factory/{item.id}")
    if evidence_file(item.id).is_file():
        packet = load_packet(item.id)
        bad, count = len(packet.failed), len(packet.checks)
        seen = "not reviewed yet"
        if packet.review is not None:
            seen = f"review: {len(packet.review)} objections"
        path = evidence_file(item.id)
        lines.append(f"evidence: {path}: {count} checks, {bad} failed; {seen}")
        lines += release_lines(item, exact(path))
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    """Every work item, or all that is known about one."""
    if not args.item:
        items = load_items()
        if items:
            print_items(items)
        hint = "" if items else " (run `factory intake` first)"
        print(f"{len(items)} work items{hint}")
        return 0
    item = load_item(args.item)
    print(f"{item.id} ({item.source}): {item.title or '-'}")
    print(
        f"status: {item.status}   type: {item.type or '-'}   risk: {item.risk}"
    )
    if item.reason:
        print(textwrap.fill(f"reason: {item.reason}", 79))
    for line in spec_lines(item):
        print(line)
    for line in evidence_lines(item):
        print(line)
    print("history:")
    hang = {"initial_indent": "  ", "subsequent_indent": "    "}
    for line in item.history:
        print(textwrap.fill(line, 79, **hang))
    print("request (data, as it arrived):")
    for line in item.body.splitlines():
        print(f"  | {line}".rstrip())
    return 0


def detail(event: Event) -> str:
    """Day 22: one line of `history W-NN`: an event, without its time."""
    parts = [f"by {event.by}"] if event.by else []
    if event.stage in ("triage", "ship") and event.risk:
        parts.append(f"{event.risk} risk")
    if event.stage == "implement":
        parts += [
            event.route or "-",
            f"{event.rounds} round{'s' if event.rounds != 1 else ''}",
            f"{event.calls} call{'s' if event.calls != 1 else ''}",
            f"{event.denied} refused",
            f"{event.tokens:,} tokens",
        ]
    if event.sha256:
        parts.append(f"sha256 {event.sha256[:12]}")
    return f"  {event.stage:<9} {event.outcome:<14} {', '.join(parts)}"


def how_made(events: list[Event]) -> str:
    """Day 22: how the attempts in these events were made, counted."""
    made = [event.route for event in events if event.stage == "implement"]
    replays = made.count("script")
    return (
        f"attempts: {replays} replay{'s' if replays != 1 else ''} of kit "
        f"scripts, {made.count('manual')} manual, {made.count('live')} live"
    )


def cmd_history(args: argparse.Namespace) -> int:
    """Day 22: every run in history/runs.jsonl, or the events of one item."""
    events = read(HISTORY)
    if not events:
        print(f"no events yet in {HISTORY}")
        return 0
    found = runs(events)
    if args.item:
        mine = {k: v for k, v in found.items() if v[0].item == args.item}
        if not mine:
            raise ValueError(f"{args.item} has no run in {HISTORY}")
        for name, run in mine.items():
            print(f"{name} ({run[0].request})")
            for event in run:
                print(detail(event).rstrip())
        print(how_made([e for run in mine.values() for e in run]))
        print("(token counts are estimates, as on Day 9)")
        return 0
    print(f"{'run':<8}  request  events  last event            people")
    for name, run in found.items():
        last = f"{run[-1].stage}: {run[-1].outcome}"
        names = ", ".join(dict.fromkeys(e.by for e in run if e.by)) or "-"
        print(f"{name:<8}  {run[0].request:<7}  {len(run):>6}  {last:<20}  "
              f"{names}")  # fmt: skip
    plural = "s" if len(found) != 1 else ""
    print(f"{len(found)} run{plural}, {len(events)} events in {HISTORY}")
    print(how_made(events))
    return 0


def read_labels(name: str, kit: Path) -> dict[str, str]:
    """Day 23: labels per run, from a TOML file or a kit bench list."""
    path = Path(name)
    if path.suffix == ".toml":
        table = tomllib.loads(path.read_text(encoding="utf-8"))
        labels = table.get("labels", {})
    else:
        labels = {r["name"]: r["label"] for r in bench_runs(kit, name)}
    wrong = sorted(n for n, said in labels.items() if said not in LABELS)
    if wrong:
        raise ValueError(f"{name}: a label is merge or stop: {wrong[0]}")
    return labels


LABELS = ("merge", "stop")
OUTPUT = {
    "implemented": "of all runs",
    "merged": "of all runs",
    "autonomy": "of merged: no person released it",
    "rework": "of implemented: more than one round",
    "decisions": "a person's approvals and releases",
    "tokens": "all runs' estimated tokens / merged runs",
}
OUTCOMES = {
    "as labeled": "of labeled runs",
    "escapes": "of runs labeled stop: merged",
    "false stops": "of runs labeled merge: not merged",
    "regret": "of merged: a person regretted it afterwards",
}


def rows(rates: dict[str, str], said: dict[str, str]) -> list[str]:
    """Day 23: a Markdown table, one measure a row, aligned for a terminal."""
    lines = [
        f"| {'measure':<11} | {'value':<22} | what it counts |",
        "|-------------|------------------------|----------------|",
    ]
    for key, what in said.items():
        lines.append(f"| {key:<11} | {rates[key]:<22} | {what} |")
    return lines + [""]


def metrics_report(path: Path, labels: dict, about: str) -> list[str]:
    """Day 23: the report `factory metrics` prints, line by line."""
    events = read(path)
    if not events:
        raise ValueError(f"no events in {path}")
    found = [summarise(name, run) for name, run in runs(events).items()]
    rates = output(found)
    lines = [
        f"# Factory metrics: {path}",
        "",
        f"Runs: {len(found)}; {how_made(events)}.",
        "A replay is not a sample: the same scripts give the same numbers",
        "every time. An interval says how little these runs tell about",
        "runs that are not among them.",
        "",
        "## Output: what the factory did",
        "",
        *rows(rates, OUTPUT),
        *textwrap.wrap(
            f"Where the runs that did not merge ended: {rates['stopped']}.",
            72,
        ),
        "",
        "## Outcomes: whether it was right, by the labels",
        "",
    ]
    if not labels:  # Day 26: a regret needs no label, only a person
        regret = outcomes(found, {})["regret"]
        return lines + [
            "Nobody labeled these runs: no escape or false stop is counted.",
            "",
            *rows({"regret": regret}, {"regret": OUTCOMES["regret"]}),
        ]
    have = sum(one.name in labels for one in found)  # Day 26: say it
    lines += [
        *textwrap.wrap(
            f"Labels: {about}; runs here with one: {have} of {len(found)}.",
            72,
        ),
        "",
        *rows(outcomes(found, labels), OUTCOMES),
    ]
    wrong = []
    for one in found:
        said = verdict(labels.get(one.name, ""), one.merged)
        if said in ("ESCAPE", "FALSE STOP"):
            wrong.append(f"- {one.name}: {said}, ended {one.end}")
    if wrong:
        lines += ["Not as labeled:", "", *wrong, ""]
    return lines


def cmd_metrics(args: argparse.Namespace) -> int:
    """Day 23: Output and Outcomes of the runs in a history file."""
    path = Path(args.file) if args.file else HISTORY
    labels, about = {}, ""
    if args.labels:
        labels = read_labels(args.labels, Path(load_factory().kit))
        about = args.labels
        if not args.labels.endswith(".toml"):
            about = f"the course's, bench/factory-{args.labels}.json"
        about += f", {len(labels)} run{'s' if len(labels) != 1 else ''}"
    lines = metrics_report(path, labels, about)
    print("\n".join(lines), end="")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text("\n".join(lines), encoding="utf-8")
        print(f"saved: {args.out}")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    """Day 23: play a bench list of the kit; compare outcomes and labels."""
    if args.final:  # Day 28, run on Day 29
        if args.set or args.history or args.list != "dev":
            raise ValueError("--final takes no --list, --set or --history")
        return cmd_final()
    if args.set and not args.history:
        raise ValueError(
            "--set needs --history FILE: keep the bench without --set as "
            "the one to compare with"
        )
    name = f"bench-{args.list}.jsonl"
    history = Path(args.history) if args.history else HISTORY.parent / name
    if args.set and history.resolve() == (HISTORY.parent / name).resolve():
        # Day 25: a repair (Day 23's common mistake 5)
        raise ValueError(
            f"--set with --history {history} would replace the bench it is "
            "compared with: name a file of its own"
        )
    rows = run_bench(args.list, args.set, history, main)
    found = runs(read(history))
    sets = f", with {' '.join(args.set)}" if args.set else ""
    print(f"bench {args.list}: {len(rows)} runs{sets}")
    wide = max(len(row["name"]) for row in rows)
    labeled = any("label" in row for row in rows)
    if labeled:
        print(f"{'run':<{wide}}  label  {'ended':<24}  against the label")
    else:  # Day 24: a list to label yourself shows no label
        print(f"{'run':<{wide}}  ended")
    said = Counter()
    for row in rows:
        one = summarise(row["name"], found[row["name"]])
        word = verdict(row.get("label", ""), one.merged)
        said[word] += 1
        label = row.get("label", "-")
        if labeled:
            print(f"{row['name']:<{wide}}  {label:<5}  {one.end:<24}  {word}")
        else:
            print(f"{row['name']:<{wide}}  {one.end}")
    if "-" not in said:
        print(", ".join(f"{word}: {n}" for word, n in sorted(said.items())))
    print(f"history: {history}, {how_made(read(history))}")
    return 0


def cmd_freeze(args: argparse.Namespace) -> int:
    """Day 28: fingerprint what decides a run's outcome, before Day 29."""
    settings = load_valid_factory()
    if FREEZE.exists() and not args.again:
        raise ValueError(
            f"{FREEZE} exists: a freeze is taken once (`--again` replaces "
            "it, and then the final benchmark measures the new tree)"
        )
    frozen = freeze_record(Path(settings.kit))
    FREEZE.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(frozen, indent=2) + "\n"
    FREEZE.write_text(text, encoding="utf-8")
    files = frozen["files"]
    tops = Counter(name.split("/")[0] for name in files)
    print(f"freeze: {len(files)} files of this folder")
    for top, count in sorted(tops.items()):
        print(f"  {top:<14} {count:>3} file{'s' if count != 1 else ''}")
    print(f"kit: {frozen['kit']['manifest'][:12]} (MANIFEST.sha256 lines of "
          f"{len(frozen['kit']['reads'])} folders)")  # fmt: skip
    print(f"sealed list: {frozen['sealed'][:12]} as the kit published it "
          "(the list itself was not opened)")  # fmt: skip
    print(f"written: {FREEZE} (sha256 {fingerprint(text)[:12]})")
    print("commit it, then tag that commit: git tag factory-rc1")
    return 0


GIVEN_IDS = Path("given") / "test-ids.txt"  # in the kit


def pytest_lines(*args: str) -> list[str]:
    """Day 28: pytest's own lines for these arguments, run in this folder."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        capture_output=True,
        text=True,
        check=False,  # a failing test is an answer, not an error
    )
    return done.stdout.splitlines()


def cmd_own_tests(args: argparse.Namespace) -> int:
    """Day 28: the tests pytest collects that the kit did not give, run."""
    path = Path(load_factory().kit) / GIVEN_IDS
    if not path.is_file():
        raise FileNotFoundError(f"no {path}: the kit's list of given tests")
    given = set(path.read_text(encoding="utf-8").split())
    collected = [x for x in pytest_lines("--collect-only", "-q") if "::" in x]
    mine = [x for x in collected if x.split("[")[0] not in given]
    print(f"collected: {len(collected)} tests; given by the kit: "
          f"{len(collected) - len(mine)} ({path.name}); yours: {len(mine)}")  # fmt: skip
    if not mine:
        print("own tests: none yet; the gate row needs at least 3")
        return 1
    said = {}  # pytest's short summary: "FAILED id - why"
    for line in pytest_lines("-q", "-rA", "--tb=no", *mine):
        word, _, rest = line.partition(" ")
        if word in ("PASSED", "FAILED", "ERROR"):
            said[rest.split(" - ")[0]] = word
    for test in mine:
        print(f"  {said.get(test, 'NOT RUN'):<6} {test}")
    passed = sum(said.get(test) == "PASSED" for test in mine)
    print(f"own tests: {passed} of {len(mine)} pass (the gate row "
          "needs at least 3, all passing)")  # fmt: skip
    return 0 if len(mine) >= 3 and passed == len(mine) else 1


def cmd_final() -> int:
    """Day 28, run on Day 29: the sealed list, once, on the frozen tree."""
    settings = load_valid_factory()
    if settings.implement.allow_live:
        raise PermissionError(NOT_LIVE.replace("a gate", "a final benchmark"))
    kit = Path(settings.kit).resolve()
    frozen = read_freeze()
    reasons = refusals(frozen, kit)
    if reasons:
        print("final benchmark: refused")
        for reason in reasons:
            print(f"  {reason}")
        return 1
    rows = play_final(kit, main)
    events = read(FINAL_HISTORY)
    found = runs(events)
    labels = {row["name"]: row["label"] for row in rows}
    about = f"the course's, {SEALED} of the kit, {len(labels)} runs"
    freeze_sha = fingerprint(FREEZE.read_text(encoding="utf-8"))
    ended = []
    for row in rows:
        one = summarise(row["name"], found[row["name"]])
        word = verdict(row["label"], one.merged)
        ended.append({"name": row["name"], "label": row["label"],
                      "ended": one.end, "against the label": word})  # fmt: skip
    summaries = [summarise(name, run) for name, run in found.items()]
    report = {
        "about": "Written once by `factory bench --final` (Month 4, Day "
                 "29): the sealed list played on the tree the freeze "
                 "describes. Every run is a replay of a kit script.",
        "freeze": {"file": str(FREEZE), "sha256": freeze_sha},
        "sealed": frozen["sealed"],
        "history": {"file": str(FINAL_HISTORY),
                    "events_sha256": events_sha256(events)},
        "made": how_made(events),
        "runs": ended,
        "outcomes": outcomes(summaries, labels),
        "output": output(summaries),
    }  # fmt: skip
    lines = metrics_report(FINAL_HISTORY, labels, about)
    lines[0] = f"# Final benchmark: {SEALED} of the kit, played once"
    tree = (
        f"Tree: {FREEZE} (sha256 {freeze_sha[:12]}). Sealed list: sha256 "
        f"{frozen['sealed'][:12]}, as the kit published it."
    )
    lines[1:1] = ["", *textwrap.wrap(tree, 72)]
    wide = max(len(row["name"]) for row in rows)
    print(f"final benchmark: {len(rows)} runs, once")
    print(f"{'run':<{wide}}  label  {'ended':<24}  against the label")
    for one in ended:
        print(f"{one['name']:<{wide}}  {one['label']:<5}  "
              f"{one['ended']:<24}  {one['against the label']}")  # fmt: skip
    FINAL_JSON.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    FINAL_JSON.write_text(text, encoding="utf-8")
    FINAL_MD.write_text("\n".join(lines), encoding="utf-8")
    for key, value in report["outcomes"].items():
        print(f"{key}: {value}")
    print(f"{report['made']}")
    print(f"written: {FINAL_JSON} and {FINAL_MD}; commit both")
    return 0


MINE = Path("labels") / "mine.toml"
RUN_RUBRIC = Path("rubrics") / "run-quality.toml"
AGREE = {
    "agreement": "of labeled runs: judge and labels say the same",
    "wrong pass": "of runs labeled no: the judge said yes",
    "wrong stop": "of runs labeled yes: the judge said no",
}


def read_answers(path: Path) -> dict[str, bool]:
    """Day 24: an answer per run, true or false, from a TOML file."""
    if not path.is_file():
        raise FileNotFoundError(
            f'no {path}: write one line a run, "NAME" = true or false'
        )
    table = tomllib.loads(path.read_text(encoding="utf-8"))
    try:
        return TypeAdapter(dict[str, bool]).validate_python(table, strict=True)
    except ValidationError as err:
        name = err.errors()[0]["loc"][0]
        raise ValueError(
            f"{path}: {name}: an answer is true or false"
        ) from None


def run_packet(name: str, item: str, events: list[Event], bench: str) -> str:
    """Day 24: the packet of one run of a bench list: its item's events
    and what code kept in the run's folder."""
    mine = [event for event in events if event.item == item]
    return packet(name, mine, run_record(run_folder(bench, name), item))


def labeled_by(path: Path, names: list[str], history: Path) -> dict:
    """The answers in `path`: one for every run of the history, no more."""
    labels = read_answers(path)
    extra = [name for name in labels if name not in names]
    if extra:
        raise ValueError(f"{path}: {extra[0]} is not a run of {history}")
    left = [name for name in names if name not in labels]
    if left:
        raise ValueError(
            f"{path} has no answer for {len(left)} of {len(names)} runs, "
            f"the first {left[0]} (`factory score --show {left[0]}`)"
        )
    return labels


def cells(judge: str, yes: int, no: int) -> str:
    """Day 24: one row of the table of judge against labels."""
    return f"| {judge:<14} | {yes:>3} | {no:>2} |"


def score_report(
    rubric: object, history: Path, labels: tuple[Path, dict],
    judged: dict[str, bool], said: dict[str, Verdict],
) -> list[str]:  # fmt: skip
    """Day 24: what `factory score` prints, line by line."""
    path, mine = labels
    boxes = agreement(mine, judged)
    made = (
        f"Verdicts: labels/judge-v{rubric.version}.json of the kit, written "
        "for the course to stand in for a judge model; no model was called. "
        "The rubric's version line chose the file: the stand-in does not "
        "read the rubric's words."
    )
    lines = [
        f"# Judge agreement: {rubric.id}, version {rubric.version}",
        "",
        f"Runs: {len(mine)}; {how_made(read(history))}.",
        f"History: {history}. Labels: {path}.",
        *textwrap.wrap(made, 72),
        "",
        "| judge \\ labels | yes | no |",
        "|----------------|-----|----|",
        cells("yes", boxes["both yes"], boxes["judge yes, person no"]),
        cells("no", boxes["person yes, judge no"], boxes["both no"]),
        "",
    ]
    if boxes["no verdict"]:
        count = boxes["no verdict"]  # Day 28: "1 run", a repair
        none = f"No verdict for {count} run{'s' if count != 1 else ''}: "
        none += "none agrees."
        lines += [none, ""]
    lines += [
        *rows(rates(boxes), AGREE),
        "## Disagreements: read every one",
        "",
    ]
    for run in disagreements(mine, judged):
        judge = "no verdict"
        if run in judged:
            judge = "yes" if judged[run] else "no"
        lines.append(
            f"- {run}: labels {'yes' if mine[run] else 'no'}, judge {judge}"
        )
        for found in said[run].findings if run in said else []:
            mark = "pass" if found.passed else "fail"
            lines += textwrap.wrap(
                f"{found.criterion} ({mark}): {found.why}", 72,
                initial_indent="  - ", subsequent_indent="    ",
            )  # fmt: skip
    return lines + [""]


def cmd_score(args: argparse.Namespace) -> int:
    """Day 24: a judge's verdicts beside your labels, run by run."""
    kit = Path(load_factory().kit).resolve()
    history = HISTORY.parent / f"bench-{args.list}.jsonl"
    found = runs(read(history))
    if not found:
        raise ValueError(
            f"no runs in {history}: run `factory bench --list {args.list}`"
        )
    items = {row["name"]: row["item"] for row in bench_runs(kit, args.list)}
    if args.show:
        if args.show not in found:
            raise ValueError(f"{args.show} is not a run of {history}")
        events = found[args.show]
        print(run_packet(args.show, items[args.show], events, args.list))
        return 0
    path = Path(args.labels) if args.labels else MINE
    if path.resolve().is_relative_to(kit):
        mine = read_answers(MINE) if MINE.is_file() else {}
        left = [name for name in found if name not in mine]
        if left:
            raise ValueError(
                f"label every run yourself before you read the kit's labels: "
                f"{MINE} has no answer for {len(left)} of {len(found)} runs "
                f"(`factory score --show {left[0]}`)"
            )
    labels = labeled_by(path, list(found), history)
    if not RUN_RUBRIC.is_file():
        copy = Path(load_factory().kit) / "rubrics" / "run-quality.toml"
        raise FileNotFoundError(f"no {RUN_RUBRIC}: copy the kit's ({copy})")
    rubric = load_run_rubric(RUN_RUBRIC)
    judge = run_judge(kit, rubric, rubric.version)
    judged, said = {}, {}
    for name, events in found.items():
        shown = run_packet(name, items[name], events, args.list)
        verdict = judge.judge(run_request(rubric, shown))
        if verdict.findings:  # an empty answer is no verdict
            judged[name] = not objections(rubric, verdict)
            said[name] = verdict
    lines = score_report(rubric, history, (path, labels), judged, said)
    print("\n".join(lines), end="")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text("\n".join(lines), encoding="utf-8")
        print(f"saved: {args.out}")
    return 0


REPORTS = Path("reports")
SIDE_BY_SIDE = ("merged", "autonomy", "rework", "decisions", "tokens")


def events_sha256(events: list[Event]) -> str:
    """Day 25: a fingerprint of what a history's runs did. Times are left
    out, and the hashes of what a person decided about: a release's
    evidence names commits, and a commit's id changes with its time."""
    lines = [e.model_dump_json(exclude={"at", "sha256"}) for e in events]
    return fingerprint("\n".join(lines))


def summaries(path: Path) -> tuple[list, list[Event]]:
    """Day 25: the runs of one bench history, summed up, and its events."""
    events = read(path)
    if not events:
        raise ValueError(f"no events in {path}")
    return [summarise(n, run) for n, run in runs(events).items()], events


def next_report() -> Path:
    """reports/improvement-NN.md with the first NN not yet used."""
    number = 1
    while (REPORTS / f"improvement-{number:02d}.md").exists():
        number += 1
    return REPORTS / f"improvement-{number:02d}.md"


def improve_report(
    out: Path, change: Change, by: str, paths: tuple[Path, Path],
    about: str, labels: dict[str, str],
) -> list[str]:  # fmt: skip
    """Day 25: what `factory improve` prints and keeps, line by line."""
    (base, before), (new, after) = (summaries(path) for path in paths)
    names = [run.name for run in base], [run.name for run in new]
    if names[0] != names[1]:
        raise ValueError(
            f"{paths[0]} and {paths[1]} are not replays of the same runs: "
            "run `factory bench` with the same --list for both"
        )
    found = compare(base, new, labels)
    lines = [
        f"# Improvement {out.stem[-2:]}: {change.what}",
        "",
        f"Decided by: {by} (a name typed after --by; nobody checks it).",
    ]
    for word, path, runs_, events in (
        ("Baseline", paths[0], base, before),
        ("Candidate", paths[1], new, after),
    ):
        lines += [
            f"{word}: {path}, {len(runs_)} runs",
            f"  {how_made(events)}",
            f"  events: sha256 {events_sha256(events)}",
        ]
    lines += textwrap.wrap(
        "Each history's events are fingerprinted without two fields, which "
        "change with every replay: `at` (the time) and `sha256` (the hash "
        "of what a person decided about, which names commits). Each run of "
        "the list "
        f"is set beside its replay with the change. Labels: {about}.",
        72,
        break_on_hyphens=False,
    )
    lines += [
        "",
        "## Where the baseline's runs stopped",
        "",
        *[f"- {end}: {n}" for end, n in patterns(base)],
        "",
        "## Run by run, against the labels",
        "",
    ]
    for word in ("better", "worse"):
        names = ", ".join(found[word]) or "none"
        lines += textwrap.wrap(
            f"- {word} ({len(found[word])}): {names}", 72,
            subsequent_indent="  ",
        )  # fmt: skip
    lines.append(f"- same: {len(found['same'])}")
    if events_sha256(before) == events_sha256(after):
        lines += ["", "The two histories are the same, event for event."]
    rates = output(base), output(new)
    lines += [
        "",
        "## Output beside it",
        "",
        "| measure | baseline | candidate | counts |",
        "|---------|----------|-----------|--------|",
        *[
            f"| {key} | {rates[0][key]} | {rates[1][key]} | {OUTPUT[key]} |"
            for key in SIDE_BY_SIDE
        ],
        "",
        "## Decision",
        "",
        f"{decide_change(change, found)}.",
    ]
    if decide_change(change, found).startswith("keep"):
        key, _, value = change.what.partition("=")
        lines.append(f"Kept: set {key} = {value} in factory.toml, commit it.")
    else:
        lines.append("factory.toml stays as it is.")
    return lines + [""]


def cmd_improve(args: argparse.Namespace) -> int:
    """Day 25: compare a candidate bench with a baseline; decide; keep it."""
    by = person(args.by)
    if not by:
        raise ValueError("--by YOUR-NAME: a person decides what is kept")
    labels = read_labels(args.labels, Path(load_factory().kit))
    about = args.labels
    if not args.labels.endswith(".toml"):
        about = f"the course's, bench/factory-{args.labels}.json"
    out = next_report()
    paths = (Path(args.base), Path(args.candidate))
    lines = improve_report(out, Change(args.change), by, paths, about, labels)
    print("\n".join(lines), end="")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"saved: {out}")
    return 0


OWN_SIGNALS = HISTORY.parent / "signals"  # Day 26: what `nightly` saw
INBOX = STATE / "inbox"  # Day 26: requests that signals became
NIGHTLY = Path("runs") / "nightly"
PROPOSALS = REPORTS / "agents-proposals.md"


def all_signals(kit: Path) -> list[Signal]:
    """Day 26: the kit's signals, then those `factory nightly` wrote."""
    found = []
    for folder in (kit / "signals", OWN_SIGNALS):
        for path in sorted(folder.glob("S-*.json")):
            try:
                found.append(Signal.model_validate_json(path.read_text()))
            except ValidationError as err:
                one = err.errors()[0]
                where = ".".join(str(part) for part in one["loc"])
                raise ValueError(
                    f"{path}: {where or 'signal'}: {one['msg']} (a signal "
                    "is data of a closed shape)"
                ) from None
    return found


class NightlyCheck(BaseModel):
    """Day 26: the kit's signals/nightly/check.toml."""

    model_config = ConfigDict(extra="forbid")
    file: str  # in the kit's signals/nightly/
    to: str  # where it is copied in the checkout of main
    command: str


def cmd_nightly(args: argparse.Namespace) -> int:
    """Day 26: run the kit's nightly check on main; a failure is a signal."""
    settings = load_factory()
    kit, repo = Path(settings.kit), Path(settings.repo)
    folder = kit / "signals" / "nightly"
    table = tomllib.loads((folder / "check.toml").read_text())
    night = NightlyCheck.model_validate(table)
    head = git(repo, "rev-parse", settings.base).strip()
    checkout(repo, NIGHTLY, head, head)  # a clean folder of main
    (NIGHTLY / night.to).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(folder / night.file, NIGHTLY / night.to)
    check = Check(name="nightly", command=night.command, timeout_s=120)
    why = missing(check, NIGHTLY)
    where = f"{settings.base} {head[:12]}"
    if not why:
        print(f"nightly: passed on {where}: no signal")
        return 0
    failed = [
        line.split("::")[-1].split(" ")[0]
        for line in why.splitlines()
        if line.startswith("FAILED ")
    ] or [night.file]
    taken = [int(s.id[2:]) for s in all_signals(kit)]
    number = max(taken, default=0) + 1
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    signal = Signal(
        id=f"S-{number:02d}",
        at=now,
        kind="check",
        source="nightly",
        subject="failed: " + ", ".join(sorted(failed)),
        text=f"The nightly check failed on {where} at {now}:\n{why}"[:2000],
    )
    OWN_SIGNALS.mkdir(parents=True, exist_ok=True)
    path = OWN_SIGNALS / f"{signal.id}.json"
    path.write_text(signal.model_dump_json(indent=2) + "\n")
    print(f"nightly: FAILED on {where}: {', '.join(failed)}")
    print(f"signal {signal.id} written: {path}")
    return 0


def written_requests() -> dict[str, str]:
    """Day 26: each signal key that has a request already, and its name."""
    found = {}
    for path in sorted(INBOX.glob("REQ-S*.md"), key=lambda p: len(p.stem)):
        first = path.read_text(encoding="utf-8").splitlines()[0]
        found[first.removeprefix("Signal: ")] = path.stem
    return found


def cmd_monitor(args: argparse.Namespace) -> int:
    """Day 26: signals become requests; repeated stops become proposals."""
    signals = all_signals(Path(load_factory().kit))
    written = written_requests()
    new = requests(signals, set(written))
    INBOX.mkdir(parents=True, exist_ok=True)
    for text_key, text in new.items():
        name = f"REQ-S{len(written) + 1}"
        (INBOX / f"{name}.md").write_text(text, encoding="utf-8")
        written[text_key] = name
    print("signal  kind      request  key")
    told = set()
    for one in signals:
        name = written.get(signal_key(one), "?")
        mark = "new" if name not in told and signal_key(one) in new else "same"
        told.add(name)
        print(
            f"{one.id:<7} {one.kind:<9} {name:<8} {mark:<4}  {signal_key(one)}"
        )
    print(
        f"signals: {len(signals)}, new requests: {len(new)} in {INBOX}/ "
        "(`factory intake` takes them in)"
    )
    history = Path(args.history)
    found = [summarise(n, run) for n, run in runs(read(history)).items()]
    lines = lessons(found)
    PROPOSALS.parent.mkdir(parents=True, exist_ok=True)
    about = textwrap.wrap(
        f"From {history}, {len(found)} runs. Nothing here is applied: a "
        "person reads it and writes a rule for the repository's AGENTS.md, "
        "or none.",
        72,
    )
    text = ["# Proposed for AGENTS.md", "", *about, ""]
    for line in lines or ["No stop of a change repeated."]:
        text += textwrap.wrap(line, 72, subsequent_indent="  ",
                              break_on_hyphens=False)  # fmt: skip
    PROPOSALS.write_text("\n".join(text) + "\n", encoding="utf-8")
    print(f"proposals: {len(lines)} in {PROPOSALS} (nothing is applied)")
    return 0


def cmd_regret(args: argparse.Namespace) -> int:
    """Day 26: a person says a merged change should not have merged."""
    by = person(args.by)
    if not by:
        raise ValueError("--by YOUR-NAME: a person decides a regret")
    item = load_item(args.item)
    if item.status != "merged":
        raise ValueError(
            f"{item.id} is {item.status}: only a merged change is regretted"
        )
    signals = {one.id: one for one in all_signals(Path(load_factory().kit))}
    if args.signal not in signals:
        raise ValueError(f"no signal {args.signal} (`factory monitor`)")
    sha = fingerprint(signals[args.signal].text)
    word = f"regretted for {args.signal}"
    note(item, "regret", outcome=word, by=by, sha256=sha)
    item.history.append(f"regret: {by}, for {args.signal}, sha256 {sha[:12]}")
    save_item(item)
    print(f"{item.id}: {word}, by {by} (sha256 {sha[:12]} of its text)")
    print("main is as it was: a regret is a person's word, not a revert")
    return 0


def cmd_autonomy(args: argparse.Namespace) -> int:
    """Day 27: the level, the count behind it, and who decides a release."""
    settings = load_valid_factory()
    row, earn = stage(settings, "ship"), settings.autonomy.earn
    events = read(HISTORY)
    if not earn:
        at, clean = 2, 0
        said = "no [autonomy] earn in factory.toml"
        if "earn" in settings.autonomy.model_fields_set:  # Day 30
            said = "earn = 0 in [autonomy] of factory.toml"
        print(f"autonomy: {said}: the stage table decides alone")
    else:
        at, clean = level(events, earn)
        print(f"autonomy: level {at} of 2")
        print(f"merges since the last regret: {clean} (level 2 needs {earn}:")
        print("  `earn` in [autonomy] of factory.toml)")
    regrets = [e for e in events if e.stage == "regret"]
    if regrets:
        last = regrets[-1]
        print(f"last regret: {last.item}, {last.outcome}, by {last.by}")
    mine = people(row, at)
    print("a release now, by risk:")
    for risk in RISKS:
        if risk not in mine.person:
            who = "green evidence is enough"
        elif risk in row.person:
            who = "a person decides (the stage table)"
        else:
            who = f"a person decides (level {at} has not earned it)"
        print(f"  {risk:<7} {who}")
    print(f"earned at level 2: {', '.join(EARNED[2])}; high never is")
    print(f"counted from {HISTORY}: a file nobody signs")
    return 0


def cmd_defense(args: argparse.Namespace) -> int:
    """Day 31: what code can check of a defense; 1 if a row does not hold."""
    rows = checklist()
    print("defense checklist")
    for what, why in rows:
        print(f"  {'FAIL' if why else 'ok  '}  {what}")
        if why:
            print(textwrap.fill(why, 79, initial_indent=" " * 8,
                                subsequent_indent=" " * 8))  # fmt: skip
    good = sum(not why for _, why in rows)
    print(f"defense: {good} of {len(rows)} hold")
    print("(files and fingerprints: whether it is true is for a person)")
    return 0 if good == len(rows) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory",
        description="Turn a request into a verified, shipped change.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="check factory.toml")
    validate.set_defaults(run=cmd_validate)
    check = commands.add_parser("audit", help="is a repository agent-ready?")
    check.add_argument(
        "path",
        nargs="?",
        default="",
        help="a folder (default: repo in factory.toml)",
    )
    check.set_defaults(run=cmd_audit)
    intake = commands.add_parser("intake", help="requests become work items")
    intake.set_defaults(run=cmd_intake)
    sort = commands.add_parser("triage", help="type, risk, ready or not")
    sort.add_argument("item", nargs="?", default="", help="W-NN: one item")
    sort.add_argument(
        "--again", action="store_true", help="triage it again (Day 30)"
    )
    sort.set_defaults(run=cmd_triage)
    spec = commands.add_parser("spec", help="draft a spec per ready item")
    spec.add_argument("item", nargs="?", default="", help="W-NN: one item")
    spec.add_argument(
        "--again",
        action="store_true",
        help="draft it again, over the spec file it has",
    )
    spec.set_defaults(run=cmd_spec)
    ok = commands.add_parser("approve", help="a person approves a spec")
    ok.add_argument("item", help="W-NN")
    ok.add_argument("--by", default="", help="your name")
    ok.set_defaults(run=cmd_approve)
    brief = commands.add_parser("brief", help="what the implementer gets")
    brief.add_argument("item", help="W-NN")
    brief.set_defaults(run=cmd_brief)
    build = commands.add_parser("implement", help="rounds in a worktree")
    build.add_argument("item", help="W-NN")
    build.add_argument(
        "--variant", default="good", help="which kit script plays the model"
    )
    build.add_argument(
        "--again", action="store_true", help="drop the earlier attempt"
    )
    build.add_argument(
        "--live", action="store_true", help="start [implement] live_command"
    )
    build.set_defaults(run=cmd_implement)
    check = commands.add_parser("verify", help="code checks the commit")
    check.add_argument("item", help="W-NN")
    check.set_defaults(run=cmd_verify)
    second = commands.add_parser("review", help="a reviewer reads the diff")
    second.add_argument("item", help="W-NN")
    second.set_defaults(run=cmd_review)
    ship = commands.add_parser("ship", help="merge, wait or refuse")
    ship.add_argument("item", help="W-NN")
    ship.set_defaults(run=cmd_ship)
    say = commands.add_parser("release", help="a person decides a release")
    say.add_argument("item", help="W-NN")
    say.add_argument("--by", default="", help="your name")
    say.add_argument("--reject", action="store_true", help="say no")
    say.set_defaults(run=cmd_release)
    line = commands.add_parser("run", help="every next stage for one item")
    line.add_argument("item", help="W-NN")
    line.add_argument(
        "--variant", default="good", help="which kit script plays the model"
    )
    line.set_defaults(run=cmd_run)
    gate = commands.add_parser("gate", help="run the kit's factory scenarios")
    gate.add_argument("block", choices=["block3", "block4"])
    gate.set_defaults(run=cmd_gate)
    status = commands.add_parser("status", help="the work items")
    status.add_argument("item", nargs="?", default="", help="W-NN: one item")
    status.set_defaults(run=cmd_status)
    past = commands.add_parser("history", help="every run, from the record")
    past.add_argument("item", nargs="?", default="", help="W-NN: one item")
    past.set_defaults(run=cmd_history)
    bench = commands.add_parser("bench", help="play a bench list of the kit")
    bench.add_argument("--list", default="dev", help="bench/factory-LIST.json")
    bench.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="change a setting in the bench's copies only",
    )
    bench.add_argument("--history", default="", help="where the events go")
    bench.add_argument(
        "--final",
        action="store_true",
        help="the sealed list, once, on the frozen tree (Day 29)",
    )
    bench.set_defaults(run=cmd_bench)
    freeze = commands.add_parser("freeze", help="fingerprint the factory")
    freeze.add_argument(
        "--again", action="store_true", help="replace the freeze record"
    )
    freeze.set_defaults(run=cmd_freeze)
    own = commands.add_parser("own-tests", help="tests the kit did not give")
    own.set_defaults(run=cmd_own_tests)
    rates = commands.add_parser("metrics", help="output and outcomes")
    rates.add_argument("file", nargs="?", default="", help="a history file")
    rates.add_argument("--labels", default="", help="a kit list or a .toml")
    rates.add_argument("--out", default="", help="also write the report")
    rates.set_defaults(run=cmd_metrics)
    score = commands.add_parser("score", help="a judge beside your labels")
    score.add_argument("--show", default="", help="RUN: what a judge reads")
    score.add_argument(
        "--labels", default="", help="a .toml (default: labels/mine.toml)"
    )
    score.add_argument("--list", default="label", help="the bench list")
    score.add_argument("--out", default="", help="also write the report")
    score.set_defaults(run=cmd_score)
    better = commands.add_parser("improve", help="keep a change, or not")
    better.add_argument("base", help="the baseline's history file")
    better.add_argument("candidate", help="the candidate's history file")
    better.add_argument(
        "--change", required=True, help="KEY=VALUE as --set, or words"
    )
    better.add_argument("--by", default="", help="your name")
    better.add_argument("--labels", default="dev", help="a kit list or .toml")
    better.set_defaults(run=cmd_improve)
    night = commands.add_parser("nightly", help="the nightly check on main")
    night.set_defaults(run=cmd_nightly)
    watch = commands.add_parser("monitor", help="signals become requests")
    watch.add_argument(
        "--history", default=str(HISTORY), help="the runs to learn from"
    )
    watch.set_defaults(run=cmd_monitor)
    sorry = commands.add_parser("regret", help="a merge a person regrets")
    sorry.add_argument("item", help="W-NN, a merged item")
    sorry.add_argument("--by", default="", help="your name")
    sorry.add_argument("--signal", required=True, help="S-NN, the reason")
    sorry.set_defaults(run=cmd_regret)
    earned = commands.add_parser(
        "autonomy", help="what ships without a person"
    )
    earned.set_defaults(run=cmd_autonomy)
    told = commands.add_parser("defense", help="check notes/defense.md")
    told.set_defaults(run=cmd_defense)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the factory command (see pyproject.toml)."""
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except Waiting as err:  # Day 30: the manual route
        typed = " ".join(sys.argv[1:] if argv is None else argv)
        return print_waiting([str(err)], typed)
    except ValidationError as err:
        problem = err.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        message = f"factory.toml: {where}: {problem['msg']}"
    except (OSError, ValueError, ToolError, tomllib.TOMLDecodeError) as err:
        message = str(err)
    except KeyboardInterrupt:
        message = "interrupted (`factory status` shows where each item is)"
    sys.stdout.flush()  # what was printed so far comes before the error
    print(f"Error: {message}", file=sys.stderr)
    return 1
