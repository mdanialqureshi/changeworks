"""The `changeworks` command (DESIGN §2.8 "CLI").

Each subcommand is a thin wrapper: the work lives in `changeworks.ops`,
`changeworks.replay` and `changeworks.bench`, which take the AWS
session, ``gh`` and command runners as arguments so tests never reach a
network. Read-only commands (``status``, ``cost``, ``metrics``,
``autonomy``, ``history``) print "nothing deployed" rather than fail
when there is no stack.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REGION = "us-east-1"
ROOT = Path.cwd()


def _session() -> Any:
    import boto3
    from botocore.exceptions import ProfileNotFound

    try:
        return boto3.Session(region_name=REGION)
    except ProfileNotFound as exc:
        from changeworks.ops.doctor import MissingProfile

        return MissingProfile(exc)


def _run_capture(argv: Sequence[str]) -> tuple[int, str]:
    done = subprocess.run(
        list(argv), capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def _run_live(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), check=False).returncode


def cmd_doctor(args: argparse.Namespace) -> int:
    from changeworks.ops.doctor import doctor, report

    checks = doctor(
        _session(),
        _run_capture,
        root=ROOT,
        workflow=Path(args.workflow) if args.workflow else None,
    )
    ok, text = report(checks)
    print(text)
    return 0 if ok else 1


def cmd_pause(args: argparse.Namespace) -> int:
    from changeworks.ops.switch import SwitchError, pause

    try:
        result = pause(_session())
    except SwitchError as exc:
        print(f"pause: {exc}", file=sys.stderr)
        return 1
    print("paused: new items and dispatches stop at the next check")
    if result.running:
        print(
            f"{len(result.running)} execution(s) still running; each "
            "stops after its current stage: " + ", ".join(result.running)
        )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    from changeworks.ops.switch import SwitchError, resume

    try:
        resume(_session())
    except SwitchError as exc:
        print(f"resume: {exc}", file=sys.stderr)
        return 1
    print("running: gate approvals sent while paused must be sent again")
    return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    from changeworks.ops.destroy import audit, destroy

    session = _session()
    if args.audit_only:
        result = audit(session)
    else:
        result = destroy(
            session, _run_live, include_bootstrap=args.include_bootstrap
        )
    print(result.summary())
    return 0 if result.clean else 1


def _aws_error(name: str, exc: Exception) -> int:
    print(
        f"{name}: AWS not reachable ({type(exc).__name__}); "
        "sign in with `aws login`",
        file=sys.stderr,
    )
    return 1


def _models(session: Any) -> dict[str, Any]:
    from changeworks.ops.cloudcheck import MODELS_PARAM

    ssm = session.client("ssm")
    try:
        raw = ssm.get_parameter(Name=MODELS_PARAM)["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def cmd_replay(args: argparse.Namespace) -> int:
    from changeworks.ops.history import export, write
    from changeworks.replay import script as scripts
    from changeworks.replay.runner import replay

    names = scripts.available() if args.item == "all" else [args.item]
    events: list[Any] = []
    tags: list[dict[str, Any]] = []
    ok = True
    for name in names:
        try:
            script = scripts.load(scripts.find(name))
        except Exception as exc:  # noqa: BLE001 - shown, exit 2
            print(f"replay: {exc}", file=sys.stderr)
            return 2
        work = Path(args.keep) / script.id if args.keep else None
        result = replay(
            script,
            work=work,
            fixtures=Path(args.fixtures) if args.fixtures else None,
        )
        verdict = "as scripted" if result.ok else "NOT as scripted"
        want = script.expect + (f" {script.refusal}" if script.refusal else "")
        print(f"replay {script.id}: {verdict} (expected {want})")
        ok = ok and result.ok
        if args.export:
            found, labelled = export(result.table.scan())
            for event in found:
                events.append(
                    event.model_copy(
                        update={"run": f"{script.id}/{event.run}"}
                    )
                )
            for tag in labelled:
                tags.append({**tag, "run": f"{script.id}/{tag['run']}"})
    if args.export:
        write(Path(args.export), events, tags)
        print(f"exported {len(events)} events to {args.export}")
    return 0 if ok else 1


def cmd_status(args: argparse.Namespace) -> int:
    from changeworks.ops.deployed import find_table, machine_arn
    from changeworks.ops.status import in_flight, render

    session = _session()
    try:
        table = find_table(session, args.table)
        found = in_flight(session, table, machine_arn(session))
    except Exception as exc:  # noqa: BLE001 - no credentials, no network
        return _aws_error("status", exc)
    print(render(found))
    return 0


def cmd_cost(args: argparse.Namespace) -> int:
    from changeworks.ops.cost import cost, render
    from changeworks.ops.deployed import find_table

    session = _session()
    try:
        table = find_table(session, args.table)
    except Exception:  # noqa: BLE001 - no credentials: nothing to read
        table = None
    print(render(cost(session, table, budget_name=args.budget)))
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    from changeworks.ops.deployed import find_table
    from changeworks.ops.history import export
    from changeworks.ops.metrics import (
        compute,
        from_file,
        labels_by_run,
        render,
    )

    if args.source:
        path = Path(args.source)
        if not path.is_file():
            print(f"metrics: no such file {path}", file=sys.stderr)
            return 1
        try:
            found = from_file(path, args.k)
        except (OSError, ValueError) as exc:
            print(f"metrics: {exc}", file=sys.stderr)
            return 1
        print(render(found, args.k, str(path)))
        return 0
    session = _session()
    try:
        table = find_table(session, args.table)
    except Exception as exc:  # noqa: BLE001 - no credentials, no network
        return _aws_error("metrics", exc)
    if table is None:
        print("metrics: nothing deployed (or use --from FILE)")
        return 0
    events, tags = export(table.scan())
    print(
        render(compute(events, labels_by_run(tags), args.k), args.k, "table")
    )
    return 0


def cmd_autonomy(args: argparse.Namespace) -> int:
    from changeworks.ops.autonomy import bench_escapes, progress, render
    from changeworks.ops.deployed import find_table

    session = _session()
    try:
        table = find_table(session, args.table)
        if table is None:
            print(render(None))
            return 0
        escapes = bench_escapes(_models(session))
        rows = table.scan()
    except Exception as exc:  # noqa: BLE001 - no credentials, no network
        return _aws_error("autonomy", exc)
    now = datetime.now(UTC)
    print(render(progress(rows, now=now, bench_docs_escapes=escapes)))
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    from changeworks.ops.deployed import find_table
    from changeworks.ops.history import export, labels_path, write

    session = _session()
    try:
        table = find_table(session, args.table)
    except Exception as exc:  # noqa: BLE001 - no credentials, no network
        return _aws_error("history", exc)
    if table is None:
        print("history: nothing deployed, nothing to export")
        return 0
    events, tags = export(table.scan())
    out = (
        Path(args.out)
        if args.out
        else (ROOT / "history" / f"remote-{datetime.now(UTC):%Y-%m-%d}.jsonl")
    )
    write(out, events, tags)
    print(
        f"wrote {len(events)} events of {len(tags)} runs to {out} "
        f"(labels: {labels_path(out)})"
    )
    return 0


def cmd_baseline_record(args: argparse.Namespace) -> int:
    from changeworks.ops.baseline import (
        BaselineError,
        GhRuns,
        record,
        render,
    )

    prices = None
    if args.prices:
        try:
            prices = json.loads(Path(args.prices).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"baseline: --prices: {exc}", file=sys.stderr)
            return 1
    out = Path(args.out) if args.out else ROOT / "runs" / "baseline"
    try:
        found = record(
            args.run, GhRuns(_run_capture), out, prices=prices, task=args.task
        )
    except BaselineError as exc:
        print(f"baseline: {exc}", file=sys.stderr)
        return 1
    print(render(found))
    return 0


def cmd_cloud_check(args: argparse.Namespace) -> int:
    from changeworks.ops.cloudcheck import GhCli, cloud_check

    result = cloud_check(
        _session(),
        GhCli(_run_capture),
        repo=args.repo,
        table_name=args.table,
        timeout_s=args.timeout * 60,
    )
    print(result.summary())
    return 0 if result.ok else 1


def cmd_bench(args: argparse.Namespace) -> int:
    from changeworks.bench import minutes
    from changeworks.bench.tasks import TaskError, load_all

    try:
        tasks = load_all(Path(args.tasks), args.task or None)
    except TaskError as exc:
        print(f"bench: {exc}", file=sys.stderr)
        return 2
    needed = minutes.estimate(tasks, args.repeat)
    billing = minutes.GhBilling(_run_capture, included=args.included_minutes)
    check = minutes.check(
        billing, args.repo, needed, minutes_left=args.minutes_left
    )
    print(
        f"bench: {len(tasks)} task(s) x {args.repeat}; Actions minutes: "
        f"{'ok' if check.ok else 'REFUSED'}: {check.detail}"
    )
    if not check.ok:
        return 1
    if args.dry_run:
        print("dry run: nothing filed")
        return 0
    return _bench_live(args, tasks)


def _bench_live(args: argparse.Namespace, tasks: list[Any]) -> int:
    from changeworks.bench.live import GhBench, LiveFactory, preflight
    from changeworks.bench.run import bench_pass, save
    from changeworks.bench.score import Scorer
    from changeworks.ops.cloudcheck import ENGINE_VAR
    from changeworks.ops.deployed import find_table, machine_arn

    session = _session()
    gh = GhBench(_run_capture)
    stamp = datetime.now(UTC)
    out = (
        Path(args.out)
        if args.out
        else (ROOT / "runs" / "bench" / f"{stamp:%Y%m%dT%H%M%SZ}")
    )
    try:
        table = find_table(session, args.table)
        machine = machine_arn(session)
        repo_id = gh.repo_id(args.repo)
        problems = preflight(session, table, machine, repo_id)
        models = _models(session)
        engine = gh.get_variable(args.repo, ENGINE_VAR) or "claude"
    except Exception as exc:  # noqa: BLE001 - no credentials, no network
        return _aws_error("bench", exc)
    for problem in problems:
        print(f"bench: {problem}", file=sys.stderr)
    if problems or table is None:
        return 1
    header = (
        f"bench · {stamp:%Y-%m-%d} · {len(tasks)} task(s) x {args.repeat} · "
        f"{engine} / {models.get('default', '?')} / "
        f"{models.get('route', '?')}"
    )
    factory = LiveFactory(session, gh, args.repo, table, machine, repo_id)
    factory.enable_bench()
    result = None
    try:
        result = bench_pass(
            tasks,
            factory,
            Scorer(args.repo, work=out / "clones"),
            repeat=args.repeat,
            header=header,
            timeout_s=args.timeout * 60,
        )
    finally:
        docs = None
        if result is not None and args.write_docs_escapes:
            escapes, merges = result.docs()
            if result.whole and not args.task and merges:
                docs = escapes
            else:
                print(
                    "bench: bench_docs_escapes not written (needs a whole "
                    "pass with at least one docs would-merge)"
                )
        print(f"bench: {factory.restore(docs)}")
    lines = save(out, result, factory.items(), args.repeat)
    print("\n".join(lines))
    print(f"results in {out}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="changeworks",
        description="Issues to verified pull requests.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="is it safe to deploy and run?")
    p.add_argument("--workflow", help="lint this workflow file too")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("pause", help="stop new items and dispatches")
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("resume", help="clear the pause flag")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser(
        "destroy", help="destroy everything, then audit for leftovers"
    )
    p.add_argument(
        "--audit-only", action="store_true", help="only run the audit"
    )
    p.add_argument(
        "--include-bootstrap",
        action="store_true",
        help="also remove the CDK bootstrap stack (CDKToolkit)",
    )
    p.set_defaults(func=cmd_destroy)

    p = sub.add_parser(
        "replay", help="one scripted item through the stages, offline"
    )
    p.add_argument("item", help="a script id (W-01), a .toml path, or all")
    p.add_argument("--keep", help="keep the work files under this folder")
    p.add_argument("--fixtures", help="recorded GitHub responses folder")
    p.add_argument(
        "--export", help="write the run(s) as Day 22 JSONL to this file"
    )
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("status", help="items in flight and their gates")
    p.add_argument("--table", help="table name (default: stack output)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("cost", help="spend by route and AWS month to date")
    p.add_argument("--table", help="table name (default: stack output)")
    p.add_argument("--budget", help="the AWS Budget's name")
    p.set_defaults(func=cmd_cost)

    p = sub.add_parser("metrics", help="resolved, refusals, cost, pass^k")
    p.add_argument(
        "--from", dest="source", help="an exported Day 22 JSONL file"
    )
    p.add_argument("--table", help="table name (default: stack output)")
    p.add_argument("--k", type=int, default=3, help="k for pass^k (3)")
    p.set_defaults(func=cmd_metrics)

    p = sub.add_parser("autonomy", help="each repo's earned auto-merge")
    p.add_argument("--table", help="table name (default: stack output)")
    p.set_defaults(func=cmd_autonomy)

    p = sub.add_parser("history", help="export the ledger as Day 22 JSONL")
    p.add_argument(
        "--remote",
        action="store_true",
        required=True,
        help="read the deployed table (the only source here)",
    )
    p.add_argument("--out", help="file to write (history/remote-<date>)")
    p.add_argument("--table", help="table name (default: stack output)")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser(
        "cloud-check", help="a fixture item through the deployed stack"
    )
    p.add_argument("--repo", required=True, help="the demo repo owner/name")
    p.add_argument("--table", help="table name (default: stack output)")
    p.add_argument(
        "--timeout", type=int, default=45, help="minutes in all (45)"
    )
    p.set_defaults(func=cmd_cloud_check)

    p = sub.add_parser("baseline", help="the bought baseline's runs")
    baseline = p.add_subparsers(dest="baseline_command", required=True)
    p = baseline.add_parser(
        "record", help="add one baseline run to its ledger and history"
    )
    p.add_argument(
        "--run",
        required=True,
        help="the run's URL (https://github.com/<o>/<r>/actions/runs/<id>)",
    )
    p.add_argument(
        "--prices", help="the dated price table (JSON) for list_usd"
    )
    p.add_argument("--task", help="the bench task this run was (for pass^k)")
    p.add_argument("--out", help="ledger and history folder (runs/baseline)")
    p.set_defaults(func=cmd_baseline_record)

    p = sub.add_parser("bench", help="a frozen bench pass in bench mode")
    p.add_argument("--repo", required=True, help="the bench repo owner/name")
    p.add_argument("--tasks", required=True, help="the tasks directory")
    p.add_argument(
        "--task", action="append", help="run only this task (repeatable)"
    )
    p.add_argument(
        "--repeat", type=int, default=1, help="runs per task (pass^k)"
    )
    p.add_argument("--out", help="results folder (runs/bench/<time>)")
    p.add_argument("--table", help="table name (default: stack output)")
    p.add_argument(
        "--timeout", type=int, default=60, help="minutes per task run (60)"
    )
    p.add_argument(
        "--minutes-left",
        type=int,
        help="Actions minutes left, read off GitHub's billing page",
    )
    p.add_argument(
        "--included-minutes",
        type=int,
        default=2000,
        help="the plan's included minutes (2000 on GitHub Free)",
    )
    p.add_argument(
        "--write-docs-escapes",
        action="store_true",
        help="record the docs escapes for earned autonomy",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="load the tasks and check minutes only",
    )
    p.set_defaults(func=cmd_bench)
    return parser


EXPIRED = {"ExpiredToken", "ExpiredTokenException", "RequestExpired"}
"""Error codes AWS returns once a sign-in session has run out."""


def main(argv: Sequence[str] | None = None) -> int:
    from botocore.exceptions import ClientError, ProfileNotFound

    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ProfileNotFound as exc:
        from changeworks.ops.doctor import ROOT_FIX

        print(f"error: {exc}: {ROOT_FIX}", file=sys.stderr)
        return 2
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in EXPIRED:
            raise
        from changeworks.ops.doctor import ROOT_FIX

        print(
            f"error: your AWS sign-in has expired: {ROOT_FIX}; then run "
            "the command again",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
