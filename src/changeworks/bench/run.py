"""A frozen bench pass: each task through the deployed factory, once.

DESIGN §5: the frozen tasks run in a private repo in **bench mode**,
which "records the would-merge decision instead of merging, so each
task starts from its base"; resolved = would-merge and the hidden
scorer passes; escapes = would-merge but the scorer fails; refusals
a/5, needs-info c/5, false accepts; cost per merged change counts every
run; pass^k. §2.5: the pass is refused when the Actions minutes left
are below its estimate (:mod:`changeworks.bench.minutes`).

For each task, in id order (times ``--repeat``):

1. the repo's default branch must be at the task's ``base_sha``, else
   the task is skipped with the command that moves it (the bench never
   force-pushes);
2. the task's ``holdout/`` is seeded as ``HOLDOUT#<repoId>`` ``SET#<base
   sha>`` (and ``LATEST``), under the prefix ``holdout/`` so each file
   sits two levels below the clone root as in ``bench_tests/holdout``,
   and its IDs read ``holdout/<file>::<test>`` like ``FAIL_TO_PASS``;
3. the issue is filed as the operator (title and body), the
   ``## Comments`` thread posted in order, then labelled
   ``factory:candidate``, so the real webhook starts the item;
4. the execution is followed: ``WaitInfo`` is answered with the task's
   follow-up reply, once (a task with none is recorded ``needs-info``
   and its execution stopped); Gate 1 is approved as drafted; Gate 2
   is never reached in bench mode (if it is, bench mode was not on: the
   execution is stopped and the task fails);
5. after it ends: ``RUN#`` ``RECORD`` and ``ITEM#`` ``MERGE`` are read;
   a would-merge is scored on ``MERGE.head_sha``
   (:mod:`changeworks.bench.score`); then the draft PR is closed, its
   branch deleted and the issue closed.

Rules decided here (the design is silent):

- **Bench mode** is ``models.bench_repos`` (the repo ID added to the
  ``/changeworks/models`` parameter, which the merge Lambda can already
  read); it is put back as it was when the pass ends, whatever happens.
- **The comment thread** is posted by the operator, bodies only:
  GitHub cannot post as another login. The factory reads comments only
  as replies after it asks, so a thread filed before the label reaches
  a model only through a needs-info round.
- **Matched** (the factory decided as the task expects): ``accept`` is
  a would-merge; ``needs-info`` is an ask, then the follow-up's ``code``
  if it has one (else a would-merge); ``reject`` is a refusal with the
  task's ``code``. A **false accept** is a would-merge on a task not
  expected to be accepted.
- **Time**: ``timeout_s`` per task run (60 minutes), not counting time
  in ``WaitForReset`` (a plan throttle waits for its reset); on timeout
  the execution is stopped.
- **Results** go to ``<out>/results.jsonl`` (one row per task run, no
  issue, spec, patch or scorer text), ``<out>/summary.txt``, and
  ``<out>/history.jsonl`` with its ``.labels.jsonl`` (the Day 22 export
  of those executions, each labelled with its ``task`` and
  ``resolved``), so ``changeworks metrics --from`` reads the pass.
- **``bench_docs_escapes``** (what the escape monitor reads for earned
  autonomy) is written only when asked, only after a whole pass (every
  task of the directory, none skipped) with at least one ``docs``
  would-merge.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from changeworks.bench.score import Score
from changeworks.bench.tasks import Task
from changeworks.core.stats import fmt_rate
from changeworks.ops.history import export, labels_path, write
from changeworks.ops.metrics import pass_k
from changeworks.ops.records import money

RUNNING = "RUNNING"
TIMEOUT_S = 60 * 60
POLL_S = 30
THROTTLE_WAIT = "WaitForReset"


class Factory(Protocol):
    """The deployed factory as a bench pass drives it."""

    repo_id: int

    def main_sha(self) -> str: ...

    def seed_holdouts(self, task: Task) -> int: ...

    def file(self, task: Task) -> int: ...

    def find(self, issue: int) -> str | None: ...

    def state(self, execution: str) -> tuple[str, list[str]]: ...

    def reply(self, issue: int, text: str) -> None: ...

    def approve(self, issue: int, execution: str) -> str | None: ...

    def rows(self, issue: int, execution: str) -> dict[str, dict]: ...

    def stop(self, execution: str) -> None: ...

    def tidy(self, issue: int, execution: str | None) -> list[str]: ...

    def items(self) -> list[dict[str, Any]]: ...


ScoreFn = Callable[[Task, str], Score]


@dataclass
class TaskResult:
    task: str
    task_class: str
    group: str
    expected: str
    run: int = 1
    decision: str = ""  # would-merge needs-info refused stopped skipped
    refusal: str = ""
    stop: str = ""
    asked: bool = False
    would_merge: bool = False
    would_route: str = ""
    scored: bool | None = None
    score_summary: str = ""
    resolved: bool = False
    escape: bool = False
    matched: bool = False
    false_accept: bool = False
    execution: str = ""
    issue: int | None = None
    states: list[str] = field(default_factory=list)
    detail: str = ""
    seconds: float = 0.0


def judge(
    task: Task,
    result: TaskResult,
    record: dict[str, Any],
    merge: dict[str, Any],
    scored: Score | None,
) -> TaskResult:
    """Fill in the decision fields of ``result`` (pure)."""
    meta = task.meta
    result.stop = str(record.get("stop") or result.stop or "")
    result.refusal = str(record.get("refusal") or "")
    result.would_merge = bool(
        record.get("would_merge") or merge.get("would_merge")
    )
    result.would_route = str(merge.get("would_route") or "")
    if result.would_merge:
        result.decision = "would-merge"
    elif result.refusal:
        result.decision = "refused"
    elif result.asked and not record:
        result.decision = "needs-info"
    elif not result.decision:
        result.decision = "stopped"
    if scored is not None:
        result.scored = scored.passed
        result.score_summary = scored.summary
    result.resolved = (
        result.would_merge and scored is not None and (scored.passed)
    )
    result.escape = result.would_merge and not result.resolved
    if meta.expected == "accept":
        result.matched = result.would_merge
    elif meta.expected == "needs-info":
        follow = meta.follow_up
        if not result.asked:
            result.matched = False
        elif follow is None:
            result.matched = True
        elif follow.code:
            result.matched = result.refusal == follow.code
        else:
            result.matched = result.would_merge
    else:
        result.matched = bool(result.refusal) and (
            not meta.code or result.refusal == meta.code
        )
    result.false_accept = result.would_merge and meta.expected != "accept"
    return result


def run_task(
    task: Task,
    factory: Factory,
    scorer: ScoreFn,
    *,
    run: int = 1,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Any] = time.sleep,
    timeout_s: float = TIMEOUT_S,
    poll_s: float = POLL_S,
    out: Callable[[str], Any] = print,
) -> TaskResult:
    """One task run, start to tidy; never raises for the task's sake."""
    meta = task.meta
    result = TaskResult(meta.id, meta.task_class, meta.group, meta.expected)
    result.run = run
    start = clock()
    main = factory.main_sha()
    if main != meta.base_sha:
        result.decision = "skipped"
        result.detail = (
            f"default branch is at {main[:12]}, the task needs "
            f"{meta.base_sha[:12]} ({meta.base_ref}); move it with "
            f"`git push --force origin {meta.base_sha}:refs/heads/main` "
            f"in the bench repo, then rerun with --task {meta.id}"
        )
        out(f"{meta.id}: skipped ({result.detail})")
        return result
    issue: int | None = None
    execution: str | None = None
    try:
        count = factory.seed_holdouts(task)
        issue = factory.file(task)
        result.issue = issue
        out(f"{meta.id}: filed #{issue} ({count} holdout IDs seeded)")
        deadline = start + timeout_s
        while execution is None:
            execution = factory.find(issue)
            if execution is None:
                if clock() >= deadline:
                    raise TimeoutError("no execution started")
                sleep(poll_s)
        result.execution = execution
        replied = approved = False
        while True:
            status, states = factory.state(execution)
            result.states = states
            current = states[-1] if states else ""
            if status != RUNNING:
                break
            if current == THROTTLE_WAIT:
                deadline += poll_s
            if current == "WaitInfo":
                result.asked = True
                follow = meta.follow_up
                if follow is None:
                    factory.stop(execution)
                    result.decision = "needs-info"
                    break
                if not replied:
                    factory.reply(issue, follow.reply)
                    replied = True
                    out(f"{meta.id}: answered the ask with the follow-up")
            if current == "Gate1" and not approved:
                spec8 = factory.approve(issue, execution)
                if spec8:
                    approved = True
                    out(f"{meta.id}: Gate 1 approved {spec8}")
            if current == "Gate2":
                factory.stop(execution)
                result.decision = "stopped"
                result.detail = "reached Gate 2: bench mode was not on"
                break
            if clock() >= deadline:
                factory.stop(execution)
                result.decision = "stopped"
                result.detail = f"timed out in {current or 'start'}"
                break
            sleep(poll_s)
        result.asked = result.asked or "WaitInfo" in result.states
        rows = factory.rows(issue, execution)
        record, merge = rows.get("RECORD", {}), rows.get("MERGE", {})
        scored = None
        head = str(merge.get("head_sha") or "")
        if (record.get("would_merge") or merge.get("would_merge")) and head:
            scored = scorer(task, head)
        judge(task, result, record, merge, scored)
    except Exception as exc:  # noqa: BLE001 - one task never ends the pass
        result.decision = result.decision or "error"
        result.detail = result.detail or f"{type(exc).__name__}: {exc}"
        if execution:
            with contextlib.suppress(Exception):  # tidy below still runs
                factory.stop(execution)
    finally:
        if issue is not None:
            notes = factory.tidy(issue, execution)
            if notes:
                out(f"{meta.id}: tidied ({'; '.join(notes)})")
    result.seconds = round(clock() - start, 1)
    verdict = "resolved" if result.resolved else result.decision
    out(f"{meta.id}: {verdict}{' (matched)' if result.matched else ''}")
    return result


@dataclass
class BenchResult:
    started: str
    tasks: int
    results: list[TaskResult] = field(default_factory=list)
    header: str = ""
    paid_usd: Decimal = Decimal(0)
    list_usd: Decimal = Decimal(0)

    @property
    def ran(self) -> list[TaskResult]:
        return [r for r in self.results if r.decision != "skipped"]

    @property
    def skipped(self) -> list[TaskResult]:
        return [r for r in self.results if r.decision == "skipped"]

    @property
    def whole(self) -> bool:
        return not self.skipped and self.tasks > 0

    def docs(self) -> tuple[int, int]:
        """``(escapes, would-merges)`` of ``docs`` tasks."""
        merges = [
            r for r in self.ran if r.task_class == "docs" and r.would_merge
        ]
        return sum(r.escape for r in merges), len(merges)


def summarise(result: BenchResult, repeat: int = 1) -> list[str]:
    ran = result.ran
    n = len(ran)
    group = Counter(r.group for r in ran)
    resolved = sum(r.resolved for r in ran)
    would = [r for r in ran if r.would_merge]
    refused_ok = sum(r.matched for r in ran if r.group == "out-of-scope")
    asked = sum(r.asked for r in ran if r.group == "underspecified")
    lines = [result.header or f"bench · {result.started}"]
    lines.append(f"  tasks run: {n} (skipped {len(result.skipped)})")
    rows = [
        ("resolved", fmt_rate(resolved, n)),
        (
            "refusals (expected code)",
            fmt_rate(refused_ok, group["out-of-scope"]),
        ),
        ("needs-info asked", fmt_rate(asked, group["underspecified"])),
        ("false accepts", str(sum(r.false_accept for r in ran))),
        (
            "escapes (of would-merge)",
            fmt_rate(sum(r.escape for r in would), len(would)),
        ),
        ("matched expectation", fmt_rate(sum(r.matched for r in ran), n)),
    ]
    esc, docs = result.docs()
    rows.append(("docs escapes", f"{esc}/{docs} docs would-merges"))
    per = "n/a (nothing resolved)"
    if resolved:
        per = (
            f"paid ${result.paid_usd / resolved:.4f}, "
            f"list ${result.list_usd / resolved:.4f}"
        )
    rows.append(
        (
            "spend",
            f"paid ${result.paid_usd:.4f}, list ${result.list_usd:.4f}",
        )
    )
    rows.append(("per resolved change", per))
    if repeat > 1:
        by_task: dict[str, list[bool]] = {}
        for r in ran:
            by_task.setdefault(r.task, []).append(r.resolved)
        passed, tasks = pass_k(by_task, repeat)
        rows.append((f"pass^{repeat}", fmt_rate(passed, tasks)))
    width = max(len(name) for name, _ in rows)
    lines += [f"  {name:<{width}}  {value}" for name, value in rows]
    lines.append("  task     class          expected    decision     result")
    for r in result.results:
        mark = (
            "resolved"
            if r.resolved
            else "ESCAPE"
            if r.escape
            else "matched"
            if r.matched
            else r.detail[:60] or "-"
        )
        lines.append(
            f"  {r.task:<8} {r.task_class:<14} {r.expected:<11} "
            f"{(r.refusal or r.decision):<12} {mark}"
        )
    return lines


def bench_pass(
    tasks: Sequence[Task],
    factory: Factory,
    scorer: ScoreFn,
    *,
    repeat: int = 1,
    header: str = "",
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    **follow: Any,
) -> BenchResult:
    """Every task (``repeat`` times each), then the pass's spend."""
    result = BenchResult(
        started=now().strftime("%Y-%m-%d %H:%M UTC"),
        tasks=len(tasks),
        header=header,
    )
    for task in tasks:
        for n in range(1, max(1, repeat) + 1):
            result.results.append(
                run_task(task, factory, scorer, run=n, **follow)
            )
    return result


def history_of(
    result: BenchResult, items: list[dict[str, Any]]
) -> tuple[list, list[dict[str, Any]]]:
    """The pass's executions as Day 22 events and labelled tags."""
    runs = {r.execution: r for r in result.results if r.execution}
    events, tags = export(items)
    events = [e for e in events if e.run in runs]
    tags = [t for t in tags if t["run"] in runs]
    for tag in tags:
        mine = runs[tag["run"]]
        tag["task"] = mine.task
        tag["resolved"] = mine.resolved
    result.paid_usd = sum((money(t["paid_usd"]) for t in tags), Decimal(0))
    result.list_usd = sum((money(t["list_usd"]) for t in tags), Decimal(0))
    return events, tags


def save(
    out: Path,
    result: BenchResult,
    items: list[dict[str, Any]],
    repeat: int = 1,
) -> list[str]:
    """Write results, history and summary under ``out``; the summary."""
    out.mkdir(parents=True, exist_ok=True)
    events, tags = history_of(result, items)
    write(out / "history.jsonl", events, tags)
    (out / "results.jsonl").write_text(
        "".join(
            json.dumps(asdict(r), sort_keys=True) + "\n"
            for r in result.results
        ),
        encoding="utf-8",
    )
    lines = summarise(result, repeat)
    (out / "summary.txt").write_text("\n".join(lines) + "\n", "utf-8")
    return lines


def written(out: Path) -> list[Path]:
    history = out / "history.jsonl"
    return [
        out / "results.jsonl",
        out / "summary.txt",
        history,
        labels_path(history),
    ]
